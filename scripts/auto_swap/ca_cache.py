"""In-memory index of chain-specific contract addresses from public token lists."""
import asyncio
import re

import httpx

from .config import NATIVE_TOKEN


ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
LIFI = "https://li.quest/v1/tokens"
EXCHANGES = (
    ("https://api.gateio.ws/api/v4/spot/currencies", "name", "addr",
     {"ETH": 1, "BSC": 56, "BASEEVM": 8453, "ARBEVM": 42161, "OPETH": 10, "MATIC": 137}),
    ("https://api.bitget.com/api/v2/spot/public/coins", "chain", "contractAddress",
     {"ETH": 1, "ERC20": 1, "BSC": 56, "BEP20": 56, "BASE": 8453, "ARBITRUMONE": 42161,
      "OPTIMISM": 10, "POLYGON": 137}),
    ("https://api.kucoin.com/api/v3/currencies", "chainId", "contractAddress",
     {"ETH": 1, "BSC": 56, "BASE": 8453, "ARBITRUM": 42161, "OPTIMISM": 10, "MATIC": 137}),
)


class VerifiedCaCache:
    def __init__(self, chain_ids=(56, 1, 8453, 42161, 10, 137), interval_sec=1800):
        self.chain_ids = tuple(dict.fromkeys(chain_ids))
        self.interval_sec = interval_sec
        self.verified: set[tuple[int, str]] = set()

    def is_ready(self) -> bool:
        return bool(self.verified)

    def is_verified(self, chain_id: int, token_ca: str) -> bool:
        return (chain_id, token_ca.lower()) in self.verified

    async def refresh_once(self, client=None) -> int:
        if client is None:
            async with httpx.AsyncClient() as client:
                return await self.refresh_once(client)

        fresh = set()

        def add(cid, address):
            if cid in self.chain_ids and isinstance(address, str) and ADDRESS.fullmatch(address):
                address = address.lower()
                if address != NATIVE_TOKEN:
                    fresh.add((cid, address))

        async def fetch(url):
            response = await client.get(url, timeout=10.0)
            response.raise_for_status()
            return response.json()

        async def load_lifi():
            chains = ",".join(map(str, sorted(self.chain_ids, key=lambda cid: cid != 1)))
            payload = await fetch(f"{LIFI}?chains={chains}")
            for cid in self.chain_ids:
                for token in payload["tokens"].get(str(cid), []):
                    if isinstance(token, dict):
                        add(cid, token.get("address"))

        async def load_exchange(url, chain_field, address_field, chain_map):
            payload = await fetch(url)
            coins = payload.get("data", []) if isinstance(payload, dict) else payload
            for coin in coins:
                if isinstance(coin, dict):
                    for chain in coin.get("chains") or []:
                        if isinstance(chain, dict):
                            cid = chain_map.get(str(chain.get(chain_field)).upper())
                            add(cid, chain.get(address_field))

        await asyncio.gather(load_lifi(), *(load_exchange(*source) for source in EXCHANGES),
                             return_exceptions=True)
        if fresh:
            self.verified = fresh
        return len(self.verified)

    async def run_forever(self):
        while True:
            await asyncio.sleep(self.interval_sec)
            await self.refresh_once()
