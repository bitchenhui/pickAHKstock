import unittest
from unittest.mock import patch, Mock

from research import cli, llm, shortlist


class RecoveryTests(unittest.TestCase):
    def test_empty_and_truncated_responses_never_reposted(self):
        for choices in ([], [{"message": {"content": " "}}],
                        [{"finish_reason": "length", "message": {"content": ""}}],
                        [{"finish_reason": "length", "message": {"content": "半截结论"}}],
                        [{"finish_reason": "content_filter", "message": {}}]):
            with patch.object(llm.requests, "post") as post:
                post.return_value.json.return_value = {"choices": choices}
                with self.assertRaises(llm.LLMError):
                    llm._call_openai("https://example.invalid", "dummy", "test", "role", "facts")
                self.assertEqual(post.call_count, 1)

    def test_timeout_identifies_stage_without_request_details(self):
        with patch.object(llm, "configured", return_value=True), \
                patch.object(llm, "_card_facts", return_value=""), \
                patch.object(llm, "_call", side_effect=["ok", llm.requests.ReadTimeout("private")]) as call:
            with self.assertRaisesRegex(llm.LLMError, "^空方：ReadTimeout$"):
                llm.debate(Mock())
            self.assertEqual(call.call_count, 2)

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
