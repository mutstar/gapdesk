"""Build exact-input router calldata locally from immutable pool metadata."""
import re
import time

from eth_abi import encode
from web3 import Web3

DIRECT_ROUTERS = {
    (56, "v2"): "0x10ed43c718714eb63d5aa57b78b54704e256024e",
    (56, "v3"): "0x13f4ea83d0bd40e75c8222255bc855a974568dd4",
    (1, "v2"): "0x7a250d5630b4cf539739df2c5dacb4c659f2488d",
    (1, "v3"): "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45",
}
WRAPPED_NATIVE = {
    56: "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
    1: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
}
_POOL_ABI = [
    {"type": "function", "name": name, "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": result}]}
    for name, result in (("token0", "address"), ("token1", "address"), ("fee", "uint24"))
]
_pool_tokens = {}
_pool_fees = {}


def detect_protocol(dex_tag: str) -> str | None:
    for protocol in ("v2", "v3"):
        if f":{protocol}:" in dex_tag:
            return protocol
    return None


def build_direct_buy_tx(w3, chain_id, dex_tag, pool_address, pay_token, token_ca,
                        amount_in_atomic, recipient, deadline_sec=120) -> dict | None:
    proto = detect_protocol(dex_tag)
    router = DIRECT_ROUTERS.get((chain_id, proto))
    if not router or not re.fullmatch(r"0x[0-9a-fA-F]{40}", pool_address or ""):
        return None
    key = chain_id, pool_address.lower()
    pay, target = pay_token.lower(), token_ca.lower()
    wrapped = WRAPPED_NATIVE[chain_id]
    try:
        if key not in _pool_tokens or (proto == "v3" and key not in _pool_fees):
            pool = w3.eth.contract(address=Web3.to_checksum_address(pool_address), abi=_POOL_ABI)
            if key not in _pool_tokens:
                _pool_tokens[key] = (pool.functions.token0().call().lower(),
                                     pool.functions.token1().call().lower())
            if proto == "v3" and key not in _pool_fees:
                _pool_fees[key] = pool.functions.fee().call()
    except Exception:
        # Missing selectors and RPC failures both leave the LI.FI route available.
        return None
    token0, token1 = _pool_tokens[key]
    if target not in (token0, token1) or pay == target:
        return None
    quote = token1 if target == token0 else token0
    if quote not in (pay, wrapped):
        return None

    if proto == "v2":
        path = [pay, target] if quote == pay else [pay, wrapped, target]
        name = "swapExactTokensForTokens"
        types = ["uint256", "uint256", "address[]", "address", "uint256"]
        args = [amount_in_atomic, 1, path, recipient, int(time.time()) + deadline_sec]
    elif quote == pay:
        name = "exactInputSingle"
        types = ["(address,address,uint24,address,uint256,uint256,uint160)"]
        args = [(pay, target, _pool_fees[key], recipient, amount_in_atomic, 1, 0)]
    else:
        name = "exactInput"
        types = ["(bytes,address,uint256,uint256)"]
        path = (bytes.fromhex(pay[2:]) + (500).to_bytes(3, "big") + bytes.fromhex(wrapped[2:])
                + _pool_fees[key].to_bytes(3, "big") + bytes.fromhex(target[2:]))
        args = [(path, recipient, amount_in_atomic, 1)]
    selector = bytes(Web3.keccak(text=f"{name}({','.join(types)})")[:4])
    return {"to": router, "data": "0x" + (selector + encode(types, args)).hex(),
            "value": "0x0", "gasLimit": hex(280_000 if proto == "v2" else 350_000),
            "router": router, "protocol": proto}
