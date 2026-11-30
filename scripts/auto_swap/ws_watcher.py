"""Detect one-minute V3 price drops against known quote assets."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .config import EVM_CHAINS
from .parser import EVM_ADDRESS_RE, SpikeAlert

log = logging.getLogger(__name__)
V3_SWAP_TOPIC = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
PANCAKE_SWAP_TOPIC = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
TOPICS = {V3_SWAP_TOPIC: "uniswap", PANCAKE_SWAP_TOPIC: "pancakeswap"}
# Wrapped native coins and other common stable quote assets, alongside USDC/USDT.
OTHER_QUOTES = {
    56: {"0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c", "0xe9e7cea3dedca5984780bafc599bd69add087d56"},
    1: {"0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", "0x6b175474e89094c44da98b954eedeac495271d0f"},
}


def decode_v3_sqrt_ratio(data: str) -> float:
    if not isinstance(data, str) or not data.startswith("0x") or len(data) < 194:
        raise ValueError("missing sqrtPriceX96")
    sqrt_price = int(data[130:194], 16)
    if not 0 < sqrt_price < 2**160:
        raise ValueError("invalid uint160 sqrtPriceX96")
    return (sqrt_price / 2**96)**2


@dataclass
class Pool:
    highs: deque = field(default_factory=deque)
    lows: deque = field(default_factory=deque)
    resolved: bool = False
    target: tuple[str, str, int] | None = None
    triggered: bool = False

    def observe(self, now, ratio):
        for series in (self.highs, self.lows):
            while series and series[0][0] < now - 60:
                series.popleft()
        if not self.highs:
            self.triggered = False
        high = max(self.highs[0][1], ratio) if self.highs else ratio
        low = min(self.lows[0][1], ratio) if self.lows else ratio
        while self.highs and self.highs[-1][1] <= ratio:
            self.highs.pop()
        while self.lows and self.lows[-1][1] >= ratio:
            self.lows.pop()
        self.highs.append((now, ratio))
        self.lows.append((now, ratio))
        return (1 - ratio / high) * 100, (1 - low / ratio) * 100


async def resolve_target(session, cfg, cid, pool):
    async def call(address, selector):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                   "params": [{"to": address, "data": selector}, "latest"]}
        async with session.post(cfg.read_rpc(cid), json=payload, timeout=8) as response:
            response.raise_for_status()
            return bytes.fromhex((await response.json())["result"].removeprefix("0x"))

    words = await asyncio.gather(call(pool, "0x0dfe1681"), call(pool, "0xd21220a7"))
    if any(len(w) != 32 or any(w[:12]) or not any(w) for w in words):
        raise ValueError("invalid pool token address")
    chain = EVM_CHAINS[cid]
    quotes = OTHER_QUOTES[cid] | {chain.usdc, chain.usdt}
    targets = [(i, "0x" + w[12:].hex()) for i, w in enumerate(words) if "0x" + w[12:].hex() not in quotes]
    if len(targets) != 1:
        return None
    index, address = targets[0]
    raw = await call(address, "0x95d89b41")
    if len(raw) == 32:  # Legacy bytes32 symbol
        raw = raw.rstrip(b"\0")
    else:
        size = int.from_bytes(raw[32:64], "big")
        if int.from_bytes(raw[:32], "big") != 32 or not 0 < size <= len(raw) - 64:
            raise ValueError("invalid symbol")
        raw = raw[64:64 + size]
    return address, raw.decode("utf8"), index


class SwapWatcher:
    def __init__(self, cfg, session, on_alert):
        self.cfg = cfg
        self.session = session
        self.on_alert = on_alert
        self.pools = OrderedDict()

    async def process(self, cid, event, now):
        topics = event.get("topics") or []
        pool = event.get("address", "").lower()
        if event.get("removed") or not topics or topics[0] not in TOPICS or not EVM_ADDRESS_RE.fullmatch(pool):
            return
        ratio = decode_v3_sqrt_ratio(event["data"])
        key = cid, pool
        if key not in self.pools:
            if len(self.pools) >= 5000:
                self.pools.popitem(last=False)
            self.pools[key] = Pool()
        self.pools.move_to_end(key)
        state = self.pools[key]
        drops = state.observe(now, ratio)

        def qualifies(drop):
            return self.cfg.min_drop_pct <= drop and (self.cfg.max_drop_pct <= 0 or drop <= self.cfg.max_drop_pct)

        if not any(map(qualifies, drops)):
            state.triggered = False
            return
        if not state.resolved:
            state.target = await resolve_target(self.session, self.cfg, cid, pool)
            state.resolved = True
        if state.target is None:
            return
        address, symbol, index = state.target
        drop = drops[index]
        if qualifies(drop) and not state.triggered:
            slug = EVM_CHAINS[cid].slug
            # The guardrails derive USD price from the executable quote.
            await self.on_alert(SpikeAlert(symbol, -drop, "1min", f"dex:{TOPICS[topics[0]]}:v3:{slug}",
                                           slug, cid, 0.0, address, pool))
        state.triggered = qualifies(drop)


async def watch_swaps(cfg, on_alert):
    import aiohttp

    async with aiohttp.ClientSession() as session:
        watcher = SwapWatcher(cfg, session, on_alert)

        async def listen(cid, url):
            delay = 2
            while True:
                try:
                    async with session.ws_connect(url, heartbeat=30) as ws:
                        await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                            "params": ["logs", {"topics": [list(TOPICS)]}]})
                        ack = await ws.receive_json(timeout=15)
                        subscription = ack.get("result")
                        if not subscription:
                            raise ValueError("subscription rejected")
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                break
                            params = msg.json().get("params", {})
                            if params.get("subscription") != subscription:
                                continue
                            delay = 2
                            try:
                                await watcher.process(cid, params["result"], time.monotonic())
                            except Exception:
                                log.exception("Could not process V3 swap on chain %s", cid)
                except Exception as exc:
                    log.warning("V3 stream on chain %s disconnected (%s)", cid, type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

        await asyncio.gather(*(listen(cid, url) for cid, url in cfg.ws_urls.items() if cid in cfg.allowed_chains))
