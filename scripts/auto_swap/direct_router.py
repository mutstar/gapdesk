"""Build exact-input router calldata locally from factory-verified pool metadata."""
from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from decimal import Decimal

import httpx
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
_gas_price_cache: dict[int, tuple[float, int]] = {}
_direct_decimals_cache: OrderedDict[tuple[int, str], int] = OrderedDict()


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


def _quote_call(chain_id, proto, path, fees, amount):
    if proto == "v2":
        to = DIRECT_ROUTERS[chain_id, proto]
        data = _calldata("getAmountsOut", ["uint256", "address[]"], [amount, path])
    elif proto == "v3":
        to = _QUOTER_V2[chain_id]
        if len(path) == 2:
            data = _calldata("quoteExactInputSingle", ["(address,address,uint256,uint24,uint160)"],
                             [(path[0], path[1], amount, fees[0], 0)])
        else:
            packed = _v3_path(path[0], fees[0], path[1], fees[1], path[2])
            data = _calldata("quoteExactInput", ["bytes", "uint256"], [packed, amount])
    else:
        raise ValueError("unsupported direct protocol")
    return {"to": Web3.to_checksum_address(to), "data": "0x" + data.hex()}


def _decode_quote_out(proto, raw, amount, path):
    if proto == "v2":
        amounts, = decode(["uint256[]"], raw)
        if len(amounts) != len(path) or amounts[0] != amount:
            raise ValueError("unexpected getAmountsOut response")
        return amounts[-1]
    out, = decode(["uint256"], raw[:32])
    return out


def _buy_path(pay, target, quote, pool_fee, wrap_fee):
    if pay.lower() == quote.lower():
        return [pay, target], [pool_fee]
    return [pay, quote, target], [wrap_fee, pool_fee]


def quote_direct_buy_out(w3, chain_id, proto, pay_token, token_ca, amount_in_atomic,
                         pool_fee, wrap_fee, quote_token) -> int | None:
    """Read the expected output of the exact route being built."""
    try:
        path, fees = _buy_path(pay_token, token_ca, quote_token, pool_fee, wrap_fee)
        raw = w3.eth.call(_quote_call(chain_id, proto, path, fees, amount_in_atomic))
        out = _decode_quote_out(proto, raw, amount_in_atomic, path)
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
            min_out = max(min_out, _minimum_output(expected, max_slippage))

    return _swap_request(router, proto, pay, target, quote, fee, wrap_fee, amount_in_atomic,
                         recipient, min_out, deadline_sec)


def _swap_request(router, proto, pay, target, quote, fee, wrap_fee, amount_in_atomic,
                  recipient, min_out, deadline_sec):
    deadline = int(time.time()) + deadline_sec
    if proto == "v2":
        path = [pay, target] if quote == pay else [pay, quote, target]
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
        path = _v3_path(pay, wrap_fee, quote, fee, target)
        args = [(path, recipient, amount_in_atomic, min_out)]
    data = _calldata(name, types, args)
    if proto == "v3" and deadline_sec > 0:
        data = _calldata("multicall", ["uint256", "bytes[]"], [deadline, [data]])
    return {"to": router, "data": "0x" + data.hex(),
            "value": "0x0", "gasLimit": hex(280_000 if proto == "v2" else 350_000),
            "router": router, "protocol": proto, "minAmountOut": str(min_out)}


async def _async_rpc_call(client: httpx.AsyncClient, rpc_url: str, method: str, params: list):
    response = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                 timeout=5.0)
    response.raise_for_status()
    body = response.json()
    if "error" in body:
        raise ValueError(f"{method} RPC error")
    return body["result"]


async def _read_word(client, rpc_url, to, data, abi_type):
    raw = await _async_rpc_call(client, rpc_url, "eth_call", [{"to": to, "data": data}, "latest"])
    value, = decode([abi_type], bytes.fromhex(raw.removeprefix("0x")))
    return value


async def _factory_pool_async(client, rpc_url, chain_id, proto, t0, t1, fee):
    dex = ROUTER_DEX[chain_id, proto]
    if proto == "v2":
        factory = V2_FACTORIES[chain_id][dex]
        data = _calldata("getPair", ["address", "address"], [t0, t1])
    else:
        factory = V3_FACTORIES[chain_id][dex]
        data = _calldata("getPool", ["address", "address", "uint24"], [t0, t1, fee])
    return await _read_word(client, rpc_url, factory, "0x" + data.hex(), "address")


async def _find_v3_wrap_fee_async(client, rpc_url, chain_id, pay, wrapped) -> int | None:
    key = chain_id, pay, wrapped
    cached = _wrap_fee_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < 300:
        return cached[1]
    fees = _V3_WRAP_FEE_CANDIDATES[chain_id]
    try:
        pools = await asyncio.gather(*(
            _factory_pool_async(client, rpc_url, chain_id, "v3", pay, wrapped, fee) for fee in fees
        ))
        existing = [(fee, pool) for fee, pool in zip(fees, pools) if pool != _ZERO_ADDR]
        liquidity = await asyncio.gather(*(
            _read_word(client, rpc_url, pool, "0x1a686502", "uint128") for _, pool in existing
        ))
    except Exception:
        return None
    best_fee = None
    best_liquidity = 0
    for (fee, _), active in zip(existing, liquidity):
        if active > best_liquidity:
            best_fee, best_liquidity = fee, active
    _remember(_wrap_fee_cache, key, (time.monotonic(), best_fee))
    return best_fee


async def _pool_meta_async(client, rpc_url, chain_id, proto, pool):
    key = chain_id, pool
    verified_key = chain_id, proto, pool
    verified = _verified_pools.get(verified_key)
    if verified is False:
        return None
    tokens, fee = _pool_tokens.get(key), _pool_fees.get(key)
    if tokens is None or (proto == "v3" and fee is None):
        reads = [_read_word(client, rpc_url, pool, selector, "address")
                 for selector in ("0x0dfe1681", "0xd21220a7")]
        if proto == "v3":
            reads.append(_read_word(client, rpc_url, pool, "0xddca3f43", "uint24"))
        t0, t1, *fees = await asyncio.gather(*reads)
        tokens = t0, t1
        fee = fees[0] if fees else None
        verified = None
    if verified is None:
        canonical = await _factory_pool_async(client, rpc_url, chain_id, proto, *tokens, fee)
        verified = canonical == pool and canonical != _ZERO_ADDR
        _remember(_verified_pools, verified_key, verified)
        if not verified:
            return None
        _remember(_pool_tokens, key, tokens)
        if proto == "v3":
            _remember(_pool_fees, key, fee)
    return tokens[0], tokens[1], fee


async def _direct_decimals(client, rpc_url, chain_id, target):
    key = chain_id, target
    decimals = _direct_decimals_cache.get(key)
    if decimals is None:
        decimals = await _read_word(client, rpc_url, target, "0x313ce567", "uint8")
        _remember(_direct_decimals_cache, key, decimals)
    return decimals


async def _direct_gas_price(client, rpc_url, chain_id):
    cached = _gas_price_cache.get(chain_id)
    if cached is not None and time.monotonic() - cached[0] < 5:
        return cached[1]
    price = int(await _async_rpc_call(client, rpc_url, "eth_gasPrice", []), 16)
    if price < 0:
        raise ValueError("invalid gas price")
    # Only ETH and BSC have direct routers, so this cache has at most two entries.
    _gas_price_cache[chain_id] = time.monotonic(), price
    return price


async def _route_output(client, rpc_url, chain_id, proto, path, fees, amount):
    call = _quote_call(chain_id, proto, path, fees, amount)
    raw = await _async_rpc_call(client, rpc_url, "eth_call", [call, "latest"])
    return _decode_quote_out(proto, bytes.fromhex(raw.removeprefix("0x")), amount, path)


def _minimum_output(expected, max_slippage):
    num, den = Decimal(str(max_slippage)).as_integer_ratio()
    return expected * (den - num) // den


async def quote_direct_buy_async(
    client, rpc_url, chain_id, dex_tag, pool_address, pay_token, token_ca, amount_in_atomic,
    wallet_address, max_slippage, *, cex_cache=None, pool_meta=None, verified_proto=None, deadline_sec=120,
) -> dict | None:
    try:
        proto = detect_protocol(dex_tag, chain_id=chain_id)
        router = DIRECT_ROUTERS.get((chain_id, proto))
        if (not router or not re.fullmatch(r"0x[0-9a-fA-F]{40}", pool_address or "")
                or amount_in_atomic <= 0 or not 0 <= max_slippage <= 1 or deadline_sec <= 0):
            return None
        if pool_meta is None or not verified_proto or f":{verified_proto}:" not in dex_tag.lower():
            pool_meta = await _pool_meta_async(client, rpc_url, chain_id, proto, pool_address.lower())
            if pool_meta is None:
                return None
        t0, t1, fee = pool_meta
        t0, t1, pay, target = t0.lower(), t1.lower(), pay_token.lower(), token_ca.lower()
        if target not in (t0, t1) or pay == target:
            return None
        quote = t1 if target == t0 else t0
        wrapped = WRAPPED_NATIVE[chain_id]
        if quote not in (pay, wrapped):
            return None
        wrap_fee = None
        if proto == "v3":
            if not isinstance(fee, int) or not 0 < fee < 1_000_000:
                return None
            if quote != pay:
                wrap_fee = await _find_v3_wrap_fee_async(client, rpc_url, chain_id, pay, wrapped)
                if wrap_fee is None:
                    return None

        path, fees = _buy_path(pay, target, quote, fee, wrap_fee)
        expected, decimals, gas_price = await asyncio.gather(
            _route_output(client, rpc_url, chain_id, proto, path, fees, amount_in_atomic),
            _direct_decimals(client, rpc_url, chain_id, target),
            _direct_gas_price(client, rpc_url, chain_id),
        )
        min_out = _minimum_output(expected, max_slippage)
        if min_out <= 1:
            return None
        tx = _swap_request(router, proto, pay, target, quote, fee, wrap_fee, amount_in_atomic,
                           wallet_address, min_out, deadline_sec)
        tx["chainId"] = chain_id
        bid = cex_cache.get_best_bid("BNB" if chain_id == 56 else "ETH") if cex_cache is not None else None
        native_usd = bid[1] if bid else (600.0 if chain_id == 56 else 2500.0)
        gas_usd = int(tx["gasLimit"], 16) * gas_price / 1e18 * native_usd
        return {
            "_direct": True,
            "_direct_meta": {"proto": proto, "router": router, "pool_fee": fee,
                             "wrap_fee": wrap_fee, "quote_token": quote},
            "action": {"fromChainId": chain_id, "toChainId": chain_id, "fromAddress": wallet_address,
                       "toAddress": wallet_address, "fromToken": {"address": pay_token},
                       "toToken": {"address": token_ca, "decimals": decimals}, "fromAmount": str(amount_in_atomic)},
            "estimate": {"toAmount": str(expected), "toAmountMin": str(min_out),
                         "gasCosts": [{"amountUSD": f"{gas_usd:.4f}"}], "feeCosts": []},
            "transactionRequest": tx,
        }
    except Exception:
        return None


async def quote_direct_sell_async(
    client, rpc_url, chain_id, direct_meta, token_ca, pay_token, token_amount_atomic, max_slippage,
) -> dict | None:
    try:
        if token_amount_atomic <= 0 or not 0 <= max_slippage <= 1:
            return None
        proto = direct_meta["proto"]
        path, fees = _buy_path(pay_token, token_ca, direct_meta["quote_token"],
                               direct_meta["pool_fee"], direct_meta["wrap_fee"])
        expected = await _route_output(client, rpc_url, chain_id, proto, path[::-1], fees[::-1], token_amount_atomic)
        min_out = _minimum_output(expected, max_slippage)
        if min_out <= 0:
            return None
        return {"estimate": {"toAmount": str(expected), "toAmountMin": str(min_out)}, "_direct": True}
    except Exception:
        return None
