"""In-memory index of chain-specific contract addresses and symbols from public token lists."""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from .config import NATIVE_TOKEN

log = logging.getLogger(__name__)
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
LIFI = "https://li.quest/v1/tokens"
EXCHANGES = (
    ("Gate", "https://api.gateio.ws/api/v4/spot/currencies", "currency", "name", "addr",
     {"ETH": 1, "BSC": 56, "BASEEVM": 8453, "ARBEVM": 42161, "OPETH": 10, "MATIC": 137}),
    ("Bitget", "https://api.bitget.com/api/v2/spot/public/coins", "coin", "chain", "contractAddress",
     {"ETH": 1, "ERC20": 1, "BSC": 56, "BEP20": 56, "BASE": 8453, "ARBITRUMONE": 42161,
      "OPTIMISM": 10, "POLYGON": 137}),
    ("KuCoin", "https://api.kucoin.com/api/v3/currencies", "currency", "chainId", "contractAddress",
     {"ETH": 1, "BSC": 56, "BASE": 8453, "ARBITRUM": 42161, "OPTIMISM": 10, "MATIC": 137}),
)


class VerifiedCaCache:
    def __init__(self, chain_ids=(56, 1, 8453, 42161, 10, 137), interval_sec=1800, source_ttl_sec: float = 7200.0):
        self.chain_ids = tuple(dict.fromkeys(chain_ids))
        self.interval_sec = interval_sec
        self.verified: set[tuple[int, str]] = set()
        # Per-source retention so a partial API outage never wipes healthy sources.
        self._by_source: dict[str, dict[tuple[int, str], set[str]]] = {}
        self._source_updated: dict[str, float] = {}
        self.source_ttl_sec = source_ttl_sec
        self._next_expiry = float("inf")
        self.verified_symbols: dict[tuple[int, str], set[str]] = {}
        self.venue_symbols: dict[tuple[int, str], dict[str, str]] = {}

    def is_ready(self) -> bool:
        self._expire_sources()
        return bool(self.verified) and (not self._source_updated or
                                        time.monotonic() - max(self._source_updated.values()) <= self.source_ttl_sec)

    def _expire_sources(self) -> None:
        if time.monotonic() > self._next_expiry:
            self._rebuild_index()

    def is_verified(self, chain_id: int, token_ca: str) -> bool:
        self._expire_sources()
        return (chain_id, token_ca.lower()) in self.verified

    def matches_symbol(self, chain_id: int, token_ca: str, symbol: str) -> bool:
        """Check whether symbol matches known symbols for (chain_id, token_ca) when metadata exists."""
        self._expire_sources()
        known = self.verified_symbols.get((chain_id, token_ca.lower()))
        if not known:
            return True
        norm = symbol.strip().upper()
        return bool(norm) and norm in known

    def preferred_venues(self, chain_id: int, token_ca: str) -> dict[str, str]:
        """Return {venue_name: symbol} for exchanges that explicitly list this CA."""
        self._expire_sources()
        return dict(self.venue_symbols.get((chain_id, token_ca.lower()), {}))

    def _rebuild_index(self) -> None:
        merged: set[tuple[int, str]] = set()
        symbols: dict[tuple[int, str], set[str]] = {}
        venues: dict[tuple[int, str], dict[str, str]] = {}
        now = time.monotonic()
        self._next_expiry = float("inf")
        for source_name, mapping in self._by_source.items():
            if source_name in self._source_updated:
                expires = self._source_updated[source_name] + self.source_ttl_sec
                if now > expires:
                    continue
                self._next_expiry = min(self._next_expiry, expires)
            for key, syms in mapping.items():
                merged.add(key)
                if syms:
                    symbols.setdefault(key, set()).update(syms)
                    if source_name != "LIFI":
                        venues.setdefault(key, {})[source_name] = sorted(syms)[0]
        self.verified = merged
        self.verified_symbols = symbols
        self.venue_symbols = venues

    async def refresh_once(self, client=None) -> int:
        if client is None:
            async with httpx.AsyncClient() as client:
                return await self.refresh_once(client)

        def record(bucket: dict[tuple[int, str], set[str]], cid, address, symbol=None):
            if cid in self.chain_ids and isinstance(address, str) and ADDRESS.fullmatch(address):
                address = address.lower()
                if address != NATIVE_TOKEN:
                    syms = bucket.setdefault((cid, address), set())
                    if isinstance(symbol, str) and symbol.strip():
                        syms.add(symbol.strip().upper())

        async def fetch(url):
            response = await client.get(url, timeout=10.0)
            response.raise_for_status()
            return response.json()

        async def load_lifi() -> tuple[str, dict[tuple[int, str], set[str]]]:
            bucket: dict[tuple[int, str], set[str]] = {}
            chains = ",".join(map(str, sorted(self.chain_ids, key=lambda cid: cid != 1)))
            payload = await fetch(f"{LIFI}?chains={chains}")
            for cid in self.chain_ids:
                for token in payload["tokens"].get(str(cid), []):
                    if isinstance(token, dict):
                        record(bucket, cid, token.get("address"), token.get("symbol"))
            return "LIFI", bucket

        async def load_exchange(venue, url, symbol_field, chain_field, address_field, chain_map):
            bucket: dict[tuple[int, str], set[str]] = {}
            payload = await fetch(url)
            coins = payload["data"] if isinstance(payload, dict) else payload
            if not isinstance(coins, list):
                raise ValueError("invalid currency list")
            for coin in coins:
                if not isinstance(coin, dict):
                    continue
                if coin.get("delisted") is True:
                    continue
                coin_sym = coin.get(symbol_field)
                for chain in coin.get("chains") or []:
                    if isinstance(chain, dict):
                        cid = chain_map.get(str(chain.get(chain_field)).upper())
                        record(bucket, cid, chain.get(address_field), coin_sym)
            return venue, bucket

        results = await asyncio.gather(
            load_lifi(),
            *(load_exchange(*source) for source in EXCHANGES),
            return_exceptions=True,
        )
        now = time.monotonic()
        for item in results:
            if isinstance(item, BaseException):
                log.debug("CA cache source refresh failed: %s", item)
                continue
            source_name, bucket = item
            self._by_source[source_name] = bucket
            self._source_updated[source_name] = now
        if self._by_source:
            self._rebuild_index()
        return len(self.verified)

    async def run_forever(self):
        retry_delay = 10
        while True:
            sleep_for = self.interval_sec if self.is_ready() else retry_delay
            await asyncio.sleep(sleep_for)
            try:
                count = await self.refresh_once()
                retry_delay = 10 if count > 0 else min(retry_delay * 2, 120)
            except Exception as exc:
                log.warning("CA cache refresh loop error: %s", exc)
                retry_delay = min(retry_delay * 2, 120)
