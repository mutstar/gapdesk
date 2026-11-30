"""Durable position tracking and split-TP + trailing-stop + SL/time-stop exit engine."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .config import BotConfig
from .guardrails import atomic_write_json

log = logging.getLogger(__name__)


@dataclass
class Position:
    id: str
    symbol: str
    chain_id: int
    token_ca: str
    pay_token: str
    pay_decimals: int
    cost_usd: float
    remaining_cost_usd: float
    opened_at: float
    peak_pnl_pct: float = 0.0
    partial_tp_done: bool = False
    last_pnl_pct: float | None = None
    last_value_usd: float | None = None
    last_checked_at: float = 0.0
    closed: bool = False
    manual_only: bool = False
    realized_usd: float = 0.0
    bought_atomic: int = 0
    remaining_atomic: int = 0
    fees_usd: float = 0.0
    cross_chain: bool = False
    buy_tx_hash: str = ""
    from_chain_id: int | None = None
    bridge_checked_at: float = 0.0
    bridge_alerted: bool = False


_POSITION_FIELDS = {f.name for f in fields(Position)}


@dataclass(frozen=True)
class ExitDecision:
    action: str  # "hold" | "sell"
    ratio: float  # 0.0..1.0
    reason: str
    pnl_pct: float
    peak_pnl_pct: float
    is_partial_tp: bool = False


class PositionStore:
    def __init__(self, path: Path):
        self.sell_lock = asyncio.Lock()
        self.path = path
        self.positions: dict[str, Position] = self._load()

    def _load(self) -> dict[str, Position]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("positions root must be a JSON object")
        except Exception as exc:
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}")
            try:
                os.replace(self.path, backup)
                log.error("PositionStore file corrupt (%s); backed up to %s", exc, backup)
            except OSError:
                log.error("PositionStore file corrupt (%s)", exc)
            return {}

        loaded: dict[str, Position] = {}
        for key, item in raw.items():
            if not isinstance(item, dict):
                log.warning("Skipping malformed position entry %s", key)
                continue
            filtered = {k: v for k, v in item.items() if k in _POSITION_FIELDS}
            try:
                loaded[key] = Position(**filtered)
            except Exception as exc:
                log.warning("Skipping unloadable position %s: %s", key, exc)
        return loaded

    def save(self) -> None:
        atomic_write_json(self.path, {k: asdict(v) for k, v in self.positions.items()})

    def open_positions(self) -> list[Position]:
        return [p for p in self.positions.values() if not p.closed]

    def has_open_position(self, chain_id: int, token_ca: str) -> bool:
        ca = token_ca.lower()
        return any(
            not p.closed and p.chain_id == chain_id and p.token_ca.lower() == ca
            for p in self.positions.values()
        )

    def add(self, pos: Position) -> None:
        self.positions[pos.id] = pos
        self.save()

    def record_partial_sale(
        self,
        pos_id: str,
        sold_ratio: float,
        *,
        sold_atomic: int = 0,
        is_partial_tp: bool = False,
    ) -> None:
        pos = self.positions.get(pos_id)
        if not pos:
            return
        if is_partial_tp:
            pos.partial_tp_done = True
        pos.remaining_cost_usd = max(0.01, pos.remaining_cost_usd * (1.0 - sold_ratio))
        if pos.remaining_atomic > 0:
            if sold_atomic > 0:
                pos.remaining_atomic = max(0, pos.remaining_atomic - sold_atomic)
            else:
                pos.remaining_atomic = max(0, int(pos.remaining_atomic * (1.0 - sold_ratio)))
        self.save()

    def mark_partial_tp(self, pos_id: str, sold_ratio: float) -> None:
        self.record_partial_sale(pos_id, sold_ratio, is_partial_tp=True)

    def close(self, pos_id: str) -> None:
        pos = self.positions.get(pos_id)
        if not pos:
            return
        pos.closed = True
        pos.remaining_atomic = 0
        self.save()


def decide_exit(
    pos: Position,
    current_value_usd: float,
    cfg: BotConfig,
    now: float | None = None,
) -> ExitDecision:
    """Evaluate partial TP (recover principal) + trailing stop + stop loss + time stop."""
    now = time.time() if now is None else now
    basis = pos.remaining_cost_usd if pos.remaining_cost_usd > 0 else pos.cost_usd
    pnl_pct = (current_value_usd / basis - 1.0) * 100.0 if basis > 0 else 0.0
    peak = max(pos.peak_pnl_pct, pnl_pct)

    # 1. Partial Take-Profit: e.g. +100% (2x) -> sell 50% to recover 100% principal.
    if not pos.partial_tp_done and cfg.partial_tp_pct > 0 and pnl_pct >= cfg.partial_tp_pct:
        return ExitDecision(
            action="sell",
            ratio=min(1.0, max(0.1, cfg.partial_tp_sell_ratio)),
            reason=f"1차 분할 익절 (+{pnl_pct:.1f}% · {int(cfg.partial_tp_sell_ratio * 100)}% 매도로 원금 회수)",
            pnl_pct=pnl_pct,
            peak_pnl_pct=peak,
            is_partial_tp=True,
        )

    # 2. Trailing Stop: once peak >= activate_pct (e.g. +30%), exit if drawdown >= trailing_drop_pct (e.g. -12%).
    if cfg.trailing_activate_pct > 0 and peak >= cfg.trailing_activate_pct and (peak - pnl_pct) >= cfg.trailing_drop_pct:
        return ExitDecision(
            action="sell",
            ratio=1.0,
            reason=f"트레일링 스탑 (고점 +{peak:.1f}% → 현재 {pnl_pct:+.1f}%)",
            pnl_pct=pnl_pct,
            peak_pnl_pct=peak,
        )

    # 3. Hard Stop-Loss: cut downside on second wave dump.
    if cfg.stop_loss_pct > 0 and pnl_pct <= -abs(cfg.stop_loss_pct):
        return ExitDecision(
            action="sell",
            ratio=1.0,
            reason=f"손절 ({pnl_pct:.1f}% <= -{cfg.stop_loss_pct:.1f}%)",
            pnl_pct=pnl_pct,
            peak_pnl_pct=peak,
        )

    # 4. Time Stop: exit stalled non-bouncing positions after N minutes (keep holding if in profit >= min_profit_pct).
    elapsed_min = (now - pos.opened_at) / 60.0
    if cfg.time_stop_min > 0 and elapsed_min >= cfg.time_stop_min and pnl_pct < cfg.time_stop_min_profit_pct:
        return ExitDecision(
            action="sell",
            ratio=1.0,
            reason=f"시간 청산 ({int(elapsed_min)}분 경과 · 수익률 {pnl_pct:+.1f}%)",
            pnl_pct=pnl_pct,
            peak_pnl_pct=peak,
        )

    return ExitDecision(action="hold", ratio=0.0, reason="보유 유지", pnl_pct=pnl_pct, peak_pnl_pct=peak)
