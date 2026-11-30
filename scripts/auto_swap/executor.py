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
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from eth_account import Account
from web3 import Web3
from web3.exceptions import TimeExhausted

from .config import BotConfig, EVM_CHAINS, LIFI_DIAMOND, NATIVE_TOKEN, RUNTIME_DIR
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

    def next_nonce(self, w3: Web3, wallet: str, chain_id: int) -> int:
        key = (wallet.lower(), chain_id)
        rpc_nonce = int(w3.eth.get_transaction_count(wallet, "pending"))
        with self._guard:
            tracked = self._next_nonce.get(key, 0)
            return max(rpc_nonce, tracked)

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
    if is_cross_chain and tx_value > cfg.max_bridge_native_wei:
        return False, f"크로스체인 네이티브 수수료 상한 초과 ({tx_value} > {cfg.max_bridge_native_wei} wei)", None, None, False

    raw_gas = tx_req.get("gasLimit") or tx_req.get("gas") or "0x7a120"
    gas_limit = _parse_int_hex(raw_gas, 500_000)
    buffered_gas = int(gas_limit * 1.2)

    tx_rpc = cfg.tx_rpc(chain_id)
    tx_w3 = w3 if tx_rpc == cfg.read_rpc(chain_id) else _web3(tx_rpc)
    lock_dir = cfg.state_file.parent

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

        nonce = _TX_COORDINATOR.next_nonce(w3, acct.address, chain_id)
        spender = Web3.to_checksum_address(allowed_spender)
        approve_hash: str | None = None

        if pay_token != NATIVE_TOKEN:
            token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
            bal = token_bal if token_bal >= 0 else int(token_c.functions.balanceOf(acct.address).call())
            if bal < spend_atomic:
                return False, "결제 스테이블코인 잔액 부족", None, None, False
            allowance = int(token_c.functions.allowance(acct.address, spender).call())
            if allowance < spend_atomic:
                # Non-standard ERC-20 (e.g. Ethereum mainnet USDT) reverts when changing non-zero allowance directly.
                if allowance > 0:
                    reset_tx = token_c.functions.approve(spender, 0).build_transaction({
                        "from": acct.address,
                        "chainId": chain_id,
                        "nonce": nonce,
                        "gas": 90_000,
                        "gasPrice": gas_price,
                    })
                    signed_reset = acct.sign_transaction(reset_tx)
                    reset_bytes = tx_w3.eth.send_raw_transaction(signed_reset.raw_transaction)
                    _TX_COORDINATOR.advance_nonce(acct.address, chain_id, nonce)
                    nonce += 1
                    try:
                        reset_rec = w3.eth.wait_for_transaction_receipt(reset_bytes, timeout=60)
                    except (TimeExhausted, TimeoutError, OSError) as exc:
                        return False, f"ERC-20 approve(0) 영수증 타임아웃 ({exc})", None, reset_bytes.hex(), False
                    if reset_rec.status != 1:
                        return False, "ERC-20 approve(0) 리셋 실패", None, reset_bytes.hex(), False

                target_allowance = spend_atomic
                if cfg.approve_multiplier > 1.0:
                    expanded = int(spend_atomic * cfg.approve_multiplier)
                    target_allowance = min(expanded, approve_cap_atomic) if approve_cap_atomic else expanded
                    target_allowance = max(spend_atomic, target_allowance)

                approve_tx = token_c.functions.approve(spender, target_allowance).build_transaction({
                    "from": acct.address,
                    "chainId": chain_id,
                    "nonce": nonce,
                    "gas": 90_000,
                    "gasPrice": gas_price,
                })
                signed_app = acct.sign_transaction(approve_tx)
                app_bytes = tx_w3.eth.send_raw_transaction(signed_app.raw_transaction)
                approve_hash = app_bytes.hex()
                _TX_COORDINATOR.advance_nonce(acct.address, chain_id, nonce)
                nonce += 1
                try:
                    rec = w3.eth.wait_for_transaction_receipt(app_bytes, timeout=60)
                except (TimeExhausted, TimeoutError, OSError) as exc:
                    return False, f"ERC-20 approve 영수증 타임아웃 ({exc})", None, approve_hash, False
                if rec.status != 1:
                    return False, "ERC-20 approve 트랜잭션 실패", None, approve_hash, False

        swap_tx = {
            "from": acct.address,
            "to": spender,
            "data": tx_req["data"],
            "value": tx_value,
            "chainId": chain_id,
            "nonce": nonce,
            "gas": buffered_gas,
            "gasPrice": gas_price,
        }
        try:
            w3.eth.call({"from": acct.address, "to": spender, "data": swap_tx["data"], "value": tx_value})
        except Exception as exc:
            if allowed_spender != LIFI_DIAMOND:
                raise _DirectSimulationFailed from exc
            return False, f"스왑 사전 시뮬레이션(eth_call) 리버트: {exc}", None, approve_hash, False

        signed = acct.sign_transaction(swap_tx)
        tx_bytes = tx_w3.eth.send_raw_transaction(signed.raw_transaction)
        tx_hash = tx_bytes.hex()
        _TX_COORDINATOR.advance_nonce(acct.address, chain_id, nonce)

    # Persist broadcast TX immediately outside the chain lock before waiting for confirmation.
    if on_broadcast is not None:
        try:
            on_broadcast(tx_hash)
        except Exception as exc:
            log.error("Failed to persist broadcast pending tx %s: %s", tx_hash, exc)

    try:
        receipt = w3.eth.wait_for_transaction_receipt(tx_bytes, timeout=90)
    except (TimeExhausted, TimeoutError, OSError) as exc:
        return False, f"PENDING(영수증 지연: {exc})", tx_hash, approve_hash, True

    if receipt_logs is not None:
        receipt_logs.extend(receipt.logs)
    ok = receipt.status == 1
    return ok, ("체결 완료" if ok else "온체인 리버트"), tx_hash, approve_hash, False


def _probe_local_funds(
    w3: Web3, address: str, pay_token: str, buy_atomic: int, gas_multiplier: float,
) -> tuple[bool, bool, tuple[int, int, int] | None]:
    """Return (has_stable, has_gas, (gas_price, native_bal, token_bal)) without redundant RPC calls."""
    try:
        token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
        token_bal = int(token_c.functions.balanceOf(address).call())
        gas_price = int(w3.eth.gas_price * gas_multiplier)
        native_bal = int(w3.eth.get_balance(address))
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


def _explorer_url(chain_id: int, tx_hash: str | None) -> str | None:
    if not tx_hash:
        return None
    normalized = tx_hash if tx_hash.startswith("0x") else f"0x{tx_hash}"
    return f"{EVM_CHAINS[chain_id].explorer}/tx/{normalized}"


def _execute_sync(
    alert: SpikeAlert,
    guard: GuardrailResult,
    cfg: BotConfig,
    state: RiskState,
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

    # Path 1: Fast same-chain execution when target chain has both stablecoin and gas.
    if has_stable and has_gas:
        receipt_logs: list[Any] = []
        pending_meta = {
            "symbol": alert.symbol,
            "pay_token": pay_token,
            "pay_decimals": pay_decimals,
            "manual_only": guard.exploit_mode,
            "cross_chain": False,
            "from_chain_id": alert.chain_id,
            "gas_usd": float(guard.buy_gas_usd or 0.0),
        }

        def on_buy_broadcast(tx_hash: str) -> None:
            state.register_pending_tx(
                tx_hash, alert.chain_id, alert.token_ca, cfg.buy_usdc, side="buy", meta=pending_meta
            )
            _append_log(cfg, {
                "ts": int(time.time()), "mode": "live_broadcast", "cross_chain": False,
                "symbol": alert.symbol, "chain_id": alert.chain_id, "token_ca": alert.token_ca,
                "buy_usdc": cfg.buy_usdc, "tx_hash": tx_hash,
            })

        result = None
        if cfg.direct_router_enabled and alert.chain_id in (1, 56):
            quote_min_out = int(((guard.buy_quote or {}).get("estimate") or {}).get("toAmountMin") or "0")
            direct = build_direct_buy_tx(
                w3_target, alert.chain_id, alert.dex_tag, alert.pool_id,
                pay_token, alert.token_ca, buy_atomic, acct.address,
                min_amount_out=quote_min_out,
            )
            if direct:
                try:
                    result = _send_lifi_tx(
                        w3_target, acct, alert.chain_id, pay_token, buy_atomic,
                        {"transactionRequest": direct}, cfg, receipt_logs,
                        allowed_spender=direct["router"],
                        on_broadcast=on_buy_broadcast,
                        prefetched=prefetched,
                        approve_cap_atomic=daily_cap_atomic,
                    )
                except _DirectSimulationFailed:
                    prefetched = None  # Refresh balances after possible approve tx
        if result is None:
            result = _send_lifi_tx(
                w3_target, acct, alert.chain_id, pay_token, buy_atomic,
                guard.buy_quote or {}, cfg, receipt_logs,
                on_broadcast=on_buy_broadcast,
                prefetched=prefetched,
                approve_cap_atomic=daily_cap_atomic,
            )

        ok, status, tx_hash, app_hash, is_pending = result
        received_token_atomic = (
            _extract_received_atomic(receipt_logs, alert.token_ca, acct.address) if ok else 0
        )
        if not is_pending:
            if tx_hash:
                settled = state.settle_pending_tx(tx_hash, ok, actual_usdc=cfg.buy_usdc)
                if settled is None and ok:
                    state.record_trade(alert.chain_id, alert.token_ca, cfg.buy_usdc)
            elif ok:
                state.record_trade(alert.chain_id, alert.token_ca, cfg.buy_usdc)

        exp = _explorer_url(alert.chain_id, tx_hash)
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "live", "cross_chain": False, "ok": ok, "pending": is_pending,
            "symbol": alert.symbol, "chain_id": alert.chain_id, "token_ca": alert.token_ca,
            "buy_usdc": cfg.buy_usdc, "received_token_atomic": received_token_atomic,
            "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
        })
        # Refuel BSC BNB AFTER trade submission so snipe latency is unaffected.
        if alert.chain_id == 56 and not is_pending:
            _maybe_refuel_bsc_bnb(w3_target, acct, cfg)
        return ExecutionResult(
            ok, False, f"동일체인 {status}", tx_hash, app_hash, exp, False,
            pending=is_pending, received_token_atomic=received_token_atomic,
            gas_fee_usd=float(guard.buy_gas_usd or 0.0), from_chain_id=alert.chain_id,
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
    limit_err = state.check_limits(alert.chain_id, alert.token_ca, cfg, spend_usd=total_hub_usd)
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
        to_token_meta = (xquote.get("action") or {}).get("toToken") or {}
        if "decimals" in to_token_meta and to_token_meta["decimals"] is not None:
            decimals = int(to_token_meta["decimals"])
            if not 0 <= decimals <= 36:
                return ExecutionResult(False, False, "크로스체인 토큰 decimals 오류", cross_chain=True)
            if guard.cex_price and guard.cex_price > 0:
                quantity = int(xquote["estimate"]["toAmountMin"]) / (10 ** decimals)
                premium = (guard.cex_price * quantity / cfg.buy_usdc - 1.0) * 100.0
                if not premium >= cfg.min_cex_premium_pct:
                    return ExecutionResult(False, False, "크로스체인 CEX 프리미엄 부족", cross_chain=True)
        elif guard.exploit_mode:
            return ExecutionResult(False, False, "크로스체인 토큰 decimals 미확인", cross_chain=True)

        action_from_amount = (xquote.get("action") or {}).get("fromAmount")
        spend_hub_atomic = int(action_from_amount) if action_from_amount else total_hub_atomic
        if spend_hub_atomic > total_hub_atomic:
            return ExecutionResult(False, False, "크로스체인 요구 투입금이 한도 초과", cross_chain=True)
    except Exception as exc:
        return ExecutionResult(False, False, f"BSC USDT 크로스체인(+가스충전) 견적 실패: {exc}", cross_chain=True)

    pending_meta = {
        "symbol": alert.symbol,
        "pay_token": pay_token,
        "pay_decimals": pay_decimals,
        "manual_only": guard.exploit_mode,
        "cross_chain": True,
        "from_chain_id": hub.chain_id,
        "gas_usd": float(x_gas_usd + refuel_usd),
    }

    def on_xchain_broadcast(tx_hash: str) -> None:
        state.register_pending_tx(
            tx_hash, alert.chain_id, alert.token_ca, total_hub_usd, side="buy", meta=pending_meta
        )
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "live_broadcast", "cross_chain": True,
            "from_chain": hub.chain_id, "to_chain": alert.chain_id, "symbol": alert.symbol,
            "token_ca": alert.token_ca, "spent_usd": total_hub_usd, "tx_hash": tx_hash,
        })

    ok, status, tx_hash, app_hash, is_pending = _send_lifi_tx(
        w3_hub, acct, hub.chain_id, hub_token, spend_hub_atomic, xquote, cfg,
        is_cross_chain=True, on_broadcast=on_xchain_broadcast, approve_cap_atomic=hub_cap_atomic,
    )
    if not is_pending:
        if tx_hash:
            settled = state.settle_pending_tx(tx_hash, ok, actual_usdc=total_hub_usd)
            if settled is None and ok:
                state.record_trade(alert.chain_id, alert.token_ca, total_hub_usd)
        elif ok:
            state.record_trade(alert.chain_id, alert.token_ca, total_hub_usd)

    exp = _explorer_url(hub.chain_id, tx_hash)
    gas_note = f" + {chain.gas_symbol} 가스 ${refuel_usd:.1f}" if refuel_usd > 0 else ""
    _append_log(cfg, {
        "ts": int(time.time()), "mode": "live", "cross_chain": True, "ok": ok, "pending": is_pending,
        "from_chain": hub.chain_id, "to_chain": alert.chain_id, "symbol": alert.symbol,
        "token_ca": alert.token_ca, "spent_usd": total_hub_usd, "refuel_gas_usd": refuel_usd,
        "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
    })
    if cfg.funding_chain_id == 56 and not is_pending:
        _maybe_refuel_bsc_bnb(w3_hub, acct, cfg)
    return ExecutionResult(
        ok, False, f"BSC USDT→{chain.name}{gas_note} {status}", tx_hash, app_hash, exp, True,
        pending=is_pending, gas_fee_usd=float(x_gas_usd + refuel_usd), from_chain_id=hub.chain_id,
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
        return ExecutionResult(False, cfg.dry_run, f"가스 충전 견적 실패: {exc}", cross_chain=target.chain_id != hub.chain_id)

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
) -> ExecutionResult:
    return await asyncio.to_thread(_execute_sync, alert, guard, cfg, state)


async def refuel_chain_gas(target_chain_id: int, usd_amount: float, cfg: BotConfig) -> ExecutionResult:
    return await asyncio.to_thread(_refuel_chain_sync, target_chain_id, usd_amount, cfg)


def _effective_position_balance(wallet_bal: int, pos: Position) -> int:
    if wallet_bal <= 0:
        return 0
    if pos.remaining_atomic > 0:
        return min(wallet_bal, pos.remaining_atomic)
    return wallet_bal


def _quote_position_sync(pos: Position, cfg: BotConfig) -> tuple[int, float, dict[str, Any] | None]:
    """Read live ERC-20 balance (bounded to position allocation) and fetch live LI.FI sell quote."""
    wallet = wallet_address_from_key(cfg.private_key)
    w3 = _web3(cfg.read_rpc(pos.chain_id), timeout=8)
    token_c = w3.eth.contract(address=Web3.to_checksum_address(pos.token_ca), abi=ERC20_MIN_ABI)
    wallet_bal = int(token_c.functions.balanceOf(Web3.to_checksum_address(wallet)).call())
    bal = _effective_position_balance(wallet_bal, pos)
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
    bal = _effective_position_balance(wallet_bal, pos)
    if bal <= 0:
        return ExecutionResult(False, False, "보유 수량 0 (이미 매도됨)")

    sell_atomic = bal if sell_ratio >= 0.999 else max(1, int(bal * sell_ratio))
    sell_slippage = max(cfg.max_slippage, 0.03)
    # Reuse full_quote only when it already matches the emergency sell slippage and full balance.
    can_reuse = (
        full_quote is not None
        and sell_ratio >= 0.999
        and cfg.max_slippage >= sell_slippage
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
            return ExecutionResult(False, False, f"매도 견적 실패: {exc}")

    sell_gas_usd = 0.0
    try:
        sell_gas_usd = estimate_gas_usd(quote, strict=False)
    except Exception:
        sell_gas_usd = 0.0

    def on_sell_broadcast(tx_hash: str) -> None:
        if state is not None:
            state.register_pending_tx(
                tx_hash, pos.chain_id, pos.token_ca, 0.0, side="sell",
                meta={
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
        on_broadcast=on_sell_broadcast,
    )
    if state is not None and tx_hash and not is_pending:
        state.settle_pending_tx(tx_hash, ok)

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
    )


def _check_pending_tx_sync(record: dict[str, Any], cfg: BotConfig) -> dict[str, Any]:
    """Query on-chain receipt for a pending TX without blocking."""
    tx_hash = record["tx_hash"]
    tx_chain_id = int(record.get("from_chain_id") or record["chain_id"])
    w3 = _web3(cfg.read_rpc(tx_chain_id), timeout=8)
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception:
        return {"state": "pending"}
    if receipt is None:
        return {"state": "pending"}
    wallet = wallet_address_from_key(cfg.private_key)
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


async def check_pending_tx(record: dict[str, Any], cfg: BotConfig) -> dict[str, Any]:
    return await asyncio.to_thread(_check_pending_tx_sync, record, cfg)


async def check_bridge_status(
    http_client: httpx.AsyncClient,
    tx_hash: str,
    from_chain_id: int,
    to_chain_id: int,
) -> str:
    """Query LI.FI /v1/status for cross-chain bridge delivery: PENDING | DONE | FAILED | UNKNOWN."""
    try:
        r = await http_client.get(
            "https://li.quest/v1/status",
            params={"txHash": tx_hash, "fromChain": str(from_chain_id), "toChain": str(to_chain_id)},
            timeout=8.0,
        )
        if r.status_code != 200:
            return "UNKNOWN"
        status = str(r.json().get("status", "UNKNOWN")).upper()
        return status if status in {"PENDING", "DONE", "FAILED", "NOT_FOUND"} else "UNKNOWN"
    except Exception:
        return "UNKNOWN"


async def quote_position_value(pos: Position, cfg: BotConfig) -> tuple[int, float, dict[str, Any] | None]:
    return await asyncio.to_thread(_quote_position_sync, pos, cfg)


async def sell_position(
    pos: Position,
    sell_ratio: float,
    cfg: BotConfig,
    reason: str,
    full_quote: dict[str, Any] | None = None,
    state: RiskState | None = None,
    is_partial_tp: bool = False,
) -> ExecutionResult:
    return await asyncio.to_thread(
        _sell_position_sync, pos, sell_ratio, cfg, reason, full_quote, state, is_partial_tp
    )
