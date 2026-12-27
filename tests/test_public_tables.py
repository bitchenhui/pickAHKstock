from contextlib import nullcontext
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from research import public_tables as tables


class SourceTests(TestCase):
    def table(self, price="12.25", symbol="玻璃", code="959"):
        return f"""<title>2026年12月05日商品现货与期货价格对比表</title>
        2026年12月05日 16:30 来源：生意社
        商品 现货 最近合约 主力合约
        <table><tr><td>氢氧化锂</td><td>1</td></tr>
        <tr><td><a href="/sf/{code}.html">{symbol}</a></td><td>{price}</td>
        <td>2701</td><td>903</td><td><table><tr><td>77</td></tr></table></td>
        <td>2703</td><td>908</td><td><table><tr><td>72</td></tr></table></td></tr></table>
        玻璃现货为元/平方米，其余元/吨。"""

    def test_spot_not_contract_and_unrelated_row(self):
        result = tables.spot_rows(self.table(), date(2026, 12, 5))
        self.assertEqual(result["FG"]["raw"], 12.25)
        self.assertEqual(result["FG"]["price"], 980)
        self.assertEqual(result["FG"]["unit"], "元/平方米")
        self.assertEqual(set(result), {"FG"})

    def test_wrong_day_product_multiplier_or_missing_units(self):
        day = date(2026, 12, 5)
        with self.assertRaises(ValueError):
            tables.spot_rows(self.table(), date(2026, 12, 4))
        self.assertFalse(tables.spot_rows(self.table("980"), day))
        self.assertFalse(tables.spot_rows(self.table(code="1162"), day))
        self.assertFalse(tables.spot_rows(self.table().replace("平方米", "吨"), day))
        self.assertFalse(tables.spot_rows(self.table("NaN"), day))
        self.assertFalse(tables.spot_rows(self.table("980", "氢氧化锂", "1162"), day))

    def test_bad_history_does_not_erase_new_quote(self):
        page = Mock()
        page.content.side_effect = [self.table().replace("05日", "04日"), "<html>失败</html>"]
        with TemporaryDirectory() as tmp, patch.object(tables, "public_page", return_value=nullcontext(page)), \
                patch.object(tables.time, "sleep"):
            rows = tables.spot_window(date(2026, 12, 3), date(2026, 12, 4), Path(tmp))
        self.assertEqual([r["day"] for r in rows], ["2026-12-04"])

    def test_truncated_members_or_pagination(self):
        for count, nxt in [(3, None), (1, "next")]:
            with self.assertRaises(ValueError):
                tables.sw_rows(dict(code="200", data=dict(count=count, next=nxt, results=[{}])))

    def test_future_and_duplicate_components_rejected(self):
        indices = [dict(swindexcode="801081", swindexname="半导体")]
        row = dict(stockcode="605358", beginningdate="2026-12-25T08:00:00+08:00")
        def check(day, rows):
            return tables.sw_members(indices, {"801081": dict(code="200", data=dict(
                count=len(rows), results=rows))}, day)
        with self.assertRaises(ValueError):
            check(date(2026, 12, 24), [row])
        with self.assertRaises(ValueError):
            check(date(2026, 12, 25), [row, row])
        self.assertEqual(check(date(2026, 12, 25), [row]), ({"605358": "半导体"}, {"801081": 1}))

    def test_retry_one_truncated_financial_response_without_merging(self):
        from research import ths
        with patch.object(ths.requests, "get") as get:
            get.return_value.json.side_effect = [ValueError("truncated"), {"flashData": "complete"}]
            self.assertEqual(ths._get_json("test"), {"flashData": "complete"})
            self.assertEqual(get.call_count, 2)
        with patch.object(ths.requests, "get") as get:
            get.return_value.json.side_effect = ValueError("truncated")
            with self.assertRaises(ths.ThsError):
                ths._get_json("test")
            self.assertEqual(get.call_count, 2)
