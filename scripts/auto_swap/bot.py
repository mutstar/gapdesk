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

import httpx
from telethon import TelegramClient, events

from .ca_cache import VerifiedCaCache
from .cex_cache import CexPriceCache
from .config import BotConfig, EVM_CHAINS, INGCHAT_ID, PACHEPOT_BOT_ID
from .executor import (
    execute_swap,
    quote_position_value,
    refuel_chain_gas,
    sell_position,
    wallet_address_from_key,
)
from .guardrails import RiskState, evaluate_alert
from .parser import SpikeAlert, parse_ingchat_spike_message
from .ws_watcher import watch_swaps
from .positions import Position, PositionStore, decide_exit

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("auto-swap")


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
            log.warning("Bot API push failed, falling back to Saved Messages: %s", exc)
    if cfg.tg_report_target:
        await client.send_message(cfg.tg_report_target, text)


def format_report(alert: SpikeAlert, status_icon: str, summary: str, cfg: BotConfig, extra: str = "") -> str:
    chain = EVM_CHAINS.get(alert.chain_id)
    chain_name = chain.name if chain else alert.chain_slug
    mode = "DRY-RUN" if cfg.dry_run else "LIVE"
    dex_slug = "ethereum" if alert.chain_id == 1 else alert.chain_slug
    lines = [
        f"{status_icon} *[PekoGap · {mode}]*",
        f"*{alert.symbol}* | `{alert.change_pct:.2f}%` ({alert.window})",
        f"체인/DEX: `{chain_name}` · `{alert.dex_tag}`",
        f"CA: `{alert.token_ca}`",
        f"결과: {summary}",
        f"[DexScreener](https://dexscreener.com/{dex_slug}/{alert.token_ca})",
    ]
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
        await evaluate_and_execute_alert(alert, cfg, state, positions, http_client, client, cex_cache, notify,
                                         ca_cache=ca_cache)


async def evaluate_and_execute_alert(
    alert: SpikeAlert, cfg: BotConfig, state: RiskState, positions: PositionStore,
    http_client: httpx.AsyncClient, client: TelegramClient, cex_cache: CexPriceCache | None,
    notify: bool = True,
    ca_cache: VerifiedCaCache | None = None,
) -> None:
    wallet = wallet_address_from_key(cfg.private_key)
    # Keep limit checks and trade recording atomic across both live feeds.
    async with state.execution_lock:
        guard = await evaluate_alert(alert, cfg, state, wallet_address=wallet, http_client=http_client,
                                     cex_cache=cex_cache, ca_cache=ca_cache)
        if not guard.ok:
            log.info("BLOCKED %s (%s %s): %s", alert.symbol, alert.chain_slug, alert.token_ca, guard.reason)
            if notify and not guard.reason.startswith("미검증/사칭 CA"):
                await send_alert(format_report(alert, "🛑", f"차단 — {guard.reason}", cfg), cfg, client, http_client)
            return

        res = await execute_swap(alert, guard, cfg, state)
        rt = f"왕복 회수율 {(guard.roundtrip_ratio or 0) * 100:.1f}% · 예상 가스 ${guard.buy_gas_usd or 0:.2f}"
        if guard.exploit_mode:
            rt = f"{guard.reason} · 예상 가스 ${guard.buy_gas_usd:.2f}"
        if res.dry_run:
            log.info("DRY-RUN PASS %s (%s): %s", alert.symbol, alert.token_ca, rt)
            if notify:
                await send_alert(format_report(alert, "🧪", f"{res.status} ({cfg.buy_usdc} USD)", cfg, rt), cfg, client, http_client)
        elif res.executed:
            chain = EVM_CHAINS[alert.chain_id]
            pay_token = chain.usdt if (cfg.prefer_usdt and chain.usdt) else chain.usdc
            pay_decimals = chain.usdt_decimals if pay_token == chain.usdt else chain.usdc_decimals
            pos_id = f"{alert.chain_id}:{alert.token_ca}:{int(time.time())}"
            positions.add(Position(
                id=pos_id,
                symbol=alert.symbol,
                chain_id=alert.chain_id,
                token_ca=alert.token_ca,
                pay_token=pay_token,
                pay_decimals=pay_decimals,
                cost_usd=cfg.buy_usdc,
                remaining_cost_usd=cfg.buy_usdc,
                opened_at=time.time(),
                manual_only=guard.exploit_mode,
            ))
            log.info("EXECUTED %s (%s): %s", alert.symbol, alert.token_ca, res.explorer_url)
            if notify:
                summary = ("🚨 해킹/초급락 패스트트랙 매수 완료 (자동 손절 꺼짐 · /sell 또는 CEX/브릿지 직접 청산)"
                           if guard.exploit_mode else f"{res.status} ({cfg.buy_usdc} USD)")
                await send_alert(
                    format_report(alert, "✅", summary, cfg, f"{rt}\n{res.explorer_url or ''}"),
                    cfg, client, http_client,
                )
        else:
            log.warning("EXEC FAILED %s (%s): %s", alert.symbol, alert.token_ca, res.status)
            if notify:
                await send_alert(format_report(alert, "⚠️", f"실행 실패 — {res.status}", cfg, rt), cfg, client, http_client)


def record_sale(positions: PositionStore, pos: Position, ratio: float, received_usd: float, reason: str) -> str:
    pos.realized_usd += received_usd
    if ratio < 0.999:
        positions.mark_partial_tp(pos.id, ratio)
        return ""
    positions.close(pos.id)
    pnl = pos.realized_usd - pos.cost_usd
    pct = f"{100 * pnl / pos.cost_usd:+.2f}%" if pos.cost_usd > 0 else "—"
    return (
        f"[청산 완료] {pos.symbol} · {EVM_CHAINS[pos.chain_id].name}\n"
        f"매수 원금 ${pos.cost_usd:,.2f}\n누적 수령 ${pos.realized_usd:,.2f}\n"
        f"최종 순손익 ${pnl:+,.2f} ({pct})\n매도 사유 {reason}"
    )


async def position_monitor_loop(cfg: BotConfig, positions: PositionStore, client: TelegramClient) -> None:
    """Poll open positions every sell_poll_sec and trigger partial TP / trailing stop / SL / time stop."""
    while True:
        try:
            open_list = positions.open_positions()
            for pos in open_list:
                async with positions.sell_lock:
                    if pos.closed or (not cfg.auto_sell_enabled and not pos.manual_only):
                        continue
                    try:
                        bal, val_usd, sell_q = await quote_position_value(pos, cfg)
                    except Exception as exc:
                        log.debug("Position quote error %s: %s", pos.symbol, exc)
                        continue
                    now = time.time()
                    if bal <= 0:
                        # Wait at least 90s for cross-chain bridge delivery before assuming empty.
                        if now - pos.opened_at > 90:
                            positions.close(pos.id)
                        continue

                    decision = decide_exit(pos, val_usd, cfg, now=now)
                    pos.peak_pnl_pct = decision.peak_pnl_pct
                    pos.last_pnl_pct = decision.pnl_pct
                    pos.last_value_usd = val_usd
                    pos.last_checked_at = now
                    positions.save()

                    if pos.manual_only or not cfg.auto_sell_enabled or decision.action != "sell":
                        continue

                    log.info("AUTO-SELL %s (%s): %s", pos.symbol, pos.token_ca, decision.reason)
                    res = await sell_position(pos, decision.ratio, cfg, decision.reason, full_quote=sell_q if decision.ratio >= 0.999 else None)
                    settlement = record_sale(positions, pos, decision.ratio, res.received_usd, decision.reason) if res.executed else ""
                    icon = "💰" if res.executed else ("🧪" if res.dry_run else "⚠️")
                    chain_name = EVM_CHAINS[pos.chain_id].name
                    msg = (
                        f"{icon} *[PekoGap 자동 매도]*\n"
                        f"*{pos.symbol}* (`{chain_name}`)\n"
                        f"사유: {decision.reason}\n"
                        f"결과: {res.status}"
                        + (f"\n{res.explorer_url}" if res.explorer_url else "")
                    )
                    await send_alert(settlement or msg, cfg, client)
        except Exception as exc:
            log.warning("Position monitor error: %s", exc)
        await asyncio.sleep(max(3, cfg.sell_poll_sec))


async def handle_saved_command(text: str, cfg: BotConfig, positions: PositionStore, client: TelegramClient) -> None:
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
            tp_tag = " · 1차익절완료" if p.partial_tp_done else ""
            lines.append(
                f"• **{p.symbol}** ({EVM_CHAINS[p.chain_id].name}) | 원가 `${p.remaining_cost_usd:.1f}` → `{val}` ({pnl}, 고점 `+{p.peak_pnl_pct:.1f}%`) | {age_m}분{tp_tag}"
            )
        await client.send_message("me", "\n".join(lines))
        return

    if cmd.startswith("/sell"):
        parts = cmd.split()
        if len(parts) < 2:
            await client.send_message("me", "사용법: `/sell all` 또는 `/sell <심볼> [비율%]` (예: `/sell ACE 50`)")
            return
        target = parts[1].upper()
        ratio = min(100.0, max(1.0, float(parts[2]))) / 100.0 if len(parts) >= 3 else 1.0
        open_list = positions.open_positions()
        matched = open_list if target == "ALL" else [p for p in open_list if p.symbol.upper() == target]
        if not matched:
            await client.send_message("me", f"매칭되는 보유 포지션이 없습니다: `{target}`")
            return
        for p in matched:
            async with positions.sell_lock:
                if p.closed:
                    continue
                reason = f"텔레그램 수동 매도 ({int(ratio * 100)}%)"
                res = await sell_position(p, ratio, cfg, reason)
                settlement = record_sale(positions, p, ratio, res.received_usd, reason) if res.executed else ""
            await client.send_message(
                "me",
                settlement or f"⚡ **수동 매도 · {p.symbol}**: {res.status}" + (f"\n{res.explorer_url}" if res.explorer_url else ""),
            )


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
        ca_cache = VerifiedCaCache(cfg.allowed_chains)
        await ca_cache.refresh_once()
        tasks = [asyncio.create_task(ca_cache.run_forever())]
        cache = CexPriceCache(client=http_client) if cfg.require_cex_listing else None
        if cache is not None:
            tasks.append(asyncio.create_task(cache.run_forever()))
        try:
            if replay > 0:
                msgs = await client.get_messages(INGCHAT_ID, from_user=PACHEPOT_BOT_ID, limit=replay)
                for m in reversed(msgs):
                    await handle_message(m.text or "", cfg, state, positions, http_client, client,
                                         notify=False, cex_cache=cache, ca_cache=ca_cache)
                await client.disconnect()
                return

            # Strictly read-only listener on Ingchat; never sends any message to Ingchat or @pachepot_bot.
            @client.on(events.NewMessage(chats=[INGCHAT_ID], from_users=[PACHEPOT_BOT_ID]))
            async def on_alert(event: events.NewMessage.Event) -> None:
                await handle_message(event.raw_text or "", cfg, state, positions, http_client, client,
                                     cex_cache=cache, ca_cache=ca_cache)

            # Manual control via user's own Saved Messages (/pos, /sell).
            @client.on(events.NewMessage(chats=["me"], outgoing=True))
            async def on_saved_cmd(event: events.NewMessage.Event) -> None:
                raw = (event.raw_text or "").strip()
                if raw.startswith(("/pos", "/sell")):
                    await handle_saved_command(raw, cfg, positions, client)

            if cfg.ws_enabled:
                async def on_swap(alert: SpikeAlert) -> None:
                    await evaluate_and_execute_alert(alert, cfg, state, positions, http_client, client, cache,
                                                     ca_cache=ca_cache)

                tasks.append(asyncio.create_task(watch_swaps(cfg, on_swap)))
            tasks.append(asyncio.create_task(position_monitor_loop(cfg, positions, client)))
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
