import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from research import analysts, backtest, cli, evolution, execution, forecast_pool, observations
from research.account import Account, portfolio_plan
from research.card import Card
from research.freshness import periods
from research.portfolio import simulate, PortfolioConfig
from research.shortlist import passes_gate, review_reasons
from test_account import research_card


class BoundaryTests(unittest.TestCase):
    def test_weekend_delayed_entry_and_no_future_balance(self):
        days = ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"]
        event = {"SECURITY_CODE": "600001", "NOTICE_DATE": "2026-12-19"}
        prices = {"600001": [{"day": d, "close": 10} for d in days[2:]]}
        result = simulate([event], prices, days, PortfolioConfig())
        self.assertEqual(result.trades[0].signal_day, "2026-12-19")
        self.assertEqual(result.trades[0].buy_day, days[2])
        self.assertTrue(all(d["cash"] == d["equity"] == 100000 and not d["positions"]
                            for d in result.ledger[:2]))
        self.assertLess(result.ledger[2]["equity"], 100000)

    def test_no_partial_or_shifted_benchmark(self):
        prices = [{"day": "b", "close": 6}, {"day": "d", "close": 7}]
        index = [{"day": "a", "close": 10}, {"day": "b", "close": 12},
                 {"day": "d", "close": 18}]
        self.assertIsNone(backtest.forward_return(prices, "", 2))
        self.assertEqual(backtest.aligned_return(prices, index, "", 1), .5)
        self.assertIsNone(backtest.aligned_return(prices, index[:-1], "", 1))

    def test_disclosure_overlap(self):
        self.assertEqual(periods(date(2027, 1, 1)), ["2026-12-31", "2026-09-30"])
        self.assertEqual(periods(date(2027, 3, 1)), ["2027-03-31", "2026-12-31"])

    def test_live_prices_never_refresh_a_stale_close(self):
        today = date.today()
        old = [{"day": "2020-01-01", "close": 1}]
        now = [{"day": today.isoformat(), "close": 2}]
        with patch.object(backtest, "load_prices", return_value=old), patch.object(
                execution, "_sina_adjusted", side_effect=[old, now]):
            self.assertFalse(execution.live_history("000001", "A", today, today))
            self.assertEqual(execution.live_history("000001", "A", today, today), now)

    def test_volume_units(self):
        for volume, expected in [(100, 1), (1, 100), (10, None)]:
            bars = [dict(day="a", low=9, high=11, volume=volume, amount=1000)]
            with patch.object(execution, "raw_bars", return_value=bars):
                result = execution.avg_turnover_a("test", 1)
                self.assertEqual((result or {}).get("shares_per_unit"), expected)

    def test_stale_and_conflicting_cards(self):
        c = research_card()
        self.assertTrue(passes_gate(c))
        c.debate = {"verdict": "谨慎看空，可进持仓研究", "as_of": date.today().isoformat()}
        self.assertIn("证据或方向冲突", review_reasons(c))
        c.debate = {"verdict": "失效条件已触发"}
        self.assertFalse(passes_gate(c))
        c.debate = {}
        c.execution["as_of"] = "1999-12-31"
        self.assertFalse(passes_gate(c))
        c.execution = {}
        self.assertFalse(passes_gate(c))

    def test_shared_budget(self):
        account = Account(capital_cny=100000, max_position_pct=.1, risk_per_trade=.1,
                          max_total_pct=.15)
        cards = [research_card(code=c, price=10, stop=9) for c in ("600001", "600002")]
        plans = portfolio_plan(cards, account)
        self.assertEqual(sum(p.notional for p in plans), 15000)
        self.assertFalse(account.positions)

    def test_seat_refilled(self):
        with tempfile.TemporaryDirectory() as tmp:
            hits = [SimpleNamespace(code=str(i), cap_at=9-i, inflection="扭亏") for i in (1, 2)]
            candidate = SimpleNamespace(code="2", name="test")
            args = SimpleNamespace(market="A", period="2026-06-30", max_cards=1, a_limit=1)
            with patch.object(cli, "CARD_DIR", Path(tmp)), patch.object(cli, "_load_all_cards", return_value=[]), \
                    patch.object(cli, "_odds_screen", return_value={"hits": hits}), \
                    patch.object(cli, "discover", side_effect=[([], {}), ([candidate], {})]), \
                    patch("research.workflow.scaffold", return_value=SimpleNamespace(name="test", save=lambda: None)):
                cli.cmd_discover_new(args)
            data = json.loads(next(Path(tmp).rglob("*.json")).read_text())
            self.assertEqual(data["counts"], {"二筛未通过": 1, "新立项": 1})

    def test_frozen_weights(self):
        with patch.object(evolution, "_load_state", return_value={"weights": {"AI": 3}}):
            self.assertFalse(any(evolution.current_weights()[0].values()))

    def test_analyst_empty_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(analysts, "CACHE_DIR", Path(tmp)), \
                patch.object(analysts, "fetch_ths_eps_forecast", return_value=[]) as fetch, \
                patch.object(analysts, "fetch_reports", return_value=[]):
            analysts.fetch("1")
            analysts.fetch("1")
            self.assertEqual(fetch.call_count, 2)

    def test_stale_pool(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(forecast_pool, "CACHE_DIR", Path(tmp)), \
                patch.object(forecast_pool, "_count", return_value=0) as count:
            day = date.today().isoformat()
            (Path(tmp) / f"pool_v{forecast_pool.POOL_VERSION}_{day}.json").write_text(
                json.dumps(dict(fetched="2020-01-01", rows=[{}], fetched_rows=1, coverage_pct=100)))
            self.assertEqual(forecast_pool.fetch_pool(day), [])
            count.assert_called_once()

    def test_no_baseline_backfill(self):
        c = research_card()
        today = date.today()
        c.expectations = dict(as_of=today.isoformat(), eps_forecast=[{"年度": "2027"}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            observations.freeze([c], root)
            self.assertIsNone(observations.baseline("A", c.code, today.isoformat(), root))
            self.assertTrue(observations.baseline("A", c.code, (today + timedelta(days=1)).isoformat(), root))

    def test_preserve_extensions(self):
        c = Card.from_dict(dict(research_card(checks=()).to_dict(), manual="保留"))
        self.assertEqual(c.to_dict()["manual"], "保留")
