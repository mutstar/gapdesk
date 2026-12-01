"""EVM hot-wallet signer and swap executor using web3.py + LI.FI Diamond.

Supports:
- Per-(wallet, chain) serialized nonce management across buys, sells, and gas refuels
- Direct same-chain swap (slippage-protected) or LI.FI Diamond fallback
- Post-buy automatic BSC BNB gas refuel without delaying entry execution
- Cross-chain fallback from BSC USDT -> target chain token + destination gas
- Pending TX recovery & LI.FI bridge status polling
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from eth_account import Account
from web3 import Web3
from web3.exceptions import TransactionNotFound

from .config import BotConfig, EVM_CHAINS, LIFI_DIAMOND, NATIVE_TOKEN, RUNTIME_DIR, sanitize_text
from .direct_router import DIRECT_ROUTERS, build_direct_buy_tx
from .guardrails import (
    GuardrailResult,
    RiskState,
    estimate_gas_usd,
    fetch_lifi_quote,
    to_atomic,
)
from .parser import SpikeAlert
from .positions import Position

log = logging.getLogger(__name__)

ERC20_MIN_ABI = [
    {"name": "balanceOf", "type": "function", "stateMutability": "view",
     "inputs": [{"name": "owner", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]},
    {"name": "allowance", "type": "function", "stateMutability": "view",
     "inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"name": "approve", "type": "function", "stateMutability": "nonpayable",
     "inputs": [{"name": "spender", "type": "address"}, {"name": "amount", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]

_TRANSFER_TOPIC = Web3.keccak(text="Transfer(address,address,uint256)")
_WEB3_CACHE: dict[tuple[str, int], Web3] = {}
_WEB3_CACHE_LOCK = threading.Lock()


class _ChainTxCoordinator:
    """Serialize all on-chain transactions per (wallet, chain_id) and track monotonic nonces."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[tuple[str, int], threading.Lock] = {}
        self._next_nonce: dict[tuple[str, int], int] = {}

    def _lock_for(self, wallet: str, chain_id: int) -> threading.Lock:
        key = (wallet.lower(), chain_id)
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    @contextlib.contextmanager
    def acquire(self, wallet: str, chain_id: int, lock_dir: Path | None = None):
        tlock = self._lock_for(wallet, chain_id)
        with tlock:
            with _cross_process_lock(lock_dir or RUNTIME_DIR, chain_id):
                yield

    def next_nonce(self, w3: Web3, wallet: str, chain_id: int, *, pending_nonces: set[int] | None = None) -> int:
        key = (wallet.lower(), chain_id)
        rpc_nonce = int(w3.eth.get_transaction_count(wallet, "pending"))
        with self._guard:
            tracked = self._next_nonce.get(key, 0)
            return max(rpc_nonce, tracked, max(pending_nonces) + 1 if pending_nonces else 0)

    def reconcile_nonce(self, wallet: str, chain_id: int, confirmed_nonce: int,
                        active_pending_nonces: set[int] | None = None) -> None:
        with self._guard:
            self._next_nonce[wallet.lower(), chain_id] = max(
                confirmed_nonce, max(active_pending_nonces) + 1 if active_pending_nonces else 0
            )

    def advance_nonce(self, wallet: str, chain_id: int, used_nonce: int) -> None:
        key = (wallet.lower(), chain_id)
        with self._guard:
            self._next_nonce[key] = max(self._next_nonce.get(key, 0), used_nonce + 1)

    def reset(self) -> None:
        with self._guard:
            self._next_nonce.clear()


_TX_COORDINATOR = _ChainTxCoordinator()


@contextlib.contextmanager
def _cross_process_lock(lock_dir: Path, chain_id: int):
    """Best-effort OS file lock so separate CLI runs (--refuel) cannot collide on nonce."""
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = lock_dir / f"tx-lock-{chain_id}.lock"
        fh = lock_file.open("a+b")
    except OSError:
        yield
        return

    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            acquired = True
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


@dataclass
class ExecutionResult:
    executed: bool
    dry_run: bool
    status: str
    tx_hash: str | None = None
    approve_tx_hash: str | None = None
    explorer_url: str | None = None
    cross_chain: bool = False
    received_usd: float = 0.0
    pending: bool = False
    received_token_atomic: int = 0
    sold_atomic: int = 0
    gas_fee_usd: float = 0.0
    from_chain_id: int | None = None
    already_settled: bool = False
    nonce: int | None = None


def wallet_address_from_key(private_key: str) -> str:
    if not private_key:
        return "0x0000000000000000000000000000000000000001"
    return Account.from_key(private_key).address


def _append_log(cfg: BotConfig, record: dict[str, Any]) -> None:
    cfg.trade_log.parent.mkdir(parents=True, exist_ok=True)
    with cfg.trade_log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _web3(rpc_url: str, timeout: int = 10) -> Web3:
    key = (rpc_url, timeout)
    with _WEB3_CACHE_LOCK:
        w3 = _WEB3_CACHE.get(key)
        if w3 is None:
            w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": timeout}))
            _WEB3_CACHE[key] = w3
        return w3


class _DirectSimulationFailed(Exception):
    """The direct swap has not been broadcast and can use the fallback."""


def _parse_int_hex(raw: Any, default: int = 0) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, str) and raw.startswith("0x"):
        return int(raw, 16)
    return int(raw)


def _extract_received_atomic(receipt_logs: list[Any], token_addr: str, recipient_addr: str) -> int:
    token_lc = token_addr.lower()
    recipient = bytes.fromhex(recipient_addr.lower().removeprefix("0x"))
    total = 0
    for event in receipt_logs:
        try:
            addr = str(event["address"]).lower()
            topics = event["topics"]
            if addr != token_lc or len(topics) < 3:
                continue
            t0 = topics[0] if isinstance(topics[0], (bytes, bytearray)) else bytes.fromhex(str(topics[0]).removeprefix("0x"))
            t2 = topics[2] if isinstance(topics[2], (bytes, bytearray)) else bytes.fromhex(str(topics[2]).removeprefix("0x"))
            if t0 != _TRANSFER_TOPIC or t2[-20:] != recipient:
                continue
            raw_data = event["data"]
            if isinstance(raw_data, (bytes, bytearray)):
                total += int.from_bytes(raw_data, "big")
            elif isinstance(raw_data, str):
                total += int(raw_data, 16)
        except Exception:
            continue
    return total


def _receipt_or_none(w3, tx_hash):
    try:
        return w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound:
        return None


def _saved_pending_nonces(cfg, wallet, chain_id, exclude_hash=None) -> set[int]:
    # Standalone refuels and receipt checks have no in-memory RiskState.
    try:
        ledger = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        if not isinstance(ledger, dict):
            return set()
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
        return set()
    return {
        int(rec["nonce"]) for tx_hash, rec in (ledger.get("pending_txs") or {}).items()
        if isinstance(rec, dict) and tx_hash != exclude_hash and rec.get("nonce") is not None
        and str(rec.get("wallet", "")).lower() == wallet.lower()
        and rec.get("from_chain_id", rec.get("chain_id")) == chain_id
    }


def _broadcast_signed(tx_w3, signed, wallet, chain_id, nonce, state, cleanup,
                      on_before_broadcast=None, on_broadcast=None):
    """The caller holds the chain lock. Keep the hash inflight until cleanup exits."""
    def mark(tx_hash):
        if state is not None:
            state.mark_inflight(tx_hash)
            cleanup.callback(state.unmark_inflight, tx_hash)

    raw_hash = getattr(signed, "hash", None)
    local_hash = "0x" + raw_hash.hex().removeprefix("0x") if isinstance(raw_hash, bytes) else None
    if local_hash:
        mark(local_hash)
        if on_before_broadcast:
            on_before_broadcast(local_hash, nonce)
    try:
        sent = tx_w3.eth.send_raw_transaction(signed.raw_transaction)
    except Exception as exc:
        error = sanitize_text(str(exc))
        rejected = any(reason in error.lower() for reason in (
            "insufficient funds", "nonce too low", "already known",
            "replacement transaction underpriced", "intrinsic gas too low",
        ))
        if rejected:
            if local_hash and state is not None:
                state.drop_pending_tx(local_hash)
            return None, error
        if local_hash:
            _TX_COORDINATOR.advance_nonce(wallet, chain_id, nonce)
        return local_hash, error

    _TX_COORDINATOR.advance_nonce(wallet, chain_id, nonce)
    tx_hash = local_hash or "0x" + sent.hex().removeprefix("0x")
    if not local_hash:
        mark(tx_hash)
        if on_before_broadcast:
            on_before_broadcast(tx_hash, nonce)
    if on_broadcast:
        try:
            on_broadcast(tx_hash)
        except Exception as exc:
            log.error("Post-broadcast callback failed for %s: %s", tx_hash, sanitize_text(str(exc)))
    return tx_hash, None


def _send_lifi_tx(
    w3: Web3,
    acct: Account,
    chain_id: int,
    pay_token: str,
    spend_atomic: int,
    quote: dict[str, Any],
    cfg: BotConfig,
    receipt_logs: list | None = None,
    *,
    allowed_spender: str = LIFI_DIAMOND,
    is_cross_chain: bool = False,
    on_broadcast: Callable[[str], None] | None = None,
    on_before_broadcast: Callable[[str, int], None] | None = None,
    state: RiskState | None = None,
    prefetched: tuple[int, int, int] | None = None,
    approve_cap_atomic: int | None = None,
) -> tuple[bool, str, str | None, str | None, bool]:
    """Approve the selected spender, simulate, sign, broadcast, and wait for receipt.

    Returns (ok, status, tx_hash, approve_hash, is_pending).
    """
    tx_req = quote.get("transactionRequest") or {}
    trusted = {router for (cid, _), router in DIRECT_ROUTERS.items() if cid == chain_id}
    if allowed_spender not in trusted | {LIFI_DIAMOND} or str(tx_req.get("to", "")).lower() != allowed_spender:
        return False, "라우터 주소 검증 실패", None, None, False
    if not tx_req.get("data"):
        return False, "스왑 calldata 누락", None, None, False

    tx_chain = tx_req.get("chainId")
    if tx_chain is not None and _parse_int_hex(tx_chain) != chain_id:
        return False, f"tx chainId 불일치 ({tx_chain} != {chain_id})", None, None, False

    tx_value = _parse_int_hex(tx_req.get("value"), 0)
    if tx_value < 0:
        return False, "음수 tx.value 거부", None, None, False
    if pay_token != NATIVE_TOKEN and not is_cross_chain and tx_value != 0:
        return False, f"동일체인 ERC-20 스왑에 비정상 tx.value 포함 ({tx_value} wei)", None, None, False
    bridge_cap = cfg.bridge_native_cap_wei(chain_id)
    if is_cross_chain and tx_value > bridge_cap:
        return False, f"크로스체인 네이티브 수수료 상한 초과 ({tx_value} > {bridge_cap} wei)", None, None, False

    raw_gas = tx_req.get("gasLimit") or tx_req.get("gas") or "0x7a120"
    gas_limit = _parse_int_hex(raw_gas, 500_000)
    buffered_gas = int(gas_limit * 1.2)

    tx_rpc = cfg.tx_rpc(chain_id)
    tx_w3 = w3 if tx_rpc == cfg.read_rpc(chain_id) else _web3(tx_rpc)
    lock_dir = cfg.state_file.parent

    with contextlib.ExitStack() as inflight:
        with _TX_COORDINATOR.acquire(acct.address, chain_id, lock_dir=lock_dir):
            if prefetched is not None:
                gas_price, native_bal, token_bal = prefetched
            else:
                gas_price = int(w3.eth.gas_price * cfg.gas_multiplier)
                native_bal = int(w3.eth.get_balance(acct.address))
                token_bal = -1

            required_native = tx_value + max(buffered_gas, 250_000) * gas_price
            if native_bal < required_native:
                return False, f"가스 토큰({EVM_CHAINS[chain_id].gas_symbol}) 잔액 부족", None, None, False

            pending = (state.pending_nonces(acct.address, chain_id) if state is not None
                       else _saved_pending_nonces(cfg, acct.address, chain_id))
            nonce = _TX_COORDINATOR.next_nonce(w3, acct.address, chain_id, pending_nonces=pending)
            spender = Web3.to_checksum_address(allowed_spender)
            approve_hash = None
            if pay_token != NATIVE_TOKEN:
                token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
                bal = token_bal if token_bal >= 0 else int(token_c.functions.balanceOf(acct.address).call())
                if bal < spend_atomic:
                    return False, "결제 스테이블코인 잔액 부족", None, None, False
                allowance = int(token_c.functions.allowance(acct.address, spender).call())
                if allowance < spend_atomic:
                    if native_bal < required_native + 180_000 * gas_price:
                        return False, "스왑 및 approve 가스 잔액 부족", None, None, False
                    target = int(spend_atomic * cfg.approve_multiplier) if cfg.approve_multiplier > 1 else spend_atomic
                    target = max(spend_atomic, min(target, approve_cap_atomic or target))
                    for amount in ([0, target] if allowance else [target]):
                        approve_tx = token_c.functions.approve(spender, amount).build_transaction({
                            "from": acct.address, "chainId": chain_id, "nonce": nonce,
                            "gas": 90_000, "gasPrice": gas_price,
                        })
                        approve_hash, error = _send_approval(
                            w3, tx_w3, acct, approve_tx, nonce, chain_id, pay_token, cfg, state,
                        )
                        if error:
                            return False, error, None, approve_hash, False
                        nonce += 1
                    if int(w3.eth.get_balance(acct.address)) < required_native:
                        return False, "approve 후 스왑 가스 잔액 부족", None, approve_hash, False

            swap_tx = {
                "from": acct.address, "to": spender, "data": tx_req["data"], "value": tx_value,
                "chainId": chain_id, "nonce": nonce, "gas": buffered_gas, "gasPrice": gas_price,
            }
            try:
                w3.eth.call({"from": acct.address, "to": spender, "data": swap_tx["data"], "value": tx_value})
            except Exception as exc:
                if allowed_spender != LIFI_DIAMOND:
                    raise _DirectSimulationFailed from None
                return False, f"스왑 사전 시뮬레이션(eth_call) 리버트: {sanitize_text(str(exc))}", None, approve_hash, False

            signed = acct.sign_transaction(swap_tx)
            tx_hash, error = _broadcast_signed(
                tx_w3, signed, acct.address, chain_id, nonce, state, inflight, on_before_broadcast, on_broadcast,
            )
            if error is not None:
                return False, error, tx_hash, approve_hash, tx_hash is not None

        try:
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)
        except Exception as exc:
            return False, f"PENDING(영수증 지연: {sanitize_text(str(exc))})", tx_hash, approve_hash, True

        if receipt_logs is not None:
            receipt_logs.extend(receipt.logs)
        ok = receipt.status == 1
        return ok, ("체결 완료" if ok else "온체인 리버트"), tx_hash, approve_hash, False


def _send_approval(w3, tx_w3, acct, tx, nonce, chain_id, token, cfg, state):
    meta = {"wallet": acct.address, "from_chain_id": chain_id, "nonce": nonce, "tx_rpc": cfg.tx_rpc(chain_id)}

    def register(tx_hash, used_nonce):
        if state is not None:
            state.register_pending_tx(tx_hash, chain_id, token, 0.0, side="approve", meta=meta)

    with contextlib.ExitStack() as inflight:
        tx_hash, error = _broadcast_signed(
            tx_w3, acct.sign_transaction(tx), acct.address, chain_id, nonce, state, inflight, register,
        )
        if error is not None:
            return tx_hash, f"ERC-20 approve 전송 미확인: {error}"
        try:
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
            ok = receipt.status == 1
        except Exception as exc:
            status = _pending_receipt_status(w3, tx_hash, chain_id, meta, cfg)
            if status["state"] == "dropped":
                active = (state.pending_nonces(acct.address, chain_id) if state is not None
                          else _saved_pending_nonces(cfg, acct.address, chain_id))
                _TX_COORDINATOR.reconcile_nonce(acct.address, chain_id, status["confirmed_nonce"], active - {nonce})
                if state is not None:
                    state.settle_pending_tx(tx_hash, False)
                return tx_hash, f"ERC-20 approve 전송 취소: {status['reason']}"
            if status["state"] not in {"confirmed", "reverted"}:
                return tx_hash, f"ERC-20 approve 영수증 미확인: {sanitize_text(str(exc))}"
            ok = status["state"] == "confirmed"
        if state is not None:
            state.settle_pending_tx(tx_hash, ok)
        return tx_hash, None if ok else "ERC-20 approve 트랜잭션 실패"


def _probe_local_funds(
    w3: Web3, address: str, pay_token: str, buy_atomic: int, gas_multiplier: float,
) -> tuple[bool, bool, tuple[int, int, int] | None]:
    """Return (has_stable, has_gas, (gas_price, native_bal, token_bal)) without redundant RPC calls."""
    try:
        token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
        with ThreadPoolExecutor(max_workers=3) as pool:
            token_read = pool.submit(token_c.functions.balanceOf(address).call)
            price_read = pool.submit(lambda: w3.eth.gas_price)
            native_read = pool.submit(w3.eth.get_balance, address)
            token_bal = int(token_read.result())
            gas_price = int(price_read.result() * gas_multiplier)
            native_bal = int(native_read.result())
        return token_bal >= buy_atomic, native_bal >= gas_price * 250_000, (gas_price, native_bal, token_bal)
    except Exception:
        return False, False, None


async def _quote_sync_wrapper(**kwargs: Any) -> dict[str, Any]:
    async with httpx.AsyncClient() as c:
        return await fetch_lifi_quote(c, **kwargs)


def _maybe_refuel_bsc_bnb(w3_bsc: Web3, acct: Account, cfg: BotConfig) -> None:
    """Post-trade top-up of BSC BNB from BSC USDT when BNB drops below threshold."""
    bsc = EVM_CHAINS[56]
    try:
        bnb_wei = int(w3_bsc.eth.get_balance(acct.address))
    except Exception:
        return
    min_wei = int(cfg.min_bsc_bnb * 10**18)
    if bnb_wei >= min_wei or bnb_wei < int(0.0005 * 10**18):
        return
    usdt = bsc.usdt
    if not usdt:
        return
    refuel_atomic = int(to_atomic(cfg.bsc_bnb_refuel_usd, bsc.usdt_decimals))
    try:
        q = asyncio.run(_quote_sync_wrapper(
            from_chain_id=56, to_chain_id=56, from_token=usdt, to_token=NATIVE_TOKEN,
            from_amount=str(refuel_atomic), wallet_address=acct.address, slippage=0.01,
        ))
        if not 0 <= estimate_gas_usd(q, strict=True) <= cfg.max_gas_usd:
            return
        _send_lifi_tx(w3_bsc, acct, 56, usdt, refuel_atomic, q, cfg)
    except Exception:
        pass


async def maybe_refuel_bsc_bnb_async(cfg: BotConfig) -> None:
    if cfg.dry_run or not cfg.private_key:
        return
    try:
        await asyncio.to_thread(_maybe_refuel_bsc_bnb, _web3(cfg.read_rpc(56)), Account.from_key(cfg.private_key), cfg)
    except Exception as exc:
        log.warning("BSC gas refuel failed: %s", sanitize_text(str(exc)))


def _explorer_url(chain_id: int, tx_hash: str | None) -> str | None:
    if not tx_hash:
        return None
    normalized = tx_hash if tx_hash.startswith("0x") else f"0x{tx_hash}"
    return f"{EVM_CHAINS[chain_id].explorer}/tx/{normalized}"


def _fallback_premium_error(quote, guard, cfg):
    if not (cfg.require_cex_listing or guard.exploit_mode):
        return None
    token = (quote.get("action") or {}).get("toToken") or {}
    raw = str(token.get("decimals"))
    if not raw.isascii() or not raw.isdigit() or not 0 <= int(raw) <= 36:
        return "토큰 decimals 미확인"
    if not guard.cex_price or not math.isfinite(guard.cex_price) or guard.cex_price <= 0:
        return "CEX 가격 미확인"
    quantity = int(quote["estimate"]["toAmountMin"]) / (10 ** int(raw))
    premium = (guard.cex_price * quantity / cfg.buy_usdc - 1.0) * 100.0
    if quantity <= 0 or not math.isfinite(premium) or not premium >= cfg.min_cex_premium_pct:
        return "CEX 프리미엄 부족"
    return None


def _execute_sync(
    alert: SpikeAlert,
    guard: GuardrailResult,
    cfg: BotConfig,
    state: RiskState,
    reservation_id: str | None = None,
) -> ExecutionResult:
    chain = EVM_CHAINS[alert.chain_id]
    if cfg.dry_run:
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "dry_run", "symbol": alert.symbol,
            "chain_id": alert.chain_id, "token_ca": alert.token_ca, "buy_usdc": cfg.buy_usdc,
            "change_pct": alert.change_pct, "window": alert.window,
            "roundtrip_ratio": guard.roundtrip_ratio, "gas_usd": guard.buy_gas_usd,
        })
        return ExecutionResult(False, True, "DRY-RUN 통과 (실체결 안 함)")

    if not cfg.private_key:
        return ExecutionResult(False, False, "HOT_WALLET_PRIVATE_KEY 미설정")

    acct = Account.from_key(cfg.private_key)
    pay_token = chain.usdt if (cfg.prefer_usdt and chain.usdt) else chain.usdc
    pay_decimals = chain.usdt_decimals if pay_token == chain.usdt else chain.usdc_decimals
    buy_atomic = int(to_atomic(cfg.buy_usdc, pay_decimals))
    daily_cap_atomic = int(to_atomic(cfg.max_daily_usdc, pay_decimals))

    w3_target = _web3(cfg.read_rpc(alert.chain_id))
    has_stable, has_gas, prefetched = _probe_local_funds(
        w3_target, acct.address, pay_token, buy_atomic, cfg.gas_multiplier
    )

    spend_usd = cfg.buy_usdc
    pending_meta = {
        "symbol": alert.symbol, "pay_token": pay_token, "pay_decimals": pay_decimals,
        "manual_only": guard.exploit_mode, "wallet": acct.address,
        "principal_usd": cfg.buy_usdc, "refuel_usd": 0.0, "nonce": None,
        "cross_chain": False, "from_chain_id": alert.chain_id, "tx_rpc": cfg.tx_rpc(alert.chain_id),
        "gas_usd": float(guard.buy_gas_usd or 0.0),
    }

    def register_buy(tx_hash: str, nonce: int) -> None:
        pending_meta["nonce"] = nonce
        with state._state_lock:
            state.register_pending_tx(tx_hash, alert.chain_id, alert.token_ca, spend_usd, side="buy", meta=pending_meta)
            if reservation_id is not None:
                state.release_reservation(reservation_id)

    def log_broadcast(tx_hash: str) -> None:
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "live_broadcast", "cross_chain": pending_meta["cross_chain"],
            "from_chain": pending_meta["from_chain_id"], "to_chain": alert.chain_id, "chain_id": alert.chain_id,
            "symbol": alert.symbol, "token_ca": alert.token_ca, "buy_usdc": cfg.buy_usdc,
            "spent_usd": spend_usd, "tx_hash": tx_hash,
        })

    def settle_buy(tx_hash, ok, is_pending) -> bool:
        if is_pending:
            return False
        if tx_hash:
            settled = state.settle_pending_tx(tx_hash, ok, actual_usdc=spend_usd)
            if settled is not None:
                return False
            if state.is_settled(tx_hash):
                return True
        if ok:
            state.record_trade(alert.chain_id, alert.token_ca, spend_usd)
        return False

    # Path 1: Fast same-chain execution when target chain has both stablecoin and gas.
    if has_stable and has_gas:
        receipt_logs: list[Any] = []
        result = None
        buy_quote = guard.buy_quote or {}
        direct_quote = None
        if buy_quote.get("_direct") is True:
            direct_quote = buy_quote
        elif cfg.direct_router_enabled and alert.chain_id in (1, 56):
            quote_min_out = int((buy_quote.get("estimate") or {}).get("toAmountMin") or "0")
            direct = build_direct_buy_tx(
                w3_target, alert.chain_id, alert.dex_tag, alert.pool_id,
                pay_token, alert.token_ca, buy_atomic, acct.address,
                min_amount_out=quote_min_out, max_slippage=cfg.max_slippage,
                pool_meta=(*alert.pool_tokens, alert.pool_fee) if (
                    alert.pool_tokens is not None and alert.verified_proto and f":{alert.verified_proto}:" in alert.dex_tag
                ) else None,
            )
            if direct:
                direct_quote = {"transactionRequest": direct}
        if direct_quote is not None:
            try:
                result = _send_lifi_tx(
                    w3_target, acct, alert.chain_id, pay_token, buy_atomic,
                    direct_quote, cfg, receipt_logs,
                    allowed_spender=direct_quote["transactionRequest"]["router"],
                    state=state, on_before_broadcast=register_buy, on_broadcast=log_broadcast,
                    prefetched=prefetched, approve_cap_atomic=daily_cap_atomic,
                )
            except _DirectSimulationFailed:
                prefetched = None  # Refresh balances after possible approve tx
        if result is None:
            if buy_quote.get("_direct"):
                try:
                    buy_quote = asyncio.run(_quote_sync_wrapper(
                        from_chain_id=alert.chain_id, to_chain_id=alert.chain_id, from_token=pay_token,
                        to_token=alert.token_ca, from_amount=str(buy_atomic), wallet_address=acct.address,
                        slippage=cfg.max_slippage,
                    ))
                    gas_usd = estimate_gas_usd(buy_quote, strict=True)
                    if not 0 <= gas_usd <= cfg.max_gas_usd:
                        return ExecutionResult(False, False, "LI.FI 대체 견적 가스비 초과")
                    premium_error = _fallback_premium_error(buy_quote, guard, cfg)
                    if premium_error:
                        return ExecutionResult(False, False, f"LI.FI 대체 견적 {premium_error}")
                    pending_meta["gas_usd"] = gas_usd
                except Exception as exc:
                    return ExecutionResult(False, False, f"LI.FI 대체 견적 실패: {sanitize_text(str(exc))}")
            result = _send_lifi_tx(
                w3_target, acct, alert.chain_id, pay_token, buy_atomic,
                buy_quote, cfg, receipt_logs,
                state=state, on_before_broadcast=register_buy, on_broadcast=log_broadcast,
                prefetched=prefetched,
                approve_cap_atomic=daily_cap_atomic,
            )

        ok, status, tx_hash, app_hash, is_pending = result
        received_token_atomic = (
            _extract_received_atomic(receipt_logs, alert.token_ca, acct.address) if ok else 0
        )
        already_settled = settle_buy(tx_hash, ok, is_pending)

        exp = _explorer_url(alert.chain_id, tx_hash)
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "live", "cross_chain": False, "ok": ok, "pending": is_pending,
            "symbol": alert.symbol, "chain_id": alert.chain_id, "token_ca": alert.token_ca,
            "buy_usdc": cfg.buy_usdc, "received_token_atomic": received_token_atomic,
            "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
        })
        return ExecutionResult(
            ok, False, f"동일체인 {status}", tx_hash, app_hash, exp, False,
            pending=is_pending, received_token_atomic=received_token_atomic,
            already_settled=already_settled, nonce=pending_meta["nonce"],
            gas_fee_usd=pending_meta["gas_usd"], from_chain_id=alert.chain_id,
        )

    # Path 2: Cross-chain fallback from BSC USDT (+ destination gas via LI.FI fromAmountForGas).
    if not cfg.allow_cross_chain_fallback or alert.chain_id == cfg.funding_chain_id:
        missing = "스테이블코인" if not has_stable else f"가스({chain.gas_symbol})"
        return ExecutionResult(False, False, f"{chain.name} {missing} 잔액 부족")

    hub = EVM_CHAINS[cfg.funding_chain_id]
    hub_token = hub.usdt or hub.usdc
    hub_decimals = hub.usdt_decimals if hub_token == hub.usdt else hub.usdc_decimals
    w3_hub = _web3(cfg.read_rpc(hub.chain_id))

    refuel_usd = cfg.refuel_gas_usd if not has_gas else 0.0
    total_hub_usd = cfg.buy_usdc + refuel_usd
    # Check and extend the reservation atomically, including destination gas.
    with state._state_lock:
        limit_err = state.check_limits(alert.chain_id, alert.token_ca, cfg, spend_usd=total_hub_usd,
                                       exclude_reservation_id=reservation_id)
        if not limit_err and reservation_id is not None:
            state.reserve_buy(reservation_id, total_hub_usd)
    if limit_err:
        return ExecutionResult(False, False, f"크로스체인 한도 초과: {limit_err}", cross_chain=True)

    hub_buy_atomic = to_atomic(cfg.buy_usdc, hub_decimals)
    hub_gas_atomic = to_atomic(refuel_usd, hub_decimals) if refuel_usd > 0 else None
    total_hub_atomic = int(to_atomic(total_hub_usd, hub_decimals))
    hub_cap_atomic = int(to_atomic(cfg.max_daily_usdc, hub_decimals))

    try:
        xquote = asyncio.run(_quote_sync_wrapper(
            from_chain_id=hub.chain_id,
            to_chain_id=alert.chain_id,
            from_token=hub_token,
            to_token=alert.token_ca,
            from_amount=hub_buy_atomic,
            wallet_address=acct.address,
            slippage=cfg.max_slippage,
            from_amount_for_gas=hub_gas_atomic,
        ))
        x_gas_usd = estimate_gas_usd(xquote, strict=True)
        if not 0 <= x_gas_usd <= cfg.max_gas_usd:
            return ExecutionResult(
                False, False, f"크로스체인 가스비 초과 (${x_gas_usd:.2f} > ${cfg.max_gas_usd:.2f})",
                cross_chain=True,
            )
        premium_error = _fallback_premium_error(xquote, guard, cfg)
        if premium_error:
            return ExecutionResult(False, False, f"크로스체인 {premium_error}", cross_chain=True)

        action_from_amount = (xquote.get("action") or {}).get("fromAmount")
        spend_hub_atomic = int(action_from_amount) if action_from_amount else total_hub_atomic
        if not 0 < spend_hub_atomic <= total_hub_atomic:
            return ExecutionResult(False, False, "크로스체인 요구 투입금이 한도 초과", cross_chain=True)
    except Exception as exc:
        return ExecutionResult(False, False, f"BSC USDT 크로스체인(+가스충전) 견적 실패: {sanitize_text(str(exc))}", cross_chain=True)

    spend_usd = spend_hub_atomic / 10**hub_decimals
    pending_meta.update(cross_chain=True, from_chain_id=hub.chain_id, tx_rpc=cfg.tx_rpc(hub.chain_id),
                        gas_usd=float(x_gas_usd + refuel_usd), refuel_usd=refuel_usd)

    ok, status, tx_hash, app_hash, is_pending = _send_lifi_tx(
        w3_hub, acct, hub.chain_id, hub_token, spend_hub_atomic, xquote, cfg,
        is_cross_chain=True, state=state, on_before_broadcast=register_buy, on_broadcast=log_broadcast,
        approve_cap_atomic=hub_cap_atomic,
    )
    already_settled = settle_buy(tx_hash, ok, is_pending)

    exp = _explorer_url(hub.chain_id, tx_hash)
    gas_note = f" + {chain.gas_symbol} 가스 ${refuel_usd:.1f}" if refuel_usd > 0 else ""
    _append_log(cfg, {
        "ts": int(time.time()), "mode": "live", "cross_chain": True, "ok": ok, "pending": is_pending,
        "from_chain": hub.chain_id, "to_chain": alert.chain_id, "symbol": alert.symbol,
        "token_ca": alert.token_ca, "spent_usd": spend_usd, "refuel_gas_usd": refuel_usd,
        "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
    })
    return ExecutionResult(
        ok, False, f"BSC USDT→{chain.name}{gas_note} {status}", tx_hash, app_hash, exp, True,
        pending=is_pending, gas_fee_usd=float(x_gas_usd + refuel_usd), from_chain_id=hub.chain_id,
        already_settled=already_settled, nonce=pending_meta["nonce"],
    )


def _refuel_chain_sync(target_chain_id: int, usd_amount: float, cfg: BotConfig) -> ExecutionResult:
    """Bridge native gas from BSC USDT to target EVM chain (e.g. Base/Arb/ETH/Polygon)."""
    if target_chain_id not in EVM_CHAINS:
        return ExecutionResult(False, cfg.dry_run, f"미지원 체인 {target_chain_id}")
    hub = EVM_CHAINS[cfg.funding_chain_id]
    target = EVM_CHAINS[target_chain_id]
    hub_token = hub.usdt or hub.usdc
    hub_decimals = hub.usdt_decimals if hub_token == hub.usdt else hub.usdc_decimals
    wallet = wallet_address_from_key(cfg.private_key)
    atomic = to_atomic(usd_amount, hub_decimals)

    try:
        q = asyncio.run(_quote_sync_wrapper(
            from_chain_id=hub.chain_id,
            to_chain_id=target.chain_id,
            from_token=hub_token,
            to_token=NATIVE_TOKEN,
            from_amount=atomic,
            wallet_address=wallet,
            slippage=0.01,
        ))
    except Exception as exc:
        return ExecutionResult(False, cfg.dry_run, f"가스 충전 견적 실패: {sanitize_text(str(exc))}", cross_chain=target.chain_id != hub.chain_id)

    min_native = int(q["estimate"]["toAmountMin"]) / 1e18
    if cfg.dry_run:
        return ExecutionResult(False, True, f"DRY-RUN 가스 충전 견적 OK: ${usd_amount:.2f} BSC USDT → 최소 {min_native:.5f} {target.gas_symbol} ({target.name})", cross_chain=target.chain_id != hub.chain_id)

    if not cfg.private_key:
        return ExecutionResult(False, False, "HOT_WALLET_PRIVATE_KEY 미설정")

    acct = Account.from_key(cfg.private_key)
    w3_hub = _web3(cfg.read_rpc(hub.chain_id))
    ok, status, tx_hash, app_hash, is_pending = _send_lifi_tx(
        w3_hub, acct, hub.chain_id, hub_token, int(atomic), q, cfg,
        is_cross_chain=target.chain_id != hub.chain_id,
    )
    exp = _explorer_url(hub.chain_id, tx_hash)
    return ExecutionResult(
        ok, False, f"{target.name} {target.gas_symbol} 충전 {status}",
        tx_hash, app_hash, exp, target.chain_id != hub.chain_id, pending=is_pending,
    )


async def execute_swap(
    alert: SpikeAlert,
    guard: GuardrailResult,
    cfg: BotConfig,
    state: RiskState,
    reservation_id: str | None = None,
) -> ExecutionResult:
    return await asyncio.to_thread(_execute_sync, alert, guard, cfg, state, reservation_id)


async def refuel_chain_gas(target_chain_id: int, usd_amount: float, cfg: BotConfig) -> ExecutionResult:
    return await asyncio.to_thread(_refuel_chain_sync, target_chain_id, usd_amount, cfg)


def _effective_position_balance(wallet_bal: int, pos: Position, other_allocated_atomic: int = 0) -> int:
    if pos.cross_chain and pos.bought_atomic <= 0:
        return 0
    avail = max(0, wallet_bal - max(0, other_allocated_atomic))
    if pos.remaining_atomic > 0:
        return min(avail, pos.remaining_atomic)
    return avail


def _quote_position_sync(pos: Position, cfg: BotConfig, other_allocated_atomic: int = 0) -> tuple[int, float, dict[str, Any] | None]:
    """Read live ERC-20 balance (bounded to position allocation) and fetch live LI.FI sell quote."""
    wallet = wallet_address_from_key(cfg.private_key)
    w3 = _web3(cfg.read_rpc(pos.chain_id), timeout=8)
    token_c = w3.eth.contract(address=Web3.to_checksum_address(pos.token_ca), abi=ERC20_MIN_ABI)
    wallet_bal = int(token_c.functions.balanceOf(Web3.to_checksum_address(wallet)).call())
    bal = _effective_position_balance(wallet_bal, pos, other_allocated_atomic)
    if bal <= 0:
        return 0, 0.0, None
    q = asyncio.run(_quote_sync_wrapper(
        from_chain_id=pos.chain_id,
        to_chain_id=pos.chain_id,
        from_token=pos.token_ca,
        to_token=pos.pay_token,
        from_amount=str(bal),
        wallet_address=wallet,
        slippage=cfg.max_slippage,
    ))
    val_usd = int(q["estimate"]["toAmountMin"]) / (10 ** pos.pay_decimals)
    return bal, val_usd, q


def _sell_position_sync(
    pos: Position,
    sell_ratio: float,
    cfg: BotConfig,
    reason: str,
    full_quote: dict[str, Any] | None = None,
    state: RiskState | None = None,
    is_partial_tp: bool = False,
    other_allocated_atomic: int = 0,
) -> ExecutionResult:
    if cfg.dry_run:
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "dry_run_sell", "symbol": pos.symbol,
            "chain_id": pos.chain_id, "token_ca": pos.token_ca, "ratio": sell_ratio, "reason": reason,
        })
        return ExecutionResult(False, True, f"DRY-RUN 매도 ({int(sell_ratio * 100)}% · {reason})")

    if not cfg.private_key:
        return ExecutionResult(False, False, "HOT_WALLET_PRIVATE_KEY 미설정")

    acct = Account.from_key(cfg.private_key)
    w3 = _web3(cfg.read_rpc(pos.chain_id))

    token_c = w3.eth.contract(address=Web3.to_checksum_address(pos.token_ca), abi=ERC20_MIN_ABI)
    wallet_bal = int(token_c.functions.balanceOf(acct.address).call())
    bal = _effective_position_balance(wallet_bal, pos, other_allocated_atomic)
    if bal <= 0:
        return ExecutionResult(False, False, "보유 수량 0 (이미 매도됨)")

    sell_atomic = bal if sell_ratio >= 0.999 else max(1, int(bal * sell_ratio))
    sell_slippage = max(cfg.max_slippage, 0.03)
    # Reuse full_quote only when it already matches the emergency sell slippage and full balance.
    can_reuse = (
        full_quote is not None
        and sell_ratio >= 0.999
        and cfg.max_slippage >= sell_slippage
        and str((full_quote.get("action") or {}).get("fromAmount") or "") == str(sell_atomic)
    )
    quote = full_quote if can_reuse else None
    if quote is None:
        try:
            quote = asyncio.run(_quote_sync_wrapper(
                from_chain_id=pos.chain_id,
                to_chain_id=pos.chain_id,
                from_token=pos.token_ca,
                to_token=pos.pay_token,
                from_amount=str(sell_atomic),
                wallet_address=acct.address,
                slippage=sell_slippage,
            ))
        except Exception as exc:
            return ExecutionResult(False, False, f"매도 견적 실패: {sanitize_text(str(exc))}")

    sell_gas_usd = 0.0
    try:
        sell_gas_usd = estimate_gas_usd(quote, strict=False)
    except Exception:
        sell_gas_usd = 0.0

    used_nonce = None

    def register_sell(tx_hash: str, nonce: int) -> None:
        nonlocal used_nonce
        used_nonce = nonce
        if state is not None:
            state.register_pending_tx(
                tx_hash, pos.chain_id, pos.token_ca, 0.0, side="sell",
                meta={
                    "wallet": acct.address,
                    "nonce": nonce,
                    "tx_rpc": cfg.tx_rpc(pos.chain_id),
                    "from_chain_id": pos.chain_id,
                    "principal_usd": pos.cost_usd,
                    "refuel_usd": 0.0,
                    "pos_id": pos.id,
                    "ratio": sell_ratio,
                    "sold_atomic": sell_atomic,
                    "reason": reason,
                    "is_partial_tp": is_partial_tp,
                    "pay_token": pos.pay_token,
                    "pay_decimals": pos.pay_decimals,
                    "gas_usd": sell_gas_usd,
                },
            )

    receipt_logs: list[Any] = []
    ok, status, tx_hash, app_hash, is_pending = _send_lifi_tx(
        w3, acct, pos.chain_id, pos.token_ca, sell_atomic, quote, cfg, receipt_logs,
        state=state, on_before_broadcast=register_sell,
    )
    already_settled = False
    if state is not None and tx_hash and not is_pending:
        settled = state.settle_pending_tx(tx_hash, ok)
        already_settled = settled is None and state.is_settled(tx_hash)

    received_atomic = _extract_received_atomic(receipt_logs, pos.pay_token, acct.address) if ok else 0
    received_usd = received_atomic / (10 ** pos.pay_decimals)
    exp = _explorer_url(pos.chain_id, tx_hash)
    out_usd = int(quote["estimate"]["toAmountMin"]) / (10 ** pos.pay_decimals)
    _append_log(cfg, {
        "ts": int(time.time()), "mode": "live_sell", "ok": ok, "pending": is_pending, "symbol": pos.symbol,
        "chain_id": pos.chain_id, "token_ca": pos.token_ca, "ratio": sell_ratio, "sold_atomic": sell_atomic,
        "received_usd": received_usd, "min_out_usd": out_usd, "reason": reason,
        "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
    })
    return ExecutionResult(
        ok, False, f"{int(sell_ratio * 100)}% 매도 {status} (수령 ${received_usd:.2f})",
        tx_hash, app_hash, exp, received_usd=received_usd, pending=is_pending,
        sold_atomic=sell_atomic if ok else 0, gas_fee_usd=sell_gas_usd if ok else 0.0,
        already_settled=already_settled, nonce=used_nonce,
    )


def _pending_receipt_status(w3, tx_hash, chain_id, record, cfg) -> dict[str, Any]:
    try:
        receipt = _receipt_or_none(w3, tx_hash)
        if receipt is None:
            reason = None
            relay_error = None
            if chain_id == 1 and "flashbots" in str(record.get("tx_rpc") or cfg.tx_rpc(1)).lower():
                try:
                    response = httpx.get(f"https://protect.flashbots.net/tx/{tx_hash}", timeout=5.0)
                    response.raise_for_status()
                    fb_status = str(response.json().get("status") or "").upper()
                    if fb_status in {"FAILED", "CANCELLED"}:
                        reason = fb_status
                except Exception as exc:
                    relay_error = sanitize_text(str(exc))
            nonce = record.get("nonce")
            if reason or nonce is not None:
                wallet = record.get("wallet") or wallet_address_from_key(cfg.private_key)
                confirmed = int(w3.eth.get_transaction_count(wallet, "latest"))
                if reason or confirmed > int(nonce):
                    # A block may have landed between the receipt and nonce reads.
                    receipt = _receipt_or_none(w3, tx_hash)
                    if receipt is None:
                        return {"state": "dropped", "reason": reason or "nonce_superseded", "confirmed_nonce": confirmed}
            if receipt is None:
                if relay_error is not None:
                    return {"state": "rpc_error", "error": relay_error}
                return {"state": "pending"}
        return {"state": "confirmed" if receipt.status == 1 else "reverted", "receipt": receipt}
    except Exception as exc:
        return {"state": "rpc_error", "error": sanitize_text(str(exc))}


def _check_pending_tx_sync(record: dict[str, Any], cfg: BotConfig, *, defer_nonce_reset: bool = False) -> dict[str, Any]:
    tx_hash = record["tx_hash"]
    chain_id = int(record.get("from_chain_id") or record["chain_id"])
    try:
        w3 = _web3(cfg.read_rpc(chain_id), timeout=8)
        result = _pending_receipt_status(w3, tx_hash, chain_id, record, cfg)
        if result["state"] == "dropped":
            if not defer_nonce_reset:
                wallet = record.get("wallet") or wallet_address_from_key(cfg.private_key)
                with _TX_COORDINATOR.acquire(wallet, chain_id, cfg.state_file.parent):
                    active = _saved_pending_nonces(cfg, wallet, chain_id, exclude_hash=tx_hash)
                    _TX_COORDINATOR.reconcile_nonce(wallet, chain_id, result["confirmed_nonce"], active)
            return {"state": "dropped", "reason": result["reason"]}
        if "receipt" not in result:
            return result
        receipt = result["receipt"]
        wallet = record.get("wallet") or wallet_address_from_key(cfg.private_key)
    except Exception as exc:
        return {"state": "rpc_error", "error": sanitize_text(str(exc))}
    ok = receipt.status == 1
    logs = list(getattr(receipt, "logs", []) or [])
    if record.get("side") == "buy":
        received_token = (
            _extract_received_atomic(logs, record["token_ca"], wallet)
            if ok and not record.get("cross_chain") else 0
        )
        return {"state": "confirmed" if ok else "reverted", "received_token_atomic": received_token}
    pay_token = record.get("pay_token", "")
    pay_decimals = int(record.get("pay_decimals", 18))
    received_atomic = _extract_received_atomic(logs, pay_token, wallet) if ok and pay_token else 0
    return {
        "state": "confirmed" if ok else "reverted",
        "received_usd": received_atomic / (10 ** pay_decimals),
    }


async def check_pending_tx(record: dict[str, Any], cfg: BotConfig, *, defer_nonce_reset: bool = False) -> dict[str, Any]:
    return await asyncio.to_thread(_check_pending_tx_sync, record, cfg, defer_nonce_reset=defer_nonce_reset)


async def check_bridge_status_detail(
    http_client: httpx.AsyncClient,
    tx_hash: str,
    from_chain_id: int,
    to_chain_id: int,
) -> dict[str, Any]:
    detail = {"status": "UNKNOWN", "substatus": "", "receiving_tx": None, "received_amount": 0}
    try:
        r = await http_client.get(
            "https://li.quest/v1/status",
            params={"txHash": tx_hash, "fromChain": str(from_chain_id), "toChain": str(to_chain_id)},
            timeout=8.0,
        )
        if r.status_code == 404:
            detail["status"] = "NOT_FOUND"
        elif r.status_code == 200:
            body = r.json()
            status = str(body.get("status", "UNKNOWN")).upper()
            substatus = str(body.get("substatus") or "").upper()
            detail["substatus"] = substatus
            if status in {"PENDING", "DONE", "FAILED", "NOT_FOUND"}:
                detail["status"] = status
            receiving = body.get("receiving") or {}
            detail["receiving_tx"] = receiving.get("txHash")
            if substatus == "REFUNDED":
                detail["status"] = "FAILED"
            elif substatus != "PARTIAL":
                detail["received_amount"] = max(0, int(str(receiving.get("amount") or 0)))
    except Exception:
        pass
    return detail


def _extract_tx_received_sync(chain_id: int, tx_hash: str, token_addr: str, cfg: BotConfig) -> int:
    if not tx_hash or not cfg.private_key:
        return 0
    try:
        w3 = _web3(cfg.read_rpc(chain_id), timeout=8)
        receipt = _receipt_or_none(w3, tx_hash)
        if receipt is None or receipt.status != 1:
            return 0
        wallet = wallet_address_from_key(cfg.private_key)
        return _extract_received_atomic(list(getattr(receipt, "logs", []) or []), token_addr, wallet)
    except Exception:
        return 0


async def extract_tx_received_atomic(chain_id: int, tx_hash: str, token_addr: str, cfg: BotConfig) -> int:
    return await asyncio.to_thread(_extract_tx_received_sync, chain_id, tx_hash, token_addr, cfg)


async def check_bridge_status(http_client: httpx.AsyncClient, tx_hash: str, from_chain_id: int, to_chain_id: int) -> str:
    detail = await check_bridge_status_detail(http_client, tx_hash, from_chain_id, to_chain_id)
    return detail["status"]


async def quote_position_value(pos: Position, cfg: BotConfig, other_allocated_atomic: int = 0) -> tuple[int, float, dict[str, Any] | None]:
    return await asyncio.to_thread(_quote_position_sync, pos, cfg, other_allocated_atomic)


async def sell_position(
    pos: Position,
    sell_ratio: float,
    cfg: BotConfig,
    reason: str,
    full_quote: dict[str, Any] | None = None,
    state: RiskState | None = None,
    is_partial_tp: bool = False,
    other_allocated_atomic: int = 0,
) -> ExecutionResult:
    return await asyncio.to_thread(
        _sell_position_sync, pos, sell_ratio, cfg, reason, full_quote, state, is_partial_tp, other_allocated_atomic
    )
