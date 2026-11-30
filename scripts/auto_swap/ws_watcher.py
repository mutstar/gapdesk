"""Detect one-minute DEX price drops against known quote assets with factory & dust-pool filtering."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .config import EVM_CHAINS, V2_FACTORIES, V3_FACTORIES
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
# (decimals, cex_symbol_or_None_for_stable, conservative_fallback_usd)
_QUOTE_META: dict[tuple[int, str], tuple[int, str | None, float]] = {
    (56, "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"): (18, "BNB", 500.0),
    (56, "0xe9e7cea3dedca5984780bafc599bd69add087d56"): (18, None, 1.0),
    (56, "0x" + "00" * 20): (18, "BNB", 500.0),
    (1, "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"): (18, "ETH", 2000.0),
    (1, "0x6b175474e89094c44da98b954eedeac495271d0f"): (18, None, 1.0),
    (1, "0x" + "00" * 20): (18, "ETH", 2000.0),
    (8453, "0x4200000000000000000000000000000000000006"): (18, "ETH", 2000.0),
    (8453, "0x" + "00" * 20): (18, "ETH", 2000.0),
    (42161, "0x82af49447d8a07e3bd95bd0d56f35241523fbab1"): (18, "ETH", 2000.0),
    (42161, "0x" + "00" * 20): (18, "ETH", 2000.0),
    (10, "0x4200000000000000000000000000000000000006"): (18, "ETH", 2000.0),
    (10, "0x" + "00" * 20): (18, "ETH", 2000.0),
    (137, "0x0d500b1d8e8ef31e21c99d1db9a6444d3adf1270"): (18, "POL", 0.25),
    (137, "0x7ceb23fd6bc0add59e62ac25578270cff1b9f619"): (18, "ETH", 2000.0),
    (137, "0x" + "00" * 20): (18, "POL", 0.25),
}

# Function selectors: factory()=0xc45a0155, fee()=0xddca3f43,
# getPair(address,address)=0xe6a43905, getPool(address,address,uint24)=0x1698ee82,
# balanceOf(address)=0x70a08231
_SEL_FACTORY = "0xc45a0155"
_SEL_FEE = "0xddca3f43"
_SEL_GET_PAIR = "0xe6a43905"
_SEL_GET_POOL = "0x1698ee82"
_SEL_BALANCE_OF = "0x70a08231"


def _signed_int256(hex_word: str) -> int:
    val = int(hex_word, 16)
    return val - (1 << 256) if val >= (1 << 255) else val


def decode_v2_sync(data: str) -> tuple[float, int, int]:
    if not isinstance(data, str) or not data.startswith("0x") or len(data) < 130:
        raise ValueError("missing Sync reserves")
    reserve0 = int(data[2:66], 16)
    reserve1 = int(data[66:130], 16)
    if not (0 < reserve0 < 2**112 and 0 < reserve1 < 2**112):
        raise ValueError("invalid uint112 Sync reserves")
    return reserve1 / reserve0, reserve0, reserve1


def decode_v2_sync_ratio(data: str) -> float:
    return decode_v2_sync(data)[0]


def decode_v3_swap(data: str) -> tuple[float, int, int]:
    if not isinstance(data, str) or not data.startswith("0x") or len(data) < 194:
        raise ValueError("missing sqrtPriceX96")
    amount0 = abs(_signed_int256(data[2:66]))
    amount1 = abs(_signed_int256(data[66:130]))
    sqrt_price = int(data[130:194], 16)
    if not 0 < sqrt_price < 2**160:
        raise ValueError("invalid uint160 sqrtPriceX96")
    # Check active liquidity word when present (word 3: [194:258]) to reject empty-tick spikes.
    if len(data) >= 258:
        liquidity = int(data[194:258], 16)
        if liquidity <= 0:
            raise ValueError("zero active liquidity in V3/V4 swap")
    return (sqrt_price / 2**96)**2, amount0, amount1


def decode_v3_sqrt_ratio(data: str) -> float:
    return decode_v3_swap(data)[0]


def estimate_quote_usd(cid: int, quote_addr: str, raw_amount: int, cex_cache=None) -> float:
    """Convert raw quote token amount (reserve or swap leg) to approximate USD."""
    if raw_amount <= 0:
        return 0.0
    q = quote_addr.lower()
    chain = EVM_CHAINS.get(cid)
    if chain is not None:
        if q == chain.usdc.lower():
            return raw_amount / (10 ** chain.usdc_decimals)
        if chain.usdt and q == chain.usdt.lower():
            return raw_amount / (10 ** chain.usdt_decimals)
    meta = _QUOTE_META.get((cid, q))
    if meta is None:
        return 0.0
    decimals, sym, fallback_price = meta
    price = fallback_price
    if sym is not None and cex_cache is not None:
        try:
            bid = cex_cache.get_best_bid(sym)
            if bid and bid[1] > 0:
                price = bid[1]
        except Exception:
            pass
    return (raw_amount / (10 ** decimals)) * price


def _addr_word(addr: str) -> str:
    return addr.lower().removeprefix("0x").rjust(64, "0")


def _uint_word(value: int) -> str:
    return f"{value:064x}"


def _decode_address(raw: bytes) -> str | None:
    if len(raw) != 32 or any(raw[:12]):
        return None
    return "0x" + raw[12:].hex()


@dataclass
class Pool:
    highs: deque = field(default_factory=deque)
    lows: deque = field(default_factory=deque)
    resolved: bool = False
    # (address, symbol, index, dex_protocol_tag, quote_addr, pool_quote_balance)
    target: tuple[str, str, int, str, str | None, int] | None = None
    triggered: bool = False
    last_block: int | None = None

    def observe(self, now, ratio, block_number: int | None = None):
        for series in (self.highs, self.lows):
            while series and series[0][0] < now - 60:
                series.popleft()
        if not self.highs:
            self.triggered = False
        # Require pre-drop high/low from a prior block when block_number is known
        # to ignore intra-block flash-loan or sandwich price swings.
        if block_number is not None:
            prior_highs = [r for _, r, blk in self.highs if blk is None or blk < block_number]
            prior_lows = [r for _, r, blk in self.lows if blk is None or blk < block_number]
            high = max(prior_highs[0], ratio) if prior_highs else ratio
            low = min(prior_lows[0], ratio) if prior_lows else ratio
        else:
            high = max(self.highs[0][1], ratio) if self.highs else ratio
            low = min(self.lows[0][1], ratio) if self.lows else ratio
        while self.highs and self.highs[-1][1] <= ratio:
            self.highs.pop()
        while self.lows and self.lows[-1][1] >= ratio:
            self.lows.pop()
        self.highs.append((now, ratio, block_number))
        self.lows.append((now, ratio, block_number))
        self.last_block = block_number
        return (1 - ratio / high) * 100, (1 - low / ratio) * 100


async def _verify_pool_factory(call, cid: int, pool: str, t0: str, t1: str, topic: str) -> str | None:
    """Verify V2/V3 pool address against canonical official factory contracts."""
    is_v2 = topic == V2_SYNC_TOPIC
    factories = V2_FACTORIES.get(cid, {}) if is_v2 else V3_FACTORIES.get(cid, {})
    if not factories:
        return None
    by_addr = {addr.lower(): dex for dex, addr in factories.items()}
    try:
        reported_factory = _decode_address(await call(pool, _SEL_FACTORY))
    except Exception:
        return None
    if not reported_factory or reported_factory not in by_addr:
        return None
    dex_name = by_addr[reported_factory]
    try:
        if is_v2:
            canonical = _decode_address(
                await call(reported_factory, _SEL_GET_PAIR + _addr_word(t0) + _addr_word(t1))
            )
            proto = "v2"
        else:
            fee_raw = await call(pool, _SEL_FEE)
            if len(fee_raw) != 32:
                return None
            fee = int.from_bytes(fee_raw, "big")
            if not 0 < fee < 1_000_000:
                return None
            canonical = _decode_address(
                await call(reported_factory, _SEL_GET_POOL + _addr_word(t0) + _addr_word(t1) + _uint_word(fee))
            )
            proto = "v3"
    except Exception:
        return None
    if canonical != pool.lower():
        return None
    return f"{dex_name}:{proto}"


async def resolve_target(session, cfg, cid, pool, *, v4=False, topic: str = V3_SWAP_TOPIC):
    async def call(address, selector):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                   "params": [{"to": address, "data": selector}, "latest"]}
        async with session.post(cfg.read_rpc(cid), json=payload, timeout=8) as response:
            response.raise_for_status()
            body = await response.json()
            if "error" in body or not isinstance(body.get("result"), str):
                raise ValueError(str(body.get("error") or "missing eth_call result"))
            return bytes.fromhex(body["result"].removeprefix("0x"))

    if v4:
        managers = V4_MANAGERS.get(cid)
        if not managers:
            return None
        raw_key = await call(managers[1], "0x86b6be7d" + pool[2:52] + "0" * 14)
        words = (raw_key[:32], raw_key[32:64])
    else:
        words = await asyncio.gather(call(pool, "0x0dfe1681"), call(pool, "0xd21220a7"))
    if any(len(w) != 32 or any(w[:12]) or (not v4 and not any(w)) for w in words):
        raise ValueError("invalid pool token address")
    t0 = "0x" + words[0][12:].hex()
    t1 = "0x" + words[1][12:].hex()

    if v4:
        verified_proto = "uniswap:v4"
    else:
        verified_proto = await _verify_pool_factory(call, cid, pool, t0, t1, topic)
        if not verified_proto:
            return None

    chain = EVM_CHAINS[cid]
    quotes = OTHER_QUOTES.get(cid, set()) | {chain.usdc, chain.usdt, "0x" + "00" * 20}
    targets = [(i, addr) for i, addr in enumerate((t0, t1)) if addr not in quotes]
    if len(targets) != 1:
        return None
    index, address = targets[0]
    quote_addr = t1 if index == 0 else t0

    # For V3 pools, fetch quote token balanceOf(pool) in parallel with symbol() to filter dust pools.
    need_v3_bal = (not v4) and topic != V2_SYNC_TOPIC and quote_addr != "0x" + "00" * 20
    if need_v3_bal:
        sym_res, bal_res = await asyncio.gather(
            call(address, "0x95d89b41"),
            call(quote_addr, _SEL_BALANCE_OF + _addr_word(pool)),
            return_exceptions=True,
        )
        if isinstance(sym_res, BaseException):
            raise sym_res
        raw = sym_res
        pool_quote_bal = (
            int.from_bytes(bal_res, "big")
            if isinstance(bal_res, (bytes, bytearray)) and len(bal_res) == 32 else 0
        )
    else:
        raw = await call(address, "0x95d89b41")
        pool_quote_bal = 0

    if len(raw) == 32:  # Legacy bytes32 symbol
        raw = raw.rstrip(b"\0")
    else:
        size = int.from_bytes(raw[32:64], "big")
        if int.from_bytes(raw[:32], "big") != 32 or not 0 < size <= len(raw) - 64:
            raise ValueError("invalid symbol")
        raw = raw[64:64 + size]
    symbol = raw.decode("utf8").strip()
    if not symbol:
        raise ValueError("empty symbol")
    return address, symbol, index, verified_proto, quote_addr, pool_quote_bal


class SwapWatcher:
    def __init__(self, cfg, session, on_alert, *, cex_cache=None, max_concurrent_alerts: int = 8):
        self.cfg = cfg
        self.session = session
        self.on_alert = on_alert
        self.cex_cache = cex_cache
        self.pools: OrderedDict[tuple[int, str], Pool] = OrderedDict()
        self._sem = asyncio.Semaphore(max_concurrent_alerts)
        self._inflight: set[tuple[int, str]] = set()
        self._tasks: set[asyncio.Task] = set()

    def _dispatch_alert(self, alert: SpikeAlert) -> None:
        token_key = (alert.chain_id, alert.token_ca)
        if token_key in self._inflight:
            return
        self._inflight.add(token_key)

        async def runner():
            try:
                async with self._sem:
                    await self.on_alert(alert)
            except Exception:
                log.exception("Alert handler error for %s (%s)", alert.symbol, alert.token_ca)
            finally:
                self._inflight.discard(token_key)

        task = asyncio.create_task(runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def process(self, cid, event, now, *, dispatch_async: bool = False):
        topics = event.get("topics") or []
        pool = event.get("address", "").lower()
        if event.get("removed") or not topics or topics[0] not in TOPICS or not EVM_ADDRESS_RE.fullmatch(pool):
            return
        topic = topics[0]
        if topic == V4_SWAP_TOPIC:
            managers = V4_MANAGERS.get(cid)
            if not managers or pool != managers[0] or len(topics) < 2:
                return
            if not isinstance(topics[1], str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", topics[1]):
                return
            pool = topics[1].lower()
        if topic == V2_SYNC_TOPIC:
            ratio, q0, q1 = decode_v2_sync(event["data"])
        else:
            ratio, q0, q1 = decode_v3_swap(event["data"])

        raw_blk = event.get("blockNumber")
        block_number = int(raw_blk, 16) if isinstance(raw_blk, str) and raw_blk.startswith("0x") else (
            int(raw_blk) if isinstance(raw_blk, int) else None
        )
        key = cid, pool
        if key not in self.pools:
            if len(self.pools) >= 10000:
                self.pools.popitem(last=False)
            self.pools[key] = Pool()
        self.pools.move_to_end(key)
        state = self.pools[key]
        drops = state.observe(now, ratio, block_number=block_number)

        def qualifies(drop):
            return self.cfg.min_drop_pct <= drop and (self.cfg.max_drop_pct <= 0 or drop <= self.cfg.max_drop_pct)

        if not any(map(qualifies, drops)):
            state.triggered = False
            return
        if not state.resolved:
            resolved = await resolve_target(
                self.session, self.cfg, cid, pool, v4=topic == V4_SWAP_TOPIC, topic=topic
            )
            if resolved is not None:
                if len(resolved) == 3:
                    addr, sym, idx = resolved
                    resolved = (addr, sym, idx, TOPICS[topic], None, 0)
                elif len(resolved) == 4:
                    addr, sym, idx, ptag = resolved
                    resolved = (addr, sym, idx, ptag, None, 0)
            state.target = resolved
            state.resolved = True
        if state.target is None:
            return
        address, symbol, index, proto_tag, quote_addr, pool_quote_bal = state.target
        drop = drops[index]
        if qualifies(drop) and not state.triggered:
            # Dust-pool filter: require either the pool quote balance or the swap quote volume
            # to meet min_ws_quote_usd (catches $1-$1,200 dust pools while preserving real hack dumps).
            if quote_addr is not None and self.cfg.min_ws_quote_usd > 0:
                event_quote_raw = q1 if index == 0 else q0
                effective_quote_raw = max(event_quote_raw, pool_quote_bal)
                quote_usd = estimate_quote_usd(cid, quote_addr, effective_quote_raw, self.cex_cache)
                if quote_usd < self.cfg.min_ws_quote_usd:
                    log.debug(
                        "Skipping dust pool %s %s (%s): quote_usd=$%.2f < $%.0f",
                        symbol, pool, proto_tag, quote_usd, self.cfg.min_ws_quote_usd,
                    )
                    state.triggered = True
                    return
            slug = EVM_CHAINS[cid].slug
            alert = SpikeAlert(
                symbol, -drop, "1min", f"dex:{proto_tag}:{slug}",
                slug, cid, 0.0, address, pool,
            )
            if dispatch_async:
                self._dispatch_alert(alert)
            else:
                await self.on_alert(alert)
        state.triggered = qualifies(drop)


async def watch_swaps(cfg, on_alert, *, cex_cache=None):
    import aiohttp

    async with aiohttp.ClientSession() as session:
        watcher = SwapWatcher(cfg, session, on_alert, cex_cache=cex_cache)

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
                                await watcher.process(cid, params["result"], time.monotonic(), dispatch_async=True)
                            except ValueError:
                                # Ignore expected empty-reserve V2 Sync or zero-liquidity V3/V4 logs.
                                continue
                            except Exception:
                                log.exception("Could not process pool event on chain %s", cid)
                except Exception as exc:
                    log.warning("Pool stream on chain %s disconnected (%s)", cid, type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

        await asyncio.gather(*(listen(cid, url) for cid, url in cfg.ws_urls.items() if cid in cfg.allowed_chains))
