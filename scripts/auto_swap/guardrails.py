"""Pre-trade safety guardrails for auto-swapping crashed EVM tokens."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial, wraps
from pathlib import Path
from threading import RLock
from typing import Any, Callable
from urllib.parse import quote

import httpx

from .cex_cache import CexPriceCache, fetch_bitget_online_symbols, meets_volume_floor, select_reference_bid
from .config import BotConfig, EVM_CHAINS, LIFI_DIAMOND, SUPPLY_LOOKBACK_BLOCKS, sanitize_text
from .direct_router import quote_direct_buy_async, quote_direct_sell_async
from .parser import SpikeAlert

log = logging.getLogger(__name__)
_HEAD_BLOCK_CACHE: dict[int, tuple[int, float]] = {}
_DECIMALS_CACHE: dict[tuple[int, str], int] = {}
PROBE_ADDRESS = "0x0000000000000000000000000000000000000001"
POOL_ID_RE = re.compile(r"^0x(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
DEXSCREENER_CHAINS = {
    1: "ethereum", 56: "bsc", 8453: "base", 42161: "arbitrum", 10: "optimism",
    137: "polygon", 43114: "avalanche", 59144: "linea",
}


@dataclass
class GuardrailResult:
    ok: bool
    reason: str
    buy_quote: dict[str, Any] | None = None
    sell_quote: dict[str, Any] | None = None
    roundtrip_ratio: float | None = None
    buy_gas_usd: float | None = None
    pool_liquidity_usd: float | None = None
    cex_venue: str | None = None
    cex_price: float | None = None
    cex_premium_pct: float | None = None
    exploit_mode: bool = False

    def __post_init__(self) -> None:
        self.reason = sanitize_text(str(self.reason))


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON with fsync and unique temp file to prevent torn or racing writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _tx_key(tx_hash: str) -> str:
    return "0x" + tx_hash.lower().removeprefix("0x")


def _locked(method):
    """Serialize ledger snapshots and mutations across receipt workers and the event loop."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._state_lock:
            return method(self, *args, **kwargs)
    return wrapped


class RiskState:
    """Durable per-token cooldown, pending-tx ledger, and daily spend circuit breaker."""

    def __init__(self, path: Path):
        self.execution_lock = asyncio.Lock()
        self._state_lock = RLock()
        self._inflight_txs: set[str] = set()
        self._active_reservations: dict[str, float] = {}
        self._token_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self.path = path
        self.load_error = False
        self.data = self._load()

    def token_lock(self, chain_id: int, token_ca: str) -> asyncio.Lock:
        key = (chain_id, token_ca.lower())
        lock = self._token_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._token_locks[key] = lock
        return lock

    def _empty_state(self) -> dict[str, Any]:
        return {
            "day": self._today(),
            "trades": 0,
            "spent_usdc": 0.0,
            "cooldowns": {},
            "supplies": {},
            "pending_txs": {},
            "settled_txs": {},
        }

    def _load(self) -> dict[str, Any]:
        marker = self.path.with_name(f"{self.path.name}.halted")
        self.load_error = marker.exists()
        if not self.path.exists():
            return self._empty_state()
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("state root must be a JSON object")
            base = self._empty_state()
            base.update(loaded)
            if not isinstance(base.get("cooldowns"), dict):
                base["cooldowns"] = {}
            if not isinstance(base.get("supplies"), dict):
                base["supplies"] = {}
            for name in ("pending_txs", "settled_txs"):
                base[name] = {_tx_key(k): v for k, v in base[name].items()}
            return base
        except Exception as exc:
            self.load_error = True
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}")
            try:
                marker.touch()
                os.replace(self.path, backup)
                log.error("RiskState file corrupt (%s); backed up to %s and halting new trades", exc, backup)
            except OSError:
                log.error("RiskState file corrupt (%s); halting new trades", exc)
            return self._empty_state()

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _roll_day(self) -> None:
        today = self._today()
        if self.data.get("day") != today:
            self.data["day"] = today
            self.data["trades"] = 0
            self.data["spent_usdc"] = 0.0

    @_locked
    def save(self) -> None:
        atomic_write_json(self.path, self.data)

    @_locked
    def mark_inflight(self, tx_hash: str) -> None:
        self._inflight_txs.add(_tx_key(tx_hash))

    @_locked
    def unmark_inflight(self, tx_hash: str) -> None:
        self._inflight_txs.discard(_tx_key(tx_hash))

    @_locked
    def is_inflight(self, tx_hash: str) -> bool:
        return _tx_key(tx_hash) in self._inflight_txs

    @_locked
    def reserve_buy(self, reservation_id: str, usdc: float) -> None:
        if not math.isfinite(usdc) or usdc < 0:
            raise ValueError("invalid buy reservation")
        self._active_reservations[reservation_id] = usdc

    @_locked
    def release_reservation(self, reservation_id: str) -> None:
        self._active_reservations.pop(reservation_id, None)

    @_locked
    def _pending_buy_totals(self, exclude_reservation_id: str | None = None) -> tuple[int, float]:
        pending = self.data.get("pending_txs") or {}
        amounts = [amount for key, amount in self._active_reservations.items() if key != exclude_reservation_id]
        count = len(amounts)
        spent = sum(amounts, 0.0)
        for rec in pending.values():
            if not isinstance(rec, dict) or rec.get("side") != "buy":
                continue
            count += 1
            spent += float(rec.get("usdc", 0.0) or 0.0)
        return count, spent

    @_locked
    def has_pending_buy(self, chain_id: int, token_ca: str) -> bool:
        ca = token_ca.lower()
        for rec in (self.data.get("pending_txs") or {}).values():
            if (isinstance(rec, dict) and rec.get("side") == "buy"
                    and int(rec.get("chain_id", -1)) == chain_id
                    and str(rec.get("token_ca", "")).lower() == ca):
                return True
        return False

    def has_pending_sell(self, pos_id: str) -> bool:
        return any(r.get("side") == "sell" and r.get("pos_id") == pos_id for r in self.pending_txs())

    def pending_nonces(self, wallet: str, chain_id: int) -> set[int]:
        return {int(r["nonce"]) for r in self.pending_txs()
                if r.get("nonce") is not None and str(r.get("wallet", "")).lower() == wallet.lower()
                and r.get("from_chain_id", r.get("chain_id")) == chain_id}

    @_locked
    def is_settled(self, tx_hash: str) -> bool:
        return _tx_key(tx_hash) in self.data["settled_txs"]

    @_locked
    def drop_pending_tx(self, tx_hash: str) -> dict | None:
        rec = self.data["pending_txs"].pop(_tx_key(tx_hash), None)
        if rec is not None:
            key = f"{rec['chain_id']}:{rec['token_ca']}"
            cooldowns = self.data["cooldowns"]
            if rec.get("side") == "buy" and cooldowns.get(key) == rec.get("created_at"):
                if rec.get("previous_cooldown") is None:
                    cooldowns.pop(key, None)
                else:
                    cooldowns[key] = rec["previous_cooldown"]
            self.save()
        return rec

    @_locked
    def check_limits(
        self,
        chain_id: int,
        token_ca: str,
        cfg: BotConfig,
        now: float | None = None,
        spend_usd: float | None = None,
        exclude_reservation_id: str | None = None,
    ) -> str | None:
        if self.load_error:
            return "상태 파일 손상 감지 — 수동 복구 전 거래 중단"
        self._roll_day()
        now = time.time() if now is None else now
        ca = token_ca.lower()
        planned = cfg.buy_usdc if spend_usd is None else float(spend_usd)
        pending_trades, pending_spent = self._pending_buy_totals(exclude_reservation_id)
        total_trades = int(self.data.get("trades", 0)) + pending_trades
        total_spent = float(self.data.get("spent_usdc", 0.0)) + pending_spent
        if total_trades >= cfg.max_daily_trades:
            return f"일일 최대 거래 횟수 초과 ({total_trades}/{cfg.max_daily_trades})"
        if total_spent + planned > cfg.max_daily_usdc:
            return f"일일 최대 투입 한도 초과 ({total_spent:.2f}+{planned:.2f} > {cfg.max_daily_usdc:.2f} USDC)"
        if self.has_pending_buy(chain_id, ca):
            return "동일 토큰 미확정(pending) 매수 트랜잭션 존재"
        key = f"{chain_id}:{ca}"
        last = float(self.data.get("cooldowns", {}).get(key, 0))
        if now - last < cfg.token_cooldown_sec:
            remain = int(cfg.token_cooldown_sec - (now - last))
            return f"동일 토큰 쿨다운 중 ({remain}초 남음)"
        return None

    @_locked
    def register_pending_tx(
        self,
        tx_hash: str,
        chain_id: int,
        token_ca: str,
        usdc: float,
        *,
        side: str = "buy",
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        """Persist broadcast TX immediately so timeouts/restarts cannot trigger duplicate orders."""
        tx_key = _tx_key(tx_hash)
        if self.is_settled(tx_key) or tx_key in self.data["pending_txs"]:
            return
        self._roll_day()
        now = time.time() if now is None else now
        ca = token_ca.lower()
        record = {
            **(meta or {}),
            "tx_hash": tx_key,
            "chain_id": chain_id,
            "token_ca": ca,
            "usdc": float(usdc),
            "side": side,
            "day": self._today(),
            "created_at": now,
        }
        self.data.setdefault("pending_txs", {})[tx_key] = record
        if side == "buy":
            key = f"{chain_id}:{ca}"
            record["previous_cooldown"] = self.data["cooldowns"].get(key)
            self.data["cooldowns"][key] = now
        self.save()

    @_locked
    def settle_pending_tx(
        self,
        tx_hash: str,
        succeeded: bool,
        *,
        actual_usdc: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        tx_key = _tx_key(tx_hash)
        settled = self.data["settled_txs"]
        if tx_key in settled:
            return None
        rec = self.data["pending_txs"].get(tx_key)
        if rec is None:
            return None
        now = time.time() if now is None else now
        spent = float(rec.get("usdc", 0.0) if actual_usdc is None else actual_usdc) if succeeded else 0.0
        self._roll_day()
        if succeeded and rec.get("side") == "buy":
            self.data["trades"] = int(self.data.get("trades", 0)) + 1
            self.data["spent_usdc"] = float(self.data.get("spent_usdc", 0.0)) + spent
            self.data.setdefault("cooldowns", {})[f"{rec['chain_id']}:{str(rec['token_ca']).lower()}"] = now
        del self.data["pending_txs"][tx_key]
        settled[tx_key] = {"side": rec["side"], "chain_id": rec["chain_id"], "token_ca": rec["token_ca"],
                           "usdc": spent, "ts": now}
        while len(settled) > 300:
            del settled[next(iter(settled))]
        self.save()
        return rec

    @_locked
    def pending_txs(self) -> list[dict[str, Any]]:
        return [dict(v) for v in (self.data.get("pending_txs") or {}).values() if isinstance(v, dict)]

    @_locked
    def record_trade(self, chain_id: int, token_ca: str, usdc: float, now: float | None = None) -> None:
        self._roll_day()
        now = time.time() if now is None else now
        ca = token_ca.lower()
        self.data["trades"] = int(self.data.get("trades", 0)) + 1
        self.data["spent_usdc"] = float(self.data.get("spent_usdc", 0.0)) + usdc
        self.data.setdefault("cooldowns", {})[f"{chain_id}:{ca}"] = now
        self.save()


def to_atomic(amount: float, decimals: int) -> str:
    return str(int(Decimal(str(amount)) * (Decimal(10) ** decimals)))


async def _rpc_call(client: httpx.AsyncClient, rpc_url: str, method: str, params: list[Any]) -> Any:
    r = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=6.0)
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise RuntimeError(str(body["error"]))
    return body.get("result")


def update_head_block(chain_id: int, block_number: int) -> None:
    now = time.monotonic()
    previous = _HEAD_BLOCK_CACHE.get(chain_id)
    if previous is None or block_number >= previous[0] or now - previous[1] >= 5:
        _HEAD_BLOCK_CACHE[chain_id] = block_number, now


async def check_supply_inflation(
    client: httpx.AsyncClient,
    chain_id: int,
    token_ca: str,
    max_inflation_pct: float,
    state: RiskState,
    rpc_url: str | None = None,
) -> str | None:
    """Detect infinite-mint exploits by comparing latest totalSupply against prior blocks.

    Fails closed when neither historical state nor a previously verified baseline is available.
    """
    rpc_url = rpc_url or EVM_CHAINS[chain_id].rpc
    ca = token_ca.lower()
    call = {"to": ca, "data": "0x18160ddd"}
    lookback = SUPPLY_LOOKBACK_BLOCKS.get(chain_id, 100)

    async def historical(block):
        try:
            value = int(await _rpc_call(client, rpc_url, "eth_call", [call, hex(block)]), 16)
            return value if value > 0 else None
        except Exception:
            return None

    try:
        head = _HEAD_BLOCK_CACHE.get(chain_id)
        latest = _rpc_call(client, rpc_url, "eth_call", [call, "latest"])
        prior_block = None
        prior_supply = None
        if head and time.monotonic() - head[1] < 5:
            prior_block = max(1, head[0] - lookback)
            latest_hex, prior_supply = await asyncio.gather(latest, historical(prior_block))
        else:
            head_hex, latest_hex = await asyncio.gather(
                _rpc_call(client, rpc_url, "eth_blockNumber", []), latest, return_exceptions=True,
            )
            if isinstance(latest_hex, BaseException):
                raise latest_hex
            if isinstance(head_hex, str) and head_hex.startswith("0x"):
                block = int(head_hex, 16)
                update_head_block(chain_id, block)
                prior_block = max(1, block - lookback)
                prior_supply = await historical(prior_block)
        if not isinstance(latest_hex, str) or not latest_hex.startswith("0x") or len(latest_hex) < 3:
            return "totalSupply 조회 불가 (비표준 토큰)"
        latest_supply = int(latest_hex, 16)
        if latest_supply <= 0:
            return "totalSupply가 0인 토큰"

        key = f"{chain_id}:{ca}"
        checked_history = prior_supply is not None
        if not checked_history:
            cached = state.data["supplies"].get(key)
            if (isinstance(cached, dict) and isinstance(cached.get("supply"), int)
                    and isinstance(cached.get("block"), int) and cached["block"] > 0
                    and isinstance(cached.get("ts"), (float, int)) and 0 <= time.time() - cached["ts"] < 24 * 3600):
                prior_supply = cached["supply"]

        if prior_supply is None or prior_supply <= 0:
            return "과거 totalSupply 기준선 조회 불가 (무한 발행 검증 실패)"

        inflation_pct = (latest_supply - prior_supply) / prior_supply * 100.0
        if inflation_pct > max_inflation_pct:
            return f"무한 발행(totalSupply) 의심 (+{inflation_pct:.2f}% 급증)"

        # Only cache baseline AFTER verifying it has not inflated.
        if checked_history:
            with state._state_lock:
                state.data["supplies"][key] = {"supply": prior_supply, "block": prior_block, "ts": time.time()}
                state.save()
    except Exception as exc:
        return f"토큰 공급량 검증 실패 ({sanitize_text(str(exc))})"
    return None


async def check_pool_liquidity(
    client: httpx.AsyncClient,
    chain_id: int,
    token_ca: str,
    min_liq_usd: float,
    pool_id: str | None = None,
) -> tuple[str | None, float | None]:
    raw_pool = (pool_id or "").strip()
    if raw_pool and not POOL_ID_RE.fullmatch(raw_pool):
        return "유효하지 않은 풀 ID 형식", None
    pid = raw_pool.lower()
    ca = token_ca.strip().lower()
    try:
        chain = DEXSCREENER_CHAINS[chain_id]
        url = (
            f"https://api.dexscreener.com/latest/dex/pairs/{chain}/{pid}"
            if pid
            else f"https://api.dexscreener.com/latest/dex/tokens/{ca}"
        )
        response = await client.get(url, timeout=5.0)
        response.raise_for_status()
        body = response.json()
        pairs = body.get("pairs")
        if not isinstance(pairs, list):
            single = body.get("pair")
            pairs = [single] if isinstance(single, dict) else []
        max_liq = 0.0
        for pair in pairs:
            if not isinstance(pair, dict) or pair.get("chainId") != chain:
                continue
            if pid:
                if str(pair.get("pairAddress") or "").lower() != pid:
                    continue
                base_addr = str((pair.get("baseToken") or {}).get("address") or "").lower()
                quote_addr = str((pair.get("quoteToken") or {}).get("address") or "").lower()
                if ca not in (base_addr, quote_addr):
                    continue
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
            if math.isfinite(liquidity) and liquidity > 0:
                max_liq = max(max_liq, liquidity)
    except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        return f"유동성 조회 실패 ({sanitize_text(str(exc))})", None
    if max_liq < min_liq_usd:
        label = f"해당 풀 ${max_liq:,.0f}" if pid else f"${max_liq:,.0f}"
        return f"풀 유동성 부족 ({label} < ${min_liq_usd:,.0f})", max_liq
    return None, max_liq


async def _fetch_best_bid(
    client: httpx.AsyncClient,
    symbol: str,
    preferred_venues: set[str] | None = None,
    venue_symbols: dict[str, str] | None = None,
    strict_preferred: bool = False,
    min_volume_usd: float = 0.0,
    *,
    cache: CexPriceCache | None = None,
) -> tuple[str, float] | None:
    volume_required = min_volume_usd > 0
    ticker = "24hr" if volume_required else "bookTicker"
    kucoin_endpoint = "stats" if volume_required else "orderbook/level1"
    tickers = (
        ("Binance", f"https://data-api.binance.vision/api/v3/ticker/{ticker}?symbol={{}}USDT", (), "bidPrice", "quoteVolume"),
        ("OKX", "https://www.okx.com/api/v5/market/ticker?instId={}-USDT", ("data", 0), "bidPx", "volCcy24h"),
        ("Bybit", "https://api.bybit.com/v5/market/tickers?category=spot&symbol={}USDT", ("result", "list", 0), "bid1Price", "turnover24h"),
        ("Gate", "https://api.gateio.ws/api/v4/spot/tickers?currency_pair={}_USDT", (0,), "highest_bid", "quote_volume"),
        ("MEXC", f"https://api.mexc.com/api/v3/ticker/{ticker}?symbol={{}}USDT", (), "bidPrice", "quoteVolume"),
        ("Bitget", "https://api.bitget.com/api/v2/spot/market/ticker?symbol={}USDT", ("data", 0), "bidPr", "usdtVolume"),
        ("KuCoin", f"https://api.kucoin.com/api/v1/market/{kucoin_endpoint}?symbol={{}}-USDT", ("data",),
         "buy" if volume_required else "bestBid", "volValue"),
    )
    if venue_symbols is not None and preferred_venues is None:
        preferred_venues = set(venue_symbols)
    if strict_preferred and preferred_venues is not None:
        tickers = tuple(t for t in tickers if t[0] in preferred_venues and
                        (venue_symbols is None or t[0] in venue_symbols))

    async def fetch_bid(venue: str, url: str, path: tuple[str | int, ...], bid_field: str, vol_field: str) -> float | None:
        sym = (venue_symbols or {}).get(venue, symbol).strip().upper()
        response = await client.get(url.format(quote(sym, safe="")), timeout=4.0)
        response.raise_for_status()
        row = response.json()
        for key in path:
            row = row[key]
        if volume_required:
            if not meets_volume_floor(row.get(vol_field), min_volume_usd):
                return None
            if venue == "Bitget":
                online = await (cache.bitget_online_symbols(client) if cache else fetch_bitget_online_symbols(client))
                if online is not None and f"{sym}USDT" not in online:
                    return None
        return float(row[bid_field])

    bids = await asyncio.gather(*(fetch_bid(*ticker) for ticker in tickers), return_exceptions=True)
    venue_bids: dict[str, float] = {}
    for (venue, *_), bid in zip(tickers, bids):
        if isinstance(bid, float) and math.isfinite(bid) and bid > 0:
            venue_bids[venue] = bid
    return select_reference_bid(venue_bids, preferred_venues, strict_preferred)


async def check_cex_reference(
    client: httpx.AsyncClient,
    symbol: str,
    dex_price_usd: float,
    min_premium_pct: float,
    cache: CexPriceCache | None = None,
    *,
    preferred_venues: set[str] | None = None,
    force_live: bool = False,
    max_age_sec: float = 15.0,
    venue_symbols: dict[str, str] | None = None,
    strict_preferred: bool = False,
    min_volume_usd: float = 0.0,
) -> tuple[str | None, str | None, float | None, float | None]:
    if not force_live and cache is not None and cache.min_volume_usd >= min_volume_usd and cache.is_fresh(max_age_sec):
        best = cache.get_best_bid(symbol, max_age_sec, preferred_venues,
                                  venue_symbols=venue_symbols, strict_preferred=strict_preferred)
    else:
        best = await _fetch_best_bid(client, symbol, preferred_venues, venue_symbols, strict_preferred,
                                     min_volume_usd=min_volume_usd, cache=cache)
    if best is None:
        return "주요 CEX 미상장 토큰 (러그풀 방지)", None, None, None
    best_venue, best_bid = best
    if not math.isfinite(dex_price_usd) or dex_price_usd <= 0:
        return "DEX 매수가 검증 실패", best_venue, best_bid, None
    premium_pct = (best_bid / dex_price_usd - 1.0) * 100.0
    if premium_pct < min_premium_pct:
        return (
            f"CEX 대비 할인율 부족 ({best_venue} ${best_bid:.6f} · 갭 {premium_pct:+.1f}% < +{min_premium_pct:.0f}%)",
            best_venue, best_bid, premium_pct,
        )
    return None, best_venue, best_bid, premium_pct


def validate_lifi_quote(
    q: dict[str, Any],
    *,
    from_chain_id: int,
    to_chain_id: int,
    from_token: str,
    to_token: str,
    wallet_address: str,
    expected_from_amount: str | None = None,
    max_from_amount: int | None = None,
) -> None:
    """Validate router, chain IDs, tokens, recipient, approvalAddress, and min output on LI.FI quotes."""
    tx = q.get("transactionRequest") or {}
    est = q.get("estimate") or {}
    action = q.get("action") or {}

    if str(tx.get("to", "")).lower() != LIFI_DIAMOND:
        raise RuntimeError("LI.FI 공식 Diamond 주소 불일치")
    if int(est.get("toAmountMin") or "0") <= 0:
        raise RuntimeError("최소 수령량이 0 이하")

    tx_chain = tx.get("chainId")
    if tx_chain is not None:
        parsed_chain = int(tx_chain, 16) if isinstance(tx_chain, str) and tx_chain.startswith("0x") else int(tx_chain)
        if parsed_chain != from_chain_id:
            raise RuntimeError(f"LI.FI tx chainId 불일치 ({parsed_chain} != {from_chain_id})")

    approval_addr = est.get("approvalAddress")
    if approval_addr and str(approval_addr).lower() != LIFI_DIAMOND:
        raise RuntimeError("LI.FI approvalAddress 불일치")

    if not isinstance(action, dict) or not action:
        raise RuntimeError("LI.FI action 누락")
    for field, chain in (("fromChainId", from_chain_id), ("toChainId", to_chain_id)):
        if str(action.get(field)) != str(chain):
            raise RuntimeError(f"LI.FI action.{field} 불일치")
    if str(action.get("toAddress", "")).lower() != wallet_address.lower():
        raise RuntimeError("LI.FI 수신자(toAddress) 불일치")
    if "fromAddress" in action and str(action["fromAddress"]).lower() != wallet_address.lower():
        raise RuntimeError("LI.FI 발신자(fromAddress) 불일치")
    for field, expected in (("fromToken", from_token), ("toToken", to_token)):
        token = action.get(field)
        if not isinstance(token, dict) or str(token.get("address", "")).lower() != expected.lower():
            raise RuntimeError(f"LI.FI {field} 불일치")
    if expected_from_amount is not None or max_from_amount is not None:
        try:
            amount = int(str(action.get("fromAmount")))
        except ValueError as exc:
            raise RuntimeError("LI.FI fromAmount 미확인") from exc
        if amount <= 0 or (max_from_amount is not None and amount > max_from_amount):
            raise RuntimeError("LI.FI fromAmount 범위 초과")
        if expected_from_amount is not None and (from_chain_id == to_chain_id or max_from_amount is None):
            if amount != int(expected_from_amount):
                raise RuntimeError("LI.FI fromAmount 불일치")


async def fetch_lifi_quote(
    client: httpx.AsyncClient,
    from_chain_id: int,
    from_token: str,
    to_token: str,
    from_amount: str,
    wallet_address: str,
    slippage: float,
    to_chain_id: int | None = None,
    from_amount_for_gas: str | None = None,
) -> dict[str, Any]:
    dest_chain = from_chain_id if to_chain_id is None else to_chain_id
    params = {
        "fromChain": str(from_chain_id),
        "toChain": str(dest_chain),
        "fromToken": from_token,
        "toToken": to_token,
        "fromAmount": from_amount,
        "fromAddress": wallet_address,
        "toAddress": wallet_address,
        "slippage": str(slippage),
        "integrator": "gapdesk",
    }
    if from_amount_for_gas and int(from_amount_for_gas) > 0 and dest_chain != from_chain_id:
        params["fromAmountForGas"] = str(from_amount_for_gas)
    r = await client.get("https://li.quest/v1/quote", params=params, timeout=12.0)
    if r.status_code != 200:
        raise RuntimeError(f"LI.FI HTTP {r.status_code}")
    q = r.json()
    # Direct-route markers are local provenance, never fields supplied by LI.FI.
    q.pop("_direct", None)
    q.pop("_direct_meta", None)
    validate_lifi_quote(
        q,
        from_chain_id=from_chain_id,
        to_chain_id=dest_chain,
        from_token=from_token,
        to_token=to_token,
        wallet_address=wallet_address,
        expected_from_amount=from_amount,
        max_from_amount=int(from_amount) + int(params["fromAmountForGas"]) if "fromAmountForGas" in params else None,
    )
    return q


def estimate_gas_usd(quote: dict[str, Any], strict: bool = True) -> float:
    est = quote.get("estimate") or {}
    costs = list(est.get("gasCosts") or []) + [f for f in (est.get("feeCosts") or []) if f.get("included") is not True]
    if strict and (not est.get("gasCosts") or any(
        c.get("amountUSD") in (None, "") or not 0 <= float(c["amountUSD"]) < math.inf for c in costs
    )):
        raise ValueError("가스비 USD 견적 미확인")
    return sum(float(c.get("amountUSD") or 0.0) for c in costs)


async def _buy_token_decimals(buy_quote, alert, cfg, client, *, live: bool) -> int | None:
    action = buy_quote.get("action")
    token = action.get("toToken") if isinstance(action, dict) else None
    raw = token.get("decimals") if isinstance(token, dict) else None
    if raw is not None:
        try:
            decimals = int(str(raw))
        except ValueError:
            return None
        return decimals if 0 <= decimals <= 36 else None
    if not live:
        return 18 if action is None else None
    key = alert.chain_id, alert.token_ca.lower()
    if key not in _DECIMALS_CACHE:
        try:
            result = await _rpc_call(client, cfg.read_rpc(alert.chain_id), "eth_call",
                                     [{"to": key[1], "data": "0x313ce567"}, "latest"])
            if not isinstance(result, str) or not result.startswith("0x"):
                return None
            decimals = int(result, 16)
        except Exception:
            return None
        if not 0 <= decimals <= 36:
            return None
        _DECIMALS_CACHE[key] = decimals
    return _DECIMALS_CACHE[key]


async def evaluate_alert(
    alert: SpikeAlert,
    cfg: BotConfig,
    state: RiskState,
    wallet_address: str = PROBE_ADDRESS,
    http_client: httpx.AsyncClient | None = None,
    quote_fn: Callable[..., Any] = fetch_lifi_quote,
    supply_fn: Callable[..., Any] | None = None,
    liquidity_fn: Callable[..., Any] = check_pool_liquidity,
    cex_fn: Callable[..., Any] | None = None,
    cex_cache: CexPriceCache | None = None,
    ca_cache: Any = None,
    venue_symbols: dict[str, str] | None = None,
    strict_preferred: bool = False,
) -> GuardrailResult:
    if alert.chain_id not in cfg.allowed_chains or alert.chain_id not in EVM_CHAINS:
        return GuardrailResult(False, f"미지원 체인 ({alert.chain_slug}/{alert.chain_id})")
    if alert.window not in cfg.allowed_windows:
        return GuardrailResult(False, f"허용 구간 외 ({alert.window} not in {cfg.allowed_windows})")
    if alert.change_pct > -abs(cfg.min_drop_pct):
        return GuardrailResult(False, f"하락폭 미달 ({alert.change_pct:.2f}% > -{cfg.min_drop_pct:.2f}%)")
    if cfg.max_drop_pct > 0 and alert.change_pct < -abs(cfg.max_drop_pct):
        return GuardrailResult(False, f"완전 붕괴/러그풀 의심 ({alert.change_pct:.2f}% < -{cfg.max_drop_pct:.1f}%)")
    if alert.token_ca in cfg.blocklist:
        return GuardrailResult(False, "블랙리스트 토큰")
    if cfg.allowlist and alert.token_ca not in cfg.allowlist:
        return GuardrailResult(False, "화이트리스트 미등록 토큰")

    # Fail closed whenever verified CA enforcement is enabled.
    if cfg.require_verified_ca:
        if ca_cache is None or not ca_cache.is_ready():
            return GuardrailResult(False, "검증 CA 캐시 미준비 (안전 차단)")
        if not ca_cache.is_verified(alert.chain_id, alert.token_ca):
            return GuardrailResult(False, "미검증/사칭 CA 토큰 (공식 거래소·LI.FI 목록 미등록)")
        if hasattr(ca_cache, "matches_symbol") and not ca_cache.matches_symbol(
            alert.chain_id, alert.token_ca, alert.symbol
        ):
            return GuardrailResult(False, "미검증/사칭 CA-심볼 불일치")

    limit_err = state.check_limits(alert.chain_id, alert.token_ca, cfg)
    if limit_err:
        return GuardrailResult(False, limit_err)

    chain = EVM_CHAINS[alert.chain_id]
    pay_token = chain.usdt if (cfg.prefer_usdt and chain.usdt) else chain.usdc
    pay_decimals = chain.usdt_decimals if pay_token == chain.usdt else chain.usdc_decimals
    if alert.token_ca in {chain.usdc, chain.usdt}:
        return GuardrailResult(False, "기준 스테이블코인 자체는 스왑 제외")

    exploit_mode = (cfg.exploit_drop_pct > 0 and alert.change_pct <= -abs(cfg.exploit_drop_pct)
                    and ca_cache is not None and ca_cache.is_ready()
                    and ca_cache.is_verified(alert.chain_id, alert.token_ca))
    if ca_cache is not None and hasattr(ca_cache, "preferred_venues"):
        venue_symbols = ca_cache.preferred_venues(alert.chain_id, alert.token_ca)
    strict_preferred = strict_preferred or bool(exploit_mode and venue_symbols)

    own_client = http_client is None
    client = http_client or httpx.AsyncClient()
    try:
        buy_atomic = to_atomic(cfg.buy_usdc, pay_decimals)

        async def _fetch_buy_quote():
            if (cfg.direct_router_enabled and quote_fn is fetch_lifi_quote
                    and alert.chain_id in (1, 56) and alert.pool_id):
                direct = await quote_direct_buy_async(
                    client, cfg.read_rpc(alert.chain_id), alert.chain_id, alert.dex_tag, alert.pool_id,
                    pay_token, alert.token_ca, int(buy_atomic), wallet_address, cfg.max_slippage,
                    cex_cache=cex_cache,
                    pool_meta=(*alert.pool_tokens, alert.pool_fee) if alert.pool_tokens is not None else None,
                    verified_proto=alert.verified_proto,
                )
                if direct is not None:
                    return direct
            return await quote_fn(client, alert.chain_id, pay_token, alert.token_ca, buy_atomic,
                                  wallet_address, cfg.max_slippage)

        if supply_fn is None:
            supply_fn = partial(check_supply_inflation, rpc_url=cfg.read_rpc(alert.chain_id))

        # Check supply in parallel with the buy quote, including in exploit mode.
        checks: list[Any] = [
            supply_fn(client, alert.chain_id, alert.token_ca, cfg.max_supply_inflation_pct, state),
            _fetch_buy_quote(),
        ]
        if not exploit_mode and cfg.min_pool_liquidity_usd > 0:
            if liquidity_fn is check_pool_liquidity:
                checks.append(
                    liquidity_fn(
                        client, alert.chain_id, alert.token_ca, cfg.min_pool_liquidity_usd,
                        pool_id=alert.pool_id,
                    )
                )
            else:
                checks.append(liquidity_fn(client, alert.chain_id, alert.token_ca, cfg.min_pool_liquidity_usd))
        supply_err, buy_q, *liquidity = await asyncio.gather(*checks, return_exceptions=True)

        if isinstance(supply_err, BaseException):
            return GuardrailResult(False, f"토큰 공급량 검증 실패 ({supply_err})")
        if supply_err:
            return GuardrailResult(False, supply_err)

        result = GuardrailResult(False, "")
        if liquidity:
            if isinstance(liquidity[0], BaseException):
                return replace(result, reason=f"유동성 조회 실패 ({liquidity[0]})")
            liquidity_err, result.pool_liquidity_usd = liquidity[0]
            if liquidity_err:
                return replace(result, reason=liquidity_err)
        if isinstance(buy_q, BaseException):
            return replace(result, reason=f"매수 견적 실패 ({buy_q})")
        result.buy_quote = buy_q
        try:
            token_min_out = int(buy_q["estimate"]["toAmountMin"])
            if token_min_out <= 0:
                raise ValueError("최소 수령량이 0 이하")
            gas_usd = estimate_gas_usd(buy_q, strict=True)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            return replace(result, reason=f"매수 견적 실패 ({exc})")

        result.buy_gas_usd = gas_usd
        if not 0 <= gas_usd <= cfg.max_gas_usd:
            return replace(result, reason=f"가스비 초과 (${gas_usd:.2f} > ${cfg.max_gas_usd:.2f})")

        stage2_checks: list[Any] = []
        if cfg.require_cex_listing or exploit_mode:
            decimals = await _buy_token_decimals(buy_q, alert, cfg, client, live=cex_fn is None)
            if decimals is None:
                return replace(result, reason="매수 토큰 decimals 미확인 (CEX 비교 불가)")
            try:
                dex_buy_price_usd = cfg.buy_usdc / (token_min_out / 10**decimals)
            except (ValueError, OverflowError, ZeroDivisionError):
                return replace(result, reason="DEX 매수가 검증 실패")
            if cex_fn is None:
                cex_fn = partial(
                    check_cex_reference,
                    cache=cex_cache,
                    venue_symbols=venue_symbols,
                    strict_preferred=strict_preferred,
                    force_live=exploit_mode,
                    max_age_sec=cfg.cex_cache_max_age_sec,
                    min_volume_usd=cfg.min_cex_volume_usd,
                )
            stage2_checks.append(cex_fn(client, alert.symbol, dex_buy_price_usd, cfg.min_cex_premium_pct))
        if not exploit_mode:
            async def _fetch_sell_quote():
                if buy_q.get("_direct") and buy_q.get("_direct_meta") and quote_fn is fetch_lifi_quote:
                    direct = await quote_direct_sell_async(
                        client, cfg.read_rpc(alert.chain_id), alert.chain_id, buy_q["_direct_meta"],
                        alert.token_ca, pay_token, token_min_out, cfg.max_slippage,
                    )
                    if direct is not None:
                        return direct
                return await quote_fn(client, alert.chain_id, alert.token_ca, pay_token, str(token_min_out),
                                      wallet_address, cfg.max_slippage)

            stage2_checks.insert(0, _fetch_sell_quote())

        results = await asyncio.gather(*stage2_checks, return_exceptions=True)
        cex = results if exploit_mode else results[1:]
        if cex:
            if isinstance(cex[0], BaseException):
                return replace(result, reason=f"CEX 조회 실패 ({cex[0]})")
            cex_err, result.cex_venue, result.cex_price, result.cex_premium_pct = cex[0]
            if cex_err:
                return replace(result, reason=cex_err)
        if exploit_mode:
            premium = result.cex_premium_pct
            if not result.cex_venue or premium is None or not math.isfinite(premium) or not premium >= cfg.min_cex_premium_pct:
                return replace(result, reason="주요 CEX 프리미엄 미확인")
            return replace(result, ok=True, reason="공식 CA 해킹/급락 패스트트랙 통과", exploit_mode=True)

        sell_q = results[0]
        if isinstance(sell_q, BaseException):
            return replace(result, reason=f"허니팟/매도 유동성 불가 ({sell_q})", roundtrip_ratio=0.0)

        result.sell_quote = sell_q
        try:
            sell_back_usd = int(sell_q["estimate"]["toAmountMin"]) / (10 ** pay_decimals)
        except (KeyError, ValueError, TypeError) as exc:
            return replace(result, reason=f"매도 견적 파싱 실패 ({exc})", roundtrip_ratio=0.0)
        ratio = sell_back_usd / cfg.buy_usdc if cfg.buy_usdc > 0 else 0.0
        result.roundtrip_ratio = ratio
        if ratio < cfg.min_roundtrip_ratio:
            return replace(
                result, reason=f"왕복 회수율 부족 ({ratio * 100:.1f}% < {cfg.min_roundtrip_ratio * 100:.1f}% · 전송세/유동성 고갈 의심)",
            )

        return replace(result, ok=True, reason="모든 안전장치 통과")
    finally:
        if own_client:
            await client.aclose()
