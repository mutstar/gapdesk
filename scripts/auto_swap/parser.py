"""Parse Ingchat @pachepot_bot Spike Alert messages into structured EVM swap alerts."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import SLUG_TO_CHAIN_ID

EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
SPIKE_LINE_RE = re.compile(
    r"(?m)^[ \t]*(?:\*\*)?([^\n*|]+?)\s*\|\s*([+-]?[0-9]+(?:\.[0-9]+)?)%\s*\(([^)]+)\)(?:\*\*)?\s*$"
)
DEX_LINE_RE = re.compile(r"(dex:[^\s:]+(?::[^\s:]+)+)\s*:\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)")
CA_LINE_RE = re.compile(r"CA:\s*`?(0x[0-9a-fA-F]{40})`?")
POOL_LINE_RE = re.compile(r"Pool:\s*`?(0x(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40}))`?(?![0-9a-fA-F])")


@dataclass(frozen=True)
class SpikeAlert:
    symbol: str
    change_pct: float
    window: str
    dex_tag: str
    chain_slug: str
    chain_id: int
    reported_price: float
    token_ca: str
    pool_id: str | None
    pool_tokens: tuple[str, str] | None = None
    pool_fee: int | None = None
    verified_proto: str | None = None


def parse_ingchat_spike_message(text: str) -> list[SpikeAlert]:
    """Extract EVM DEX crash alerts from a @pachepot_bot message.

    Non-spike messages, CEX-only spikes, and non-EVM chains (e.g. Solana) are ignored.
    Duplicate (chain_id, token_ca) entries in one message keep the sharpest drop.
    """
    if not text or "Spike Alert" not in text.splitlines()[0]:
        return []

    by_token: dict[tuple[int, str], SpikeAlert] = {}
    for block in re.split(r"➖+", text):
        sm = SPIKE_LINE_RE.search(block)
        dm = DEX_LINE_RE.search(block)
        cm = CA_LINE_RE.search(block)
        if not (sm and dm and cm):
            continue

        symbol = sm.group(1).strip()
        change_pct = float(sm.group(2))
        window = sm.group(3).strip()
        dex_tag = dm.group(1).strip().lower()
        reported_price = float(dm.group(2))
        token_ca = cm.group(1).lower()

        if not EVM_ADDRESS_RE.match(token_ca) or int(token_ca[2:], 16) == 0:
            continue

        parts = dex_tag.split(":")
        chain_slug = parts[-1] if len(parts) >= 3 else ""
        chain_id = SLUG_TO_CHAIN_ID.get(chain_slug)
        if chain_id is None:
            continue

        pm = POOL_LINE_RE.search(block)
        pool_id = pm.group(1).lower() if pm else None
        alert = SpikeAlert(
            symbol=symbol,
            change_pct=change_pct,
            window=window,
            dex_tag=dex_tag,
            chain_slug=chain_slug,
            chain_id=chain_id,
            reported_price=reported_price,
            token_ca=token_ca,
            pool_id=pool_id,
        )
        key = (chain_id, token_ca)
        prev = by_token.get(key)
        if prev is None or (alert.window == "1min" and prev.window != "1min") or (
            alert.window == prev.window and alert.change_pct < prev.change_pct
        ):
            by_token[key] = alert

    return list(by_token.values())
