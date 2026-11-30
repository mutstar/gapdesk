"""In-memory best USDT spot bids from the bulk ticker feeds."""
from __future__ import annotations

import asyncio
import math
import time

import httpx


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


async def _fetch_bids(
    client: httpx.AsyncClient, url: str, path: tuple[str, ...], market_field: str, suffix: str, bid_field: str,
) -> dict[str, float]:
    response = await client.get(url, timeout=5.0)
    response.raise_for_status()
    rows = response.json()
    for key in path:
        rows = rows[key]

    bids = {}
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
    def __init__(self, interval_sec: float = 10, *, client: httpx.AsyncClient | None = None):
        self.interval_sec = interval_sec
        self._client = client
        self.best_bids: dict[str, tuple[str, float]] = {}
        self.updated_at: float = 0.0

    def is_fresh(self, max_age_sec: float = 35.0) -> bool:
        return self.updated_at > 0 and 0 <= time.time() - self.updated_at <= max_age_sec

    def get_best_bid(self, symbol: str, max_age_sec: float = 35.0) -> tuple[str, float] | None:
        if self.is_fresh(max_age_sec):
            return self.best_bids.get(symbol.strip().upper())
        return None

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
        best: dict[str, tuple[str, float]] = {}
        for (venue, *_), bids in zip(_FEEDS, results):
            if isinstance(bids, BaseException):
                continue
            for symbol, bid in bids.items():
                if symbol not in best or bid > best[symbol][1]:
                    best[symbol] = (venue, bid)
        # A complete outage must not renew the age of the previous snapshot.
        if best:
            self.best_bids = best
            self.updated_at = time.time()

    async def run_forever(self) -> None:
        while True:
            started = time.monotonic()
            await self.refresh_once()
            await asyncio.sleep(max(0.0, self.interval_sec - (time.monotonic() - started)))
