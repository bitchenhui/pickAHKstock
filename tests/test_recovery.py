import unittest
from unittest.mock import patch, Mock

from research import cli, llm, shortlist


class RecoveryTests(unittest.TestCase):
    def test_limit_to_failed_record(self):
        card = Mock(market="A", code="002044", debate={"as_of": "2026-12-24"},
                    market_context={"debate_failed_at": "2026-12-28T13:58:20"})
        with patch.object(cli.Card, "load", return_value=card) as load, \
                patch.object(llm, "configured", return_value=True), \
                patch.object(llm, "debate_state", return_value="stale"), \
                patch("research.freshness.recent", return_value=True), \
                patch("research.freshness.source_problems", return_value=[]) as problems, \
                patch.object(cli, "_debate_one", return_value=(True, "")) as run, \
                patch("sys.stdout"):
            cli.retry_002044()
            load.assert_called_once_with("A", "002044")
            problems.return_value = ["商品过期"]
            with self.assertRaises(SystemExit):
                cli.retry_002044()
            problems.return_value = []
            card.market_context.clear()
            with self.assertRaises(SystemExit):
                cli.retry_002044()
            run.assert_called_once_with(card, compact=True)

    def test_compact_retry_keeps_quotes_without_legacy_values(self):
        facts = llm._compact_facts("情景·旧估值\n流动性：单日混均值\n盯的价格：新值\n研究主线：盈利")
        self.assertNotIn("旧估值", facts)
        self.assertNotIn("混均值", facts)
        self.assertIn("新值", facts)
        self.assertIn("未经复核", facts)

    def test_empty_side_stops_and_preserves(self):
        for side, answers in [("多方", [" "]), ("空方", ["ok", ""])]:
            card = Mock(debate={"verdict": "旧判断"})
            with patch.object(llm, "configured", return_value=True), \
                    patch.object(llm, "_card_facts", return_value=""), \
                    patch.object(llm, "plain_conclusion", return_value={}), \
                    patch.object(llm, "_call", side_effect=answers) as call:
                ok, message = cli._debate_one(card)
                self.assertFalse(ok)
                self.assertIn(side, message)
                self.assertEqual(call.call_count, len(answers))
                self.assertEqual(card.debate, {"verdict": "旧判断"})
                card.save.assert_not_called()

    def test_warning_expires_with_replaced_debate(self):
        card = Mock(debate={"as_of": "2026-12-27"}, market_context={
            "debate_review": {"as_of": "2026-12-27", "reason": "旧市值"}})
        self.assertIn("旧市值", shortlist.debate_warning(card))
        card.debate["as_of"] = "2026-12-28"
        self.assertFalse(shortlist.debate_warning(card))
