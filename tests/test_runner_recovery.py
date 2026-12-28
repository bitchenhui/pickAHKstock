import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from research import analysts, card, commodity, context, deepdive, freshness, public_tables


class RunnerRecoveryTests(unittest.TestCase):
    def test_cross_check_previous_close_preserves_day(self):
        anchor = dict(swindexcode="801012", l8=2132.23, l3=2149.97)
        today = date.today()
        previous = (today - timedelta(days=1)).isoformat()
        row = dict(swindexcode="801012", closeindex=2149.97, bargaindate=previous)
        match = public_tables.match_close
        self.assertEqual(match(anchor, row, today), (previous, "昨收"))
        for bad in [dict(closeindex=2148), dict(bargaindate=today.isoformat()),
                    dict(swindexcode="801013"), dict(bargaindate="2000-01-01")]:
            with self.assertRaises(ValueError):
                match(anchor, dict(row, **bad), today)

    def test_killed_before_completion_retains_marker_and_old_data(self):
        with tempfile.TemporaryDirectory() as td, patch.object(card, "CARD_DIR", Path(td)):
            c = card.Card(market="A", code="002167", name="测试")
            c.market_context["bars_as_of"] = "2026-12-25"
            c.save()
            with patch.object(deepdive, "fill_quote", side_effect=SystemExit):
                with self.assertRaises(SystemExit):
                    deepdive.deep_dive(c.market, c.code)
            deepdive.mark_interrupted(c.market, c.code, "124")
            saved = card.Card.load(c.market, c.code)
            self.assertEqual(saved.market_context["bars_as_of"], "2026-12-25")
            self.assertIn("124", freshness.source_problems(saved)[0])
            self.assertIn("行情快照", freshness.source_problems(saved)[0])

    def test_stuck_source_does_not_swallow_deadline(self):
        def slow():
            try:
                time.sleep(1)
            except Exception:
                return
        with self.assertRaises(TimeoutError):
            deepdive.bounded_face(.02, slow)
        self.assertEqual(deepdive.bounded_face(.02, lambda: 1), 1)

    def test_bounded_retries(self):
        good = {"title": ["a"], "report": [["2026-09-30"]]}
        with patch.object(context, "_read_statement", side_effect=[{}, good]) as src:
            self.assertEqual(context._f10_statement("600409", "cash"), good)
            self.assertEqual(src.call_count, 2)
        with patch.object(analysts, "fetch_reports", side_effect=TimeoutError) as src:
            with self.assertRaises(TimeoutError):
                analysts._retry_source(src, "600409")
            self.assertEqual(src.call_count, 2)

    def test_latest_cached_date_included_in_increment(self):
        import json
        today = date.today()
        rows = [dict(day=(today - timedelta(days=n)).isoformat(), symbol="SI", price=1)
                for n in range(34, 3, -1)]
        with tempfile.TemporaryDirectory() as td, patch.object(commodity, "CACHE_DIR", Path(td)), \
                patch.object(commodity, "_bounded_daily", return_value=rows[-1:]) as fetch:
            Path(td, "spot_SI.json").write_text(json.dumps(rows))
            commodity.series("SI")
            self.assertEqual(fetch.call_args.args[0], rows[-1]["day"].replace("-", ""))
