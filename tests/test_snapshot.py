from datetime import date, timedelta
from unittest import TestCase

from research import llm, note, governance
from research.card import Card


class SnapshotTests(TestCase):
    def setUp(self):
        self.card = Card(market="HK", code="09696", name="测试", status="观察")
        self.card.debate = dict(as_of="2026-12-24", verdict="可进入持仓研究")

    def test_overnight(self):
        self.assertEqual(note._expiry(self.card), "2026-12-27")
        self.assertFalse(llm.cards_needing_debate([self.card], today="2026-12-27"))
        self.assertEqual(llm.cards_needing_debate([self.card], today="2026-12-28"), [self.card])
        self.card.status = "降级"
        self.assertNotIn("09696", note._snapshot([self.card]))

    def test_warning_and_export(self):
        self.card.debate["as_of"] = date.today().isoformat()
        self.card.market_context["debate_review"] = dict(as_of=self.card.debate["as_of"], reason="冲突")
        page = note.note_fragment(self.card)
        self.assertIn("生成时最终限制 · 仅供观察", page)
        self.assertNotIn("质量门通过", page)
        feed = note._xhs_feed([note._card_summary(self.card)])
        self.assertIn("仅供观察", feed)
        self.assertIn("对辩引用冲突", feed)
        self.assertIn(str(date.today()+timedelta(days=3)), note._snapshot([self.card]))

    def test_old_governance_and_short_window(self):
        item = dict(category="担保", detail="统计区间 55 次，金额 1（万元），占归母净资产 2800%", severity="高")
        self.card.scans = {"governance": [item]}
        self.card.commodities = {"items": {"LC": dict(chg_250d_short=True, chg_250d=.5, position_250d=.99)}}
        self.assertIn("非余额", governance.governance_detail(item))
        self.assertNotIn("2800%", llm._card_facts(self.card))
        self.assertIn("2800%", item["detail"])
        self.assertNotIn("99%", note._commodity_rows(self.card))
