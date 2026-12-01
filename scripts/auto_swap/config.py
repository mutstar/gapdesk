"""Configuration and EVM chain registry for Ingchat -> EVM auto-swap."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = ROOT_DIR / ".sites-runtime"
LIFI_DIAMOND = "0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae"
INGCHAT_ID = -1001996837963
PACHEPOT_BOT_ID = 6589745182
FLASHBOTS_FAST_RPC = "https://rpc.flashbots.net/fast"

DEFAULT_MAX_BRIDGE_NATIVE_WEI_BY_CHAIN = {
    1: 15 * 10**15, 56: 5 * 10**16, 8453: 15 * 10**15, 42161: 15 * 10**15,
    10: 15 * 10**15, 137: 100 * 10**18, 43114: 10**18, 59144: 15 * 10**15,
}


def sanitize_text(text: str) -> str:
    text = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<REDACTED>", text)
    text = re.sub(r"(/v[23]/)[A-Za-z0-9_-]{8,}", r"\1<REDACTED>", text)
    return re.sub(r"""([?&](?:api_?key|key|token)=)[^&\s'"]+""", r"\1<REDACTED>", text, flags=re.I)


DEFAULT_WS_URLS = {
    56: "wss://bsc-rpc.publicnode.com",
    1: "wss://ethereum-rpc.publicnode.com",
    8453: "wss://base-rpc.publicnode.com",
    42161: "wss://arbitrum-one-rpc.publicnode.com",
    10: "wss://optimism-rpc.publicnode.com",
    137: "wss://polygon-bor-rpc.publicnode.com",
}

# Approximate ~20-30 minute block lookback per chain for totalSupply inflation checks.
SUPPLY_LOOKBACK_BLOCKS: dict[int, int] = {
    1: 120,       # ~24 min (12s/block)
    56: 1200,     # ~15-30 min (0.75-1.5s/block)
    8453: 600,    # ~20 min (2s/block)
    42161: 4800,  # ~20 min (0.25s/block)
    10: 600,      # ~20 min (2s/block)
    137: 600,     # ~20 min (2s/block)
    43114: 600,   # ~20 min (2s/block)
    59144: 600,   # ~20 min (2s/block)
}

# Canonical V2/V3 Factory contracts per chain (aligned with lib/factory-registry.mjs).
V2_FACTORIES: dict[int, dict[str, str]] = {
    1: {
        "uniswap": "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f",
    },
    56: {
        "pancakeswap": "0xca143ce32fe78f1f7019d7d551a6402fc5350c73",
        "uniswap": "0x8909dc15e40173ff4699343b6eb8132c65e18ec6",
    },
    8453: {
        "uniswap": "0x8909dc15e40173ff4699343b6eb8132c65e18ec6",
    },
    42161: {
        "uniswap": "0xf1d7cc64fb4452f05c498126312ebe29f30fbcf9",
    },
}

V3_FACTORIES: dict[int, dict[str, str]] = {
    1: {
        "uniswap": "0x1f98431c8ad98523631ae4a59f267346ea31f984",
    },
    56: {
        "pancakeswap": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
        "uniswap": "0xdb1d10011ad0ff90774d0c6bb92e5c5c8b4461f7",
    },
    8453: {
        "uniswap": "0x33128a8fc17869897dce68ed026d694621f6fdfd",
        "pancakeswap": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
    },
    42161: {
        "uniswap": "0x1f98431c8ad98523631ae4a59f267346ea31f984",
        "pancakeswap": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
    },
    10: {
        "uniswap": "0x1f98431c8ad98523631ae4a59f267346ea31f984",
    },
    137: {
        "uniswap": "0x1f98431c8ad98523631ae4a59f267346ea31f984",
    },
}


@dataclass(frozen=True)
class EvmChain:
    chain_id: int
    slug: str
    name: str
    rpc: str
    usdc: str
    usdc_decimals: int
    usdt: str | None
    usdt_decimals: int
    gas_symbol: str
    explorer: str


EVM_CHAINS: dict[int, EvmChain] = {
    56: EvmChain(56, "bsc", "BNB Chain", "https://bsc-rpc.publicnode.com",
                 "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d", 18,
                 "0x55d398326f99059ff775485246999027b3197955", 18, "BNB", "https://bscscan.com"),
    1: EvmChain(1, "eth", "Ethereum", "https://ethereum-rpc.publicnode.com",
                "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", 6,
                "0xdac17f958d2ee523a2206206994597c13d831ec7", 6, "ETH", "https://etherscan.io"),
    8453: EvmChain(8453, "base", "Base", "https://mainnet.base.org",
                   "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 6,
                   None, 6, "ETH", "https://basescan.org"),
    42161: EvmChain(42161, "arb", "Arbitrum", "https://arb1.arbitrum.io/rpc",
                    "0xaf88d065e77c8cc2239327c5edb3a432268e5831", 6,
                    "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9", 6, "ETH", "https://arbiscan.io"),
    10: EvmChain(10, "op", "Optimism", "https://mainnet.optimism.io",
                 "0x0b2c639c533813f4aa9d7837caf62653d097ff85", 6,
                 "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58", 6, "ETH", "https://optimistic.etherscan.io"),
    137: EvmChain(137, "polygon", "Polygon", "https://polygon-bor-rpc.publicnode.com",
                  "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359", 6,
                  "0xc2132d05d31c914a87c6611c10748aeb04b58e8f", 6, "POL", "https://polygonscan.com"),
    43114: EvmChain(43114, "avax", "Avalanche", "https://avalanche-c-chain-rpc.publicnode.com",
                    "0xb97ef9ef8734c71904d8002f8b6bc66dd9c48a6e", 6,
                    "0x9702230a8ea53601f5cd2dc00fdbc13d4df4a8c7", 6, "AVAX", "https://snowtrace.io"),
    59144: EvmChain(59144, "linea", "Linea", "https://rpc.linea.build",
                    "0x176211869ca2b568f2a7d4ee941e073a821ee1ff", 6,
                    "0xa219439258ca9da29e9cc4ce5596924745e12b93", 6, "ETH", "https://lineascan.build"),
}

NATIVE_TOKEN = "0x0000000000000000000000000000000000000000"

SLUG_TO_CHAIN_ID: dict[str, int] = {
    "bsc": 56, "bnb": 56,
    "eth": 1, "ethereum": 1,
    "base": 8453,
    "arb": 42161, "arbitrum": 42161,
    "op": 10, "optimism": 10,
    "polygon": 137, "matic": 137,
    "avax": 43114, "avalanche": 43114,
    "linea": 59144,
}


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


@dataclass
class BotConfig:
    tg_api_id: int
    tg_api_hash: str
    tg_session: Path = field(default_factory=lambda: RUNTIME_DIR / "gapdesk_telegram")
    tg_report_target: str = "me"
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    dry_run: bool = True
    private_key: str = ""
    buy_usdc: float = 50.0
    max_daily_usdc: float = 250.0
    max_daily_trades: int = 5
    token_cooldown_sec: int = 1800
    min_drop_pct: float = 50.0
    allowed_windows: tuple[str, ...] = ("1min",)
    allowed_chains: tuple[int, ...] = (56, 1, 8453, 42161, 10, 137)
    max_slippage: float = 0.02
    max_gas_usd: float = 20.0
    min_roundtrip_ratio: float = 0.70
    max_supply_inflation_pct: float = 1.0
    funding_chain_id: int = 56
    prefer_usdt: bool = True
    allow_cross_chain_fallback: bool = True
    refuel_gas_usd: float = 3.0
    min_bsc_bnb: float = 0.005
    bsc_bnb_refuel_usd: float = 5.0
    auto_sell_enabled: bool = True
    sell_poll_sec: int = 8
    partial_tp_pct: float = 100.0
    partial_tp_sell_ratio: float = 0.50
    trailing_activate_pct: float = 30.0
    trailing_drop_pct: float = 12.0
    stop_loss_pct: float = 30.0
    time_stop_min: int = 20
    time_stop_min_profit_pct: float = 10.0
    allowlist: set[str] = field(default_factory=set)
    blocklist: set[str] = field(default_factory=set)
    state_file: Path = field(default_factory=lambda: RUNTIME_DIR / "auto-swap-state.json")
    positions_file: Path = field(default_factory=lambda: RUNTIME_DIR / "auto-swap-positions.json")
    trade_log: Path = field(default_factory=lambda: RUNTIME_DIR / "auto-swap-trades.jsonl")
    max_drop_pct: float = 99.99
    min_pool_liquidity_usd: float = 20000.0
    require_cex_listing: bool = True
    min_cex_premium_pct: float = 10.0
    min_cex_volume_usd: float = 50000.0
    gas_multiplier: float = 1.5
    rpc_overrides: dict[int, str] = field(default_factory=dict)
    tx_rpc_overrides: dict[int, str] = field(default_factory=lambda: {1: FLASHBOTS_FAST_RPC})

    ws_enabled: bool = True
    ws_urls: dict[int, str] = field(default_factory=lambda: DEFAULT_WS_URLS.copy())
    require_verified_ca: bool = True
    exploit_drop_pct: float = 90.0
    direct_router_enabled: bool = True
    cex_cache_max_age_sec: float = 15.0
    min_ws_quote_usd: float = 2000.0
    bridge_timeout_sec: int = 1200
    manual_poll_sec: int = 60
    max_bridge_native_wei: int = 5 * 10**16  # 0.05 native gas token cap for bridge tx.value
    approve_multiplier: float = 1.0  # >1.0 pre-approves bounded allowance up to max_daily_usdc
    _bridge_cap_explicit: bool = False

    def bridge_native_cap_wei(self, chain_id: int) -> int:
        if self._bridge_cap_explicit or self.max_bridge_native_wei != 5 * 10**16:
            return self.max_bridge_native_wei
        return DEFAULT_MAX_BRIDGE_NATIVE_WEI_BY_CHAIN.get(chain_id, self.max_bridge_native_wei)

    def read_rpc(self, chain_id: int) -> str:
        return self.rpc_overrides.get(chain_id) or EVM_CHAINS[chain_id].rpc

    def tx_rpc(self, chain_id: int) -> str:
        return self.tx_rpc_overrides.get(chain_id) or self.read_rpc(chain_id)

    @classmethod
    def from_env(cls) -> "BotConfig":
        load_env_file(RUNTIME_DIR / "telegram.env")
        load_env_file(RUNTIME_DIR / "auto-swap.env")
        chains = tuple(
            int(x.strip()) for x in os.getenv("AUTO_SWAP_CHAINS", "56,1,8453,42161,10,137").split(",") if x.strip()
        )
        windows = tuple(
            x.strip() for x in os.getenv("AUTO_SWAP_WINDOWS", "1min").split(",") if x.strip()
        )
        allow = {x.strip().lower() for x in os.getenv("AUTO_SWAP_ALLOWLIST", "").split(",") if x.strip()}
        block = {x.strip().lower() for x in os.getenv("AUTO_SWAP_BLOCKLIST", "").split(",") if x.strip()}
        bridge_cap = os.getenv("AUTO_SWAP_MAX_BRIDGE_NATIVE_WEI")
        def rpc_settings(prefix: str) -> dict[int, str]:
            return {cid: url for cid in EVM_CHAINS if (url := os.getenv(f"{prefix}_{cid}", "").strip())}

        return cls(
            tg_api_id=int(os.environ["TG_API_ID"]),
            tg_api_hash=os.environ["TG_API_HASH"],
            tg_report_target=os.getenv("TG_TARGET", "me"),
            tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
            tg_chat_id=os.getenv("TG_CHAT_ID", "").strip(),
            dry_run=os.getenv("AUTO_SWAP_DRY_RUN", "1") != "0",
            direct_router_enabled=os.getenv("AUTO_SWAP_DIRECT_ROUTER", "1") != "0",
            private_key=os.getenv("HOT_WALLET_PRIVATE_KEY", "").strip(),
            buy_usdc=float(os.getenv("AUTO_SWAP_BUY_USDC", "50")),
            max_daily_usdc=float(os.getenv("AUTO_SWAP_MAX_DAILY_USDC", "250")),
            max_daily_trades=int(os.getenv("AUTO_SWAP_MAX_DAILY_TRADES", "5")),
            token_cooldown_sec=int(os.getenv("AUTO_SWAP_COOLDOWN_SEC", "1800")),
            min_drop_pct=float(os.getenv("AUTO_SWAP_MIN_DROP_PCT", "50")),
            max_drop_pct=float(os.getenv("AUTO_SWAP_MAX_DROP_PCT", "99.99")),
            exploit_drop_pct=float(os.getenv("AUTO_SWAP_EXPLOIT_DROP_PCT", "90")),
            min_pool_liquidity_usd=float(os.getenv("AUTO_SWAP_MIN_LIQUIDITY_USD", "20000")),
            require_cex_listing=os.getenv("AUTO_SWAP_REQUIRE_CEX", "1") != "0",
            require_verified_ca=os.getenv("AUTO_SWAP_REQUIRE_VERIFIED_CA", "1") != "0",
            min_cex_premium_pct=float(os.getenv("AUTO_SWAP_MIN_CEX_PREMIUM_PCT", "10")),
            min_cex_volume_usd=float(os.getenv("AUTO_SWAP_MIN_CEX_VOLUME_USD", "50000")),
            allowed_windows=windows,
            allowed_chains=chains,
            max_slippage=float(os.getenv("AUTO_SWAP_MAX_SLIPPAGE", "0.02")),
            max_gas_usd=float(os.getenv("AUTO_SWAP_MAX_GAS_USD", "20")),
            gas_multiplier=float(os.getenv("AUTO_SWAP_GAS_MULTIPLIER", "1.5")),
            ws_enabled=os.getenv("AUTO_SWAP_WS_ENABLED", "1") != "0",
            ws_urls={cid: os.getenv(f"AUTO_SWAP_WS_{cid}") or url for cid, url in DEFAULT_WS_URLS.items()},
            rpc_overrides=rpc_settings("AUTO_SWAP_RPC"),
            tx_rpc_overrides={1: FLASHBOTS_FAST_RPC, **rpc_settings("AUTO_SWAP_TX_RPC")},
            min_roundtrip_ratio=float(os.getenv("AUTO_SWAP_MIN_ROUNDTRIP_RATIO", "0.70")),
            max_supply_inflation_pct=float(os.getenv("AUTO_SWAP_MAX_SUPPLY_INFLATION_PCT", "1.0")),
            funding_chain_id=int(os.getenv("AUTO_SWAP_FUNDING_CHAIN", "56")),
            prefer_usdt=os.getenv("AUTO_SWAP_PREFER_USDT", "1") != "0",
            allow_cross_chain_fallback=os.getenv("AUTO_SWAP_CROSS_CHAIN_FALLBACK", "1") != "0",
            refuel_gas_usd=float(os.getenv("AUTO_SWAP_REFUEL_GAS_USD", "3")),
            min_bsc_bnb=float(os.getenv("AUTO_SWAP_MIN_BSC_BNB", "0.005")),
            bsc_bnb_refuel_usd=float(os.getenv("AUTO_SWAP_BSC_BNB_REFUEL_USD", "5")),
            auto_sell_enabled=os.getenv("AUTO_SELL_ENABLED", "1") != "0",
            sell_poll_sec=int(os.getenv("AUTO_SELL_POLL_SEC", "8")),
            partial_tp_pct=float(os.getenv("AUTO_SELL_PARTIAL_TP_PCT", "100")),
            partial_tp_sell_ratio=float(os.getenv("AUTO_SELL_PARTIAL_RATIO", "0.5")),
            trailing_activate_pct=float(os.getenv("AUTO_SELL_TRAILING_ACTIVATE_PCT", "30")),
            trailing_drop_pct=float(os.getenv("AUTO_SELL_TRAILING_DROP_PCT", "12")),
            stop_loss_pct=float(os.getenv("AUTO_SELL_STOP_LOSS_PCT", "30")),
            time_stop_min=int(os.getenv("AUTO_SELL_TIME_STOP_MIN", "20")),
            time_stop_min_profit_pct=float(os.getenv("AUTO_SELL_TIME_STOP_MIN_PROFIT_PCT", "10")),
            allowlist=allow,
            blocklist=block,
            cex_cache_max_age_sec=float(os.getenv("AUTO_SWAP_CEX_CACHE_MAX_AGE_SEC", "15")),
            min_ws_quote_usd=float(os.getenv("AUTO_SWAP_MIN_WS_QUOTE_USD", "2000")),
            bridge_timeout_sec=int(os.getenv("AUTO_SWAP_BRIDGE_TIMEOUT_SEC", "1200")),
            manual_poll_sec=int(os.getenv("AUTO_SELL_MANUAL_POLL_SEC", "60")),
            max_bridge_native_wei=int(bridge_cap) if bridge_cap is not None else 5 * 10**16,
            _bridge_cap_explicit=bridge_cap is not None,
            approve_multiplier=max(1.0, float(os.getenv("AUTO_SWAP_APPROVE_MULTIPLIER", "1"))),
        )
