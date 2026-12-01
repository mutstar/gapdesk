"""Build exact-input router calldata locally from factory-verified pool metadata."""
from __future__ import annotations

import re
import time
from collections import OrderedDict
from decimal import Decimal

from eth_abi import decode, encode
from web3 import Web3

from .config import V2_FACTORIES, V3_FACTORIES

DIRECT_ROUTERS = {
    (56, "v2"): "0x10ed43c718714eb63d5aa57b78b54704e256024e",
    (56, "v3"): "0x13f4ea83d0bd40e75c8222255bc855a974568dd4",
    (1, "v2"): "0x7a250d5630b4cf539739df2c5dacb4c659f2488d",
    (1, "v3"): "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45",
}
ROUTER_DEX = {
    (56, "v2"): "pancakeswap",
    (56, "v3"): "pancakeswap",
    (1, "v2"): "uniswap",
    (1, "v3"): "uniswap",
}
WRAPPED_NATIVE = {
    56: "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
    1: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
}
_V3_WRAP_FEE_CANDIDATES = {
    56: (500, 100, 2500, 10000),
    1: (500, 3000, 100, 10000),
}
_QUOTER_V2 = {
    56: "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    1: "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
}
_ZERO_ADDR = "0x0000000000000000000000000000000000000000"

_POOL_ABI = [
    {"type": "function", "name": name, "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": result}]}
    for name, result in (("token0", "address"), ("token1", "address"), ("fee", "uint24"))
]
_V2_FACTORY_ABI = [
    {"type": "function", "name": "getPair", "stateMutability": "view",
     "inputs": [{"name": "tokenA", "type": "address"}, {"name": "tokenB", "type": "address"}],
     "outputs": [{"name": "", "type": "address"}]},
]
_V3_FACTORY_ABI = [
    {"type": "function", "name": "getPool", "stateMutability": "view",
     "inputs": [{"name": "tokenA", "type": "address"}, {"name": "tokenB", "type": "address"},
                {"name": "fee", "type": "uint24"}],
     "outputs": [{"name": "", "type": "address"}]},
]

_pool_tokens: OrderedDict[tuple[int, str], tuple[str, str]] = OrderedDict()
_pool_fees: OrderedDict[tuple[int, str], int] = OrderedDict()
_verified_pools: OrderedDict[tuple[int, str, str], bool] = OrderedDict()
_wrap_fee_cache: OrderedDict[tuple[int, str, str], tuple[float, int | None]] = OrderedDict()


def _remember(cache, key, value):
    cache[key] = value
    if len(cache) > 4096:
        cache.popitem(last=False)


def detect_protocol(dex_tag: str, chain_id: int | None = None) -> str | None:
    """Return 'v2' or 'v3' only when dex_tag matches the configured direct router DEX."""
    tag = (dex_tag or "").lower()
    for protocol in ("v2", "v3"):
        if f":{protocol}:" not in tag:
            continue
        if chain_id is not None:
            expected_dex = ROUTER_DEX.get((chain_id, protocol))
            if not expected_dex or f":{expected_dex}:{protocol}:" not in tag:
                return None
        return protocol
    return None


def _verify_factory_pool(w3, chain_id: int, proto: str, pool_addr: str, t0: str, t1: str, fee: int | None) -> bool:
    cache_key = (chain_id, proto, pool_addr)
    cached = _verified_pools.get(cache_key)
    if cached is not None:
        return cached
    dex = ROUTER_DEX.get((chain_id, proto))
    factories = V2_FACTORIES if proto == "v2" else V3_FACTORIES
    factory_addr = factories.get(chain_id, {}).get(dex or "")
    if not factory_addr:
        return False
    try:
        abi = _V2_FACTORY_ABI if proto == "v2" else _V3_FACTORY_ABI
        factory = w3.eth.contract(address=Web3.to_checksum_address(factory_addr), abi=abi)
        t0_cs, t1_cs = Web3.to_checksum_address(t0), Web3.to_checksum_address(t1)
        if proto == "v2":
            canonical = factory.functions.getPair(t0_cs, t1_cs).call().lower()
        else:
            canonical = factory.functions.getPool(t0_cs, t1_cs, int(fee)).call().lower()
        ok = canonical == pool_addr and canonical != _ZERO_ADDR
    except Exception:
        return False
    _remember(_verified_pools, cache_key, ok)
    return ok


def _find_v3_wrap_fee(w3, chain_id: int, pay: str, wrapped: str) -> int | None:
    cache_key = (chain_id, pay, wrapped)
    cached = _wrap_fee_cache.get(cache_key)
    if cached is not None and time.monotonic() - cached[0] < 300:
        return cached[1]
    dex = ROUTER_DEX.get((chain_id, "v3"))
    factory_addr = V3_FACTORIES.get(chain_id, {}).get(dex or "")
    if not factory_addr:
        return None
    try:
        factory = w3.eth.contract(address=Web3.to_checksum_address(factory_addr), abi=_V3_FACTORY_ABI)
        pay_cs, wrapped_cs = Web3.to_checksum_address(pay), Web3.to_checksum_address(wrapped)
    except Exception:
        return None
    best_fee, best_liquidity = None, 0
    failed = False
    for candidate_fee in _V3_WRAP_FEE_CANDIDATES.get(chain_id, (500,)):
        try:
            pool_addr = factory.functions.getPool(pay_cs, wrapped_cs, candidate_fee).call().lower()
            if pool_addr == _ZERO_ADDR:
                continue
            raw = w3.eth.call({"to": Web3.to_checksum_address(pool_addr), "data": "0x1a686502"})
            liquidity, = decode(["uint128"], raw)
            if liquidity > best_liquidity:
                best_fee, best_liquidity = candidate_fee, liquidity
        except Exception:
            failed = True
    if not failed:
        _remember(_wrap_fee_cache, cache_key, (time.monotonic(), best_fee))
    return best_fee


def _calldata(name, types, args) -> bytes:
    signature = f"{name}({','.join(types)})"
    return bytes(Web3.keccak(text=signature)[:4]) + encode(types, args)


def _v3_path(pay, wrap_fee, wrapped, pool_fee, target) -> bytes:
    return (bytes.fromhex(pay[2:]) + wrap_fee.to_bytes(3, "big") + bytes.fromhex(wrapped[2:])
            + pool_fee.to_bytes(3, "big") + bytes.fromhex(target[2:]))


def quote_direct_buy_out(w3, chain_id, proto, pay_token, token_ca, amount_in_atomic,
                         pool_fee, wrap_fee, quote_token) -> int | None:
    """Read the expected output of the exact route being built."""
    try:
        single = pay_token.lower() == quote_token.lower()
        if proto == "v2":
            to = DIRECT_ROUTERS[chain_id, proto]
            path = [pay_token, token_ca] if single else [pay_token, quote_token, token_ca]
            data = _calldata("getAmountsOut", ["uint256", "address[]"], [amount_in_atomic, path])
        elif proto == "v3":
            to = _QUOTER_V2[chain_id]
            if single:
                data = _calldata("quoteExactInputSingle", ["(address,address,uint256,uint24,uint160)"],
                                 [(pay_token, token_ca, amount_in_atomic, pool_fee, 0)])
            else:
                path = _v3_path(pay_token, wrap_fee, quote_token, pool_fee, token_ca)
                data = _calldata("quoteExactInput", ["bytes", "uint256"], [path, amount_in_atomic])
        else:
            return None
        raw = w3.eth.call({"to": Web3.to_checksum_address(to), "data": "0x" + data.hex()})
        if proto == "v2":
            amounts, = decode(["uint256[]"], raw)
            if len(amounts) != len(path) or amounts[0] != amount_in_atomic:
                return None
            out = amounts[-1]
        else:
            out, = decode(["uint256"], raw[:32])
        return out if out > 0 else None
    except Exception:
        return None


def build_direct_buy_tx(
    w3,
    chain_id: int,
    dex_tag: str,
    pool_address: str | None,
    pay_token: str,
    token_ca: str,
    amount_in_atomic: int,
    recipient: str,
    min_amount_out: int | None = None,
    deadline_sec: int = 120,
    *,
    pool_meta: tuple[str, str, int | None] | None = None,
    max_slippage: float | None = None,
) -> dict | None:
    """pool_meta must come from the watcher's factory check for this pool and DEX."""
    if min_amount_out is None or int(min_amount_out) <= 1:
        return None
    min_out = int(min_amount_out)
    proto = detect_protocol(dex_tag, chain_id=chain_id)
    router = DIRECT_ROUTERS.get((chain_id, proto))
    if not router or not re.fullmatch(r"0x[0-9a-fA-F]{40}", pool_address or ""):
        return None
    pool_lc = pool_address.lower()
    key = chain_id, pool_lc
    pay, target = pay_token.lower(), token_ca.lower()
    wrapped = WRAPPED_NATIVE[chain_id]
    try:
        if pool_meta is not None:
            token0, token1, fee = pool_meta
            token0, token1 = token0.lower(), token1.lower()
        else:
            tokens, fee = _pool_tokens.get(key), _pool_fees.get(key)
            if tokens is None or (proto == "v3" and fee is None):
                pool = w3.eth.contract(address=Web3.to_checksum_address(pool_address), abi=_POOL_ABI)
                if tokens is None:
                    tokens = (pool.functions.token0().call().lower(), pool.functions.token1().call().lower())
                    _remember(_pool_tokens, key, tokens)
                if proto == "v3" and fee is None:
                    fee = int(pool.functions.fee().call())
                    _remember(_pool_fees, key, fee)
            token0, token1 = tokens
            if not _verify_factory_pool(w3, chain_id, proto, pool_lc, token0, token1, fee):
                return None
    except Exception:
        # Missing selectors and RPC failures both leave the LI.FI route available.
        return None
    if target not in (token0, token1) or pay == target:
        return None
    if proto == "v3" and (not isinstance(fee, int) or not 0 < fee < 1_000_000):
        return None
    quote = token1 if target == token0 else token0
    if quote not in (pay, wrapped):
        return None

    wrap_fee = None
    if proto == "v3" and quote != pay:
        wrap_fee = _find_v3_wrap_fee(w3, chain_id, pay, wrapped)
        if wrap_fee is None:
            return None
    if max_slippage is not None:
        if not 0 <= max_slippage <= 1:
            return None
        expected = quote_direct_buy_out(w3, chain_id, proto, pay, target, amount_in_atomic, fee, wrap_fee, quote)
        if expected is not None:
            num, den = Decimal(str(max_slippage)).as_integer_ratio()
            min_out = max(min_out, expected * (den - num) // den)

    deadline = int(time.time()) + deadline_sec
    if proto == "v2":
        path = [pay, target] if quote == pay else [pay, wrapped, target]
        name = "swapExactTokensForTokens"
        types = ["uint256", "uint256", "address[]", "address", "uint256"]
        args = [amount_in_atomic, min_out, path, recipient, deadline]
    elif quote == pay:
        name = "exactInputSingle"
        types = ["(address,address,uint24,address,uint256,uint256,uint160)"]
        args = [(pay, target, fee, recipient, amount_in_atomic, min_out, 0)]
    else:
        name = "exactInput"
        types = ["(bytes,address,uint256,uint256)"]
        path = _v3_path(pay, wrap_fee, wrapped, fee, target)
        args = [(path, recipient, amount_in_atomic, min_out)]
    data = _calldata(name, types, args)
    if proto == "v3" and deadline_sec > 0:
        data = _calldata("multicall", ["uint256", "bytes[]"], [deadline, [data]])
    return {"to": router, "data": "0x" + data.hex(),
            "value": "0x0", "gasLimit": hex(280_000 if proto == "v2" else 350_000),
            "router": router, "protocol": proto, "minAmountOut": str(min_out)}
