#!/usr/bin/env python3
"""Adversarial tests: rate limits, unknown tokens, empty/malformed data.
Run: python3 tests/test_exitcheck.py  (no network, no key needed)"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import exitcheck as ec


class FakeCG:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, path):
        for prefix, resp in self.responses.items():
            if path.startswith(prefix):
                self.calls.append((path, resp[0], "2026-12-12T00:00:00Z"))
                return resp
        self.calls.append((path, 404, "2026-12-12T00:00:00Z"))
        return 404, None


POOL = {"data": [{"attributes": {
    "name": "TEST / SOL", "address": "PoolAddr",
    "reserve_in_usd": "100000", "fdv_usd": "500000",
    "market_cap_usd": "400000", "base_token_price_usd": "0.01",
    "price_change_percentage": {"h24": "-12.5"},
    "volume_usd": {"h24": "900000"},
    "transactions": {"h24": {"buys": 900, "sells": 100, "unique_traders": 30}},
}}]}


class MathTests(unittest.TestCase):
    def test_exit_capacity_inverts_impact(self):
        cap = ec.exit_capacity_usd(100_000, 0.05)
        self.assertAlmostEqual(ec.impact_fraction(cap, 100_000), 0.05, places=9)

    def test_missing_reserve_is_none_not_zero(self):
        self.assertIsNone(ec.exit_capacity_usd(None))
        self.assertIsNone(ec.exit_capacity_usd(0))
        self.assertIsNone(ec.round_trip_cost_pct(1000, None))


class PipelineTests(unittest.TestCase):
    def test_unknown_token_unverifiable_no_invented_numbers(self):
        cg = FakeCG({"/onchain/networks/solana/tokens/": (404, None)})
        text, verdict = ec.run("NoSuchMint1111111111111111111111111111111", 1000, cg)
        self.assertEqual(verdict, "UNVERIFIABLE")
        self.assertIn("no Solana pools", text)

    def test_empty_data_unverifiable(self):
        cg = FakeCG({"/onchain/networks/solana/tokens/": (200, {"data": []})})
        _, verdict = ec.run("Mint", 1000, cg)
        self.assertEqual(verdict, "UNVERIFIABLE")

    def test_trapped_when_position_exceeds_exit_and_authority_live(self):
        cg = FakeCG({"/onchain/networks/solana/tokens/": (200, POOL)})
        with patch.object(ec, "mint_authorities",
                          return_value={"mint_authority": "SomeKey",
                                        "freeze_authority": None}):
            text, verdict = ec.run("Mint", 50_000, cg)
        self.assertEqual(verdict, "TRAPPED")
        self.assertIn("Mint authority is still live", text)
        self.assertIn("wash-trading smell", text)  # $30k volume per trader

    def test_missing_fields_render_as_missing(self):
        sparse = {"data": [{"attributes": {"name": "SPARSE / SOL",
                                           "reserve_in_usd": "50000"}}]}
        cg = FakeCG({"/onchain/networks/solana/tokens/": (200, sparse)})
        with patch.object(ec, "mint_authorities", return_value=None):
            text, _ = ec.run("Mint", 100, cg)
        self.assertIn("missing", text)
        self.assertIn("authority risk unverified", text)


class RetryTests(unittest.TestCase):
    def test_429_retried_then_succeeds(self):
        cg = ec.CoinGecko(use_vault=False, max_retries=2)
        cg.key = "test"
        calls = {"n": 0}

        class Resp:
            status = 200
            def read(self):
                return b'{"ok": true}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def flaky(req, timeout=30):
            calls["n"] += 1
            if calls["n"] < 3:
                raise ec.urllib.error.HTTPError(req.full_url, 429, "rate", {}, None)
            return Resp()

        with patch.object(ec.urllib.request, "urlopen", flaky), \
             patch.object(ec.time, "sleep", lambda s: None):
            status, body = cg.get("/ping")
        self.assertEqual(status, 200)
        self.assertEqual(calls["n"], 3)


class AdversarialRoundTests(unittest.TestCase):
    def test_capacity_uses_quote_side_half_of_total_reserve(self):
        # reserve_in_usd is total TVL; quote side of a balanced pool is half.
        self.assertAlmostEqual(ec.exit_capacity_usd(100_000, 0.05),
                               0.05 * 50_000 / 0.95, places=6)

    def test_quote_side_pool_ignored_when_base_pool_exists(self):
        mint = "MintAddr1111111111111111111111111111111111"
        quote_pool = {"attributes": {"name": "OTHER / TEST",
                                     "reserve_in_usd": "9000000"},
                      "relationships": {"base_token": {"data": {"id": "solana_Other"}}}}
        base_pool = {"attributes": {"name": "TEST / SOL",
                                    "reserve_in_usd": "100000"},
                     "relationships": {"base_token": {"data": {"id": f"solana_{mint}"}}}}
        cg = FakeCG({"/onchain/networks/solana/tokens/":
                     (200, {"data": [quote_pool, base_pool]})})
        with patch.object(ec, "mint_authorities", return_value=
                          {"mint_authority": None, "freeze_authority": None}):
            text, _ = ec.run(mint, 100, cg)
        self.assertIn("TEST / SOL", text)
        self.assertNotIn("OTHER", text)

    def test_freeze_authority_alone_is_trapped(self):
        cg = FakeCG({"/onchain/networks/solana/tokens/": (200, POOL)})
        with patch.object(ec, "mint_authorities", return_value=
                          {"mint_authority": None, "freeze_authority": "Key"}):
            _, verdict = ec.run("Mint", 10, cg)
        self.assertEqual(verdict, "TRAPPED")

    def test_thin_pool_tiny_position_still_flagged_by_cost(self):
        thin = {"data": [{"attributes": {"name": "THIN / SOL",
                                         "reserve_in_usd": "2000"}}]}
        cg = FakeCG({"/onchain/networks/solana/tokens/": (200, thin)})
        with patch.object(ec, "mint_authorities", return_value=
                          {"mint_authority": None, "freeze_authority": None}):
            _, verdict = ec.run("Mint", 500, cg)
        self.assertIn(verdict, ("TRAPPED", "CAUTION"))

    def test_cli_rejects_bad_inputs(self):
        for argv in (["--position", "-5", "Mint111111111111111111111111111111111"],
                     ["--scan-trending", "0"],
                     ["not a mint!!"]):
            with self.assertRaises(SystemExit):
                ec.main(argv)


class UnseenVariantRegressionTests(unittest.TestCase):
    def _pool(self, reserve):
        return {"attributes": {"name": "X/SOL", "reserve_in_usd": str(reserve),
                "volume_usd": {"h24": "1000"},
                "transactions": {"h24": {"unique_traders": 100, "buys": 50, "sells": 50}}}}
    def test_zero_or_negative_reserve_unverifiable_not_crash(self):
        for r in (0, -5000):
            verdict, _ = ec.score(ec.analyse_pool(self._pool(r)), {}, 1000)
            self.assertEqual(verdict, "UNVERIFIABLE")
    def test_nan_inf_never_exitable(self):
        for r in ("nan", "inf", "-inf"):
            verdict, _ = ec.score(ec.analyse_pool(self._pool(r)), {}, 1000)
            self.assertEqual(verdict, "UNVERIFIABLE")
        verdict, _ = ec.score(ec.analyse_pool(self._pool(100000)), {}, float("nan"))
        self.assertEqual(verdict, "UNVERIFIABLE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
