"""Pre-trade safety guardrails for auto-swapping crashed EVM tokens."""
from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

from .cex_cache import CexPriceCache
from .config import BotConfig, EVM_CHAINS, LIFI_DIAMOND
from .parser import SpikeAlert

PROBE_ADDRESS = "0x0000000000000000000000000000000000000001"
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


class RiskState:
    """Durable per-token cooldown and daily spend circuit breaker."""

    def __init__(self, path: Path):
        self.execution_lock = asyncio.Lock()
        self.path = path
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"day": self._today(), "trades": 0, "spent_usdc": 0.0, "cooldowns": {}, "supplies": {}}

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _roll_day(self) -> None:
        today = self._today()
        if self.data.get("day") != today:
            self.data["day"] = today
            self.data["trades"] = 0
            self.data["spent_usdc"] = 0.0

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def check_limits(self, chain_id: int, token_ca: str, cfg: BotConfig, now: float | None = None) -> str | None:
        self._roll_day()
        now = time.time() if now is None else now
        if self.data["trades"] >= cfg.max_daily_trades:
            return f"일일 최대 거래 횟수 초과 ({self.data['trades']}/{cfg.max_daily_trades})"
        if self.data["spent_usdc"] + cfg.buy_usdc > cfg.max_daily_usdc:
            return f"일일 최대 투입 한도 초과 ({self.data['spent_usdc']:.2f}+{cfg.buy_usdc:.2f} > {cfg.max_daily_usdc:.2f} USDC)"
        key = f"{chain_id}:{token_ca}"
        last = float(self.data.get("cooldowns", {}).get(key, 0))
        if now - last < cfg.token_cooldown_sec:
            remain = int(cfg.token_cooldown_sec - (now - last))
            return f"동일 토큰 쿨다운 중 ({remain}초 남음)"
        return None

    def record_trade(self, chain_id: int, token_ca: str, usdc: float, now: float | None = None) -> None:
        self._roll_day()
        now = time.time() if now is None else now
        self.data["trades"] = int(self.data.get("trades", 0)) + 1
        self.data["spent_usdc"] = float(self.data.get("spent_usdc", 0.0)) + usdc
        self.data.setdefault("cooldowns", {})[f"{chain_id}:{token_ca}"] = now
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


async def check_supply_inflation(
    client: httpx.AsyncClient,
    chain_id: int,
    token_ca: str,
    max_inflation_pct: float,
    state: RiskState,
    rpc_url: str | None = None,
) -> str | None:
    """Detect infinite-mint exploits by comparing latest totalSupply against ~100 blocks prior."""
    rpc_url = rpc_url or EVM_CHAINS[chain_id].rpc
    try:
        head_hex = await _rpc_call(client, rpc_url, "eth_blockNumber", [])
        latest_hex = await _rpc_call(client, rpc_url, "eth_call", [{"to": token_ca, "data": "0x18160ddd"}, "latest"])
        if not isinstance(latest_hex, str) or not latest_hex.startswith("0x") or len(latest_hex) < 3:
            return "totalSupply 조회 불가 (비표준 토큰)"
        latest_supply = int(latest_hex, 16)
        if latest_supply <= 0:
            return "totalSupply가 0인 토큰"

        key = f"{chain_id}:{token_ca}"
        prior_supply: int | None = None
        if isinstance(head_hex, str) and head_hex.startswith("0x"):
            prior_block = max(1, int(head_hex, 16) - 100)
            try:
                prior_hex = await _rpc_call(
                    client, rpc_url, "eth_call", [{"to": token_ca, "data": "0x18160ddd"}, hex(prior_block)]
                )
                if isinstance(prior_hex, str) and prior_hex.startswith("0x") and len(prior_hex) >= 3:
                    prior_supply = int(prior_hex, 16)
            except Exception:
                prior_supply = None

        cached = state.data.setdefault("supplies", {}).get(key)
        if prior_supply is None and isinstance(cached, int) and cached > 0:
            prior_supply = cached
        if cached is None:
            state.data["supplies"][key] = latest_supply
            state.save()

        if prior_supply and prior_supply > 0:
            inflation_pct = (latest_supply - prior_supply) / prior_supply * 100.0
            if inflation_pct > max_inflation_pct:
                return f"무한 발행(totalSupply) 의심 (+{inflation_pct:.2f}% 급증)"
    except Exception as exc:
        return f"토큰 공급량 검증 실패 ({exc})"
    return None


async def check_pool_liquidity(
    client: httpx.AsyncClient, chain_id: int, token_ca: str, min_liq_usd: float,
) -> tuple[str | None, float | None]:
    try:
        chain = DEXSCREENER_CHAINS[chain_id]
        response = await client.get(f"https://api.dexscreener.com/latest/dex/tokens/{token_ca}", timeout=5.0)
        response.raise_for_status()
        max_liq = 0.0
        for pair in response.json().get("pairs") or []:
            if pair.get("chainId") == chain:
                liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
                if math.isfinite(liquidity):
                    max_liq = max(max_liq, liquidity)
    except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        return f"유동성 조회 실패 ({exc})", None
    if max_liq < min_liq_usd:
        return f"풀 유동성 부족 (${max_liq:,.0f} < ${min_liq_usd:,.0f})", max_liq
    return None, max_liq


async def _fetch_best_bid(client: httpx.AsyncClient, symbol: str) -> tuple[str, float] | None:
    sym = quote(symbol.strip().upper(), safe="")
    tickers = (
        ("Binance", f"https://data-api.binance.vision/api/v3/ticker/bookTicker?symbol={sym}USDT", ("bidPrice",)),
        ("OKX", f"https://www.okx.com/api/v5/market/ticker?instId={sym}-USDT", ("data", 0, "bidPx")),
        ("Bybit", f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={sym}USDT", ("result", "list", 0, "bid1Price")),
        ("Gate", f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={sym}_USDT", (0, "highest_bid")),
        ("MEXC", f"https://api.mexc.com/api/v3/ticker/bookTicker?symbol={sym}USDT", ("bidPrice",)),
        ("Bitget", f"https://api.bitget.com/api/v2/spot/market/ticker?symbol={sym}USDT", ("data", 0, "bidPr")),
        ("KuCoin", f"https://api.kucoin.com/api/v1/market/orderbook/level1?symbol={sym}-USDT", ("data", "bestBid")),
    )

    async def fetch_bid(url: str, path: tuple[str | int, ...]) -> float:
        response = await client.get(url, timeout=4.0)
        response.raise_for_status()
        value = response.json()
        for key in path:
            value = value[key]
        return float(value)

    bids = await asyncio.gather(*(fetch_bid(url, path) for _, url, path in tickers), return_exceptions=True)
    best_venue, best_bid = None, 0.0
    for (venue, _, _), bid in zip(tickers, bids):
        if isinstance(bid, float) and math.isfinite(bid) and bid > best_bid:
            best_venue, best_bid = venue, bid
    return (best_venue, best_bid) if best_venue is not None else None


async def check_cex_reference(
    client: httpx.AsyncClient, symbol: str, dex_price_usd: float, min_premium_pct: float,
    cache: CexPriceCache | None = None,
) -> tuple[str | None, str | None, float | None, float | None]:
    if cache is not None and cache.is_fresh():
        best = cache.get_best_bid(symbol)
    else:
        best = await _fetch_best_bid(client, symbol)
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
    tx = q.get("transactionRequest") or {}
    est = q.get("estimate") or {}
    if str(tx.get("to", "")).lower() != LIFI_DIAMOND:
        raise RuntimeError("LI.FI 공식 Diamond 주소 불일치")
    if int(est.get("toAmountMin") or "0") <= 0:
        raise RuntimeError("최소 수령량이 0 이하")
    return q


def estimate_gas_usd(quote: dict[str, Any], strict: bool = False) -> float:
    est = quote.get("estimate") or {}
    costs = list(est.get("gasCosts") or []) + [f for f in (est.get("feeCosts") or []) if f.get("included") is not True]
    if strict and (not est.get("gasCosts") or any(
        c.get("amountUSD") in (None, "") or not 0 <= float(c["amountUSD"]) < math.inf for c in costs
    )):
        raise ValueError("가스비 USD 견적 미확인")
    return sum(float(c.get("amountUSD") or 0.0) for c in costs)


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
    if (cfg.require_verified_ca and ca_cache is not None and ca_cache.is_ready()
            and not ca_cache.is_verified(alert.chain_id, alert.token_ca)):
        return GuardrailResult(False, "미검증/사칭 CA 토큰 (공식 거래소·LI.FI 목록 미등록)")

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
    own_client = http_client is None
    client = http_client or httpx.AsyncClient()
    try:
        buy_atomic = to_atomic(cfg.buy_usdc, pay_decimals)
        buy_request = quote_fn(client, alert.chain_id, pay_token, alert.token_ca, buy_atomic, wallet_address, cfg.max_slippage)
        liquidity = []
        if exploit_mode:
            buy_q, = await asyncio.gather(buy_request, return_exceptions=True)
        else:
            if supply_fn is None:
                supply_fn = partial(check_supply_inflation, rpc_url=cfg.read_rpc(alert.chain_id))
            checks = [
                supply_fn(client, alert.chain_id, alert.token_ca, cfg.max_supply_inflation_pct, state),
                buy_request,
            ]
            if cfg.min_pool_liquidity_usd > 0:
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
            gas_usd = estimate_gas_usd(buy_q, strict=exploit_mode)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            return replace(result, reason=f"매수 견적 실패 ({exc})")

        result.buy_gas_usd = gas_usd
        if not 0 <= gas_usd <= cfg.max_gas_usd:
            return replace(result, reason=f"가스비 초과 (${gas_usd:.2f} > ${cfg.max_gas_usd:.2f})")

        checks = [] if exploit_mode else [
            quote_fn(client, alert.chain_id, alert.token_ca, pay_token, str(token_min_out),
                     wallet_address, cfg.max_slippage),
        ]
        if cfg.require_cex_listing or exploit_mode:
            if cex_fn is None:
                cex_fn = partial(check_cex_reference, cache=cex_cache)
            try:
                to_token = (buy_q.get("action") or {}).get("toToken") or {}
                to_decimals = int(to_token.get("decimals", 18))
                if not 0 <= to_decimals <= 255:
                    raise ValueError("invalid token decimals")
                dex_buy_price_usd = cfg.buy_usdc / (token_min_out / 10**to_decimals)
            except (AttributeError, ValueError, TypeError, OverflowError):
                dex_buy_price_usd = alert.reported_price
            checks.append(cex_fn(client, alert.symbol, dex_buy_price_usd, cfg.min_cex_premium_pct))
        results = await asyncio.gather(*checks, return_exceptions=True)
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
        sell_back_usd = int(sell_q["estimate"]["toAmountMin"]) / (10 ** pay_decimals)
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
