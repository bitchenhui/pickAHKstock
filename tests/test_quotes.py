import unittest

from research.quotes import _align, _num, _parse_a, _parse_hk, tencent_symbol


def _a_payload(price="10.50", turnover_wan="12345.67", total_cap_yi="88.8",
               pe="20.5", pb="3.2", change_pct="1.23",
               as_of="2026/11/28 15:00:00", vol="1234") -> str:
    """A 股快照行：字段下标是腾讯接口的实测口径（见 _parse_a）。"""
    fields = [""] * 47
    fields[1] = "测试 股 "
    fields[3] = price
    fields[30] = as_of
    fields[32] = change_pct
    fields[36] = vol
    fields[37] = turnover_wan
    fields[39] = pe
    fields[45] = total_cap_yi
    fields[46] = pb
    return "~".join(fields)


def _hk_payload(price="10.50", turnover="9876543.0", total_cap_yi="105.0",
                shares="1000000000", lot="500", turnover_rate="1.5",
                pe="15.5", pb="2.5", change_pct="0.8", vol="2000000") -> str:
    """港股快照行：总市值取 [45]，用「总股本 [69] × 最新价」交叉验证。"""
    fields = [""] * 70
    fields[1] = "测试 股 "
    fields[3] = price
    fields[6] = vol
    fields[30] = "2026/11/28 16:00:00"
    fields[32] = change_pct
    fields[37] = turnover
    fields[39] = pe
    fields[45] = total_cap_yi
    fields[58] = pb
    fields[59] = turnover_rate
    fields[60] = lot
    fields[69] = shares
    return "~".join(fields)


class ParseATests(unittest.TestCase):
    def test_maps_fields_with_unit_conversion(self):
        snap = _parse_a("600001", _a_payload())
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual((snap.market, snap.code, snap.name), ("A", "600001", "测试股"))
        self.assertAlmostEqual(snap.price, 10.50)
        self.assertAlmostEqual(snap.turnover, 12345.67 * 1e4)     # 万元 → 元
        self.assertAlmostEqual(snap.market_cap, 88.8 * 1e8)      # 亿元 → 元
        self.assertAlmostEqual(snap.pe, 20.5)
        self.assertAlmostEqual(snap.pb, 3.2)
        self.assertAlmostEqual(snap.change_pct, 1.23)
        self.assertEqual(snap.as_of, "2026/11/28 15:00:00")
        self.assertAlmostEqual(snap.volume, 1234.0)              # 成交量，手

    def test_rejects_short_or_priceless_payload(self):
        self.assertIsNone(_parse_a("600001", "1~2~3"))
        self.assertIsNone(_parse_a("600001", _a_payload(price="0")))
        self.assertIsNone(_parse_a("600001", _a_payload(price="停牌")))

    def test_missing_optional_fields_become_none(self):
        snap = _parse_a("600001", _a_payload(total_cap_yi="", pe=""))
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertIsNone(snap.market_cap)
        self.assertIsNone(snap.pe)
        self.assertAlmostEqual(snap.turnover, 12345.67 * 1e4)    # 市值缺了不拖垮其余字段


class ParseHKTests(unittest.TestCase):
    def test_maps_fields_and_keeps_cap_that_cross_checks(self):
        snap = _parse_hk("00700", _hk_payload())
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual((snap.market, snap.code), ("HK", "00700"))
        self.assertAlmostEqual(snap.price, 10.50)
        self.assertAlmostEqual(snap.turnover, 9876543.0)          # 港股成交额本来就是元
        self.assertAlmostEqual(snap.market_cap, 105.0 * 1e8)     # 10.5 × 10 亿股 = 105 亿
        self.assertEqual(snap.lot_size, 500)
        self.assertAlmostEqual(snap.turnover_rate, 1.5)
        self.assertAlmostEqual(snap.volume, 2000000.0)           # 成交量，股

    def test_drops_cap_when_shares_disagree(self):
        # 总市值与「总股本 × 最新价」对不上时宁可空着，不挂错数
        snap = _parse_hk("00700", _hk_payload(total_cap_yi="300.0"))
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertAlmostEqual(snap.price, 10.50)
        self.assertIsNone(snap.market_cap)

    def test_rejects_short_or_priceless_payload(self):
        self.assertIsNone(_parse_hk("00700", "1~2~3"))
        self.assertIsNone(_parse_hk("00700", _hk_payload(price="0")))


class SymbolTests(unittest.TestCase):
    def test_exchange_prefixes(self):
        self.assertEqual(tencent_symbol("A", "600001"), "sh600001")
        self.assertEqual(tencent_symbol("A", "000002"), "sz000002")
        self.assertEqual(tencent_symbol("A", "300750"), "sz300750")
        self.assertEqual(tencent_symbol("A", "830001"), "bj830001")
        self.assertEqual(tencent_symbol("HK", "00700"), "r_hk00700")

    def test_unrecognized_prefix_left_as_is(self):
        self.assertEqual(tencent_symbol("A", "100001"), "100001")


class AlignTests(unittest.TestCase):
    def test_aligns_by_symbol_not_line_order(self):
        # 腾讯会跳过无数据标的：返回行序不可信，必须按 v_<symbol>= 的 key 对齐
        text = ("v_sz000002=2~乙~2.0~" + "~" * 64 + ";\n"
                "v_sh600001=1~甲~1.0~" + "~" * 64 + ";")
        lines = _align([("A", "600001"), ("A", "000002")], text)
        self.assertTrue(lines[0].startswith("v_sh600001=1~甲"))
        self.assertTrue(lines[1].startswith("v_sz000002=2~乙"))

    def test_missing_symbol_yields_empty_line(self):
        lines = _align([("A", "600001")], "v_sz000002=whatever")
        self.assertEqual(lines, ["v_sh600001="])


class NumTests(unittest.TestCase):
    def test_plain_floats_and_garbage(self):
        self.assertAlmostEqual(_num("1.5"), 1.5)
        self.assertIsNone(_num(""))
        self.assertIsNone(_num("abc"))
        self.assertIsNone(_num(None))


if __name__ == "__main__":
    unittest.main()
