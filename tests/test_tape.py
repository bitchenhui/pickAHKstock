from dataclasses import replace
from datetime import datetime, timedelta
import unittest

from research.card import Card
from research.tape import TZ, inspect, old_reference, pattern
from scripts.replay_dashboard import replay
from test_core import rising_bars


class TapeTests(unittest.TestCase):
    def setUp(self):
        self.card = Card("A", "000001", "示例")
        self.bars = [replace(b, turnover=b.close*b.volume) for b in
                     rising_bars(volume=4000000, last_volume=6000000)]

    def test_conditions_and_prefix(self):
        bars = self.bars
        self.assertEqual(pattern(bars, "A")[0], "放量突破")
        before = list(replay(bars, "A"))
        b = bars[-1]
        bars[-1] = replace(b, volume=4000000, turnover=4000000*b.close)
        self.assertEqual(pattern(bars, "A")[0], "趋势回踩")
        self.assertEqual(before[:-1], list(replay(bars, "A"))[:-1])
        bars[-1] = replace(b, volume=4600000, turnover=4600000*b.close)
        self.assertIsNone(pattern(bars, "A")[0])
        with self.assertRaises(ValueError):
            pattern(bars[-79:], "A")
        with self.assertRaises(ValueError):
            pattern(bars + [bars[-1]], "A")

    def test_snapshot_and_intraday_exclusion(self):
        bars = self.bars
        now = datetime.combine(bars[-1].day + timedelta(days=1), datetime.min.time(), TZ)
        fields = [""]*50
        fields[1:5] = ["示例", self.card.code, str(bars[-1].close), str(bars[-1].close)]
        fields[30], fields[36], fields[37], fields[45] = now.strftime("%Y%m%d%H%M%S"), "100", "40", "50"
        data = dict(fields=fields, fetched=now.isoformat(), key="sz000001",
                    bars=[[str(b.day), "", str(b.close)] for b in bars],
                    daily=[dict(date=str(b.day), open=b.open, close=b.close, high=b.high,
                                low=b.low, volume=b.volume, amount=b.turnover) for b in bars])
        data["daily"].append(dict(date=str(now.date()), close=900))
        self.assertEqual(inspect(self.card, data, now)["signal"], "放量突破")
        fields[45] = "500"
        self.assertTrue(inspect(self.card, data, now)["gate"])
        fields[3] = str(bars[-1].close * .95)
        self.assertEqual(inspect(self.card, data, now)["alarm"], "触及异动线")
        with self.assertRaises(ValueError):
            inspect(self.card, data, now + timedelta(days=1))
        fields[4] = "5"
        with self.assertRaises(ValueError):
            inspect(self.card, data, now)

    def test_old_conditions_do_not_become_exit(self):
        self.card.invalidation = ["收盘价≤12元（2ATR）"]
        self.assertTrue(old_reference(self.card, 12)[1])
        self.assertFalse(old_reference(self.card, 12.01)[1])
        self.card.invalidation = ["利润低于12元"]
        self.assertFalse(old_reference(self.card, 11)[1])
