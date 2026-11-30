import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from eth_abi import decode

from scripts.auto_swap.ca_cache import VerifiedCaCache
from scripts.auto_swap.config import BotConfig, LIFI_DIAMOND
from scripts.auto_swap import direct_router
from scripts.auto_swap.guardrails import RiskState, check_cex_reference, check_pool_liquidity, evaluate_alert
from scripts.auto_swap.parser import parse_ingchat_spike_message
from scripts.auto_swap.positions import Position, decide_exit
from scripts.auto_swap.ws_watcher import decode_v2_sync_ratio, decode_v3_sqrt_ratio

REAL_ACE_MSG = """**📉 Spike Alert**

**ACE | -84.69% (1min)**
dex:uniswap:v4:bsc: 0.000011
CA: `0xc27a719105a987b4c34116223cae8bd8f4b5def4`
Pool: `0xeb3486b85cf264a68fb435bcf213d986df975046b81a4ea3d59cf2a3ad37279e`

[Dexscreener](https://dexscreener.com/bsc/0xc27a719105a987b4c34116223cae8bd8f4b5def4) | [OKX DEX](https://web3.okx.com/token/bsc/0xc27a719105a987b4c34116223cae8bd8f4b5def4)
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


def fake_quote(to_amount_min: str, gas_usd: float = 0.25):
    return {
        "estimate": {"toAmountMin": to_amount_min, "gasCosts": [{"amountUSD": str(gas_usd)}], "feeCosts": []},
        "transactionRequest": {"to": LIFI_DIAMOND, "data": "0x1234", "value": "0x0", "gasLimit": "0x50000"},
    }


class AutoSwapTests(unittest.TestCase):
    def test_v2_sync_reserve_ratio(self):
        self.assertEqual(decode_v2_sync_ratio(f"0x{8:064x}{2:064x}"), 0.25)
        for reserves in ((0, 2), (8, 0)):
            with self.subTest(reserves=reserves), self.assertRaises(ValueError):
                decode_v2_sync_ratio("0x" + "".join(f"{r:064x}" for r in reserves))

    def test_v4_swap_uses_third_word_for_sqrt_price(self):
        words = (2**256 - 1, 17, 3 * 2**95, 1000, 1, 3000)
        data = "0x" + "".join(f"{word:064x}" for word in words)
        self.assertEqual(decode_v3_sqrt_ratio(data), 2.25)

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
            passed = asyncio.run(evaluate_alert(alert, cfg, state, **checks))
            self.assertTrue(passed.ok, passed.reason)
            self.assertEqual(quote.await_count, 2)
            supply.assert_awaited_once()

    def test_parser_extracts_evm_and_skips_solana_and_cex(self):
        alerts = parse_ingchat_spike_message(REAL_ACE_MSG)
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a.symbol, "ACE")
        self.assertEqual(a.chain_id, 56)
        self.assertEqual(a.window, "1min")
        self.assertEqual(a.token_ca, "0xc27a719105a987b4c34116223cae8bd8f4b5def4")
        self.assertEqual(parse_ingchat_spike_message(SOLANA_MSG), [])
        self.assertEqual(parse_ingchat_spike_message(CEX_MSG), [])

    def test_parser_deduplicates_multiblock_preferring_1min(self):
        alerts = parse_ingchat_spike_message(MULTI_BLOCK_MSG)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].window, "1min")
        self.assertEqual(alerts[0].change_pct, -80.0)

    def test_guardrails_blocks_infinite_mint_and_honeypot_and_passes_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                tg_api_id=1, tg_api_hash="x", buy_usdc=50.0,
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
                # Selling back returns only 5 USDC out of 50 USDC (10% < 70%)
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

            # -100% rug pull blocked by max_drop_pct
            rug_alert = parse_ingchat_spike_message(RUG_100_MSG)[0]
            r_rug = asyncio.run(evaluate_alert(rug_alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertFalse(r_rug.ok)
            self.assertIn("완전 붕괴", r_rug.reason)

            # Low liquidity blocked
            r_liq = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_low, cex_fn=cex_ok))
            self.assertFalse(r_liq.ok)
            self.assertIn("유동성 부족", r_liq.reason)
            self.assertEqual(r_liq.pool_liquidity_usd, 3078.0)

            # CEX unlisted blocked
            r_cex = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_unlisted))
            self.assertFalse(r_cex.ok)
            self.assertIn("CEX 미상장", r_cex.reason)

            r3 = asyncio.run(evaluate_alert(alert, cfg, state, quote_fn=healthy_quote, supply_fn=supply_ok, liquidity_fn=liq_ok, cex_fn=cex_ok))
            self.assertTrue(r3.ok)
            self.assertAlmostEqual(r3.roundtrip_ratio, 0.92)
            self.assertEqual(r3.cex_venue, "Binance")
            self.assertEqual(r3.cex_price, 0.75)
            self.assertAlmostEqual(r3.cex_premium_pct, 50.0)

            # Recording a trade engages cooldown on the same token.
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

        # +40% bounce -> hold and record peak (+40%)
        d1 = decide_exit(pos, 70.0, cfg, now=opened + 60)
        self.assertEqual(d1.action, "hold")
        self.assertAlmostEqual(d1.peak_pnl_pct, 40.0)
        pos.peak_pnl_pct = d1.peak_pnl_pct

        # +120% strong bounce -> 1st partial TP sells 50% to recover principal
        d2 = decide_exit(pos, 110.0, cfg, now=opened + 120)
        self.assertEqual(d2.action, "sell")
        self.assertTrue(d2.is_partial_tp)
        self.assertAlmostEqual(d2.ratio, 0.50)

        # After 50% sold: remaining_cost=25, peak=+120%, now surges to +200% (value $75) -> hold!
        pos.partial_tp_done = True
        pos.remaining_cost_usd = 25.0
        pos.peak_pnl_pct = 200.0
        d3 = decide_exit(pos, 75.0, cfg, now=opened + 300)
        self.assertEqual(d3.action, "hold")

        # Pulls back from +200% peak to +185% (-15% drawdown >= 12%) -> trailing stop sells 100%!
        d4 = decide_exit(pos, 71.25, cfg, now=opened + 360)
        self.assertEqual(d4.action, "sell")
        self.assertEqual(d4.ratio, 1.0)
        self.assertIn("트레일링", d4.reason)

        # Separate position: drops -32% -> hard stop loss
        pos2 = Position(
            id="56:0xdef:2", symbol="DUMP", chain_id=56, token_ca="0xdef",
            pay_token="0x55d3", pay_decimals=18, cost_usd=50.0, remaining_cost_usd=50.0, opened_at=opened,
        )
        d5 = decide_exit(pos2, 34.0, cfg, now=opened + 120)
        self.assertEqual(d5.action, "sell")
        self.assertIn("손절", d5.reason)

        # 25 min elapsed at +2% (< +10%) -> time stop; at +25% -> hold!
        d6 = decide_exit(pos2, 51.0, cfg, now=opened + 25 * 60)
        self.assertEqual(d6.action, "sell")
        self.assertIn("시간 청산", d6.reason)
        d7 = decide_exit(pos2, 62.5, cfg, now=opened + 25 * 60)
        self.assertEqual(d7.action, "hold")


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_exploit_fast_track_requires_verified_ca_when_sell_unavailable(self):
        alert = replace(parse_ingchat_spike_message(REAL_ACE_MSG)[0], change_pct=-99.95)
        cache = VerifiedCaCache()
        cache.verified.add((alert.chain_id, alert.token_ca))
        quote = AsyncMock(side_effect=[fake_quote(str(100 * 10**18), 15.63), ValueError("SELL: n/a")])
        checks = dict(ca_cache=cache, quote_fn=quote, cex_fn=AsyncMock(return_value=(None, "Gate", 1.0, 100.0)))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(1, "x", state_file=Path(tmp) / "state.json")
            state = RiskState(cfg.state_file)
            unknown = replace(alert, token_ca="0x" + "ab" * 20)
            blocked = await evaluate_alert(unknown, cfg, state, **checks)
            self.assertFalse(blocked.ok)
            self.assertFalse(blocked.exploit_mode)
            self.assertIn("미검증", blocked.reason)
            quote.assert_not_awaited()

            result = await evaluate_alert(alert, cfg, state, **checks)
            self.assertTrue(result.ok, result.reason)
            self.assertTrue(result.exploit_mode)
            self.assertEqual(result.buy_gas_usd, 15.63)
            self.assertIsNone(result.sell_quote)
            quote.assert_awaited_once()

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

    async def test_cex_selects_best_valid_bid_and_enforces_premium(self):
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
            cfg = BotConfig(1, "x", state_file=Path(tmp) / "state.json")
            result = await asyncio.wait_for(evaluate_alert(
                alert, cfg, RiskState(cfg.state_file), quote_fn=quote, supply_fn=supply,
                liquidity_fn=liquidity, cex_fn=reference,
            ), timeout=3.0)
            self.assertTrue(result.ok, result.reason)


class DirectRouterTests(unittest.TestCase):
    target = "0x" + "11" * 20
    recipient = "0x" + "22" * 20
    pool = "0x" + "33" * 20

    def build(self, chain, proto, pay, quote):
        w3 = Mock()
        functions = w3.eth.contract.return_value.functions
        functions.token0.return_value.call.return_value = self.target
        functions.token1.return_value.call.return_value = quote
        functions.fee.return_value.call.return_value = 3000
        with patch.dict(direct_router._pool_tokens, clear=True), patch.dict(direct_router._pool_fees, clear=True):
            tx = direct_router.build_direct_buy_tx(w3, chain, f"dex:pool:{proto}:chain", self.pool,
                                                   pay, self.target, 123, self.recipient)
        if proto == "v4":
            w3.eth.contract.assert_not_called()
        return tx

    @patch("scripts.auto_swap.direct_router.time.time", return_value=1000)
    def test_bsc_v2_paths(self, _clock):
        pay = "0x55d398326f99059ff775485246999027b3197955"
        wrapped = direct_router.WRAPPED_NATIVE[56]
        for quote, path in [(pay, (pay, self.target)), (wrapped, (pay, wrapped, self.target))]:
            with self.subTest(quote=quote):
                tx = self.build(56, "v2", pay, quote)
                self.assertEqual(tx["to"], direct_router.DIRECT_ROUTERS[56, "v2"])
                self.assertEqual(tx["data"][:10], "0x38ed1739")
                args = decode(["uint256", "uint256", "address[]", "address", "uint256"],
                              bytes.fromhex(tx["data"][10:]))
                self.assertEqual(args, (123, 1, path, self.recipient, 1120))

    def test_eth_v3_single_and_multihop(self):
        pay = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        wrapped = direct_router.WRAPPED_NATIVE[1]
        packed = bytes.fromhex(pay[2:] + "0001f4" + wrapped[2:] + "000bb8" + self.target[2:])
        for quote, selector, abi, expected in [
            (pay, "0x04e45aaf", "(address,address,uint24,address,uint256,uint256,uint160)",
             (pay, self.target, 3000, self.recipient, 123, 1, 0)),
            (wrapped, "0xb858183f", "(bytes,address,uint256,uint256)", (packed, self.recipient, 123, 1)),
        ]:
            with self.subTest(quote=quote):
                tx = self.build(1, "v3", pay, quote)
                self.assertEqual(tx["to"], direct_router.DIRECT_ROUTERS[1, "v3"])
                self.assertEqual(tx["data"][:10], selector)
                self.assertEqual(decode([abi], bytes.fromhex(tx["data"][10:])), (expected,))

    def test_v4_falls_back(self):
        self.assertIsNone(self.build(56, "v4", self.recipient, self.recipient))


if __name__ == "__main__":
    unittest.main()
