"""Detect one-minute DEX price drops against known quote assets."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .config import EVM_CHAINS
from .parser import EVM_ADDRESS_RE, SpikeAlert

log = logging.getLogger(__name__)
V3_SWAP_TOPIC = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
PANCAKE_SWAP_TOPIC = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
V2_SYNC_TOPIC = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
V4_SWAP_TOPIC = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"
TOPICS = {V3_SWAP_TOPIC: "uniswap:v3", PANCAKE_SWAP_TOPIC: "pancakeswap:v3",
          V2_SYNC_TOPIC: "amm:v2", V4_SWAP_TOPIC: "uniswap:v4"}
# PoolManager, PositionManager from Uniswap's v4 deployment registry.
V4_MANAGERS = {
    1: ("0x000000000004444c5dc75cb358380d2e3de08a90", "0xbd216513d74c8cf14cf4747e6aaa6420ff64ee9e"),
    56: ("0x28e2ea090877bf75740558f6bfb36a5ffee9e9df", "0x7a4a5c919ae2541aed11041a1aeee68f1287f95b"),
    8453: ("0x498581ff718922c3f8e6a244956af099b2652b2b", "0x7c5f5a4bbd8fd63184577525326123b519429bdc"),
    42161: ("0x360e68faccca8ca495c1b759fd9eee466db9fb32", "0xd88f38f930b7952f2db2432cb002e7abbf3dd869"),
    10: ("0x9a13f98cb987694c9f086b1f5eb990eea8264ec3", "0x3c3ea4b57a46241e54610e5f022e5c45859a1017"),
    137: ("0x67366782805870060151383f4bbff9dab53e5cd6", "0x1ec2ebf4f37e7363fdfe3551602425af0b3ceef9"),
}
# Wrapped native coins and other common stable quote assets, alongside USDC/USDT.
OTHER_QUOTES = {
    56: {"0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c", "0xe9e7cea3dedca5984780bafc599bd69add087d56"},
    1: {"0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", "0x6b175474e89094c44da98b954eedeac495271d0f"},
    8453: {"0x4200000000000000000000000000000000000006"},
    42161: {"0x82af49447d8a07e3bd95bd0d56f35241523fbab1"},
    10: {"0x4200000000000000000000000000000000000006"},
    137: {"0x0d500b1d8e8ef31e21c99d1db9a6444d3adf1270", "0x7ceb23fd6bc0add59e62ac25578270cff1b9f619"},
}


def decode_v2_sync_ratio(data: str) -> float:
    if not isinstance(data, str) or not data.startswith("0x") or len(data) < 130:
        raise ValueError("missing Sync reserves")
    reserve0 = int(data[2:66], 16)
    reserve1 = int(data[66:130], 16)
    if not (0 < reserve0 < 2**112 and 0 < reserve1 < 2**112):
        raise ValueError("invalid uint112 Sync reserves")
    return reserve1 / reserve0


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


async def resolve_target(session, cfg, cid, pool, *, v4=False):
    async def call(address, selector):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                   "params": [{"to": address, "data": selector}, "latest"]}
        async with session.post(cfg.read_rpc(cid), json=payload, timeout=8) as response:
            response.raise_for_status()
            return bytes.fromhex((await response.json())["result"].removeprefix("0x"))

    if v4:
        raw_key = await call(V4_MANAGERS[cid][1], "0x86b6be7d" + pool[2:52] + "0" * 14)
        words = (raw_key[:32], raw_key[32:64])
    else:
        words = await asyncio.gather(call(pool, "0x0dfe1681"), call(pool, "0xd21220a7"))
    if any(len(w) != 32 or any(w[:12]) or (not v4 and not any(w)) for w in words):
        raise ValueError("invalid pool token address")
    chain = EVM_CHAINS[cid]
    quotes = OTHER_QUOTES[cid] | {chain.usdc, chain.usdt, "0x" + "00" * 20}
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
        topic = topics[0]
        if topic == V4_SWAP_TOPIC:
            if pool != V4_MANAGERS[cid][0] or len(topics) < 2:
                return
            if not isinstance(topics[1], str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", topics[1]):
                return
            pool = topics[1].lower()
        decoder = decode_v2_sync_ratio if topic == V2_SYNC_TOPIC else decode_v3_sqrt_ratio
        ratio = decoder(event["data"])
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
            state.target = await resolve_target(self.session, self.cfg, cid, pool, v4=topic == V4_SWAP_TOPIC)
            state.resolved = True
        if state.target is None:
            return
        address, symbol, index = state.target
        drop = drops[index]
        if qualifies(drop) and not state.triggered:
            slug = EVM_CHAINS[cid].slug
            # The guardrails derive USD price from the executable quote.
            await self.on_alert(SpikeAlert(symbol, -drop, "1min", f"dex:{TOPICS[topic]}:{slug}",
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
                                log.exception("Could not process pool event on chain %s", cid)
                except Exception as exc:
                    log.warning("Pool stream on chain %s disconnected (%s)", cid, type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

        await asyncio.gather(*(listen(cid, url) for cid, url in cfg.ws_urls.items() if cid in cfg.allowed_chains))
