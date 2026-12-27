import argparse
from datetime import date, timedelta
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from research import cli, commodity, evolution, execution, freshness, governance, industry
from research import llm, observations, shortlist, ths
from test_account import research_card


class RefreshSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.today = date.today().isoformat()

    def test_hard_timeout_and_per_symbol_cooldown(self):
        with patch.object(commodity, "CACHE_DIR", self.root), patch.object(
                subprocess, "run", side_effect=subprocess.TimeoutExpired("spot", 25)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                commodity.series("SI")
            with self.assertRaisesRegex(RuntimeError, "冷却"):
                commodity.series("SI")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs["timeout"], 25)
            self.assertFalse((self.root / "spot_SI.json").exists())

    def test_failed_commodity_does_not_restamp_old_quote_or_skip_second_symbol(self):
        c = research_card("03323")
        c.commodities = {"items": {"SA": dict(day="2000-01-01", latest=22)}}
        with patch.object(commodity, "series", side_effect=[
                TimeoutError(), [dict(day=self.today, symbol="FG", price=10)]]):
            with self.assertRaisesRegex(RuntimeError, "SA"):
                commodity.fill_commodities(c)
        self.assertEqual(c.commodities["items"]["FG"]["day"], self.today)
        self.assertEqual(c.commodities["as_of"], "2000-01-01")
        self.assertFalse(shortlist.passes_gate(c))

    def test_price_gap_is_not_continuous_history(self):
        stats = commodity.changes([dict(day="2000-01-01", price=5),
                                   dict(day=self.today, price=8)])
        self.assertIsNone(stats["chg_30d"])

    def test_gate_checks_actual_rows_even_if_wrapper_is_new(self):
        c = research_card()
        self.assertTrue(shortlist.passes_gate(c))
        c.debate = {}
        self.assertFalse(shortlist.passes_gate(c))
        c = research_card()
        c.commodities["as_of"] = self.today
        c.commodities["items"]["SI"]["day"] = "2000-01-01"
        c.scans["segment_as_of"]["governance"] = "2000-01-01"
        reasons = str(freshness.source_problems(c))
        self.assertIn("商品 SI", reasons)
        self.assertIn("治理", reasons)

    def test_reference_uses_unadjusted_fallback_only_if_complete(self):
        bars = [dict(day=(date.today() - timedelta(days=i)).isoformat(),
                     close=8, low=7, high=9, source="备用") for i in reversed(range(15))]
        with patch.object(ths, "fetch_daily_history", side_effect=ths.ThsError("403")), \
                patch.object(execution, "raw_bars", return_value=bars):
            self.assertEqual(ths.reference_levels("600001")["source"], "备用")
            bars.pop()
            with self.assertRaises(ths.ThsError):
                ths.reference_levels("600001")

    def test_bad_industry_map_does_not_poison_cache(self):
        with patch.object(industry, "CACHE_DIR", self.root), patch.object(
                industry, "_sw_lists", side_effect=ValueError) as source:
            with self.assertRaises(ValueError):
                industry.industry_map()
            with self.assertRaises(industry.IndustryError):
                industry.industry_map()
            source.assert_called_once()
            self.assertFalse(list(self.root.glob("*.json")))

    def test_governance_reuses_only_valid_market_table(self):
        with patch.object(Path, "home", return_value=self.root), patch.object(governance, "_ak") as ak:
            fn = ak.return_value.stock_hold_num_cninfo
            fn.return_value.to_dict.side_effect = [[], [{"证券代码": "600001"}]]
            with self.assertRaises(RuntimeError):
                governance.fetch_holder_numbers()
            for _ in range(2):
                self.assertIn("600001", governance.fetch_holder_numbers())
            self.assertEqual(fn.call_count, 2)

    def test_replay_same_snapshot_but_keep_changed_data(self):
        c = research_card()
        observations.freeze([c], self.root)
        observations.freeze([c], self.root)
        c.view = "更新"
        observations.freeze([c], self.root)
        self.assertEqual(len(list((self.root / "_observations").glob("*.json"))), 2)

    def test_prediction_key_includes_market_and_corrupt_file_is_preserved(self):
        with patch.object(evolution, "JOURNAL_DIR", self.root):
            evo = evolution.Evolution()
            rows = [evolution.Prediction(self.today, "1", "测试", m, 1, 0, {}, 1, "观察")
                    for m in ["A", "HK"]]
            evo.log_predictions(rows)
            evo.log_predictions(rows)
            self.assertEqual(len(evo.load_journal()), 2)
            path = self.root / f"{self.today}.json"
            path.write_text("bad")
            with self.assertRaises(ValueError):
                evo.log_predictions(rows)
            self.assertEqual(path.read_text(), "bad")

    def test_parallel_debate_isolated_deadlines_and_partial_failure(self):
        cards = [research_card(str(i)) for i in range(12)]
        for card in cards:
            card.debate = {}
        def fake(c):
            self.assertLessEqual(llm.request_timeout(), 120)
            return c.code != "2", "回放"
        with patch.object(cli.Card, "load") as load, patch.object(
                cli, "_load_all_cards", return_value=cards), patch.object(
                llm, "configured", return_value=True), patch.object(
                cli, "_debate_one", side_effect=fake) as call, patch("sys.stdout"):
            args = argparse.Namespace(workers=2, max_age_days=3, budget_minutes=20)
            self.assertEqual(cli.cmd_debate(args), 1)
            self.assertEqual(call.call_count, 12)
            load.assert_called_once_with("A", "2")
        self.assertIsNone(llm.deadline.get())

    def test_unattempted_cards_get_a_turn_before_repeat_failures(self):
        a, b = research_card("1"), research_card("2")
        a.debate = b.debate = {}
        a.market_context["debate_failed_at"] = self.today
        self.assertEqual(llm.cards_needing_debate([a, b]), [b, a])

    def test_future_debate_and_exhausted_request(self):
        c = research_card()
        c.debate["as_of"] = "2099-01-01"
        self.assertEqual(llm.debate_state(c), "stale")
        token = llm.deadline.set(0)
        try:
            with self.assertRaises(TimeoutError):
                llm.request_timeout()
        finally:
            llm.deadline.reset(token)

    def test_fallback_replaces_whole_series_and_stops_after_failures(self):
        from research.odds import recover_screen_prices
        typed = [dict(SECURITY_CODE=str(i), NOTICE_DATE="2026-09-20") for i in range(6)]
        prices = {str(i): [] for i in range(6)}
        prices["0"] = [{"day": "2026-09-01", "close": 99}]
        replacement = [{"day": "2026-09-19", "close": 1}, {"day": "2026-09-20", "close": 2}]
        with patch.object(execution, "_sina_adjusted", side_effect=[
                replacement, [], TimeoutError(), []]) as fetch:
            self.assertEqual(recover_screen_prices(prices, typed, date.today(), date.today()), ["0"])
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(prices["0"], replacement)

    def test_filtered_caps_do_not_mask_required_prices_missing(self):
        from types import SimpleNamespace
        import json
        rows = [SimpleNamespace(code=code, cap_at=None) for code in ("1", "2")]
        data = dict(evaluated=rows, hits=[], prefiltered=["2"],
                    snapshots={x.code: SimpleNamespace(market_cap=1) for x in rows})
        args = argparse.Namespace(market="A", period="2026-09-30", max_cards=1, a_limit=1)
        with patch.object(cli, "CARD_DIR", self.root), patch.object(cli, "_load_all_cards", return_value=[]), \
                patch.object(cli, "_odds_screen", return_value=data), patch("sys.stdout"):
            self.assertEqual(cli.cmd_discover_new(args), 1)
        scan = json.loads(next(self.root.rglob("*.json")).read_text())
        self.assertEqual(scan["status"], "部分失败")
        self.assertEqual(scan["batches"][0]["missing"][0]["code"], "2")
        self.assertEqual(scan["batches"][0]["rejected"]["当前市值预筛未通过"], 1)
