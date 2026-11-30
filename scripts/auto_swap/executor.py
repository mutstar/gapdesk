"""EVM hot-wallet signer and swap executor using web3.py + LI.FI Diamond.

Supports:
- Direct same-chain swap using USDT or USDC on the alert chain
- Automatic BSC BNB gas refuel from BSC USDT when BNB drops below threshold
- Cross-chain fallback from BSC USDT -> target chain token + destination gas (LI.FI fromAmountForGas)
- On-demand cross-chain gas refuel (--refuel) from BSC USDT to any supported EVM chain
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from eth_account import Account
from web3 import Web3

from .config import BotConfig, EVM_CHAINS, LIFI_DIAMOND, NATIVE_TOKEN
from .direct_router import DIRECT_ROUTERS, build_direct_buy_tx
from .guardrails import GuardrailResult, RiskState, estimate_gas_usd, fetch_lifi_quote, to_atomic
from .parser import SpikeAlert
from .positions import Position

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


def wallet_address_from_key(private_key: str) -> str:
    if not private_key:
        return "0x0000000000000000000000000000000000000001"
    return Account.from_key(private_key).address


def _append_log(cfg: BotConfig, record: dict[str, Any]) -> None:
    cfg.trade_log.parent.mkdir(parents=True, exist_ok=True)
    with cfg.trade_log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _web3(rpc_url: str, timeout: int = 10) -> Web3:
    return Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": timeout}))


class _DirectSimulationFailed(Exception):
    """The direct swap has not been broadcast and can use the fallback."""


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
) -> tuple[bool, str, str | None, str | None]:
    """Approve the selected spender, simulate, then sign and broadcast."""
    tx_req = quote.get("transactionRequest") or {}
    trusted = {router for (cid, _), router in DIRECT_ROUTERS.items() if cid == chain_id}
    if allowed_spender not in trusted | {LIFI_DIAMOND} or str(tx_req.get("to", "")).lower() != allowed_spender:
        return False, "라우터 주소 검증 실패", None, None

    tx_rpc = cfg.tx_rpc(chain_id)
    tx_w3 = w3 if tx_rpc == cfg.read_rpc(chain_id) else _web3(tx_rpc)
    gas_price = int(w3.eth.gas_price * cfg.gas_multiplier)
    native_bal = w3.eth.get_balance(acct.address)
    if native_bal < gas_price * 250_000:
        return False, f"가스 토큰({EVM_CHAINS[chain_id].gas_symbol}) 잔액 부족", None, None

    nonce = w3.eth.get_transaction_count(acct.address, "pending")
    spender = Web3.to_checksum_address(allowed_spender)
    approve_hash: str | None = None

    if pay_token != NATIVE_TOKEN:
        token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
        bal = token_c.functions.balanceOf(acct.address).call()
        if bal < spend_atomic:
            return False, "결제 스테이블코인 잔액 부족", None, None
        allowance = token_c.functions.allowance(acct.address, spender).call()
        if allowance < spend_atomic:
            approve_tx = token_c.functions.approve(spender, spend_atomic).build_transaction({
                "from": acct.address,
                "chainId": chain_id,
                "nonce": nonce,
                "gas": 90_000,
                "gasPrice": gas_price,
            })
            signed_app = acct.sign_transaction(approve_tx)
            app_bytes = tx_w3.eth.send_raw_transaction(signed_app.raw_transaction)
            approve_hash = app_bytes.hex()
            rec = w3.eth.wait_for_transaction_receipt(app_bytes, timeout=60)
            if rec.status != 1:
                return False, "ERC-20 approve 트랜잭션 실패", None, approve_hash
            nonce += 1

    raw_gas = tx_req.get("gasLimit") or tx_req.get("gas") or "0x7a120"
    gas_limit = int(raw_gas, 16) if isinstance(raw_gas, str) and raw_gas.startswith("0x") else int(raw_gas)
    raw_val = tx_req.get("value") or "0x0"
    tx_value = int(raw_val, 16) if isinstance(raw_val, str) and raw_val.startswith("0x") else int(raw_val)

    swap_tx = {
        "from": acct.address,
        "to": spender,
        "data": tx_req["data"],
        "value": tx_value,
        "chainId": chain_id,
        "nonce": nonce,
        "gas": int(gas_limit * 1.2),
        "gasPrice": gas_price,
    }
    try:
        w3.eth.call({"from": acct.address, "to": spender, "data": swap_tx["data"], "value": tx_value})
    except Exception as exc:
        if allowed_spender != LIFI_DIAMOND:
            raise _DirectSimulationFailed from exc
        return False, f"스왑 사전 시뮬레이션(eth_call) 리버트: {exc}", None, approve_hash

    signed = acct.sign_transaction(swap_tx)
    tx_bytes = tx_w3.eth.send_raw_transaction(signed.raw_transaction)
    tx_hash = tx_bytes.hex()
    receipt = w3.eth.wait_for_transaction_receipt(tx_bytes, timeout=90)
    if receipt_logs is not None:
        receipt_logs.extend(receipt.logs)
    ok = receipt.status == 1
    return ok, ("체결 완료" if ok else "온체인 리버트"), tx_hash, approve_hash


def _has_local_funds(w3: Web3, address: str, pay_token: str, buy_atomic: int, gas_multiplier: float) -> tuple[bool, bool]:
    """Return (has_stable, has_gas) on the given chain."""
    try:
        if not w3.is_connected():
            return False, False
        token_c = w3.eth.contract(address=Web3.to_checksum_address(pay_token), abi=ERC20_MIN_ABI)
        has_stable = token_c.functions.balanceOf(address).call() >= buy_atomic
        gas_price = int(w3.eth.gas_price * gas_multiplier)
        has_gas = w3.eth.get_balance(address) >= gas_price * 250_000
        return has_stable, has_gas
    except Exception:
        return False, False


async def _quote_sync_wrapper(**kwargs: Any) -> dict[str, Any]:
    async with httpx.AsyncClient() as c:
        return await fetch_lifi_quote(c, **kwargs)


def _maybe_refuel_bsc_bnb(w3_bsc: Web3, acct: Account, cfg: BotConfig) -> None:
    """If BSC BNB is low (but still enough for 1 tx), top up BNB from BSC USDT."""
    bsc = EVM_CHAINS[56]
    bnb_wei = w3_bsc.eth.get_balance(acct.address)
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
        _send_lifi_tx(w3_bsc, acct, 56, usdt, refuel_atomic, q, cfg)
    except Exception:
        pass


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

    w3_target = _web3(cfg.read_rpc(alert.chain_id))
    has_stable, has_gas = _has_local_funds(w3_target, acct.address, pay_token, buy_atomic, cfg.gas_multiplier)

    # Path 1: Fast same-chain execution when target chain has both stablecoin and gas.
    if has_stable and has_gas:
        if alert.chain_id == 56:
            _maybe_refuel_bsc_bnb(w3_target, acct, cfg)
        result = None
        if cfg.direct_router_enabled and alert.chain_id in (1, 56):
            direct = build_direct_buy_tx(w3_target, alert.chain_id, alert.dex_tag, alert.pool_id,
                                         pay_token, alert.token_ca, buy_atomic, acct.address)
            if direct:
                try:
                    result = _send_lifi_tx(w3_target, acct, alert.chain_id, pay_token, buy_atomic,
                                           {"transactionRequest": direct}, cfg, allowed_spender=direct["router"])
                except _DirectSimulationFailed:
                    pass
        if result is None:
            result = _send_lifi_tx(w3_target, acct, alert.chain_id, pay_token, buy_atomic, guard.buy_quote or {}, cfg)
        ok, status, tx_hash, app_hash = result
        if ok:
            state.record_trade(alert.chain_id, alert.token_ca, cfg.buy_usdc)
        exp = f"{chain.explorer}/tx/{tx_hash if tx_hash and tx_hash.startswith('0x') else '0x' + (tx_hash or '')}" if tx_hash else None
        _append_log(cfg, {
            "ts": int(time.time()), "mode": "live", "cross_chain": False, "ok": ok,
            "symbol": alert.symbol, "chain_id": alert.chain_id, "token_ca": alert.token_ca,
            "buy_usdc": cfg.buy_usdc, "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
        })
        return ExecutionResult(ok, False, f"동일체인 {status}", tx_hash, app_hash, exp, False)

    # Path 2: Cross-chain fallback from BSC USDT (+ destination gas via LI.FI fromAmountForGas).
    if not cfg.allow_cross_chain_fallback or alert.chain_id == cfg.funding_chain_id:
        missing = "스테이블코인" if not has_stable else f"가스({chain.gas_symbol})"
        return ExecutionResult(False, False, f"{chain.name} {missing} 잔액 부족")

    hub = EVM_CHAINS[cfg.funding_chain_id]
    hub_token = hub.usdt or hub.usdc
    hub_decimals = hub.usdt_decimals if hub_token == hub.usdt else hub.usdc_decimals
    w3_hub = _web3(cfg.read_rpc(hub.chain_id))
    if not w3_hub.is_connected():
        return ExecutionResult(False, False, f"{hub.name} 허브 RPC 연결 실패")

    if cfg.funding_chain_id == 56:
        _maybe_refuel_bsc_bnb(w3_hub, acct, cfg)

    refuel_usd = cfg.refuel_gas_usd if not has_gas else 0.0
    total_hub_usd = cfg.buy_usdc + refuel_usd
    hub_buy_atomic = to_atomic(cfg.buy_usdc, hub_decimals)
    hub_gas_atomic = to_atomic(refuel_usd, hub_decimals) if refuel_usd > 0 else None
    total_hub_atomic = int(to_atomic(total_hub_usd, hub_decimals))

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
        if guard.exploit_mode:
            if not 0 <= estimate_gas_usd(xquote, strict=True) <= cfg.max_gas_usd:
                return ExecutionResult(False, False, "크로스체인 가스비 초과", cross_chain=True)
            decimals = int(xquote["action"]["toToken"]["decimals"])
            quantity = int(xquote["estimate"]["toAmountMin"]) / 10**decimals
            premium = ((guard.cex_price or 0) * quantity / cfg.buy_usdc - 1) * 100
            if not premium >= cfg.min_cex_premium_pct:
                return ExecutionResult(False, False, "크로스체인 CEX 프리미엄 부족", cross_chain=True)
    except Exception as exc:
        return ExecutionResult(False, False, f"BSC USDT 크로스체인(+가스충전) 견적 실패: {exc}", cross_chain=True)

    ok, status, tx_hash, app_hash = _send_lifi_tx(w3_hub, acct, hub.chain_id, hub_token, total_hub_atomic, xquote, cfg)
    if ok:
        state.record_trade(alert.chain_id, alert.token_ca, total_hub_usd)
    exp = f"{hub.explorer}/tx/{tx_hash if tx_hash and tx_hash.startswith('0x') else '0x' + (tx_hash or '')}" if tx_hash else None
    gas_note = f" + {chain.gas_symbol} 가스 ${refuel_usd:.1f}" if refuel_usd > 0 else ""
    _append_log(cfg, {
        "ts": int(time.time()), "mode": "live", "cross_chain": True, "ok": ok,
        "from_chain": hub.chain_id, "to_chain": alert.chain_id, "symbol": alert.symbol,
        "token_ca": alert.token_ca, "spent_usd": total_hub_usd, "refuel_gas_usd": refuel_usd,
        "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
    })
    return ExecutionResult(ok, False, f"BSC USDT→{chain.name}{gas_note} {status}", tx_hash, app_hash, exp, True)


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
    ok, status, tx_hash, app_hash = _send_lifi_tx(w3_hub, acct, hub.chain_id, hub_token, int(atomic), q, cfg)
    exp = f"{hub.explorer}/tx/{tx_hash if tx_hash and tx_hash.startswith('0x') else '0x' + (tx_hash or '')}" if tx_hash else None
    return ExecutionResult(ok, False, f"{target.name} {target.gas_symbol} 충전 {status}", tx_hash, app_hash, exp, target.chain_id != hub.chain_id)


async def execute_swap(
    alert: SpikeAlert,
    guard: GuardrailResult,
    cfg: BotConfig,
    state: RiskState,
) -> ExecutionResult:
    return await asyncio.to_thread(_execute_sync, alert, guard, cfg, state)


async def refuel_chain_gas(target_chain_id: int, usd_amount: float, cfg: BotConfig) -> ExecutionResult:
    return await asyncio.to_thread(_refuel_chain_sync, target_chain_id, usd_amount, cfg)


def _quote_position_sync(pos: Position, cfg: BotConfig) -> tuple[int, float, dict[str, Any] | None]:
    """Read live ERC-20 balance on pos.chain_id and fetch live LI.FI sell quote to stablecoin."""
    chain = EVM_CHAINS[pos.chain_id]
    wallet = wallet_address_from_key(cfg.private_key)
    w3 = _web3(cfg.read_rpc(pos.chain_id), timeout=8)
    if not w3.is_connected():
        raise RuntimeError(f"{chain.name} RPC 연결 실패")
    token_c = w3.eth.contract(address=Web3.to_checksum_address(pos.token_ca), abi=ERC20_MIN_ABI)
    bal = int(token_c.functions.balanceOf(Web3.to_checksum_address(wallet)).call())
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
) -> ExecutionResult:
    chain = EVM_CHAINS[pos.chain_id]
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
    if not w3.is_connected():
        return ExecutionResult(False, False, f"{chain.name} RPC 연결 실패")

    token_c = w3.eth.contract(address=Web3.to_checksum_address(pos.token_ca), abi=ERC20_MIN_ABI)
    bal = int(token_c.functions.balanceOf(acct.address).call())
    if bal <= 0:
        return ExecutionResult(False, False, "보유 수량 0 (이미 매도됨)")

    sell_atomic = bal if sell_ratio >= 0.999 else max(1, int(bal * sell_ratio))
    quote = full_quote if (full_quote and sell_ratio >= 0.999) else None
    if quote is None:
        try:
            quote = asyncio.run(_quote_sync_wrapper(
                from_chain_id=pos.chain_id,
                to_chain_id=pos.chain_id,
                from_token=pos.token_ca,
                to_token=pos.pay_token,
                from_amount=str(sell_atomic),
                wallet_address=acct.address,
                slippage=max(cfg.max_slippage, 0.03),
            ))
        except Exception as exc:
            return ExecutionResult(False, False, f"매도 견적 실패: {exc}")

    receipt_logs = []
    ok, status, tx_hash, app_hash = _send_lifi_tx(
        w3, acct, pos.chain_id, pos.token_ca, sell_atomic, quote, cfg, receipt_logs
    )
    transfer = Web3.keccak(text="Transfer(address,address,uint256)")
    recipient = bytes.fromhex(acct.address[2:])
    received_atomic = sum(
        int.from_bytes(event["data"], "big")
        for event in receipt_logs
        if event["address"].lower() == pos.pay_token.lower() and len(event["topics"]) == 3
        and event["topics"][0] == transfer and event["topics"][2][-20:] == recipient
    )
    received_usd = received_atomic / 10**pos.pay_decimals
    exp = f"{chain.explorer}/tx/{tx_hash if tx_hash and tx_hash.startswith('0x') else '0x' + (tx_hash or '')}" if tx_hash else None
    out_usd = int(quote["estimate"]["toAmountMin"]) / (10 ** pos.pay_decimals)
    _append_log(cfg, {
        "ts": int(time.time()), "mode": "live_sell", "ok": ok, "symbol": pos.symbol,
        "chain_id": pos.chain_id, "token_ca": pos.token_ca, "ratio": sell_ratio,
        "received_usd": received_usd, "min_out_usd": out_usd, "reason": reason, "tx_hash": tx_hash, "approve_tx_hash": app_hash, "explorer": exp,
    })
    return ExecutionResult(ok, False, f"{int(sell_ratio * 100)}% 매도 {status} (수령 ${received_usd:.2f})", tx_hash, app_hash, exp, received_usd=received_usd)


async def quote_position_value(pos: Position, cfg: BotConfig) -> tuple[int, float, dict[str, Any] | None]:
    return await asyncio.to_thread(_quote_position_sync, pos, cfg)


async def sell_position(
    pos: Position,
    sell_ratio: float,
    cfg: BotConfig,
    reason: str,
    full_quote: dict[str, Any] | None = None,
) -> ExecutionResult:
    return await asyncio.to_thread(_sell_position_sync, pos, sell_ratio, cfg, reason, full_quote)
