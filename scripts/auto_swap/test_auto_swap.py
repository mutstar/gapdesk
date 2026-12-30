import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from eth_abi import decode, encode
from web3 import Web3
from web3.exceptions import TimeExhausted

from scripts.auto_swap import bot, direct_router, executor, guardrails, ws_watcher
from scripts.auto_swap.ca_cache import VerifiedCaCache
from scripts.auto_swap.cex_cache import CexPriceCache, select_reference_bid
from scripts.auto_swap.config import BotConfig, LIFI_DIAMOND, V2_FACTORIES, sanitize_text
from scripts.auto_swap.guardrails import (
    GuardrailResult,
    RiskState,
    check_cex_reference,
    check_pool_liquidity,
    check_supply_inflation,
    estimate_gas_usd,
    evaluate_alert,
    validate_lifi_quote,
)
from scripts.auto_swap.parser import SpikeAlert, parse_ingchat_spike_message
from scripts.auto_swap.positions import Position, PositionStore, decide_exit
from scripts.auto_swap.ws_watcher import (
    SwapWatcher,
    V2_SYNC_TOPIC,
    V3_SWAP_TOPIC,
    V4_MANAGERS,
    V4_SWAP_TOPIC,
    decode_v2_sync_ratio,
    decode_v3_sqrt_ratio,
    resolve_target,
)

REAL_ACE_MSG = """**📉 Spike Alert**

**ACE | -84.69% (1min)**
dex:uniswap:v4:bsc: 0.000011
CA: `0xc27a719105a987b4c34116223cae8bd8f4b5def4`
Pool: `0xeb3486b85cf264a68fb435bcf213d986df975046b81a4ea3d59cf2a3ad37279e`

[Dexscreener](https://dexscreener.com/bsc/0xc27a719105a987b4c34116223cae8bd8f4b5def4) | [OKX DEX](https://web3.okx.com/token/bsc/0xc27a719105a987b4c34116223cae8bd8f4b5def4)
"""

PLAIN_RAW_ACE_MSG = """📉 Spike Alert

ACE | -84.69% (1min)
dex:uniswap:v4:bsc: 1.1e-05
CA: 0xc27a719105a987b4c34116223cae8bd8f4b5def4
Pool: 0xeb3486b85cf264a68fb435bcf213d986df975046b81a4ea3d59cf2a3ad37279e
"""

RUG_100_MSG = """**📉 Spike Alert**

**IBS | -100.00% (1min)**
dex:pancakeswap:v2:bsc: 0.000011
CA: `0x255e746abb8d9acac00d6d023e5e63e3b8dfa7cd`
Pool: `0x2a4b99a9c4544d35e8d266111c50b67fea01d53d`
"""

MULTI_BLOCK_MSG = """**📉 Spike Alert**

**IBS | -100.00% (60min)**
dex:pancakeswap:v2:bsc: 0.000011
CA: `0x255e746abb8d9acac00d6d023e5e63e3b8dfa7cd`
Pool: `0x2a4b99a9c4544d35e8d266111c50b67fea01d53d`

➖➖➖➖➖➖➖➖➖➖➖➖

**IBS | -80.00% (1min)**
dex:pancakeswap:v2:bsc: 0.000011
CA: `0x255e746abb8d9acac00d6d023e5e63e3b8dfa7cd`
Pool: `0x2a4b99a9c4544d35e8d266111c50b67fea01d53d`
"""

SOLANA_MSG = """**📉 Spike Alert**

**SOLTOKEN | -75.00% (1min)**
dex:meteora:dlmm:sol: 0.001234
CA: `So11111111111111111111111111111111111111112`
"""

CEX_MSG = """**📉 Spike Alert**

**OP | -95.07% (60min)**
cex:bitget: 0.067205
"""


def fake_quote(to_amount_min: str, gas_usd: float | None = 0.25, value: str = "0x0", decimals: int | None = None):
    gas_costs = [{"amountUSD": str(gas_usd)}] if gas_usd is not None else []
    q = {
        "estimate": {"toAmountMin": to_amount_min, "gasCosts": gas_costs, "feeCosts": []},
        "transactionRequest": {"to": LIFI_DIAMOND, "data": "0x1234", "value": value, "gasLimit": "0x50000"},
    }
    if decimals is not None:
        q["action"] = {"toToken": {"decimals": decimals}}
    return q


def mock_account(address: str = "0x" + "aa" * 20):
    acct = Mock()
    acct.address = address
    signed = Mock()
    signed.raw_transaction = b"\xde\xad\xbe\xef"
    acct.sign_transaction = Mock(return_value=signed)
    return acct


class AutoSwapTests(unittest.TestCase):
    def test_prebuilt_direct_execution_and_fresh_lifi_fallback(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        alert = replace(alert, dex_tag="dex:pancakeswap:v2:bsc", pool_id="0x" + "33" * 20)
        account = mock_account()
        pay = executor.EVM_CHAINS[56].usdt
        router = direct_router.DIRECT_ROUTERS[56, "v2"]
        direct = fake_quote(str(100 * 10**18), decimals=18)
        direct["_direct"] = True
        direct["transactionRequest"].update(to=router, router=router)
        guard = GuardrailResult(True, "ok", buy_quote=direct, cex_price=1, buy_gas_usd=0.25)
        prefetched = (10**9, 10**18, 50 * 10**18)
        sent = (True, "confirmed", None, None, False)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", dry_run=False, private_key="mock", buy_usdc=50, max_gas_usd=5,
                            state_file=Path(tmp) / "state.json", trade_log=Path(tmp) / "trade.jsonl")
            state = RiskState(cfg.state_file)
            with patch.object(executor.Account, "from_key", return_value=account), \
                 patch.object(executor, "_web3"), \
                 patch.object(executor, "_probe_local_funds", return_value=(True, True, prefetched)), \
                 patch.object(executor, "build_direct_buy_tx") as build, \
                 patch.object(executor, "_send_lifi_tx", return_value=sent) as send, \
                 patch.object(executor, "_quote_sync_wrapper") as fetch:
                result = executor._execute_sync(alert, guard, cfg, state)
                self.assertTrue(result.executed, result.status)
                self.assertIs(send.call_args.args[5], direct)
                self.assertEqual(send.call_args.kwargs["allowed_spender"], router)
                self.assertIs(send.call_args.kwargs["prefetched"], prefetched)
                fetch.assert_not_awaited()

                for label, fallback, accepted, fast in (
                    ("valid", fake_quote(str(60 * 10**6), 2.0, decimals=6), True, False),
                    ("excess gas", fake_quote(str(60 * 10**6), 6.0, decimals=6), False, False),
                    ("unknown gas", fake_quote(str(60 * 10**6), None, decimals=6), False, False),
                    ("low premium", fake_quote(str(51 * 10**6), 2.0, decimals=6), False, False),
                    ("fast low premium", fake_quote(str(51 * 10**6), 2.0, decimals=6), False, True),
                    ("unknown decimals", fake_quote(str(60 * 10**6)), False, False),
                    ("quote unavailable", None, False, False),
                ):
                    with self.subTest(label=label):
                        send.reset_mock()
                        send.side_effect = [executor._DirectSimulationFailed(), sent]
                        fetch.reset_mock()
                        fetch.return_value = fallback
                        fetch.side_effect = None if fallback else TimeoutError()
                        result = executor._execute_sync(alert, replace(guard, exploit_mode=fast),
                                                        replace(cfg, require_cex_listing=not fast), state)
                        self.assertEqual(result.executed, accepted, result.status)
                        self.assertFalse(result.dry_run)
                        fetch.assert_awaited_once_with(from_chain_id=56, to_chain_id=56, from_token=pay,
                                                       to_token=alert.token_ca, from_amount=str(prefetched[2]),
                                                       wallet_address=account.address, slippage=cfg.max_slippage)
                        self.assertEqual(send.call_count, 2 if accepted else 1)
                        if accepted:
                            self.assertIs(send.call_args.args[5], fallback)
                            self.assertNotIn("allowed_spender", send.call_args.kwargs)
                            self.assertIsNone(send.call_args.kwargs["prefetched"])
                            self.assertEqual(result.gas_fee_usd, 2.0)
                build.assert_not_called()

    def test_v2_sync_reserve_ratio(self):
        self.assertEqual(decode_v2_sync_ratio(f"0x{8:064x}{2:064x}"), 0.25)
        for reserves in ((0, 2), (8, 0)):
            with self.subTest(reserves=reserves), self.assertRaises(ValueError):
                decode_v2_sync_ratio("0x" + "".join(f"{r:064x}" for r in reserves))

    def test_v4_swap_uses_third_word_for_sqrt_price_and_rejects_zero_liquidity(self):
        words = (2**256 - 1, 17, 3 * 2**95, 1000, 1, 3000)
        data = "0x" + "".join(f"{word:064x}" for word in words)
        self.assertEqual(decode_v3_sqrt_ratio(data), 2.25)

        zero_liq = "0x" + "".join(f"{word:064x}" for word in (0, 0, 3 * 2**95, 0, 1, 3000))
        with self.assertRaises(ValueError):
            decode_v3_sqrt_ratio(zero_liq)

    def test_namesake_rejected_before_remote_checks(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        namesake = replace(alert, token_ca="0x" + "ab" * 20)
        cache = VerifiedCaCache()
        cache.verified.update({(56, alert.token_ca), (1, namesake.token_ca)})
        quote = AsyncMock(return_value=fake_quote(str(50 * 10**18)))
        supply = AsyncMock(return_value=None)
        liquidity = AsyncMock(return_value=(None, 50000.0))
        cex = AsyncMock(return_value=(None, "Gate", 1.1, 10.0))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(tg_api_id=1, tg_api_hash="x")
            state = RiskState(Path(tmp) / "state.json")
            checks = dict(ca_cache=cache, quote_fn=quote, supply_fn=supply, liquidity_fn=liquidity, cex_fn=cex)
            blocked = asyncio.run(evaluate_alert(namesake, cfg, state, **checks))
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.reason, "미검증/사칭 CA 토큰 (공식 거래소·LI.FI 목록 미등록)")
            for check in (quote, supply, liquidity, cex):
                check.assert_not_called()
            passed = asyncio.run(evaluate_alert(replace(alert, change_pct=-60.0), cfg, state, **checks))
            self.assertTrue(passed.ok, passed.reason)
            self.assertFalse(passed.exploit_mode)
            self.assertEqual(quote.await_count, 2)
            supply.assert_awaited_once()
            quote.reset_mock()
            fast = asyncio.run(evaluate_alert(alert, cfg, state, **checks))
            self.assertTrue(fast.ok, fast.reason)
            self.assertTrue(fast.exploit_mode)
            self.assertEqual(quote.await_count, 1)

    def test_parser_extracts_markdown_and_plain_raw_text_and_scientific_notation(self):
        indented = REAL_ACE_MSG.replace("**ACE |", "  **ACE |")
        for sample in (REAL_ACE_MSG, PLAIN_RAW_ACE_MSG, indented):
            with self.subTest(sample=sample[:20]):
                alerts = parse_ingchat_spike_message(sample)
                self.assertEqual(len(alerts), 1)
                a = alerts[0]
                self.assertEqual(a.symbol, "ACE")
                self.assertEqual(a.change_pct, -84.69)
                self.assertEqual(a.chain_id, 56)
                self.assertEqual(a.window, "1min")
                self.assertAlmostEqual(a.reported_price, 0.000011)
                self.assertEqual(a.token_ca, "0xc27a719105a987b4c34116223cae8bd8f4b5def4")
        self.assertEqual(parse_ingchat_spike_message(SOLANA_MSG), [])
        self.assertEqual(parse_ingchat_spike_message(CEX_MSG), [])

    def test_sanitize_text_redacts_credentials_in_request_urls(self):
        for url, redacted in [
            ("https://api.telegram.org/bot123456:test_token-123/sendMessage",
             "https://api.telegram.org/bot<REDACTED>/sendMessage"),
            ("https://eth-mainnet.g.alchemy.com/v2/test_alchemy-key",
             "https://eth-mainnet.g.alchemy.com/v2/<REDACTED>"),
            ("https://example.test/rpc?apikey=test-secret&chain=1",
             "https://example.test/rpc?apikey=<REDACTED>&chain=1"),
        ]:
            with self.subTest(url=url):
                self.assertEqual(sanitize_text(url), redacted)

    def test_parser_deduplicates_multiblock_preferring_1min(self):
        alerts = parse_ingchat_spike_message(MULTI_BLOCK_MSG)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].window, "1min")
        self.assertEqual(alerts[0].change_pct, -80.0)

    def test_guardrails_blocks_infinite_mint_and_honeypot_and_passes_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                tg_api_id=1, tg_api_hash="x", buy_usdc=50.0, require_verified_ca=False,
                state_file=Path(tmp) / "state.json", trade_log=Path(tmp) / "trades.jsonl",
            )
            state = RiskState(cfg.state_file)
            alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]

            async def supply_inflated(*_):
                return "무한 발행(totalSupply) 의심 (+500.00% 급증)"

            async def supply_ok(*_):
                return None

            async def liq_ok(*_):
                return None, 50000.0

            async def liq_low(*_):
                return "풀 유동성 부족 ($3,078 < $20,000)", 3078.0

            async def cex_ok(*_):
                return None, "Binance", 0.75, 50.0

            async def cex_unlisted(*_):
                return "주요 CEX 미상장 토큰 (러그풀 방지)", None, None, None

            async def honeypot_quote(_c, _cid, from_t, to_t, *_):
                if from_t != alert.token_ca:
                    return fake_quote("100000000000000000000")
                return fake_quote(str(5 * 10**18))

            async def healthy_quote(_c, _cid, from_t, to_t, *_):
                if from_t != alert.token_ca:
                    return fake_quote("100000000000000000000")
                return fake_quote(str(46 * 10**18))

            r1 = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_inflated, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertFalse(r1.ok)
            self.assertIn("무한 발행", r1.reason)

            r2 = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=honeypot_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertFalse(r2.ok)
            self.assertIn("왕복 회수율", r2.reason)

            rug_alert = parse_ingchat_spike_message(RUG_100_MSG)[0]
            r_rug = asyncio.run(evaluate_alert(rug_alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertFalse(r_rug.ok)
            self.assertIn("완전 붕괴", r_rug.reason)

            r_liq = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_low, cex_fn=cex_ok))
            self.assertFalse(r_liq.ok)
            self.assertIn("유동성 부족", r_liq.reason)
            self.assertEqual(r_liq.pool_liquidity_usd, 3078.0)

            r_cex = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_unlisted))
            self.assertFalse(r_cex.ok)
            self.assertIn("CEX 미상장", r_cex.reason)

            r3 = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertTrue(r3.ok)
            self.assertAlmostEqual(r3.roundtrip_ratio, 0.92)
            self.assertEqual(r3.cex_venue, "Binance")
            self.assertEqual(r3.cex_price, 0.75)
            self.assertAlmostEqual(r3.cex_premium_pct, 50.0)

            state.record_trade(alert.chain_id, alert.token_ca, cfg.buy_usdc)
            r4 = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertFalse(r4.ok)
            self.assertIn("쿨다운", r4.reason)

    def test_auto_sell_partial_tp_trailing_stop_loss_and_time_stop(self):
        cfg = BotConfig(tg_api_id=1, tg_api_hash="x", buy_usdc=50.0)
        opened = 1_700_000_000.0
        pos = Position(
            id="56:0xabc:1", symbol="ACE", chain_id=56, token_ca="0xabc",
            pay_token="0x55d3", pay_decimals=18, cost_usd=50.0, remaining_cost_usd=50.0, opened_at=opened,
        )

        d1 = decide_exit(pos, 70.0, cfg, now=opened + 60)
        self.assertEqual(d1.action, "hold")
        self.assertAlmostEqual(d1.peak_pnl_pct, 40.0)
        pos.peak_pnl_pct = d1.peak_pnl_pct

        d2 = decide_exit(pos, 110.0, cfg, now=opened + 120)
        self.assertEqual(d2.action, "sell")
        self.assertTrue(d2.is_partial_tp)
        self.assertAlmostEqual(d2.ratio, 0.50)

        pos.partial_tp_done = True
        pos.remaining_cost_usd = 25.0
        pos.peak_pnl_pct = 200.0
        d3 = decide_exit(pos, 75.0, cfg, now=opened + 300)
        self.assertEqual(d3.action, "hold")

        d4 = decide_exit(pos, 71.25, cfg, now=opened + 360)
        self.assertEqual(d4.action, "sell")
        self.assertEqual(d4.ratio, 1.0)
        self.assertIn("트레일링", d4.reason)

        pos2 = Position(
            id="56:0xdef:2", symbol="DUMP", chain_id=56, token_ca="0xdef",
            pay_token="0x55d3", pay_decimals=18, cost_usd=50.0, remaining_cost_usd=50.0, opened_at=opened,
        )
        d5 = decide_exit(pos2, 34.0, cfg, now=opened + 120)
        self.assertEqual(d5.action, "sell")
        self.assertIn("손절", d5.reason)

        d6 = decide_exit(pos2, 51.0, cfg, now=opened + 25 * 60)
        self.assertEqual(d6.action, "sell")
        self.assertIn("시간 청산", d6.reason)
        d7 = decide_exit(pos2, 62.5, cfg, now=opened + 25 * 60)
        self.assertEqual(d7.action, "hold")


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_direct_guard_routes_and_lifi_fallbacks(self):
        original = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        pay = executor.EVM_CHAINS[56].usdt
        pool = "0x" + "33" * 20
        cache = VerifiedCaCache()
        cache.verified.add((56, original.token_ca))
        amount = str(50 * 10**18)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", buy_usdc=50, state_file=Path(tmp) / "s.json")
            state = RiskState(cfg.state_file)
            for proto in ("v2", "v3"):
                for drop, miss in ((-60, None), (-75, None), (-60, "buy"), (-60, "sell")):
                    with self.subTest(proto=proto, drop=drop, miss=miss):
                        tag = f"pancakeswap:{proto}"
                        alert = replace(original, change_pct=drop, pool_id=pool, dex_tag=f"dex:{tag}:bsc",
                                        pool_tokens=(pay, original.token_ca), verified_proto=tag,
                                        pool_fee=500 if proto == "v3" else None)
                        buy = AsyncMock(wraps=direct_router.quote_direct_buy_async)
                        sell = AsyncMock(wraps=direct_router.quote_direct_sell_async)
                        if miss == "buy":
                            buy.return_value = None
                        if miss == "sell":
                            sell.return_value = None
                        lifi_inputs = []

                        def transport(req):
                            if req.method == "POST":
                                body = json.loads(req.content)
                                if body["method"] == "eth_gasPrice":
                                    result = hex(10**9)
                                else:
                                    data = body["params"][0]["data"]
                                    if data == "0x313ce567":
                                        raw = encode(["uint8"], [18])
                                    elif proto == "v2" and data.startswith("0xd06ca61f"):
                                        amount_in, _ = decode(["uint256", "address[]"], bytes.fromhex(data[10:]))
                                        raw = encode(["uint256[]"], [[amount_in, int(amount)]])
                                    else:
                                        self.assertEqual(data[:10], "0xc6a5026a")
                                        raw = encode(["uint256"], [int(amount)])
                                    result = "0x" + raw.hex()
                                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})
                            self.assertEqual((req.method, req.url.host), ("GET", "li.quest"))
                            p = req.url.params
                            lifi_inputs.append(p["fromToken"])
                            q = fake_quote(amount)
                            q["action"] = {"fromChainId": 56, "toChainId": 56, "fromAmount": p["fromAmount"],
                                           "toAddress": p["toAddress"], "fromToken": {"address": p["fromToken"]},
                                           "toToken": {"address": p["toToken"], "decimals": 18}}
                            return httpx.Response(200, json=q)

                        with patch.dict(direct_router._gas_price_cache, clear=True), \
                             patch.dict(direct_router._direct_decimals_cache, clear=True), \
                             patch.object(guardrails, "quote_direct_buy_async", buy), \
                             patch.object(guardrails, "quote_direct_sell_async", sell):
                            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
                                result = await evaluate_alert(
                                    alert, cfg, state, http_client=client, ca_cache=cache,
                                    supply_fn=AsyncMock(return_value=None),
                                    liquidity_fn=AsyncMock(return_value=(None, 50000)),
                                    cex_fn=AsyncMock(return_value=(None, "Gate", 2, 100)),
                                )
                        self.assertTrue(result.ok, result.reason)
                        self.assertEqual(bool(result.buy_quote.get("_direct")), miss != "buy")
                        buy.assert_awaited_once()
                        self.assertEqual(buy.await_args.kwargs["pool_meta"], (*alert.pool_tokens, alert.pool_fee))
                        self.assertEqual(buy.await_args.kwargs["verified_proto"], tag)
                        self.assertEqual(result.exploit_mode, drop == -75)
                        self.assertEqual(sell.await_count, int(drop == -60 and miss != "buy"))
                        expected_inputs = {"buy": [pay, original.token_ca], "sell": [original.token_ca], None: []}
                        self.assertEqual(lifi_inputs, expected_inputs[miss])

    async def test_exploit_fast_track_requires_verified_ca_and_still_checks_supply_inflation(self):
        alert = replace(parse_ingchat_spike_message(REAL_ACE_MSG)[0], change_pct=-99.95)
        cache = VerifiedCaCache()
        cache.verified.add((alert.chain_id, alert.token_ca))
        quote = AsyncMock(side_effect=[fake_quote(str(100 * 10**18), 15.63), fake_quote(str(100 * 10**18), 15.63)])
        supply_ok = AsyncMock(return_value=None)
        checks = dict(
            ca_cache=cache, quote_fn=quote, supply_fn=supply_ok,
            cex_fn=AsyncMock(return_value=(None, "Gate", 1.0, 100.0)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", state_file=Path(tmp) / "state.json")
            state = RiskState(cfg.state_file)
            unknown = replace(alert, token_ca="0x" + "ab" * 20)
            blocked = await evaluate_alert(unknown, cfg, state, **checks)
            self.assertFalse(blocked.ok)
            self.assertFalse(blocked.exploit_mode)
            self.assertIn("미검증", blocked.reason)
            quote.assert_not_awaited()

            # Exploit mode still blocks infinite-mint exploits on official CAs!
            mint_blocked = await evaluate_alert(
                alert, cfg, state,
                ca_cache=cache, quote_fn=quote,
                supply_fn=AsyncMock(return_value="무한 발행(totalSupply) 의심 (+900.00% 급증)"),
                cex_fn=checks["cex_fn"],
            )
            self.assertFalse(mint_blocked.ok)
            self.assertIn("무한 발행", mint_blocked.reason)

            # Healthy supply exploit fast-track passes without sell_quote.
            result = await evaluate_alert(alert, cfg, state, **checks)
            self.assertTrue(result.ok, result.reason)
            self.assertTrue(result.exploit_mode)
            self.assertEqual(result.buy_gas_usd, 15.63)
            self.assertIsNone(result.sell_quote)
            supply_ok.assert_awaited_once()

    async def test_ca_cache_fails_closed_when_unready_and_retains_healthy_sources(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        empty_cache = VerifiedCaCache()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", require_verified_ca=True, state_file=Path(tmp) / "state.json")
            state = RiskState(cfg.state_file)
            blocked = await evaluate_alert(alert, cfg, state, ca_cache=empty_cache)
            self.assertFalse(blocked.ok)
            self.assertIn("미준비", blocked.reason)

        # Partial refresh keeps healthy sources intact & filters Gate delisted tokens.
        cache = VerifiedCaCache(chain_ids=(56,), source_ttl_sec=10)
        lifi_token = (56, "0x" + "11" * 20)
        gate_token = (56, "0x" + "22" * 20)
        cache._by_source["LIFI"] = {lifi_token: {"TOK1"}}
        cache._source_updated["LIFI"] = 100.0

        def partial_transport(req: httpx.Request):
            if "api.gateio.ws" in str(req.url):
                return httpx.Response(200, json=[
                    {"currency": "OKTOK", "delisted": False, "chains": [{"name": "BSC", "addr": "0x" + "22" * 20}]},
                    {"currency": "DEAD", "delisted": True, "chains": [{"name": "BSC", "addr": "0x" + "33" * 20}]},
                ])
            return httpx.Response(503)

        with patch("scripts.auto_swap.ca_cache.time") as clock:
            clock.monotonic.return_value = 105.0
            async with httpx.AsyncClient(transport=httpx.MockTransport(partial_transport)) as client:
                await cache.refresh_once(client)
            self.assertTrue(cache.is_verified(*lifi_token))
            self.assertTrue(cache.is_verified(*gate_token))
            clock.monotonic.return_value = 111.0
            self.assertFalse(cache.is_verified(*lifi_token))
            self.assertTrue(cache.is_verified(*gate_token))
            self.assertTrue(cache.is_ready())
            self.assertEqual(cache.preferred_venues(*gate_token), {"Gate": "OKTOK"})
            self.assertFalse(cache.is_verified(56, "0x" + "33" * 20))
            self.assertTrue(cache.matches_symbol(*gate_token, "OKTOK"))
            self.assertFalse(cache.matches_symbol(*gate_token, "BTC"))

    async def test_liquidity_uses_largest_same_chain_pool_and_fails_closed(self):
        pairs = [
            {"chainId": "ethereum", "liquidity": {"usd": 100000}},
            {"chainId": "bsc", "liquidity": {"usd": "3078"}},
            {"chainId": "bsc", "liquidity": {"usd": 2000}},
        ]
        responses = iter([httpx.Response(200, json={"pairs": pairs}), httpx.Response(503)])
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(responses))) as client:
            self.assertEqual(await check_pool_liquidity(client, 56, "0xabc", 20000),
                             ("풀 유동성 부족 ($3,078 < $20,000)", 3078.0))
            reason, liquidity = await check_pool_liquidity(client, 56, "0xabc", 20000)
            self.assertIn("유동성 조회 실패", reason)
            self.assertIsNone(liquidity)

    async def test_cex_selects_best_valid_bid_and_rejects_outlier_collision(self):
        def ticker(request):
            if request.url.host == "api.kucoin.com":
                return httpx.Response(200, json={"data": {"bestBid": "1.25"}})
            if request.url.host == "www.okx.com":
                return httpx.Response(200, json={"data": [{"bidPx": "1.10"}]})
            if request.url.host == "api.mexc.com":
                return httpx.Response(200, json={"bidPrice": "Infinity"})
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(ticker)) as client:
            self.assertEqual(await check_cex_reference(client, "ace", 1.0, 25), (None, "KuCoin", 1.25, 25.0))
            reason, *reference = await check_cex_reference(client, "ace", 1.0, 26)
            self.assertIn("할인율 부족", reason)
            self.assertEqual(reference, ["KuCoin", 1.25, 25.0])

        # Single-venue 100x colliding ticker / frozen book is rejected.
        def outlier_feeds(req: httpx.Request):
            if "binance" in str(req.url):
                return httpx.Response(200, json=[{"symbol": "COLLIDEUSDT", "bidPrice": "0.05"}])
            if "okx" in str(req.url):
                return httpx.Response(200, json={"data": [{"instId": "COLLIDE-USDT", "bidPx": "0.06"}]})
            if "mexc" in str(req.url):
                return httpx.Response(200, json=[{"symbol": "COLLIDEUSDT", "bidPrice": "5.00"}])
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(outlier_feeds)) as client:
            cache = CexPriceCache(client=client)
            await cache.refresh_once()
        self.assertEqual(cache.get_best_bid("COLLIDE"), ("OKX", 0.06))
        # Expired cache (>15s) returns None
        cache.updated_at = time.time() - 20.0
        self.assertFalse(cache.is_fresh(15.0))
        self.assertIsNone(cache.get_best_bid("COLLIDE", max_age_sec=15.0))

    def test_two_venue_outlier_and_strict_preferred_bid(self):
        bids = {"Gate": 1.0, "MEXC": 100.0}
        self.assertEqual(select_reference_bid(bids), ("Gate", 1.0))
        self.assertIsNone(select_reference_bid(bids, preferred_venues={"KuCoin"}, strict_preferred=True))

    def test_weeth_reference_uses_median_or_lower_bid_on_wide_spread(self):
        bids = {"Bitget": 2567.85, "Gate": 1822.24, "MEXC": 1308.0}
        self.assertEqual(select_reference_bid(bids), ("Gate", 1822.24))
        del bids["MEXC"]
        self.assertEqual(select_reference_bid(bids), ("Gate", 1822.24))

    async def test_cache_excludes_zero_volume_and_halted_bitget_markets(self):
        weeth = {"symbol": "WEETHUSDT", "bidPr": "2567.85", "usdtVolume": "0"}
        active = {"symbol": "ETHUSDT", "bidPr": "1900", "usdtVolume": "50000"}
        weeth_status = {"symbol": "WEETHUSDT", "status": "online"}
        symbols = Mock(return_value={"data": [weeth_status, {"symbol": "ETHUSDT", "status": "online"}]})

        def tickers(req):
            if req.url.path == "/api/v2/spot/public/symbols":
                return httpx.Response(200, json=symbols())
            if req.url.path == "/api/v2/spot/market/tickers":
                return httpx.Response(200, json={"data": [weeth, active]})
            if req.url.host == "api.gateio.ws":
                return httpx.Response(200, json=[{"currency_pair": "WEETH_USDT", "highest_bid": "1822.24",
                                                  "quote_volume": "80000"}])
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(tickers)) as client:
            cache = CexPriceCache(client=client, min_volume_usd=50000.0)
            with patch("scripts.auto_swap.cex_cache.time") as clock:
                clock.time.return_value = clock.monotonic.return_value = 100
                await cache.refresh_once()
                self.assertEqual(cache.venue_bids["WEETH"], {"Gate": 1822.24})
                self.assertEqual(cache.get_best_bid("ETH"), ("Bitget", 1900.0))

                weeth["usdtVolume"] = "90000"
                await cache.refresh_once()
                self.assertIn("Bitget", cache.venue_bids["WEETH"])
                symbols.assert_called_once()

                clock.time.return_value = clock.monotonic.return_value = 700
                weeth_status["status"] = "halt"
                active["usdtVolume"] = "0"
                await cache.refresh_once()
                self.assertEqual(cache.venue_bids["WEETH"], {"Gate": 1822.24})
                self.assertIsNone(cache.get_best_bid("ETH"))

    async def test_live_bid_requires_finite_24h_quote_volume(self):
        for venue, path, wrap_row, bid, volume in (
            ("Binance", "/api/v3/ticker/24hr", dict, "bidPrice", "quoteVolume"),
            ("OKX", "/api/v5/market/ticker", lambda r: {"data": [r]}, "bidPx", "volCcy24h"),
            ("Bybit", "/v5/market/tickers", lambda r: {"result": {"list": [r]}}, "bid1Price", "turnover24h"),
            ("Gate", "/api/v4/spot/tickers", lambda r: [r], "highest_bid", "quote_volume"),
            ("MEXC", "/api/v3/ticker/24hr", dict, "bidPrice", "quoteVolume"),
            ("Bitget", "/api/v2/spot/market/ticker", lambda r: {"data": [r]}, "bidPr", "usdtVolume"),
            ("KuCoin", "/api/v1/market/stats", lambda r: {"data": r}, "buy", "volValue"),
        ):
            row = {bid: "1.5"}

            def ticker(req):
                if req.url.path == "/api/v2/spot/public/symbols":
                    return httpx.Response(200, json={"data": [{"symbol": "ACEUSDT", "status": "online"}]})
                if req.url.path == path:
                    return httpx.Response(200, json=wrap_row(row))
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(ticker)) as client:
                for value in (None, "0", "49999", "NaN", "Infinity", "50000"):
                    with self.subTest(venue=venue, volume=value):
                        if value is not None:
                            row[volume] = value
                        result = await guardrails._fetch_best_bid(
                            client, "ACE", {venue}, strict_preferred=True, min_volume_usd=50000.0,
                        )
                        self.assertEqual(result, (venue, 1.5) if value == "50000" else None)

    async def test_cex_refresh_does_not_extend_failed_venues_ttl(self):
        def tickers(req):
            if req.url.host == "api.gateio.ws" and clock.monotonic() == 100:
                return httpx.Response(200, json=[{"currency_pair": "ACE_USDT", "highest_bid": "1.2"}])
            if req.url.host == "api.mexc.com":
                return httpx.Response(200, json=[{"symbol": "ACEUSDT", "bidPrice": "1.0"}])
            return httpx.Response(503)

        with patch("scripts.auto_swap.cex_cache.time") as clock:
            async with httpx.AsyncClient(transport=httpx.MockTransport(tickers)) as client:
                cache = CexPriceCache(client=client)
                clock.monotonic.return_value = clock.time.return_value = 100
                await cache.refresh_once()
                self.assertEqual(cache.get_best_bid("ACE"), ("Gate", 1.2))
                clock.monotonic.return_value = clock.time.return_value = 116
                await cache.refresh_once()
                self.assertTrue(cache.is_fresh(15))
                self.assertEqual(cache.get_best_bid("ACE", max_age_sec=15), ("MEXC", 1.0))

    async def test_live_cex_comparison_fails_closed_when_token_decimals_are_unknown(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        buy = fake_quote(str(100 * 10**18))
        buy["action"] = {"toToken": {"address": alert.token_ca}}
        quote = AsyncMock(return_value=buy)
        client = AsyncMock()
        cfg = BotConfig(1, "x", require_verified_ca=False)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(guardrails._DECIMALS_CACHE, clear=True), \
             patch.object(guardrails, "_rpc_call", side_effect=TimeoutError("decimals unavailable")) as rpc:
            result = await evaluate_alert(
                alert, cfg, RiskState(Path(tmp) / "state.json"), http_client=client, quote_fn=quote,
                supply_fn=AsyncMock(return_value=None), liquidity_fn=AsyncMock(return_value=(None, 50_000)),
                cex_fn=None,
            )
        rpc.assert_awaited_once_with(client, cfg.read_rpc(56), "eth_call",
                                     [{"to": alert.token_ca, "data": "0x313ce567"}, "latest"])
        self.assertFalse(result.ok)
        self.assertIn("decimals", result.reason)
        client.get.assert_not_awaited()
        quote.assert_awaited_once()

    async def test_supply_inflation_fails_closed_on_pruned_rpc(self):
        async def fake_rpc(_client, _rpc, method, params):
            if method == "eth_blockNumber":
                return hex(50_000_000)
            if method == "eth_call" and params[1] == "latest":
                return hex(10**27)
            raise RuntimeError("missing trie node")

        with tempfile.TemporaryDirectory() as tmp:
            state = RiskState(Path(tmp) / "state.json")
            with patch("scripts.auto_swap.guardrails._rpc_call", side_effect=fake_rpc):
                err = await check_supply_inflation(None, 56, "0x" + "ab" * 20, 1.0, state)
            self.assertIsNotNone(err)
            self.assertIn("기준선 조회 불가", err)
            self.assertEqual(state.data["supplies"], {})

    async def test_preflight_stages_overlap_and_use_quote_token_decimals(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        buy_started, sell_started = asyncio.Event(), asyncio.Event()
        supply_started, liquidity_started, cex_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def supply(*_):
            supply_started.set()
            await buy_started.wait()

        async def liquidity(*_):
            liquidity_started.set()
            await buy_started.wait()
            return None, 20000.0

        async def quote(_client, _chain, from_token, *_):
            if from_token == alert.token_ca:
                sell_started.set()
                await cex_started.wait()
                return fake_quote(str(46 * 10**18))
            buy_started.set()
            await supply_started.wait()
            await liquidity_started.wait()
            return {**fake_quote(str(100 * 10**6)), "action": {"toToken": {"decimals": 6}}}

        async def reference(_client, symbol, dex_buy_price_usd, min_premium_pct):
            cex_started.set()
            await sell_started.wait()
            self.assertEqual((symbol, dex_buy_price_usd, min_premium_pct), ("ACE", 0.5, 10.0))
            return None, "Binance", 0.75, 50.0

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", require_verified_ca=False, state_file=Path(tmp) / "state.json")
            result = await asyncio.wait_for(evaluate_alert(
                alert, cfg, RiskState(cfg.state_file), quote_fn=quote, supply_fn=supply,
                liquidity_fn=liquidity, cex_fn=reference,
            ), timeout=3.0)
            self.assertTrue(result.ok, result.reason)

    async def test_lifi_quote_validation_and_strict_gas(self):
        valid = {
            "action": {
                "fromChainId": 56, "toChainId": 56,
                "fromAmount": "123",
                "fromToken": {"address": "0x" + "11" * 20},
                "toToken": {"address": "0x" + "22" * 20},
                "toAddress": "0x" + "aa" * 20,
            },
            "estimate": {"toAmountMin": "100", "approvalAddress": LIFI_DIAMOND, "gasCosts": []},
            "transactionRequest": {"to": LIFI_DIAMOND, "chainId": 56, "data": "0x1234", "value": "0x0"},
        }
        expected = dict(
            from_chain_id=56, to_chain_id=56, expected_from_amount="123",
            from_token="0x" + "11" * 20, to_token="0x" + "22" * 20, wallet_address="0x" + "aa" * 20,
        )
        validate_lifi_quote(valid, **expected)
        without_action = valid.copy()
        del without_action["action"]
        with self.assertRaisesRegex(RuntimeError, "action"):
            validate_lifi_quote(without_action, **expected)
        wrong_amount = {**valid, "action": {**valid["action"], "fromAmount": "124"}}
        with self.assertRaisesRegex(RuntimeError, "fromAmount"):
            validate_lifi_quote(wrong_amount, **expected)
        bad_to = {**valid, "action": {**valid["action"], "toAddress": "0x" + "ff" * 20}}
        with self.assertRaises(RuntimeError):
            validate_lifi_quote(bad_to, **expected)
        # Missing gasCosts fails closed by default
        with self.assertRaises(ValueError):
            estimate_gas_usd(valid)


class DirectRouterTests(unittest.TestCase):
    target = "0x" + "11" * 20
    recipient = "0x" + "22" * 20
    pool = "0x" + "33" * 20
    wrap_pool = "0x" + "44" * 20

    def _make_w3(self, chain, proto, quote, canonical_pool=None):
        w3 = Mock()
        canonical = self.pool if canonical_pool is None else canonical_pool

        def contract_factory(address, abi):
            addr_lc = address.lower()
            c = Mock()
            if addr_lc == self.pool:
                c.functions.token0.return_value.call.return_value = self.target
                c.functions.token1.return_value.call.return_value = quote
                c.functions.fee.return_value.call.return_value = 3000
            else:
                c.functions.getPair.return_value.call.return_value = canonical

                def fake_get_pool(a, b, fee):
                    m = Mock()
                    if self.target in (a.lower(), b.lower()):
                        m.call.return_value = canonical
                    else:
                        m.call.return_value = self.wrap_pool if fee == 500 else "0x" + "00" * 20
                    return m

                c.functions.getPool.side_effect = fake_get_pool
            return c

        w3.eth.contract.side_effect = contract_factory

        def eth_call(tx):
            if tx["to"].lower() == self.wrap_pool and tx["data"] == "0x1a686502":
                return encode(["uint128"], [500_000])
            raise AssertionError(f"Unexpected eth_call: {tx}")

        w3.eth.call.side_effect = eth_call
        return w3

    def build(self, chain, dex, proto, pay, quote, min_out=999, canonical_pool=None):
        w3 = self._make_w3(chain, proto, quote, canonical_pool=canonical_pool)
        with patch.dict(direct_router._pool_tokens, clear=True), \
             patch.dict(direct_router._pool_fees, clear=True), \
             patch.dict(direct_router._verified_pools, clear=True), \
             patch.dict(direct_router._wrap_fee_cache, clear=True):
            tx = direct_router.build_direct_buy_tx(
                w3, chain, f"dex:{dex}:{proto}:chain", self.pool,
                pay, self.target, 123, self.recipient, min_amount_out=min_out,
            )
        if proto == "v4":
            w3.eth.contract.assert_not_called()
        return tx

    @patch("scripts.auto_swap.direct_router.time.time", return_value=1000)
    def test_bsc_v2_paths_enforce_min_out(self, _clock):
        pay = "0x55d398326f99059ff775485246999027b3197955"
        wrapped = direct_router.WRAPPED_NATIVE[56]
        for quote, path in [(pay, (pay, self.target)), (wrapped, (pay, wrapped, self.target))]:
            with self.subTest(quote=quote):
                tx = self.build(56, "pancakeswap", "v2", pay, quote, min_out=777)
                self.assertEqual(tx["to"], direct_router.DIRECT_ROUTERS[56, "v2"])
                self.assertEqual(tx["data"][:10], "0x38ed1739")
                args = decode(["uint256", "uint256", "address[]", "address", "uint256"],
                              bytes.fromhex(tx["data"][10:]))
                self.assertEqual(args, (123, 777, path, self.recipient, 1120))

    @patch("scripts.auto_swap.direct_router.time.time", return_value=1000)
    def test_eth_v3_single_and_multihop_enforce_min_out(self, _clock):
        pay = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        wrapped = direct_router.WRAPPED_NATIVE[1]
        packed = bytes.fromhex(pay[2:] + "0001f4" + wrapped[2:] + "000bb8" + self.target[2:])
        for quote, selector, abi, expected in [
            (pay, "0x04e45aaf", "(address,address,uint24,address,uint256,uint256,uint160)",
             (pay, self.target, 3000, self.recipient, 123, 888, 0)),
            (wrapped, "0xb858183f", "(bytes,address,uint256,uint256)", (packed, self.recipient, 123, 888)),
        ]:
            with self.subTest(quote=quote):
                tx = self.build(1, "uniswap", "v3", pay, quote, min_out=888)
                self.assertEqual(tx["to"], direct_router.DIRECT_ROUTERS[1, "v3"])
                self.assertEqual(tx["data"][:10], "0x5ae401dc")
                deadline, calls = decode(["uint256", "bytes[]"], bytes.fromhex(tx["data"][10:]))
                self.assertEqual(deadline, 1120)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:4], bytes.fromhex(selector[2:]))
                self.assertEqual(decode([abi], calls[0][4:]), (expected,))

    def test_verified_pool_meta_skips_metadata_rpcs_and_enforces_quoted_min_out(self):
        pay = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        w3 = Mock()
        w3.eth.call.return_value = encode(["uint256"], [2000])
        with patch.dict(direct_router._pool_tokens, clear=True), \
             patch.dict(direct_router._pool_fees, clear=True), \
             patch.dict(direct_router._verified_pools, clear=True):
            tx = direct_router.build_direct_buy_tx(
                w3, 1, "dex:uniswap:v3:eth", self.pool, pay, self.target, 123, self.recipient,
                min_amount_out=888, pool_meta=(pay, self.target, 3000), max_slippage=0.02,
            )
        w3.eth.contract.assert_not_called()
        w3.eth.call.assert_called_once()
        quote_call = w3.eth.call.call_args.args[0]
        self.assertEqual(quote_call["to"].lower(), direct_router._QUOTER_V2[1].lower())
        self.assertEqual(quote_call["data"][:10], "0xc6a5026a")  # quoteExactInputSingle
        self.assertEqual(tx["minAmountOut"], "1960")
        _, calls = decode(["uint256", "bytes[]"], bytes.fromhex(tx["data"][10:]))
        args, = decode(["(address,address,uint24,address,uint256,uint256,uint160)"], calls[0][4:])
        self.assertEqual(args[5], 1960)

    def test_wrap_fee_retries_rpc_failure_and_picks_liquid_pool(self):
        pay = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        wrapped = direct_router.WRAPPED_NATIVE[1]
        empty_pool = "0x" + "55" * 20
        shallow_pool = "0x" + "66" * 20
        pools = {500: empty_pool, 3000: shallow_pool, 100: self.wrap_pool}
        liquidities = {empty_pool: 0, shallow_pool: 1000, self.wrap_pool: 500_000}
        w3 = Mock()
        get_pool = w3.eth.contract.return_value.functions.getPool

        def lookup(a, b, fee):
            return Mock(call=Mock(return_value=pools.get(fee, "0x" + "00" * 20)))

        get_pool.side_effect = lookup
        with patch.dict(direct_router._wrap_fee_cache, clear=True):
            w3.eth.call.side_effect = TimeoutError("liquidity RPC timeout")
            self.assertIsNone(direct_router._find_v3_wrap_fee(w3, 1, pay, wrapped))
            w3.eth.call.side_effect = lambda tx: encode(["uint128"], [liquidities[tx["to"].lower()]])
            self.assertEqual(direct_router._find_v3_wrap_fee(w3, 1, pay, wrapped), 100)

    def test_rejects_missing_min_out_wrong_dex_and_unverified_pool(self):
        pay = "0x55d398326f99059ff775485246999027b3197955"
        self.assertIsNone(self.build(56, "pancakeswap", "v2", pay, pay, min_out=1))
        self.assertIsNone(self.build(56, "uniswap", "v3", pay, pay, min_out=500))
        self.assertIsNone(self.build(56, "pancakeswap", "v2", pay, pay, min_out=500, canonical_pool="0x" + "99" * 20))
        self.assertIsNone(self.build(56, "uniswap", "v4", self.recipient, self.recipient, min_out=500))


class AsyncDirectRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for cache in (direct_router._pool_tokens, direct_router._pool_fees, direct_router._verified_pools,
                      direct_router._wrap_fee_cache, direct_router._gas_price_cache, direct_router._direct_decimals_cache):
            patcher = patch.dict(cache, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_buy_and_reverse_sell_calldata_and_rpc_counts(self):
        pay, target, pool, wallet = ("0x" + c * 40 for c in "1234")
        for chain, dex in ((56, "pancakeswap"), (1, "uniswap")):
            for proto in ("v2", "v3"):
                for multi in (False, True):
                    with self.subTest(chain=chain, proto=proto, multi=multi):
                        wrapped = direct_router.WRAPPED_NATIVE[chain]
                        quote = wrapped if multi else pay
                        path = [pay, wrapped, target] if multi else [pay, target]
                        fee = 3000 if proto == "v3" else None
                        meta = (target, quote, fee)
                        router = direct_router.DIRECT_ROUTERS[chain, proto]
                        requests = []
                        direct_router._gas_price_cache.clear()
                        direct_router._direct_decimals_cache.clear()

                        def rpc(req):
                            body = json.loads(req.content)
                            if body["method"] == "eth_gasPrice":
                                requests.append("gas")
                                result = hex(10**9)
                            else:
                                tx, block = body["params"]
                                self.assertEqual(block, "latest")
                                selector = tx["data"][:10]
                                requests.append(selector)
                                data = bytes.fromhex(tx["data"][10:])
                                if selector == "0x313ce567":
                                    self.assertEqual(tx["to"], target)
                                    raw = encode(["uint8"], [8])
                                elif proto == "v2":
                                    self.assertEqual(tx["to"].lower(), router)
                                    self.assertEqual(selector, "0xd06ca61f")
                                    amount, actual = decode(["uint256", "address[]"], data)
                                    self.assertEqual(list(actual), path if amount == 123 else path[::-1])
                                    raw = encode(["uint256[]"], [[amount] + ([1200] if multi else []) + [2000]])
                                else:
                                    self.assertEqual(tx["to"].lower(), direct_router._QUOTER_V2[chain].lower())
                                    if multi:
                                        self.assertEqual(selector, "0xcdca1753")
                                        packed, amount = decode(["bytes", "uint256"], data)
                                        expected = (pay[2:] + "0001f4" + wrapped[2:] + "000bb8" + target[2:]
                                                    if amount == 123 else
                                                    target[2:] + "000bb8" + wrapped[2:] + "0001f4" + pay[2:])
                                        self.assertEqual(packed.hex(), expected)
                                    else:
                                        self.assertEqual(selector, "0xc6a5026a")
                                        args, = decode(["(address,address,uint256,uint24,uint160)"], data)
                                        a, b, amount, tier, limit = args
                                        self.assertEqual((a, b), (pay, target) if amount == 123 else (target, pay))
                                        self.assertEqual((tier, limit), (fee, 0))
                                    raw = encode(["uint256"], [2000])
                                result = "0x" + raw.hex()
                            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

                        cache = Mock()
                        cache.get_best_bid.return_value = ("Gate", 700.0) if chain == 56 else None
                        tag = f"dex:{dex}:{proto}:chain"
                        with patch.object(direct_router.time, "time", return_value=1000), \
                             patch.object(direct_router, "_find_v3_wrap_fee_async", return_value=500), \
                             patch.object(direct_router, "_find_v3_wrap_fee", return_value=500):
                            async with httpx.AsyncClient(transport=httpx.MockTransport(rpc)) as client:
                                async def buy():
                                    return await direct_router.quote_direct_buy_async(
                                        client, "https://rpc.test", chain, tag, pool, pay, target, 123, wallet, 0.03,
                                        pool_meta=meta, verified_proto=f"{dex}:{proto}", cex_cache=cache,
                                    )

                                q = await buy()
                                self.assertIsNotNone(q)
                                self.assertEqual(len(requests), 3)
                                self.assertTrue(q["_direct"])
                                self.assertEqual(q["action"]["toToken"], {"address": target, "decimals": 8})
                                self.assertEqual(q["estimate"]["toAmount"], "2000")
                                self.assertEqual(q["estimate"]["toAmountMin"], "1940")
                                gas_limit = 280000 if proto == "v2" else 350000
                                gas = gas_limit * 1e-9 * (700 if chain == 56 else 2500)
                                self.assertEqual(q["estimate"]["gasCosts"], [{"amountUSD": f"{gas:.4f}"}])
                                cache.get_best_bid.assert_called_once_with("BNB" if chain == 56 else "ETH")
                                expected_tx = direct_router.build_direct_buy_tx(
                                    None, chain, tag, pool, pay, target, 123, wallet, 1940, pool_meta=meta,
                                )
                                self.assertEqual(q["transactionRequest"], dict(expected_tx, chainId=chain))
                                self.assertEqual(await buy(), q)
                                self.assertEqual(len(requests), 4)
                                sell = await direct_router.quote_direct_sell_async(
                                    client, "https://rpc.test", chain, q["_direct_meta"], target, pay, 1940, 0.03,
                                )
                                self.assertEqual(len(requests), 5)
                                self.assertEqual(sell, {"_direct": True, "estimate": {
                                    "toAmount": "2000", "toAmountMin": "1940"}})

    async def test_wrap_fee_retries_failures_and_caches_most_liquid_tier(self):
        pools = {500: "0x" + "11" * 20, 2500: "0x" + "22" * 20}
        lookup = AsyncMock(side_effect=lambda *args: pools.get(args[-1], direct_router._ZERO_ADDR))
        read = AsyncMock(side_effect=TimeoutError)
        args = (None, "rpc", 56, "pay", "wrapped")
        with patch.object(direct_router, "_factory_pool_async", lookup), patch.object(direct_router, "_read_word", read):
            self.assertIsNone(await direct_router._find_v3_wrap_fee_async(*args))
            self.assertFalse(direct_router._wrap_fee_cache)
            read.side_effect = lambda client, url, pool, selector, abi: 100 if pool == pools[2500] else 1
            self.assertEqual(await direct_router._find_v3_wrap_fee_async(*args), 2500)
            lookup.reset_mock()
            read.reset_mock()
            self.assertEqual(await direct_router._find_v3_wrap_fee_async(*args), 2500)
            lookup.assert_not_awaited()
            read.assert_not_awaited()


class WatcherRegressionTests(unittest.IsolatedAsyncioTestCase):
    pool = "0x" + "11" * 20
    pool_id = "0x" + "22" * 32
    token = "0x" + "33" * 20
    usdt = "0x55d398326f99059ff775485246999027b3197955"

    def setUp(self):
        self.alert = AsyncMock()
        self.watcher = SwapWatcher(BotConfig(1, "x", min_ws_quote_usd=2000), None, self.alert)
        cache = patch.dict(guardrails._HEAD_BLOCK_CACHE, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

    def sync(self, block, quote_reserve):
        data = encode(["uint112", "uint112"], [1000 * 10**18, quote_reserve * 10**18])
        return {"address": self.pool, "topics": [V2_SYNC_TOPIC], "blockNumber": hex(block), "data": "0x" + data.hex()}

    def swap(self, topic, block, sqrt_price, quote_volume, liquidity):
        address, topics = self.pool, [topic]
        types = ["int256", "int256", "uint160", "uint128", "int24"]
        words = [10**18, -quote_volume * 10**18, sqrt_price * 2**96, liquidity, 0]
        if topic == V4_SWAP_TOPIC:
            address, topics = V4_MANAGERS[56][0], [topic, self.pool_id]
            types.append("uint24")
            words.append(3000)
        return {"address": address, "topics": topics, "blockNumber": hex(block), "data": "0x" + encode(types, words).hex()}

    def resolved_target(self, proto):
        return self.token, "ACE", 0, proto, self.usdt, 0

    async def test_uptick_then_drop_in_same_block_emits_without_resolving_small_swap(self):
        with patch.object(ws_watcher, "resolve_target", return_value=self.resolved_target("pancakeswap:v2")) as resolve:
            await self.watcher.process(56, self.sync(100, 100_000), now=10)
            await self.watcher.process(56, self.sync(101, 101_000), now=11, dispatch_async=True)
            await asyncio.gather(*self.watcher._tasks)
            resolve.assert_not_called()
            await self.watcher.process(56, self.sync(101, 10_000), now=11.1)
        self.alert.assert_awaited_once()
        self.assertAlmostEqual(self.alert.await_args.args[0].change_pct, -90.0)

    async def test_same_block_recovery_cancels_debounced_dispatch(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def wait_for_recovery(_delay):
            started.set()
            await release.wait()

        with patch.object(ws_watcher, "resolve_target", return_value=self.resolved_target("pancakeswap:v2")), \
             patch("scripts.auto_swap.ws_watcher.asyncio.sleep", side_effect=wait_for_recovery) as delay:
            await self.watcher.process(56, self.sync(100, 100_000), now=10, dispatch_async=True)
            await self.watcher.process(56, self.sync(101, 100_000), now=11, dispatch_async=True)
            await self.watcher.process(56, self.sync(101, 10_000), now=11.01, dispatch_async=True)
            await asyncio.wait_for(started.wait(), timeout=0.5)
            state = self.watcher.pools[56, self.pool]
            pending = state.pending_alert
            self.assertIsNotNone(pending)
            delay.assert_awaited_once_with(0.15)
            await self.watcher.process(56, self.sync(101, 100_000), now=11.02, dispatch_async=True)
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
        self.assertTrue(pending.cancelled())
        self.assertFalse(state.triggered)
        self.alert.assert_not_awaited()

    async def test_v2_drain_uses_pre_dump_quote_reserve(self):
        with patch.object(ws_watcher, "resolve_target", return_value=self.resolved_target("pancakeswap:v2")):
            await self.watcher.process(56, self.sync(100, 100_000), now=10)
            await self.watcher.process(56, self.sync(101, 1000), now=11)
        self.alert.assert_awaited_once()
        self.assertAlmostEqual(self.alert.await_args.args[0].change_pct, -99.0)

    async def test_v4_dust_does_not_latch_before_large_dump(self):
        with patch.object(ws_watcher, "resolve_target", return_value=self.resolved_target("uniswap:v4")):
            await self.watcher.process(56, self.swap(V4_SWAP_TOPIC, 100, 10, 10, 500), now=10)
            await self.watcher.process(56, self.swap(V4_SWAP_TOPIC, 101, 2, 10, 500), now=11)
            self.alert.assert_not_awaited()
            self.assertFalse(self.watcher.pools[56, self.pool_id].triggered)
            await self.watcher.process(56, self.swap(V4_SWAP_TOPIC, 102, 1, 25_000, 500), now=12)
        self.alert.assert_awaited_once()

    async def test_zero_liquidity_drain_with_large_quote_volume_emits(self):
        for topic, proto in [(V3_SWAP_TOPIC, "uniswap:v3"), (V4_SWAP_TOPIC, "uniswap:v4")]:
            with self.subTest(proto=proto), patch.object(ws_watcher, "resolve_target", return_value=self.resolved_target(proto)):
                self.alert.reset_mock()
                await self.watcher.process(56, self.swap(topic, 100, 10, 10, 500), now=10)
                await self.watcher.process(56, self.swap(topic, 101, 1, 25_000, 0), now=11)
                self.alert.assert_awaited_once()
                self.assertAlmostEqual(self.alert.await_args.args[0].change_pct, -99.0)

    async def test_transient_factory_failure_backs_off_then_retries(self):
        factory = V2_FACTORIES[56]["pancakeswap"]
        factory_reads = 0

        async def pool_call(session, cfg, cid, address, data):
            nonlocal factory_reads
            if data == "0xc45a0155":
                factory_reads += 1
                if factory_reads == 1:
                    raise ws_watcher._TransientRpcError("factory timeout")
                return encode(["address"], [factory])
            if data.startswith("0xe6a43905") and address == factory.lower():
                return encode(["address"], [self.pool])
            if data == "0x95d89b41":
                return encode(["bytes32"], [b"ACE"])
            token = {"0x0dfe1681": self.token, "0xd21220a7": self.usdt}[data]
            return encode(["address"], [token])

        with patch.object(ws_watcher, "_pool_call", side_effect=pool_call) as rpc:
            await self.watcher.process(56, self.sync(100, 100_000), now=10)
            await self.watcher.process(56, self.sync(101, 10_000), now=11)
            state = self.watcher.pools[56, self.pool]
            retry_at = state.next_resolve_at
            self.assertFalse(state.resolved)
            self.assertGreater(retry_at, 11)
            self.alert.assert_not_awaited()
            rpc.reset_mock()
            await self.watcher.process(56, self.sync(102, 10_000), now=(11 + retry_at) / 2)
            rpc.assert_not_called()
            await self.watcher.process(56, self.sync(103, 10_000), now=retry_at)
        self.assertEqual(factory_reads, 2)
        self.assertTrue(state.resolved)
        self.alert.assert_awaited_once()


class LedgerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = BotConfig(
            1, "x", dry_run=False, private_key="mock", state_file=Path(tmp.name) / "state.json",
            positions_file=Path(tmp.name) / "positions.json",
        )
        self.state = RiskState(self.cfg.state_file)
        self.store = PositionStore(self.cfg.positions_file)
        self.tx_hash = "0x" + "bc" * 32
        self.pos = Position(
            id="first", symbol="ACE", chain_id=1, token_ca="0x" + "11" * 20,
            pay_token="0x" + "22" * 20, pay_decimals=6, cost_usd=50, remaining_cost_usd=50,
            opened_at=1000, bought_atomic=1000, remaining_atomic=1000, buy_tx_hash=self.tx_hash,
        )

    async def test_inflight_buy_skipped_and_settlement_and_position_are_idempotent(self):
        pos = self.pos
        self.state.register_pending_tx(self.tx_hash, pos.chain_id, pos.token_ca, 50)
        self.state.mark_inflight(self.tx_hash)
        with patch.object(bot, "check_pending_tx") as check:
            await bot.reconcile_pending_txs(self.cfg, self.state, self.store, AsyncMock())
        check.assert_not_awaited()
        self.assertTrue(self.state.has_pending_buy(pos.chain_id, pos.token_ca))
        self.state.unmark_inflight(self.tx_hash)
        self.assertIsNotNone(self.state.settle_pending_tx(self.tx_hash, True))
        self.assertIsNone(self.state.settle_pending_tx(self.tx_hash, True))
        self.assertTrue(bot._finalize_buy_position(self.store, pos))
        self.assertFalse(bot._finalize_buy_position(self.store, replace(pos, id="duplicate")))
        self.assertEqual(self.state.data["trades"], 1)
        self.assertEqual(self.state.data["spent_usdc"], 50)
        self.assertEqual(self.store.open_positions(), [pos])

    async def test_pending_sell_blocks_stop_loss_and_manual_sell(self):
        pos = self.pos
        self.store.add(pos)
        self.state.register_pending_tx("0x" + "dd" * 32, 1, pos.token_ca, 0, side="sell", meta={"pos_id": pos.id})
        tg = AsyncMock()
        with patch.object(bot, "quote_position_value", return_value=(1000, 1, None)) as quote, \
             patch.object(bot, "sell_position") as sell:
            await bot._poll_position(pos, self.cfg, self.store, self.state, None)
            await bot.handle_saved_command("/sell ACE 100", self.cfg, self.store, tg, self.state)
        quote.assert_not_awaited()
        sell.assert_not_awaited()
        self.assertIn("미확정 매도", tg.send_message.await_args.args[1])

    async def test_bridge_receipt_backfills_only_this_positions_allocation(self):
        bridge = replace(self.pos, cross_chain=True, from_chain_id=56, manual_only=True,
                         bought_atomic=0, remaining_atomic=0)
        other = replace(self.pos, id="other", bought_atomic=4200, remaining_atomic=4200)
        self.store.add(bridge)
        self.store.add(other)
        self.assertEqual(executor._effective_position_balance(5000, bridge), 0)
        allocated = self.store.allocated_atomic_for_token(1, bridge.token_ca, exclude_pos_id=bridge.id)
        self.assertEqual(allocated, 4200)
        with patch.object(bot, "check_bridge_status_detail", return_value={"status": "DONE", "received_amount": 900}) as status, \
             patch.object(bot, "quote_position_value", return_value=(800, 50, None)) as quote:
            await bot._poll_position(bridge, self.cfg, self.store, self.state, None)
        status.assert_awaited_once_with(None, self.tx_hash, 56, 1)
        quote.assert_awaited_once_with(bridge, self.cfg, other_allocated_atomic=4200)
        saved = PositionStore(self.cfg.positions_file).positions[bridge.id]
        self.assertEqual((saved.bridge_status, saved.bought_atomic, saved.remaining_atomic), ("DONE", 900, 900))
        self.assertEqual(executor._effective_position_balance(5000, saved, other_allocated_atomic=allocated), 800)

    def test_flashbots_drop_releases_nonce_and_restart_respects_persisted_pending(self):
        wallet = "0x" + "aa" * 20
        coordinator = executor._TX_COORDINATOR
        self.addCleanup(coordinator.reset)
        w3 = Mock()
        w3.eth.get_transaction_receipt.return_value = None
        w3.eth.get_transaction_count.return_value = 7
        for n, relay_status in enumerate(("FAILED", "CANCELLED"), 1):
            with self.subTest(status=relay_status):
                tx_hash = "0x" + f"{n:064x}"
                meta = {"nonce": 7, "wallet": wallet, "tx_rpc": "https://rpc.flashbots.net/fast"}
                self.state.register_pending_tx(tx_hash, 1, self.pos.token_ca, 50, meta=meta)
                coordinator.reset()
                state = RiskState(self.cfg.state_file)
                pending = state.pending_nonces(wallet, 1)
                self.assertEqual(coordinator.next_nonce(w3, wallet, 1, pending_nonces=pending), 8)
                coordinator.advance_nonce(wallet, 1, 7)
                rec, = state.pending_txs()
                response = Mock()
                response.json.return_value = {"status": relay_status}
                with patch.object(executor, "_web3", return_value=w3), \
                     patch.object(executor.httpx, "get", return_value=response) as protect:
                    result = executor._check_pending_tx_sync(rec, self.cfg, defer_nonce_reset=True)
                    self.assertEqual(result, {"state": "dropped", "reason": relay_status})
                    self.assertEqual(coordinator.next_nonce(w3, wallet, 1), 8)
                    self.assertTrue(bot._settle_dropped_tx(rec, self.cfg, state))
                    w3.eth.get_transaction_count.assert_called_with(wallet, "latest")
                protect.assert_called_once_with(f"https://protect.flashbots.net/tx/{tx_hash}", timeout=5.0)
                self.assertEqual(state.pending_txs(), [])
                self.assertEqual(coordinator.next_nonce(w3, wallet, 1), 7)
                self.state = state

    async def test_old_pending_buy_keeps_budget_reserved_during_rpc_outage(self):
        cfg = replace(self.cfg, max_daily_usdc=50)
        self.state.register_pending_tx(self.tx_hash, 1, self.pos.token_ca, 50, now=time.time() - 1801)
        with patch.dict(bot._PENDING_WARNED_AT, clear=True), \
             patch.object(bot, "check_pending_tx", return_value={"state": "rpc_error"}) as check, \
             patch.object(bot, "send_alert") as warning:
            await bot.reconcile_pending_txs(cfg, self.state, self.store, AsyncMock())
        check.assert_awaited_once()
        warning.assert_awaited_once()
        restored = RiskState(cfg.state_file)
        self.assertTrue(restored.has_pending_buy(1, self.pos.token_ca))
        self.assertIn("한도", restored.check_limits(1, "0x" + "33" * 20, cfg))
        self.assertEqual(restored.data["trades"], 0)

    def test_corrupt_position_row_backed_up_and_valid_position_kept(self):
        good = asdict(self.pos)
        rows = {self.pos.id: good, "bad": {**good, "id": "bad", "remaining_atomic": "invalid"}}
        path = self.cfg.positions_file
        original = json.dumps(rows).encode()
        path.write_bytes(original)
        restored = PositionStore(path)
        self.assertTrue(restored.load_error)
        self.assertEqual(restored.open_positions(), [self.pos])
        backup, = path.parent.glob(f"{path.name}.corrupt.*")
        self.assertEqual(backup.read_bytes(), original)

    def test_partial_sale_exhausting_remaining_amount_closes_position(self):
        pos = self.pos
        self.store.add(pos)
        self.store.record_partial_sale(pos.id, 0.5, sold_atomic=pos.remaining_atomic)
        restored = PositionStore(self.cfg.positions_file)
        self.assertEqual(restored.positions[pos.id].remaining_atomic, 0)
        self.assertTrue(restored.positions[pos.id].closed)
        self.assertEqual(restored.open_positions(), [])


class ExecutionAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        executor._TX_COORDINATOR.reset()

    async def test_execution_reports_and_logs_include_cex_reference(self):
        alert = parse_ingchat_spike_message(REAL_ACE_MSG)[0]
        guard = GuardrailResult(True, "ok", cex_venue="Gate", cex_price=1822.24, cex_premium_pct=13.7)
        reference = " · CEX Gate $1822.240000 (+13.7%)"
        for result in (
            executor.ExecutionResult(False, True, "DRY-RUN"),
            executor.ExecutionResult(False, False, "PENDING", pending=True),
            executor.ExecutionResult(True, False, "EXECUTED", received_token_atomic=100),
            executor.ExecutionResult(False, False, "FAILED"),
        ):
            with self.subTest(status=result.status), tempfile.TemporaryDirectory() as tmp:
                cfg = BotConfig(1, "x", dry_run=result.dry_run)
                state = RiskState(Path(tmp) / "state.json")
                positions = PositionStore(Path(tmp) / "positions.json")
                with patch.object(bot, "evaluate_alert", AsyncMock(return_value=guard)), \
                     patch.object(bot, "execute_swap", AsyncMock(return_value=result)), \
                     patch.object(bot, "_schedule_refuel"), patch.object(bot, "send_alert", new_callable=AsyncMock) as send, \
                     self.assertLogs(bot.log, level="INFO") as logs:
                    await bot.evaluate_and_execute_alert(alert, cfg, state, positions, None, AsyncMock(), None)
                send.assert_awaited_once()
                self.assertIn(reference, send.await_args.args[0])
                self.assertTrue(any(reference in line for line in logs.output))

    async def test_ws_watcher_blocks_spoofed_pool_and_flashloan_intrablock_swing(self):
        fake_pool = "0x" + "de" * 20
        verified_token = "0xc27a719105a987b4c34116223cae8bd8f4b5def4"
        usdt_bsc = "0x55d398326f99059ff775485246999027b3197955"

        # Fake session where pool reports an unknown factory address.
        class FakeResp:
            def __init__(self, result):
                self._result = result
            def raise_for_status(self):
                pass
            async def json(self):
                return {"result": self._result}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                pass

        class FakeSession:
            def post(self, _url, json, timeout=8):
                sel = json["params"][0]["data"][:10]
                if sel == "0x0dfe1681":
                    return FakeResp("0x" + verified_token[2:].rjust(64, "0"))
                if sel == "0xd21220a7":
                    return FakeResp("0x" + usdt_bsc[2:].rjust(64, "0"))
                if sel == "0xc45a0155":  # factory() returns attacker contract
                    return FakeResp("0x" + ("fe" * 20).rjust(64, "0"))
                return FakeResp("0x" + "00" * 32)

        cfg = BotConfig(tg_api_id=1, tg_api_hash="x")
        resolved = await resolve_target(FakeSession(), cfg, 56, fake_pool, v4=False, topic=V3_SWAP_TOPIC)
        self.assertIsNone(resolved)

        # Intra-block flash-loan drop (same blockNumber) must not fire alert!
        emitted = []
        watcher = SwapWatcher(cfg, session=None, on_alert=AsyncMock(side_effect=emitted.append))
        with patch("scripts.auto_swap.ws_watcher.resolve_target", AsyncMock(return_value=(verified_token, "ACE", 0, "uniswap:v3"))):
            def ev(sqrt_x96, blk):
                return {
                    "address": fake_pool,
                    "topics": [V3_SWAP_TOPIC],
                    "data": "0x" + f"{0:064x}{0:064x}{sqrt_x96:064x}{1000:064x}",
                    "blockNumber": hex(blk),
                }
            await watcher.process(56, ev(10 * 2**96, 100), now=10.0)
            await watcher.process(56, ev(1 * 2**96, 100), now=10.1)  # Same block -> ignored
            self.assertEqual(emitted, [])
            await watcher.process(56, ev(1 * 2**96, 101), now=12.0)  # Next block -> fires
            self.assertEqual(len(emitted), 1)

    async def test_post_send_timeout_records_pending_prevents_duplicate_and_reconciles(self):
        alert = SpikeAlert(
            symbol="ACE", change_pct=-80.0, window="1min", dex_tag="dex:pancakeswap:v2:bsc",
            chain_slug="bsc", chain_id=56, reported_price=0.1, token_ca="0x" + "44" * 20, pool_id=None,
        )
        broadcasts = []
        w3 = Mock()
        w3.eth.gas_price = 3 * 10**9
        w3.eth.get_balance.return_value = 10**18
        w3.eth.get_transaction_count.return_value = 7
        token_c = w3.eth.contract.return_value
        token_c.functions.balanceOf.return_value.call.return_value = 500 * 10**18
        token_c.functions.allowance.return_value.call.return_value = 500 * 10**18
        w3.eth.call.return_value = b""
        tx_bytes = bytes.fromhex("ab" * 32)
        w3.eth.send_raw_transaction.side_effect = lambda raw: (broadcasts.append(raw), tx_bytes)[1]
        w3.eth.wait_for_transaction_receipt.side_effect = TimeExhausted("timed out")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                tg_api_id=1, tg_api_hash="x", dry_run=False, private_key="mock",
                direct_router_enabled=False,
                state_file=Path(tmp) / "state.json",
                positions_file=Path(tmp) / "pos.json",
                trade_log=Path(tmp) / "trades.jsonl",
            )
            state = RiskState(cfg.state_file)
            positions = PositionStore(cfg.positions_file)
            acct = mock_account()
            tg_client = AsyncMock()
            guard_ok = GuardrailResult(True, "ok", buy_quote=fake_quote(str(100 * 10**18)), roundtrip_ratio=0.95, buy_gas_usd=0.2)

            with patch("scripts.auto_swap.executor._web3", return_value=w3), \
                 patch("scripts.auto_swap.executor.Account.from_key", return_value=acct), \
                 patch.object(bot, "_schedule_refuel"), \
                 patch("scripts.auto_swap.bot.evaluate_alert", AsyncMock(return_value=guard_ok)):
                await bot.evaluate_and_execute_alert(alert, cfg, state, positions, None, tg_client, None, notify=False)
                # Pending tx recorded; second feed alert is blocked!
                self.assertEqual(len(broadcasts), 1)
                self.assertEqual(len(state.pending_txs()), 1)
                self.assertTrue(state.has_pending_buy(56, alert.token_ca))
                await bot.evaluate_and_execute_alert(alert, cfg, state, positions, None, tg_client, None, notify=False)
                self.assertEqual(len(broadcasts), 1)  # Duplicate buy blocked!

                # Now simulate restart reconciliation where receipt confirms with Transfer log
                transfer_topic = Web3.keccak(text="Transfer(address,address,uint256)")
                rcpt = SimpleNamespace(
                    status=1,
                    logs=[{
                        "address": alert.token_ca,
                        "topics": [transfer_topic, b"\x00" * 32, b"\x00" * 12 + bytes.fromhex("aa" * 20)],
                        "data": (123456).to_bytes(32, "big"),
                    }],
                )
                w3.eth.get_transaction_receipt.return_value = rcpt
                await bot.reconcile_pending_txs(cfg, state, positions, tg_client)

            self.assertEqual(len(state.pending_txs()), 0)
            self.assertEqual(state.data["trades"], 1)
            self.assertEqual(len(positions.open_positions()), 1)
            self.assertEqual(positions.open_positions()[0].bought_atomic, 123456)

    def test_concurrent_buy_and_sell_share_chain_nonce_lock(self):
        nonces_used = []
        w3 = Mock()
        w3.eth.gas_price = 3 * 10**9
        w3.eth.get_balance.return_value = 10**18
        # Simulate lagging RPC / Flashbots private mempool always returning 42
        w3.eth.get_transaction_count.return_value = 42
        token_c = w3.eth.contract.return_value
        token_c.functions.balanceOf.return_value.call.return_value = 10**24
        token_c.functions.allowance.return_value.call.return_value = 10**24
        w3.eth.call.return_value = b""
        w3.eth.send_raw_transaction.return_value = bytes.fromhex("12" * 32)
        w3.eth.wait_for_transaction_receipt.return_value = SimpleNamespace(status=1, logs=[])

        acct = mock_account()
        def capture_sign(tx):
            nonces_used.append(tx["nonce"])
            return SimpleNamespace(raw_transaction=b"\x01")
        acct.sign_transaction.side_effect = capture_sign

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(tg_api_id=1, tg_api_hash="x", state_file=Path(tmp) / "s.json", tx_rpc_overrides={})
            executor._send_lifi_tx(w3, acct, 56, "0x" + "11" * 20, 100, fake_quote("100"), cfg)
            executor._send_lifi_tx(w3, acct, 56, "0x" + "22" * 20, 100, fake_quote("100"), cfg)
        self.assertEqual(nonces_used, [42, 43])

    def test_normal_cross_chain_enforces_gas_daily_limit_and_tx_value_cap(self):
        alert = SpikeAlert(
            symbol="ACE", change_pct=-60.0, window="1min", dex_tag="dex:uniswap:v3:base",
            chain_slug="base", chain_id=8453, reported_price=0.5, token_ca="0x" + "55" * 20, pool_id=None,
        )
        guard = GuardrailResult(True, "ok", buy_quote=fake_quote("100"), exploit_mode=False)
        w3_base = Mock()
        w3_base.eth.contract.return_value.functions.balanceOf.return_value.call.return_value = 0
        w3_base.eth.gas_price = 10**8
        w3_base.eth.get_balance.return_value = 0
        w3_bsc = Mock()
        acct = mock_account()

        with tempfile.TemporaryDirectory() as tmp:
            # 1) Daily limit exceeded by buy_usdc + refuel_gas_usd ($50 + $3 > $50)
            cfg = BotConfig(
                tg_api_id=1, tg_api_hash="x", dry_run=False, private_key="mock",
                buy_usdc=50.0, max_daily_usdc=50.0, max_gas_usd=20.0, refuel_gas_usd=3.0,
                state_file=Path(tmp) / "s.json", trade_log=Path(tmp) / "t.jsonl",
            )
            state = RiskState(cfg.state_file)
            with patch("scripts.auto_swap.executor._web3", side_effect=[w3_base, w3_bsc]), \
                 patch("scripts.auto_swap.executor.Account.from_key", return_value=acct):
                res = executor._execute_sync(alert, guard, cfg, state)
            self.assertFalse(res.executed)
            self.assertIn("한도 초과", res.status)

            # 2) Normal mode cross-chain gas > max_gas_usd blocked
            cfg2 = replace(cfg, max_daily_usdc=200.0)
            expensive = fake_quote(str(10 * 10**18), gas_usd=95.0)
            with patch("scripts.auto_swap.executor._web3", side_effect=[w3_base, w3_bsc]), \
                 patch("scripts.auto_swap.executor.Account.from_key", return_value=acct), \
                 patch("scripts.auto_swap.executor._quote_sync_wrapper", AsyncMock(return_value=expensive)):
                res2 = executor._execute_sync(alert, guard, cfg2, state)
            self.assertFalse(res2.executed)
            self.assertIn("가스비 초과", res2.status)

            # 3) Same-chain ERC-20 swap with non-zero tx.value rejected
            ok, status, *_ = executor._send_lifi_tx(
                w3_bsc, acct, 56, "0x" + "11" * 20, 100, fake_quote("100", value=hex(10**18)), cfg2,
            )
            self.assertFalse(ok)
            self.assertIn("tx.value", status)

    def test_eth_usdt_approve_resets_nonzero_allowance_to_zero_first(self):
        w3 = Mock()
        w3.eth.gas_price = 10 * 10**9
        w3.eth.get_balance.return_value = 10**18
        w3.eth.get_transaction_count.return_value = 5
        token_c = w3.eth.contract.return_value
        token_c.functions.balanceOf.return_value.call.return_value = 100 * 10**6
        token_c.functions.allowance.return_value.call.return_value = 10 * 10**6
        approve_amounts = []

        def fake_approve(spender, amount):
            approve_amounts.append(amount)
            m = Mock()
            m.build_transaction.return_value = {"to": "0xdac1", "nonce": 5}
            return m

        token_c.functions.approve.side_effect = fake_approve
        w3.eth.send_raw_transaction.return_value = bytes.fromhex("11" * 32)
        w3.eth.wait_for_transaction_receipt.return_value = SimpleNamespace(status=1, logs=[])
        w3.eth.call.return_value = b""

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(tg_api_id=1, tg_api_hash="x", state_file=Path(tmp) / "s.json", tx_rpc_overrides={})
            executor._send_lifi_tx(
                w3, mock_account(), 1, "0xdac17f958d2ee523a2206206994597c13d831ec7",
                50 * 10**6, fake_quote("100"), cfg,
            )
        self.assertEqual(approve_amounts, [0, 50 * 10**6])

    async def test_position_accounting_manual_sell_bridge_delay_corrupt_store_and_3pct_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                tg_api_id=1, tg_api_hash="x", dry_run=False, private_key="mock",
                sell_poll_sec=3, manual_poll_sec=3, auto_sell_enabled=False,
                state_file=Path(tmp) / "state.json",
                positions_file=Path(tmp) / "pos.json",
                trade_log=Path(tmp) / "trades.jsonl",
            )
            store = PositionStore(cfg.positions_file)
            pos = Position(
                id="1:0xabc:1", symbol="ACE", chain_id=1, token_ca="0x" + "ab" * 20,
                pay_token="0xdac17f958d2ee523a2206206994597c13d831ec7", pay_decimals=6,
                cost_usd=50.0, remaining_cost_usd=50.0, opened_at=time.time() - 95.0,
                manual_only=True, cross_chain=True, buy_tx_hash="0x" + "cc" * 32,
                bought_atomic=1000, remaining_atomic=1000, fees_usd=2.5,
            )
            store.add(pos)

            # 1) manual_only + cross_chain is NOT closed after 95s when bal == 0
            with patch("scripts.auto_swap.bot.quote_position_value", AsyncMock(return_value=(0, 0.0, None))), \
                 patch("scripts.auto_swap.bot.asyncio.sleep", side_effect=asyncio.CancelledError()):
                with self.assertRaises(asyncio.CancelledError):
                    await bot.position_monitor_loop(cfg, store, AsyncMock())
            self.assertFalse(store.positions[pos.id].closed)

            # 2) Effective balance is capped at pos.remaining_atomic (isolates multiple positions)
            self.assertEqual(executor._effective_position_balance(5000, pos), 1000)

            # 3) Manual 20% sell does NOT set partial_tp_done=True and deducts remaining_atomic
            bot.record_sale(store, pos, 0.20, 12.0, "수동 매도", sold_atomic=200, is_partial_tp=False)
            self.assertFalse(store.positions[pos.id].partial_tp_done)
            self.assertEqual(store.positions[pos.id].remaining_atomic, 800)

            # 4) 100% emergency sell re-quotes at 3% slippage when cfg.max_slippage=2%
            w3 = Mock()
            w3.eth.contract.return_value.functions.balanceOf.return_value.call.return_value = 800
            quote_mock = AsyncMock(return_value=fake_quote("40"))
            with patch("scripts.auto_swap.executor._web3", return_value=w3), \
                 patch("scripts.auto_swap.executor.Account.from_key", return_value=mock_account()), \
                 patch("scripts.auto_swap.executor._quote_sync_wrapper", quote_mock), \
                 patch("scripts.auto_swap.executor._send_lifi_tx", return_value=(True, "체결 완료", "0x1", None, False)):
                res = await executor.sell_position(pos, 1.0, cfg, "손절", full_quote=fake_quote("40"))
            self.assertTrue(res.executed)
            quote_mock.assert_awaited_once()
            self.assertEqual(quote_mock.call_args.kwargs["slippage"], 0.03)

            # 5) Unknown future field in positions.json does NOT wipe valid records
            p_path = Path(tmp) / "compat.json"
            p_path.write_text(json.dumps({
                "56:0x1:1": {
                    "id": "56:0x1:1", "symbol": "ACE", "chain_id": 56, "token_ca": "0x1",
                    "pay_token": "0x2", "pay_decimals": 18, "cost_usd": 50.0,
                    "remaining_cost_usd": 50.0, "opened_at": 1.0, "future_extra_key": 999,
                }
            }), encoding="utf-8")
            compat_store = PositionStore(p_path)
            self.assertIn("56:0x1:1", compat_store.positions)

            # 6) Corrupt state.json is backed up and halts trading (fail-closed)
            bad_state_path = Path(tmp) / "bad_state.json"
            bad_state_path.write_text("{corrupt json", encoding="utf-8")
            bad_state = RiskState(bad_state_path)
            self.assertTrue(bad_state.load_error)
            self.assertIn("손상", bad_state.check_limits(56, "0x1", cfg) or "")
            self.assertTrue(bad_state_path.with_suffix(".json.halted").is_file())
            restarted = RiskState(bad_state_path)
            self.assertTrue(restarted.load_error)
            self.assertIn("손상", restarted.check_limits(56, "0x1", cfg) or "")

            # 7) /sell non-numeric percentage handled gracefully, /pos shows 수동전용
            tg = AsyncMock()
            await bot.handle_saved_command("/sell ACE abc", cfg, store, tg)
            self.assertIn("숫자", tg.send_message.call_args[0][1])
            await bot.handle_saved_command("/pos", cfg, store, tg)
            self.assertIn("수동전용", tg.send_message.call_args[0][1])

    async def test_ws_dust_pool_filtered_while_real_hack_dump_passes_and_no_discount_push_suppressed(self):
        cfg = BotConfig(tg_api_id=1, tg_api_hash="x", min_ws_quote_usd=2000.0)
        usdt_bsc = "0x55d398326f99059ff775485246999027b3197955"
        token = "0x000008d2175f9aeaddb2430c26f8a6f73c5a0000"
        dust_pool = "0x" + "6a" * 20
        real_pool = "0x" + "57" * 20
        emitted = []
        watcher = SwapWatcher(cfg, session=None, on_alert=AsyncMock(side_effect=emitted.append))

        def v3_ev(pool, amt0, amt1_signed, sqrt_x96, blk):
            a0 = amt0 & ((1 << 256) - 1)
            a1 = amt1_signed & ((1 << 256) - 1)
            return {
                "address": pool,
                "topics": [V3_SWAP_TOPIC],
                "data": "0x" + f"{a0:064x}{a1:064x}{sqrt_x96:064x}{5000:064x}",
                "blockNumber": hex(blk),
            }

        # 1) Dust V3 pool ($2 balance + $1.50 swap -> -99% drop) is silently blocked!
        with patch(
            "scripts.auto_swap.ws_watcher.resolve_target",
            AsyncMock(return_value=(token, "UP", 0, "pancakeswap:v3", usdt_bsc, 2 * 10**18)),
        ):
            await watcher.process(56, v3_ev(dust_pool, 10**18, -1 * 10**18, 10 * 2**96, 100), now=10.0)
            await watcher.process(56, v3_ev(dust_pool, 10**18, -2 * 10**18, 1 * 2**96, 101), now=12.0)
        self.assertEqual(emitted, [])

        # 2) Real hack crash: pool drained down to $50 balance, but draining swap moved $25,000 USDT -> PASSES!
        with patch(
            "scripts.auto_swap.ws_watcher.resolve_target",
            AsyncMock(return_value=(token, "UP", 0, "pancakeswap:v3", usdt_bsc, 50 * 10**18)),
        ):
            await watcher.process(56, v3_ev(real_pool, 10**18, -500 * 10**18, 10 * 2**96, 200), now=20.0)
            await watcher.process(56, v3_ev(real_pool, 10**22, -25000 * 10**18, 1 * 2**96, 201), now=22.0)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].symbol, "UP")

        # 3) V2 dust pool ($10 USDT reserve -> -90% drop) is blocked!
        v2_dust = "0x" + "77" * 20
        with patch(
            "scripts.auto_swap.ws_watcher.resolve_target",
            AsyncMock(return_value=(token, "UP", 0, "pancakeswap:v2", usdt_bsc, 0)),
        ):
            ev1 = {"address": v2_dust, "topics": [V2_SYNC_TOPIC], "data": f"0x{100 * 10**18:064x}{100 * 10**18:064x}", "blockNumber": hex(300)}
            ev2 = {"address": v2_dust, "topics": [V2_SYNC_TOPIC], "data": f"0x{1000 * 10**18:064x}{10 * 10**18:064x}", "blockNumber": hex(301)}
            await watcher.process(56, ev1, now=30.0)
            await watcher.process(56, ev2, now=32.0)
        self.assertEqual(len(emitted), 1)  # Still 1 (V2 dust ignored)

        # 4) Bot suppresses Telegram push for CEX no-discount dust blocks (gap <= 0%), keeps positive gap alerts.
        alert = SpikeAlert("UP", -99.65, "1min", "dex:pancakeswap:v3:bsc", "bsc", 56, 0.23, token, dust_pool)
        send_mock = AsyncMock()
        bot._BLOCK_ALERT_COOLDOWN.clear()
        with tempfile.TemporaryDirectory() as tmp:
            state = RiskState(Path(tmp) / "s.json")
            positions = PositionStore(Path(tmp) / "p.json")
            with patch("scripts.auto_swap.bot.send_alert", send_mock), \
                 patch("scripts.auto_swap.bot.evaluate_alert", AsyncMock(return_value=GuardrailResult(
                     False, "CEX 대비 할인율 부족 (Gate $0.23 · 갭 -1.9% < +10%)", cex_premium_pct=-1.9
                 ))):
                await bot.evaluate_and_execute_alert(alert, cfg, state, positions, None, AsyncMock(), None, notify=True)
            send_mock.assert_not_awaited()

            with patch("scripts.auto_swap.bot.send_alert", send_mock), \
                 patch("scripts.auto_swap.bot.evaluate_alert", AsyncMock(return_value=GuardrailResult(
                     False, "CEX 대비 할인율 부족 (Gate $0.25 · 갭 +6.5% < +10%)", cex_premium_pct=6.5
                 ))):
                await bot.evaluate_and_execute_alert(alert, cfg, state, positions, None, AsyncMock(), None, notify=True)
            send_mock.assert_awaited_once()
            report_msg = send_mock.await_args.args[0]
            self.assertIn(f"Pool: `{dust_pool}`", report_msg)
            self.assertIn(f"[DexScreener (해당 풀)](https://dexscreener.com/bsc/{dust_pool})", report_msg)
            self.assertIn(f"[전체 풀](https://dexscreener.com/bsc/{token})", report_msg)

            # 5) Unlisted CEX tokens (e.g., delisted MATIC/UST) and low-liquidity pool blocks do NOT spam Telegram.
            send_mock.reset_mock()
            for silent_reason in (
                "주요 CEX 미상장 토큰 (러그풀 방지)",
                "풀 유동성 부족 (해당 풀 $810 < $20,000)",
                "허용 구간 외 (60min not in ('1min',))",
            ):
                bot._BLOCK_ALERT_COOLDOWN.clear()
                with patch("scripts.auto_swap.bot.send_alert", send_mock), \
                     patch("scripts.auto_swap.bot.evaluate_alert", AsyncMock(return_value=GuardrailResult(
                         False, silent_reason
                     ))):
                    await bot.evaluate_and_execute_alert(
                        alert, cfg, state, positions, None, AsyncMock(), None, notify=True
                    )
                send_mock.assert_not_awaited()

            # 6) Security-significant blocks (e.g., infinite-mint totalSupply spike) still notify Telegram!
            bot._BLOCK_ALERT_COOLDOWN.clear()
            arb_alert = SpikeAlert("ARBTOK", -65.0, "1min", "dex:uniswap:v3:arb", "arb", 42161, 0.5, token, real_pool)
            with patch("scripts.auto_swap.bot.send_alert", send_mock), \
                 patch("scripts.auto_swap.bot.evaluate_alert", AsyncMock(return_value=GuardrailResult(
                     False, "무한 발행(totalSupply) 의심 (+55.00% 급증)"
                 ))):
                await bot.evaluate_and_execute_alert(
                    arb_alert, cfg, state, positions, None, AsyncMock(), None, notify=True
                )
            send_mock.assert_awaited_once()
            self.assertIn(f"https://dexscreener.com/arbitrum/{real_pool}", send_mock.await_args.args[0])

    async def test_pool_specific_liquidity_rejects_dust_pool_despite_zombie_sibling_pool(self):
        ust_ca = "0x23396cf899ca06c4472205fc903bdb4de249d6fc"
        dust_pool = "0x348e414212e99fab834df43155947a2d6eba70f9"
        zombie_pool = "0x05faf555522fa3f93959f86b41a3808666093210"
        wbnb = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"

        def transport(req: httpx.Request):
            path = req.url.path
            if path == f"/latest/dex/pairs/bsc/{dust_pool}":
                return httpx.Response(200, json={
                    "pairs": [{
                        "chainId": "bsc",
                        "pairAddress": "0x348e414212e99fAb834DF43155947a2D6ebA70f9",
                        "baseToken": {"address": ust_ca},
                        "quoteToken": {"address": wbnb},
                        "liquidity": {"usd": 809.54},
                    }],
                })
            if path == f"/latest/dex/pairs/bsc/{zombie_pool}":
                # Mismatched token CA inside spoofed pool_id must be rejected!
                return httpx.Response(200, json={
                    "pairs": [{
                        "chainId": "bsc",
                        "pairAddress": zombie_pool,
                        "baseToken": {"address": "0x" + "99" * 20},
                        "quoteToken": {"address": wbnb},
                        "liquidity": {"usd": 103919.15},
                    }],
                })
            if path == f"/latest/dex/tokens/{ust_ca}":
                return httpx.Response(200, json={
                    "pairs": [
                        {"chainId": "bsc", "pairAddress": zombie_pool, "liquidity": {"usd": 103919.15}},
                        {"chainId": "bsc", "pairAddress": dust_pool, "liquidity": {"usd": 809.54}},
                    ],
                })
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            # 1) Pool-specific check catches $810 dust pool instead of $103K zombie sibling pool!
            err, liq = await check_pool_liquidity(client, 56, ust_ca, 20000.0, pool_id=dust_pool)
            self.assertEqual((err, liq), ("풀 유동성 부족 (해당 풀 $810 < $20,000)", 809.54))

            # 2) Spoofed pool_id belonging to a different token fails closed at $0!
            err2, liq2 = await check_pool_liquidity(client, 56, ust_ca, 20000.0, pool_id=zombie_pool)
            self.assertEqual((err2, liq2), ("풀 유동성 부족 (해당 풀 $0 < $20,000)", 0.0))

            # 3) Malformed pool_id fails closed without making HTTP requests!
            err3, liq3 = await check_pool_liquidity(client, 56, ust_ca, 20000.0, pool_id="../bad")
            self.assertIn("유효하지 않은 풀 ID", err3 or "")
            self.assertIsNone(liq3)

            # 4) evaluate_alert passes alert.pool_id into default check_pool_liquidity automatically!
            alert = SpikeAlert("UST", -55.0, "1min", "dex:pancakeswap:v2:bsc", "bsc", 56, 0.01, ust_ca, dust_pool)
            with tempfile.TemporaryDirectory() as tmp:
                cfg = BotConfig(1, "x", require_verified_ca=False, state_file=Path(tmp) / "s.json")
                res = await evaluate_alert(
                    alert, cfg, RiskState(cfg.state_file), http_client=client,
                    quote_fn=AsyncMock(return_value=fake_quote(str(100 * 10**18), decimals=18)),
                    supply_fn=AsyncMock(return_value=None),
                    cex_fn=AsyncMock(return_value=(None, "Gate", 1.0, 50.0)),
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "풀 유동성 부족 (해당 풀 $810 < $20,000)")
            self.assertEqual(res.pool_liquidity_usd, 809.54)


if __name__ == "__main__":
    unittest.main()
