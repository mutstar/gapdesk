"""In-memory USDT spot bids from bulk CEX ticker feeds with outlier and staleness guards."""
from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time

import httpx

log = logging.getLogger(__name__)

# Venue, bulk endpoint, path to rows, market field, USDT suffix, bid and 24h quote volume fields.
_FEEDS = (
    ("Binance", "https://data-api.binance.vision/api/v3/ticker/24hr", (), "symbol", "USDT", "bidPrice", "quoteVolume"),
    ("OKX", "https://www.okx.com/api/v5/market/tickers?instType=SPOT", ("data",), "instId", "-USDT", "bidPx", "volCcy24h"),
    ("Bybit", "https://api.bybit.com/v5/market/tickers?category=spot", ("result", "list"), "symbol", "USDT", "bid1Price", "turnover24h"),
    ("Gate", "https://api.gateio.ws/api/v4/spot/tickers", (), "currency_pair", "_USDT", "highest_bid", "quote_volume"),
    ("MEXC", "https://api.mexc.com/api/v3/ticker/24hr", (), "symbol", "USDT", "bidPrice", "quoteVolume"),
    ("Bitget", "https://api.bitget.com/api/v2/spot/market/tickers", ("data",), "symbol", "USDT", "bidPr", "usdtVolume"),
    ("KuCoin", "https://api.kucoin.com/api/v1/market/allTickers", ("data", "ticker"), "symbol", "-USDT", "buy", "volValue"),
)

OUTLIER_RATIO_THRESHOLD = 2.5
TWO_VENUE_SPREAD_THRESHOLD = 1.25


def select_reference_bid(
    venue_bids: dict[str, float],
    preferred_venues: set[str] | None = None,
    strict_preferred: bool = False,
) -> tuple[str, float] | None:
    """Pick a valid CEX bid, preferring CA-verified venues and rejecting single-venue outliers."""
    valid = [(v, b) for v, b in venue_bids.items() if isinstance(b, (int, float)) and math.isfinite(b) and b > 0]
    if not valid:
        return None
    if preferred_venues is not None:
        matched = [(v, b) for v, b in valid if v in preferred_venues]
        if matched:
            valid = matched
        elif strict_preferred:
            return None
    valid.sort(key=lambda pair: pair[1], reverse=True)
    if len(valid) >= 3:
        med = statistics.median(b for _, b in valid)
        # Drop extreme high outliers caused by ticker collisions or frozen orderbooks.
        filtered = [(v, b) for v, b in valid if b <= med * OUTLIER_RATIO_THRESHOLD]
        if not filtered:
            return valid[-1]
        if len(filtered) >= 3:
            return filtered[len(filtered) // 2]
        valid = filtered
    if len(valid) == 2 and valid[0][1] > valid[1][1] * TWO_VENUE_SPREAD_THRESHOLD:
        return valid[-1]
    return valid[0]


def meets_volume_floor(value: object, min_volume_usd: float) -> bool:
    try:
        volume = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(volume) and volume >= min_volume_usd


async def fetch_bitget_online_symbols(client: httpx.AsyncClient) -> set[str] | None:
    try:
        response = await client.get("https://api.bitget.com/api/v2/spot/public/symbols", timeout=5.0)
        response.raise_for_status()
        rows = response.json()["data"]
        if not isinstance(rows, list):
            raise ValueError("invalid Bitget symbol list")
        return {row["symbol"].upper() for row in rows if isinstance(row, dict)
                and row.get("status") == "online" and isinstance(row.get("symbol"), str)}
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("Bitget symbol status unavailable: %s", exc)
        return None


async def _fetch_bids(
    client: httpx.AsyncClient, url: str, path: tuple[str, ...], market_field: str, suffix: str, bid_field: str,
    vol_field: str, min_volume_usd: float = 0.0, allowed_symbols: set[str] | None = None,
) -> dict[str, float]:
    response = await client.get(url, timeout=5.0)
    response.raise_for_status()
    rows = response.json()
    for key in path:
        rows = rows[key]
    if not isinstance(rows, list):
        raise ValueError("invalid bulk ticker list")

    bids: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        market = row.get(market_field)
        if not isinstance(market, str) or not market.upper().endswith(suffix):
            continue
        if allowed_symbols is not None and market.upper() not in allowed_symbols:
            continue
        if min_volume_usd > 0 and not meets_volume_floor(row.get(vol_field), min_volume_usd):
            continue
        base = market[:-len(suffix)].upper()
        try:
            bid = float(row[bid_field])
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if base and math.isfinite(bid) and bid > bids.get(base, 0.0):
            bids[base] = bid
    return bids


class CexPriceCache:
    def __init__(self, interval_sec: float = 5, *, client: httpx.AsyncClient | None = None,
                 min_volume_usd: float = 0.0):
        self.interval_sec = interval_sec
        self._client = client
        self.min_volume_usd = min_volume_usd
        self._bitget_online_symbols: set[str] | None = None
        self._bitget_symbols_lock = asyncio.Lock()
        self._bitget_next_refresh = 0.0
        self.best_bids: dict[str, tuple[str, float]] = {}
        self.venue_bids: dict[str, dict[str, float]] = {}
        self._by_venue: dict[str, dict[str, float]] = {}
        self._venue_updated: dict[str, float] = {}
        self.updated_at: float = 0.0
        self._updated_monotonic: float = 0.0

    def is_fresh(self, max_age_sec: float = 15.0) -> bool:
        if self._updated_monotonic > 0:
            age = time.monotonic() - self._updated_monotonic
            if 0 <= age <= max_age_sec:
                # Also honor manual test overrides of updated_at when set.
                if self.updated_at > 0 and time.time() - self.updated_at > max_age_sec:
                    return False
                return True
            return False
        return self.updated_at > 0 and 0 <= time.time() - self.updated_at <= max_age_sec

    def get_best_bid(
        self,
        symbol: str,
        max_age_sec: float = 15.0,
        preferred_venues: set[str] | None = None,
        *,
        venue_symbols: dict[str, str] | None = None,
        strict_preferred: bool = False,
    ) -> tuple[str, float] | None:
        if not self.is_fresh(max_age_sec):
            return None
        sym = symbol.strip().upper()
        bids = self.venue_bids.get(sym, {}).copy()
        if not bids and sym in self.best_bids:
            venue, bid = self.best_bids[sym]
            bids[venue] = bid
        if venue_symbols is not None:
            if preferred_venues is None:
                preferred_venues = set(venue_symbols)
            if strict_preferred:
                bids.clear()
            for venue, ticker in venue_symbols.items():
                bids.pop(venue, None)
                bid = self._by_venue.get(venue, {}).get(ticker.strip().upper())
                if bid is not None:
                    bids[venue] = bid
        # A status refresh can invalidate a bid before the next ticker response arrives.
        if "Bitget" in bids and self._bitget_online_symbols is not None:
            ticker = (venue_symbols or {}).get("Bitget", sym).strip().upper()
            if f"{ticker}USDT" not in self._bitget_online_symbols:
                del bids["Bitget"]
        now = time.monotonic()
        fresh = {v: b for v, b in bids.items() if now - self._venue_updated.get(v, now) <= max_age_sec}
        return select_reference_bid(fresh, preferred_venues, strict_preferred)

    async def refresh_once(self) -> None:
        if self._client is None:
            async with httpx.AsyncClient() as client:
                await self._refresh(client)
        else:
            await self._refresh(self._client)

    async def bitget_online_symbols(self, client: httpx.AsyncClient) -> set[str] | None:
        async with self._bitget_symbols_lock:
            if time.monotonic() >= self._bitget_next_refresh:
                symbols = await fetch_bitget_online_symbols(client)
                if symbols is not None:
                    self._bitget_online_symbols = symbols
                self._bitget_next_refresh = time.monotonic() + 600
        return self._bitget_online_symbols

    async def _refresh(self, client: httpx.AsyncClient) -> None:
        async def fetch_venue(venue, *fields):
            allowed = await self.bitget_online_symbols(client) if venue == "Bitget" else None
            return await asyncio.wait_for(
                _fetch_bids(client, *fields, min_volume_usd=self.min_volume_usd, allowed_symbols=allowed),
                timeout=5.0,
            )

        results = await asyncio.gather(*(fetch_venue(*feed) for feed in _FEEDS), return_exceptions=True)
        succeeded = 0
        now_mono = time.monotonic()
        for (venue, *_), bids in zip(_FEEDS, results):
            if isinstance(bids, BaseException):
                continue
            # An empty successful snapshot also removes previously eligible bids.
            self._by_venue[venue] = bids
            self._venue_updated[venue] = now_mono
            succeeded += 1
        # A complete outage must not renew the age of the previous snapshot.
        if succeeded == 0:
            return
        per_symbol: dict[str, dict[str, float]] = {}
        for venue, bids in self._by_venue.items():
            for symbol, bid in bids.items():
                per_symbol.setdefault(symbol, {})[venue] = bid
        best: dict[str, tuple[str, float]] = {}
        for symbol, vmap in per_symbol.items():
            picked = select_reference_bid(vmap)
            if picked is not None:
                best[symbol] = picked
        self.venue_bids = per_symbol
        self.best_bids = best
        self.updated_at = time.time()
        self._updated_monotonic = now_mono

    async def run_forever(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.refresh_once()
            except Exception as exc:
                log.warning("CEX price cache refresh error: %s", exc)
            await asyncio.sleep(max(0.0, self.interval_sec - (time.monotonic() - started)))
