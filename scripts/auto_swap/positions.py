"""Durable position tracking and split-TP + trailing-stop + SL/time-stop exit engine."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import BotConfig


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
            return {k: Position(**v) for k, v in raw.items()}
        except Exception:
            return {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({k: asdict(v) for k, v in self.positions.items()}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def open_positions(self) -> list[Position]:
        return [p for p in self.positions.values() if not p.closed]

    def add(self, pos: Position) -> None:
        self.positions[pos.id] = pos
        self.save()

    def mark_partial_tp(self, pos_id: str, sold_ratio: float) -> None:
        pos = self.positions.get(pos_id)
        if not pos:
            return
        pos.partial_tp_done = True
        pos.remaining_cost_usd = max(0.01, pos.remaining_cost_usd * (1.0 - sold_ratio))
        self.save()

    def close(self, pos_id: str) -> None:
        pos = self.positions.get(pos_id)
        if not pos:
            return
        pos.closed = True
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
