from datetime import date, timedelta
import unittest

from research.actions import reviews
from research.card import LogEntry
from research.note import notebook_fragment
from research.shortlist import passes_gate
import test_note


def example(status):
    c = test_note.RenderTests()._full_card()
    day = date.today().isoformat()
    c.market_context["as_of"] = day + " 00:00:00"
    c.market_context["price"] = 12.5
    c.market_context["refreshed"]["行情快照"] = day
    c.status = status
    claim = "2026 年度净利润低于 1 亿元"
    c.invalidation = [claim]
    c.log = [LogEntry(day, claim, "观察", status)]
    e = c.evidence[0]
    e.claim, e.published, e.observed, e.value = claim, day, day, "0.6 亿元"
    return c


class ActionTests(unittest.TestCase):
    def test_no_entry_even_when_gate_passes(self):
        c = example("观察")
        c.debate["verdict"] = "可进持仓研究"
        c.market_context["market_regime"]["state"] = "上行"
        self.assertTrue(passes_gate(c))
        self.assertFalse(reviews([c])[0].exit_action)
        self.assertIn('data-kind="buy">买入策略<strong>未配置', notebook_fragment([c]))

    def test_confirmed_exit(self):
        for status, action in (("降级", "减仓"), ("淘汰", "清仓")):
            c = example(status)
            self.assertEqual(reviews([c])[0].exit_action, action)
            self.assertIn(f'data-exit="{action}"', notebook_fragment([c]))
            c.log[-1].at = "2000-01-01"
            self.assertFalse(reviews([c])[0].exit_action)

    def test_exit_citation_with_unexpired_disclosure(self):
        c = example("降级")
        c.log[-1].event = "年报确认盈利不达标 失效依据[E1]"
        c.evidence[0].observed = c.evidence[0].published = (date.today() - timedelta(days=3)).isoformat()
        c.log[-1].at = (date.today() - timedelta(days=2)).isoformat()
        c.evidence[0].next_check = date.today().isoformat()
        self.assertEqual(reviews([c])[0].exit_action, "减仓")
        c.log[-1].event = "另见 [E1]"
        self.assertFalse(reviews([c])[0].exit_action)
        c.log[-1].event = "年报确认盈利不达标 失效依据[E2]"
        self.assertFalse(reviews([c])[0].exit_action)
        c.log[-1].event = "年报确认盈利不达标 失效依据[E1]"
        c.evidence[0].next_check = (date.today() - timedelta(days=1)).isoformat()
        self.assertFalse(reviews([c])[0].exit_action)

    def test_quote_needs_actual_time_and_success(self):
        c = example("观察")
        self.assertTrue(reviews([c])[0].usable)
        for value in ("", date.today().isoformat(), date.today().isoformat()+" 25:00:00"):
            c.market_context["as_of"] = value
            self.assertFalse(reviews([c])[0].usable)
        c = example("观察")
        c.market_context["refresh_failures"] = {"行情快照":"失败"}
        self.assertFalse(reviews([c])[0].usable)

    def test_counterexamples(self):
        for change in (
            lambda c: c.market_context.update(refresh_pending="行情"),
            lambda c: c.market_context.update(refresh_failures={"行情": "失败"}),
            lambda c: c.market_context.update(as_of="2000-01-01"),
            lambda c: c.market_context.update(as_of="2999-01-01"),
            lambda c: c.market_context.update(price=float("nan")),
            lambda c: c.market_context["refreshed"].pop("行情快照"),
            lambda c: c.debate.update(verdict="证据冲突"),
            lambda c: setattr(c.evidence[0], "claim", "无关公告"),
            lambda c: setattr(c.evidence[0], "url", ""),
            lambda c: setattr(c.evidence[0], "status", "待核实"),
            lambda c: c.invalidation.clear(),
        ):
            c = example("降级")
            change(c)
            self.assertFalse(reviews([c])[0].exit_action)
        a, b = example("降级"), example("观察")
        b.code = "600002"
        b.market_context["market_regime"]["state"] = "上行"
        self.assertFalse(any(r.exit_action for r in reviews([a, b])))

    def test_empty_and_escape(self):
        self.assertIn("继续观察<strong>0", notebook_fragment([]))
        c = example("降级")
        c.log[-1].event = "<script>bad()</script>"
        self.assertNotIn(c.log[-1].event, notebook_fragment([c]))
