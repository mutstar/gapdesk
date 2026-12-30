"""Real-time Telethon listener: Ingchat (@pachepot_bot) -> EVM auto-swap + auto-sell bot.

Usage:
  python -m scripts.auto_swap.bot                 # Live listener + auto-sell monitor
  python -m scripts.auto_swap.bot --replay 5      # Dry-run test on last 5 Ingchat bot messages
  python -m scripts.auto_swap.bot --refuel 8453   # Refuel Base gas from BSC USDT
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time
import uuid

import httpx
from telethon import TelegramClient, events

from . import executor
from .ca_cache import VerifiedCaCache
from .cex_cache import CexPriceCache
from .config import BotConfig, EVM_CHAINS, INGCHAT_ID, PACHEPOT_BOT_ID, sanitize_text
from .executor import (
    check_bridge_status_detail,
    check_pending_tx,
    execute_swap,
    extract_tx_received_atomic,
    maybe_refuel_bsc_bnb_async,
    quote_position_value,
    refuel_chain_gas,
    sell_position,
    wallet_address_from_key,
)
from .guardrails import DEXSCREENER_CHAINS, POOL_ID_RE, GuardrailResult, RiskState, evaluate_alert
from .parser import SpikeAlert, parse_ingchat_spike_message
from .positions import Position, PositionStore, decide_exit
from .ws_watcher import watch_swaps

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("auto-swap")
_BLOCK_ALERT_COOLDOWN: dict[tuple[int, str], float] = {}
_PENDING_WARNED_AT: dict[str, float] = {}
_REFUEL_TASKS: set[asyncio.Task] = set()
_SILENT_BLOCK_PREFIXES = (
    "미검증/사칭 CA",
    "주요 CEX 미상장 토큰",
    "풀 유동성 부족",
    "허용 구간 외",
    "하락폭 미달",
    "미지원 체인",
    "기준 스테이블코인 자체는 스왑 제외",
)


def should_notify_block(guard: GuardrailResult) -> bool:
    """Return True only for actionable or security-significant guardrail blocks."""
    if guard.reason.startswith(_SILENT_BLOCK_PREFIXES):
        return False
    if (
        guard.reason.startswith("CEX 대비 할인율 부족")
        and guard.cex_premium_pct is not None
        and guard.cex_premium_pct <= 0.0
    ):
        return False
    return True


async def send_alert(
    text: str,
    cfg: BotConfig,
    client: TelegramClient,
    http_client: httpx.AsyncClient | None = None,
) -> None:
    """Push notification via @PekoGap_bot (Bot API) for loud mobile/desktop alerts; fallback to Saved Messages."""
    if cfg.tg_bot_token and cfg.tg_chat_id:
        url = f"https://api.telegram.org/bot{cfg.tg_bot_token}/sendMessage"
        payload = {"chat_id": cfg.tg_chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}
        try:
            if http_client is not None:
                r = await http_client.post(url, json=payload, timeout=8.0)
            else:
                async with httpx.AsyncClient() as c:
                    r = await c.post(url, json=payload, timeout=8.0)
            if r.status_code == 200:
                return
            # Retry plain text if markdown formatting rejected
            payload.pop("parse_mode", None)
            if http_client is not None:
                r = await http_client.post(url, json=payload, timeout=8.0)
            else:
                async with httpx.AsyncClient() as c:
                    r = await c.post(url, json=payload, timeout=8.0)
            if r.status_code == 200:
                return
        except Exception as exc:
            error = sanitize_text(str(exc).replace(cfg.tg_bot_token, "<REDACTED>"))
            log.warning("Bot API push failed, falling back to Saved Messages: %s", error)
    if cfg.tg_report_target:
        await client.send_message(cfg.tg_report_target, text)


def format_report(alert: SpikeAlert, status_icon: str, summary: str, cfg: BotConfig, extra: str = "") -> str:
    chain = EVM_CHAINS.get(alert.chain_id)
    chain_name = chain.name if chain else alert.chain_slug
    mode = "DRY-RUN" if cfg.dry_run else "LIVE"
    dex_slug = DEXSCREENER_CHAINS.get(alert.chain_id, "ethereum" if alert.chain_id == 1 else alert.chain_slug)
    raw_pool = (alert.pool_id or "").strip().lower()
    has_valid_pool = bool(raw_pool and POOL_ID_RE.fullmatch(raw_pool))
    lines = [
        f"{status_icon} *[PekoGap · {mode}]*",
        f"*{alert.symbol}* | `{alert.change_pct:.2f}%` ({alert.window})",
        f"체인/DEX: `{chain_name}` · `{alert.dex_tag}`",
        f"CA: `{alert.token_ca}`",
    ]
    if has_valid_pool:
        lines.append(f"Pool: `{raw_pool}`")
    lines.append(f"결과: {summary}")
    if has_valid_pool:
        lines.append(
            f"[DexScreener (해당 풀)](https://dexscreener.com/{dex_slug}/{raw_pool})"
            f" · [전체 풀](https://dexscreener.com/{dex_slug}/{alert.token_ca})"
        )
    else:
        lines.append(f"[DexScreener](https://dexscreener.com/{dex_slug}/{alert.token_ca})")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def handle_message(
    text: str,
    cfg: BotConfig,
    state: RiskState,
    positions: PositionStore,
    http_client: httpx.AsyncClient,
    client: TelegramClient,
    notify: bool = True,
    cex_cache: CexPriceCache | None = None,
    ca_cache: VerifiedCaCache | None = None,
) -> None:
    for alert in parse_ingchat_spike_message(text):
        await evaluate_and_execute_alert(
            alert, cfg, state, positions, http_client, client, cex_cache, notify, ca_cache=ca_cache
        )


def _new_position(
    *,
    symbol: str,
    chain_id: int,
    token_ca: str,
    pay_token: str,
    pay_decimals: int,
    cost_usd: float,
    manual_only: bool,
    bought_atomic: int = 0,
    fees_usd: float = 0.0,
    cross_chain: bool = False,
    buy_tx_hash: str = "",
    from_chain_id: int | None = None,
) -> Position:
    pos_id = f"{chain_id}:{token_ca.lower()}:{int(time.time())}:{uuid.uuid4().hex[:6]}"
    return Position(
        id=pos_id,
        symbol=symbol,
        chain_id=chain_id,
        token_ca=token_ca.lower(),
        pay_token=pay_token,
        pay_decimals=pay_decimals,
        cost_usd=cost_usd,
        remaining_cost_usd=cost_usd,
        opened_at=time.time(),
        manual_only=manual_only,
        bought_atomic=bought_atomic,
        remaining_atomic=bought_atomic,
        fees_usd=fees_usd,
        cross_chain=cross_chain,
        buy_tx_hash=buy_tx_hash,
        from_chain_id=from_chain_id,
    )


def _finalize_buy_position(positions: PositionStore, pos: Position) -> bool:
    # Both callers run on the event loop. No await separates the check and insertion.
    tx_key = pos.buy_tx_hash.lower().removeprefix("0x")
    if tx_key and any(p.buy_tx_hash.lower().removeprefix("0x") == tx_key for p in positions.positions.values()):
        return False
    positions.add(pos)
    return True


def _schedule_refuel(cfg: BotConfig) -> None:
    task = asyncio.create_task(maybe_refuel_bsc_bnb_async(cfg))
    _REFUEL_TASKS.add(task)
    task.add_done_callback(_REFUEL_TASKS.discard)


async def evaluate_and_execute_alert(
    alert: SpikeAlert,
    cfg: BotConfig,
    state: RiskState,
    positions: PositionStore,
    http_client: httpx.AsyncClient,
    client: TelegramClient,
    cex_cache: CexPriceCache | None,
    notify: bool = True,
    ca_cache: VerifiedCaCache | None = None,
) -> None:
    wallet = wallet_address_from_key(cfg.private_key)
    # Lock per token so independent tokens do not block each other's preflight HTTP calls.
    async with state.token_lock(alert.chain_id, alert.token_ca):
        guard = await evaluate_alert(
            alert, cfg, state, wallet_address=wallet, http_client=http_client,
            cex_cache=cex_cache, ca_cache=ca_cache,
        )
        if not guard.ok:
            log.info("BLOCKED %s (%s %s): %s", alert.symbol, alert.chain_slug, alert.token_ca, guard.reason)
            if notify and should_notify_block(guard):
                bkey = (alert.chain_id, alert.token_ca)
                now_mono = time.monotonic()
                if len(_BLOCK_ALERT_COOLDOWN) > 1000:
                    for key, last in list(_BLOCK_ALERT_COOLDOWN.items()):
                        if now_mono - last > 180:
                            del _BLOCK_ALERT_COOLDOWN[key]
                if now_mono - _BLOCK_ALERT_COOLDOWN.get(bkey, 0.0) >= 180.0:
                    _BLOCK_ALERT_COOLDOWN[bkey] = now_mono
                    await send_alert(format_report(alert, "🛑", f"차단 — {guard.reason}", cfg), cfg, client, http_client)
            return

        # Re-check global daily limits atomically immediately before trade execution.
        res_id = uuid.uuid4().hex
        async with state.execution_lock:
            with state._state_lock:
                limit_err = state.check_limits(alert.chain_id, alert.token_ca, cfg)
                if limit_err:
                    log.info("BLOCKED %s (%s %s): %s", alert.symbol, alert.chain_slug, alert.token_ca, limit_err)
                    return
                state.reserve_buy(res_id, cfg.buy_usdc)

        cancelled = False
        try:
            worker = asyncio.create_task(execute_swap(alert, guard, cfg, state, reservation_id=res_id))
            try:
                res = await asyncio.shield(worker)
            except asyncio.CancelledError:
                # The signing thread is still running. Book its result before releasing the token lock.
                cancelled = True
                res = await worker
        finally:
            state.release_reservation(res_id)

        if res.already_settled:
            if cancelled:
                raise asyncio.CancelledError
            return

        rt = f"왕복 회수율 {(guard.roundtrip_ratio or 0) * 100:.1f}% · 예상 가스 ${guard.buy_gas_usd or 0:.2f}"
        if guard.exploit_mode:
            rt = f"{guard.reason} · 예상 가스 ${guard.buy_gas_usd or 0:.2f}"
        rt += " · 경로 직통" if (guard.buy_quote or {}).get("_direct") else " · 경로 LI.FI"
        if guard.cex_venue and guard.cex_price is not None and guard.cex_premium_pct is not None:
            rt += f" · CEX {guard.cex_venue} ${guard.cex_price:.6f} ({guard.cex_premium_pct:+.1f}%)"
        if cancelled and not res.executed:
            raise asyncio.CancelledError
        if res.dry_run:
            log.info("DRY-RUN PASS %s (%s): %s", alert.symbol, alert.token_ca, rt)
            if notify:
                await send_alert(
                    format_report(alert, "🧪", f"{res.status} ({cfg.buy_usdc} USD)", cfg, rt),
                    cfg, client, http_client,
                )
        elif res.pending:
            log.warning("PENDING TX %s (%s): %s · %s", alert.symbol, alert.token_ca, res.explorer_url, rt)
            if notify:
                await send_alert(
                    format_report(
                        alert, "⏳",
                        f"브로드캐스트 완료 · 영수증 지연 ({res.status}) — 백그라운드 정산 대기",
                        cfg, f"{rt}\n{res.explorer_url or ''}",
                    ),
                    cfg, client, http_client,
                )
        elif res.executed:
            chain = EVM_CHAINS[alert.chain_id]
            pay_token = chain.usdt if (cfg.prefer_usdt and chain.usdt) else chain.usdc
            pay_decimals = chain.usdt_decimals if pay_token == chain.usdt else chain.usdc_decimals
            pos = _new_position(
                symbol=alert.symbol,
                chain_id=alert.chain_id,
                token_ca=alert.token_ca,
                pay_token=pay_token,
                pay_decimals=pay_decimals,
                cost_usd=cfg.buy_usdc,
                manual_only=guard.exploit_mode,
                bought_atomic=res.received_token_atomic,
                fees_usd=res.gas_fee_usd,
                cross_chain=res.cross_chain,
                buy_tx_hash=res.tx_hash or "",
                from_chain_id=res.from_chain_id,
            )
            if _finalize_buy_position(positions, pos) and (alert.chain_id == 56 or res.from_chain_id == 56):
                _schedule_refuel(cfg)
            if cancelled:
                raise asyncio.CancelledError
            log.info("EXECUTED %s (%s): %s · %s", alert.symbol, alert.token_ca, res.explorer_url, rt)
            if notify:
                summary = (
                    "🚨 해킹/초급락 패스트트랙 매수 완료 (자동 손절 꺼짐 · /sell 또는 CEX/브릿지 직접 청산)"
                    if guard.exploit_mode else f"{res.status} ({cfg.buy_usdc} USD)"
                )
                await send_alert(
                    format_report(alert, "✅", summary, cfg, f"{rt}\n{res.explorer_url or ''}"),
                    cfg, client, http_client,
                )
        else:
            log.warning("EXEC FAILED %s (%s): %s · %s", alert.symbol, alert.token_ca, res.status, rt)
            if notify:
                await send_alert(
                    format_report(alert, "⚠️", f"실행 실패 — {res.status}", cfg, rt),
                    cfg, client, http_client,
                )


def record_sale(
    positions: PositionStore,
    pos: Position,
    ratio: float,
    received_usd: float,
    reason: str,
    *,
    sold_atomic: int = 0,
    is_partial_tp: bool = False,
    gas_fee_usd: float = 0.0,
) -> str:
    pos.realized_usd += received_usd
    pos.fees_usd += gas_fee_usd
    if ratio < 0.999:
        positions.record_partial_sale(pos.id, ratio, sold_atomic=sold_atomic, is_partial_tp=is_partial_tp)
        if not pos.closed:
            return ""
    else:
        positions.close(pos.id)
    gross_pnl = pos.realized_usd - pos.cost_usd
    net_pnl = gross_pnl - pos.fees_usd
    pct = f"{100 * net_pnl / pos.cost_usd:+.2f}%" if pos.cost_usd > 0 else "—"
    fee_line = f"\n추정 수수료/가스 ${pos.fees_usd:,.2f}" if pos.fees_usd > 0 else ""
    return (
        f"[청산 완료] {pos.symbol} · {EVM_CHAINS[pos.chain_id].name}\n"
        f"매수 원금 ${pos.cost_usd:,.2f}\n누적 수령 ${pos.realized_usd:,.2f}{fee_line}\n"
        f"최종 순손익 ${net_pnl:+,.2f} ({pct})\n매도 사유 {reason}"
    )


def _settle_dropped_tx(rec: dict, cfg: BotConfig, state: RiskState) -> bool:
    wallet = rec.get("wallet") or wallet_address_from_key(cfg.private_key)
    chain_id = int(rec.get("from_chain_id") or rec["chain_id"])
    tx_hash = rec["tx_hash"]
    with executor._TX_COORDINATOR.acquire(wallet, chain_id, cfg.state_file.parent):
        if state.is_inflight(tx_hash) or state.is_settled(tx_hash):
            return False
        w3 = executor._web3(cfg.read_rpc(chain_id), timeout=8)
        confirmed = int(w3.eth.get_transaction_count(wallet, "latest"))
        if state.settle_pending_tx(tx_hash, False) is None:
            return False
        executor._TX_COORDINATOR.reconcile_nonce(wallet, chain_id, confirmed, state.pending_nonces(wallet, chain_id))
        return True


async def reconcile_pending_txs(
    cfg: BotConfig,
    state: RiskState,
    positions: PositionStore,
    client: TelegramClient,
    http_client: httpx.AsyncClient | None = None,
) -> None:
    """Apply confirmed receipts once. Keep ambiguous transactions reserved across outages."""
    if cfg.dry_run or not cfg.private_key:
        return
    records = state.pending_txs()
    for key in _PENDING_WARNED_AT.keys() - {r.get("tx_hash") for r in records}:
        del _PENDING_WARNED_AT[key]
    for rec in records:
        tx_hash = rec.get("tx_hash")
        if not tx_hash or state.is_inflight(tx_hash):
            continue
        status = await check_pending_tx(rec, cfg, defer_nonce_reset=True)
        if state.is_inflight(tx_hash) or state.is_settled(tx_hash):
            continue
        tx_state = status.get("state")
        if tx_state == "dropped":
            try:
                dropped = await asyncio.to_thread(_settle_dropped_tx, rec, cfg, state)
            except Exception as exc:
                tx_state = "rpc_error"
                status["error"] = sanitize_text(str(exc))
            else:
                if dropped:
                    await send_alert(
                        f"⚠️ *[PekoGap TX 취소 확인]*\n`{tx_hash}` · {status.get('reason', 'dropped')}",
                        cfg, client, http_client,
                    )
                continue
        if tx_state in {"pending", "rpc_error"}:
            age = time.time() - float(rec.get("created_at", 0))
            now = time.monotonic()
            if age > 1800 and now - _PENDING_WARNED_AT.get(tx_hash, float("-inf")) >= 1800:
                _PENDING_WARNED_AT[tx_hash] = now
                reason = "RPC 조회 오류" if tx_state == "rpc_error" else "영수증 미확인"
                await send_alert(f"⚠️ *[PekoGap 미확정 TX]*\n`{tx_hash}` · {reason} (30분 초과, 추적 중)",
                                 cfg, client, http_client)
            continue
        if tx_state not in {"confirmed", "reverted"}:
            continue

        confirmed = tx_state == "confirmed"
        if rec.get("side") == "sell" and confirmed:
            pos_id = rec.get("pos_id")
            if not pos_id:
                continue
            async with positions.position_lock(pos_id):
                if state.is_inflight(tx_hash) or state.is_settled(tx_hash):
                    continue
                settled = state.settle_pending_tx(tx_hash, True)
                pos = positions.positions.get(pos_id)
                if settled is None or pos is None or pos.closed:
                    continue
                message = record_sale(
                    positions, pos, float(settled.get("ratio", 1.0)), float(status.get("received_usd", 0.0)),
                    str(settled.get("reason", "지연 체결 복구")), sold_atomic=int(settled.get("sold_atomic", 0)),
                    is_partial_tp=bool(settled.get("is_partial_tp", False)), gas_fee_usd=float(settled.get("gas_usd", 0.0)),
                )
            if message:
                await send_alert(message, cfg, client, http_client)
            continue

        settled = state.settle_pending_tx(tx_hash, confirmed)
        if settled is None or settled.get("side") != "buy" or not confirmed:
            continue
        pos = _new_position(
            symbol=str(settled.get("symbol", "UNKNOWN")), chain_id=int(settled["chain_id"]),
            token_ca=str(settled["token_ca"]), pay_token=str(settled.get("pay_token", "")),
            pay_decimals=int(settled.get("pay_decimals", 18)),
            cost_usd=float(settled.get("principal_usd", settled.get("usdc", cfg.buy_usdc))),
            manual_only=bool(settled.get("manual_only", False)), bought_atomic=int(status.get("received_token_atomic", 0)),
            fees_usd=float(settled.get("gas_usd", 0.0)), cross_chain=bool(settled.get("cross_chain", False)),
            buy_tx_hash=tx_hash, from_chain_id=settled.get("from_chain_id"),
        )
        if _finalize_buy_position(positions, pos):
            if pos.chain_id == 56 or pos.from_chain_id == 56:
                _schedule_refuel(cfg)
            await send_alert(f"✅ *[PekoGap 지연 체결 복구]*\n*{pos.symbol}* 포지션 등록 완료\nTX: `{tx_hash}`",
                             cfg, client, http_client)


async def _poll_position(pos, cfg, positions, state, hc) -> str | None:
    # Caller owns this position's lock. Return notifications for delivery after release.
    if pos.closed or (state is not None and state.has_pending_sell(pos.id)):
        return None
    now = time.time()
    if pos.manual_only and now - pos.last_checked_at < cfg.manual_poll_sec:
        return None
    if pos.cross_chain and pos.bought_atomic <= 0:
        interval = cfg.manual_poll_sec if pos.manual_only else 30
        if not pos.buy_tx_hash or pos.bridge_status == "FAILED" or now - pos.bridge_checked_at < interval:
            return None
        detail = await check_bridge_status_detail(
            hc, pos.buy_tx_hash, pos.from_chain_id or cfg.funding_chain_id, pos.chain_id,
        )
        now = time.time()
        previous = pos.bridge_status
        pos.bridge_status = detail["status"]
        pos.bridge_checked_at = pos.last_checked_at = now
        if pos.bridge_status == "DONE":
            if not pos.bridge_done_at:
                pos.bridge_done_at = now
            received = int(detail.get("received_amount") or 0)
            if received <= 0 and detail.get("receiving_tx"):
                received = await extract_tx_received_atomic(pos.chain_id, str(detail["receiving_tx"]), pos.token_ca, cfg)
            if received > 0:
                pos.bought_atomic = pos.remaining_atomic = received
        timed_out = now - pos.opened_at > cfg.bridge_timeout_sec and pos.bridge_status in {"PENDING", "UNKNOWN"}
        partial_done = pos.bridge_status == "DONE" and str(detail.get("substatus") or "").upper() == "PARTIAL"
        warn = pos.bridge_status in {"FAILED", "NOT_FOUND"} or timed_out or partial_done
        notify = warn and (not pos.bridge_alerted or pos.bridge_status != previous)
        if notify:
            pos.bridge_alerted = True
        positions.save()
        if notify:
            tag = f"{pos.bridge_status}/PARTIAL" if partial_done else pos.bridge_status
            return f"⚠️ *[PekoGap 브릿지 확인 필요]*\n*{pos.symbol}* · `{tag}` · TX: `{pos.buy_tx_hash}`"
        if pos.bought_atomic <= 0:
            return None

    if not cfg.auto_sell_enabled and not pos.manual_only:
        return None
    other = positions.allocated_atomic_for_token(pos.chain_id, pos.token_ca, exclude_pos_id=pos.id)
    pos.last_checked_at = now
    bal, val_usd, quote = await quote_position_value(pos, cfg, other_allocated_atomic=other)
    if bal <= 0:
        if pos.manual_only:
            positions.save()
            return None
        if pos.cross_chain:
            can_close = pos.bridge_done_at > 0 and now - pos.bridge_done_at > 60
        else:
            can_close = now - pos.opened_at > 90
        if can_close:
            positions.close(pos.id)
            return f"ℹ️ *[PekoGap 포지션 종료]*\n*{pos.symbol}* 보유 잔액 0 확인으로 추적 종료"
        return None

    if pos.remaining_atomic <= 0 and not pos.cross_chain:
        pos.bought_atomic = pos.remaining_atomic = bal
    decision = decide_exit(pos, val_usd, cfg, now=now)
    pos.peak_pnl_pct = decision.peak_pnl_pct
    pos.last_pnl_pct = decision.pnl_pct
    pos.last_value_usd = val_usd
    positions.save()
    if pos.manual_only or decision.action != "sell":
        return None

    log.info("AUTO-SELL %s (%s): %s", pos.symbol, pos.token_ca, decision.reason)
    res = await sell_position(
        pos, decision.ratio, cfg, decision.reason,
        full_quote=quote if decision.ratio >= 0.999 else None, state=state, is_partial_tp=decision.is_partial_tp,
        other_allocated_atomic=positions.allocated_atomic_for_token(pos.chain_id, pos.token_ca, exclude_pos_id=pos.id),
    )
    if res.already_settled:
        return None
    if res.executed:
        settlement = record_sale(
            positions, pos, decision.ratio, res.received_usd, decision.reason,
            sold_atomic=res.sold_atomic, is_partial_tp=decision.is_partial_tp, gas_fee_usd=res.gas_fee_usd,
        )
        if settlement:
            return settlement
    icon = "💰" if res.executed else ("⏳" if res.pending else ("🧪" if res.dry_run else "⚠️"))
    return (
        f"{icon} *[PekoGap 자동 매도]*\n*{pos.symbol}* (`{EVM_CHAINS[pos.chain_id].name}`)\n"
        f"사유: {decision.reason}\n결과: {res.status}" + (f"\n{res.explorer_url}" if res.explorer_url else "")
    )


async def position_monitor_loop(
    cfg: BotConfig,
    positions: PositionStore,
    client: TelegramClient,
    state: RiskState | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> None:
    own_http = http_client is None
    hc = http_client or httpx.AsyncClient()
    try:
        while True:
            if state is not None:
                try:
                    await reconcile_pending_txs(cfg, state, positions, client, hc)
                except Exception as exc:
                    log.warning("Pending reconciliation error: %s", sanitize_text(str(exc)))
            for pos in positions.open_positions():
                try:
                    async with positions.position_lock(pos.id):
                        message = await _poll_position(pos, cfg, positions, state, hc)
                    if message:
                        await send_alert(message, cfg, client, hc)
                except Exception as exc:
                    log.warning("Position monitor error for %s: %s", pos.id, sanitize_text(str(exc)))
            await asyncio.sleep(max(3, cfg.sell_poll_sec))
    finally:
        if own_http:
            await hc.aclose()


async def handle_saved_command(
    text: str,
    cfg: BotConfig,
    positions: PositionStore,
    client: TelegramClient,
    state: RiskState | None = None,
) -> None:
    cmd = text.strip()
    if cmd == "/pos":
        open_list = positions.open_positions()
        if not open_list:
            await client.send_message("me", "📭 현재 보유 중인 자동 스왑 포지션이 없습니다.")
            return
        lines = ["📊 **현재 보유 포지션**"]
        for p in open_list:
            age_m = int((time.time() - p.opened_at) / 60)
            pnl = f"{p.last_pnl_pct:+.1f}%" if p.last_pnl_pct is not None else "조회 중"
            val = f"${p.last_value_usd:.2f}" if p.last_value_usd is not None else "-"
            tags = []
            if p.manual_only:
                tags.append("수동전용")
            if p.cross_chain and p.remaining_atomic <= 0:
                tags.append("브릿지대기")
            if p.partial_tp_done:
                tags.append("1차익절완료")
            tag_str = f" · {'/'.join(tags)}" if tags else ""
            lines.append(
                f"• **{p.symbol}** ({EVM_CHAINS[p.chain_id].name}) | 원가 `${p.remaining_cost_usd:.1f}` → `{val}` ({pnl}, 고점 `+{p.peak_pnl_pct:.1f}%`) | {age_m}분{tag_str}"
            )
        await client.send_message("me", "\n".join(lines))
        return

    if cmd.startswith("/sell"):
        parts = cmd.split()
        if len(parts) < 2:
            await client.send_message("me", "사용법: `/sell all` 또는 `/sell <심볼> [비율%]` (예: `/sell ACE 50`)")
            return
        target = parts[1].upper()
        try:
            ratio = min(100.0, max(1.0, float(parts[2]))) / 100.0 if len(parts) >= 3 else 1.0
        except ValueError:
            await client.send_message("me", "비율은 숫자로 입력해 주세요. 예: `/sell ACE 50`")
            return
        open_list = positions.open_positions()
        matched = open_list if target == "ALL" else [p for p in open_list if p.symbol.upper() == target]
        if not matched:
            await client.send_message("me", f"매칭되는 보유 포지션이 없습니다: `{target}`")
            return
        for pos in matched:
            if state is not None and state.has_pending_sell(pos.id):
                await client.send_message("me", "이미 미확정 매도 트랜잭션이 진행 중입니다")
                continue
            async with positions.position_lock(pos.id):
                if pos.closed:
                    continue
                if state is not None and state.has_pending_sell(pos.id):
                    message = "이미 미확정 매도 트랜잭션이 진행 중입니다"
                elif pos.cross_chain and pos.bought_atomic <= 0:
                    message = f"{pos.symbol} 브릿지 수령량 확인 대기 중입니다"
                else:
                    reason = f"텔레그램 수동 매도 ({int(ratio * 100)}%)"
                    res = await sell_position(
                        pos, ratio, cfg, reason, state=state,
                        other_allocated_atomic=positions.allocated_atomic_for_token(
                            pos.chain_id, pos.token_ca, exclude_pos_id=pos.id,
                        ),
                    )
                    message = f"⚡ **수동 매도 · {pos.symbol}**: {res.status}"
                    if res.explorer_url:
                        message += f"\n{res.explorer_url}"
                    if res.executed and not res.already_settled:
                        message = record_sale(
                            positions, pos, ratio, res.received_usd, reason,
                            sold_atomic=res.sold_atomic, gas_fee_usd=res.gas_fee_usd,
                        ) or message
            await client.send_message("me", message)


async def run(replay: int = 0) -> None:
    cfg = BotConfig.from_env()
    if replay > 0:
        cfg.dry_run = True
    state = RiskState(cfg.state_file)
    positions = PositionStore(cfg.positions_file)
    wallet = wallet_address_from_key(cfg.private_key)
    log.info(
        "Starting Ingchat EVM Auto-Swap | mode=%s | wallet=%s | buy=%s USD | chains=%s | auto_sell=%s (TP +%s%%/%s%%, trail +%s%%/-%s%%, SL -%s%%, time %sm)",
        "DRY-RUN" if cfg.dry_run else "LIVE",
        wallet, cfg.buy_usdc, cfg.allowed_chains,
        cfg.auto_sell_enabled, cfg.partial_tp_pct, int(cfg.partial_tp_sell_ratio * 100),
        cfg.trailing_activate_pct, cfg.trailing_drop_pct, cfg.stop_loss_pct, cfg.time_stop_min,
    )

    client = TelegramClient(str(cfg.tg_session), cfg.tg_api_id, cfg.tg_api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telethon 세션이 인증되지 않았습니다. 먼저 텔레그램 로그인을 완료해 주세요.")

    async with httpx.AsyncClient() as http_client:
        if state.load_error or positions.load_error:
            stores = ", ".join(str(path) for path, failed in (
                (cfg.state_file, state.load_error), (cfg.positions_file, positions.load_error),
            ) if failed)
            await send_alert(f"🚨 *[PekoGap 긴급]* 저장 파일 로드 오류\n`{stores}`\n원본과 백업을 확인해 주세요.",
                             cfg, client, http_client)
            if positions.writes_blocked:
                raise RuntimeError("포지션 파일을 안전하게 저장할 수 없어 실행을 중단합니다.")
        ca_cache = VerifiedCaCache(cfg.allowed_chains)
        cache = CexPriceCache(client=http_client, min_volume_usd=cfg.min_cex_volume_usd)
        # Warm both caches in parallel before accepting alerts.
        await asyncio.gather(ca_cache.refresh_once(http_client), cache.refresh_once(), return_exceptions=True)
        await reconcile_pending_txs(cfg, state, positions, client, http_client)

        tasks = [
            asyncio.create_task(ca_cache.run_forever()),
            asyncio.create_task(cache.run_forever()),
        ]
        try:
            if replay > 0:
                msgs = await client.get_messages(INGCHAT_ID, from_user=PACHEPOT_BOT_ID, limit=replay)
                for m in reversed(msgs):
                    await handle_message(m.text or m.raw_text or "", cfg, state, positions, http_client, client,
                                         notify=False, cex_cache=cache, ca_cache=ca_cache)
                await client.disconnect()
                return

            # Strictly read-only listener on Ingchat; never sends any message to Ingchat or @pachepot_bot.
            @client.on(events.NewMessage(chats=[INGCHAT_ID], from_users=[PACHEPOT_BOT_ID]))
            async def on_alert(event: events.NewMessage.Event) -> None:
                await handle_message(
                    event.text or event.raw_text or "", cfg, state, positions, http_client, client,
                    cex_cache=cache, ca_cache=ca_cache,
                )

            # Manual control via user's own Saved Messages (/pos, /sell).
            @client.on(events.NewMessage(chats=["me"], outgoing=True))
            async def on_saved_cmd(event: events.NewMessage.Event) -> None:
                raw = (event.raw_text or "").strip()
                if raw.startswith(("/pos", "/sell")):
                    await handle_saved_command(raw, cfg, positions, client, state=state)

            if cfg.ws_enabled:
                async def on_swap(alert: SpikeAlert) -> None:
                    await evaluate_and_execute_alert(
                        alert, cfg, state, positions, http_client, client, cache, ca_cache=ca_cache
                    )

                tasks.append(asyncio.create_task(watch_swaps(cfg, on_swap, cex_cache=cache)))
            tasks.append(asyncio.create_task(position_monitor_loop(cfg, positions, client, state, http_client)))
            log.info("Listening for @pachepot_bot alerts in Ingchat (%s) + auto-sell monitor...", INGCHAT_ID)
            await client.run_until_disconnected()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_refuel(target: str, usd: float) -> None:
    cfg = BotConfig.from_env()
    chain_ids = [cid for cid in cfg.allowed_chains if cid != cfg.funding_chain_id] if target == "all" else [int(target)]
    for cid in chain_ids:
        res = await refuel_chain_gas(cid, usd, cfg)
        log.info("REFUEL chain=%s | %s | tx=%s", cid, res.status, res.explorer_url or "-")


def main() -> None:
    ap = argparse.ArgumentParser(description="Ingchat -> EVM Auto-Swap + Auto-Sell Bot")
    ap.add_argument("--replay", type=int, default=0, help="Dry-run test on last N Ingchat bot messages")
    ap.add_argument("--refuel", type=str, default="", help="Refuel gas from BSC USDT to chain ID (e.g. 8453, 42161, 1, or 'all')")
    ap.add_argument("--refuel-usd", type=float, default=5.0, help="USD of BSC USDT to convert to target chain gas (default: 5)")
    args = ap.parse_args()
    if args.refuel:
        asyncio.run(run_refuel(args.refuel, args.refuel_usd))
    else:
        asyncio.run(run(replay=args.replay))


if __name__ == "__main__":
    main()
