"""In-memory USDT spot bids from bulk CEX ticker feeds with outlier and staleness guards."""
from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time

import httpx

log = logging.getLogger(__name__)

# Venue, bulk endpoint, path to rows, market field, USDT suffix, bid field.
_FEEDS = (
    ("Binance", "https://data-api.binance.vision/api/v3/ticker/bookTicker", (), "symbol", "USDT", "bidPrice"),
    ("OKX", "https://www.okx.com/api/v5/market/tickers?instType=SPOT", ("data",), "instId", "-USDT", "bidPx"),
    ("Bybit", "https://api.bybit.com/v5/market/tickers?category=spot", ("result", "list"), "symbol", "USDT", "bid1Price"),
    ("Gate", "https://api.gateio.ws/api/v4/spot/tickers", (), "currency_pair", "_USDT", "highest_bid"),
    ("MEXC", "https://api.mexc.com/api/v3/ticker/bookTicker", (), "symbol", "USDT", "bidPrice"),
    ("Bitget", "https://api.bitget.com/api/v2/spot/market/tickers", ("data",), "symbol", "USDT", "bidPr"),
    ("KuCoin", "https://api.kucoin.com/api/v1/market/allTickers", ("data", "ticker"), "symbol", "-USDT", "buy"),
)

# Reject a single-venue outlier bid exceeding this multiple of the next-highest venue
# (protects against colliding tickers and frozen post-hack orderbooks).
OUTLIER_RATIO_THRESHOLD = 2.5


def select_reference_bid(
    venue_bids: dict[str, float],
    preferred_venues: set[str] | None = None,
) -> tuple[str, float] | None:
    """Pick a valid CEX bid, preferring CA-verified venues and rejecting single-venue outliers."""
    valid = [(v, b) for v, b in venue_bids.items() if isinstance(b, (int, float)) and math.isfinite(b) and b > 0]
    if not valid:
        return None
    if preferred_venues:
        matched = [(v, b) for v, b in valid if v in preferred_venues]
        if matched:
            valid = matched
    valid.sort(key=lambda pair: pair[1], reverse=True)
    if len(valid) >= 2:
        med = statistics.median(b for _, b in valid)
        # Drop extreme high outliers caused by ticker collisions or frozen orderbooks.
        filtered = [(v, b) for v, b in valid if b <= med * OUTLIER_RATIO_THRESHOLD]
        if filtered:
            return filtered[0]
        # All top values wildly diverged: fall back to the conservative lower bid.
        return valid[-1]
    return valid[0]


async def _fetch_bids(
    client: httpx.AsyncClient, url: str, path: tuple[str, ...], market_field: str, suffix: str, bid_field: str,
) -> dict[str, float]:
    response = await client.get(url, timeout=5.0)
    response.raise_for_status()
    rows = response.json()
    for key in path:
        rows = rows[key]

    bids: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        market = row.get(market_field)
        if not isinstance(market, str) or not market.upper().endswith(suffix):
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
    def __init__(self, interval_sec: float = 5, *, client: httpx.AsyncClient | None = None):
        self.interval_sec = interval_sec
        self._client = client
        self.best_bids: dict[str, tuple[str, float]] = {}
        self.venue_bids: dict[str, dict[str, float]] = {}
        self._by_venue: dict[str, dict[str, float]] = {}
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
    ) -> tuple[str, float] | None:
        if not self.is_fresh(max_age_sec):
            return None
        sym = symbol.strip().upper()
        per_venue = self.venue_bids.get(sym)
        if per_venue:
            return select_reference_bid(per_venue, preferred_venues=preferred_venues)
        return self.best_bids.get(sym)

    async def refresh_once(self) -> None:
        if self._client is None:
            async with httpx.AsyncClient() as client:
                await self._refresh(client)
        else:
            await self._refresh(self._client)

    async def _refresh(self, client: httpx.AsyncClient) -> None:
        results = await asyncio.gather(*(
            asyncio.wait_for(_fetch_bids(client, *fields), timeout=5.0) for _, *fields in _FEEDS
        ), return_exceptions=True)
        succeeded = 0
        for (venue, *_), bids in zip(_FEEDS, results):
            if isinstance(bids, BaseException):
                continue
            if bids:
                self._by_venue[venue] = bids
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
        if best:
            self.venue_bids = per_symbol
            self.best_bids = best
            self.updated_at = time.time()
            self._updated_monotonic = time.monotonic()

    async def run_forever(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.refresh_once()
            except Exception as exc:
                log.warning("CEX price cache refresh error: %s", exc)
            await asyncio.sleep(max(0.0, self.interval_sec - (time.monotonic() - started)))
