"""本地 Chrome 冒烟测试，仅读取卡片，所有测试产物放临时目录。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from research.cli import _load_all_cards
from research.note import notebook_fragment, save_document
from test_actions import example


def check(browser, folder):
    path = folder / "index.html"
    cards = _load_all_cards()
    save_document(notebook_fragment(cards), path, "真实卡片", dark=True)
    for width in (320, 390, 1440):
        page = browser.new_page(viewport={"width": width, "height": 844})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("request", lambda req: errors.append(req.url) if req.url.startswith("http") else None)
        page.goto(path.as_uri())
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        panel = page.locator("#actions")
        rows = panel.locator("article:visible")
        panel.locator('[data-kind="buy"]').click()
        count = panel.locator('[data-kind="buy"] strong').inner_text()
        assert rows.count() == min(5, int(count) if count.isdigit() else 0)
        panel.locator('[data-kind="all"]').click()
        if panel.locator("#expand").is_visible():
            panel.locator("#expand").click()
        assert rows.count() == len(cards)
        rows.first.locator(".mark").click()
        rows.first.locator(".edit").click()
        rows.first.locator('[data-price="buy"]').fill("12345.6789")
        rows.first.locator(".save").click()
        page.reload()
        panel.locator("#held-only").check()
        assert rows.count() == 1
        assert "12345.6789" in rows.first.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        with page.expect_download() as export:
            page.locator("[data-export-xhs]").click()
        doc = export.value.path().read_text()
        assert "data-clock" in doc and "localStorage" not in doc and "data-key=" not in doc
        assert "12345.6789" not in doc and "pickAHKstock.prices" not in doc
        rows.first.locator(".edit").click()
        rows.first.locator(".clear").click()
        assert rows.first.locator(".personal").is_hidden()
        rows.first.locator(".mark").click()
        assert rows.count() == 0
        assert not errors, errors
        page.close()

    # 同一合成股测试买价、止盈、止损，风险冲突不改变个人价格比较。
    for market, currency in (("A", "CNY"), ("HK", "HKD")):
        c = example("观察")
        c.market, c.code = market, "600001" if market == "A" else "00001"
        c.debate["verdict"] = "证据冲突"
        save_document(notebook_fragment([c]), path, "假设示例", dark=True)
        page = browser.new_page(viewport={"width": 320, "height": 844})
        errors = []
        page.on("request", lambda req: errors.append(req.url) if req.url.startswith("http") else None)
        page.goto(path.as_uri())
        row = page.locator("#actions article")
        def set_prices(buy, take, stop):
            if row.locator(".editor").is_hidden():
                row.locator(".edit").click()
            for kind, value in zip(("buy", "take", "stop"), (buy, take, stop)):
                row.locator(f'[data-price="{kind}"]').fill(value)
            row.locator(".save").click()
        line = row.locator(".personal")
        set_prices("-1", "11", "15")
        assert "正数" in row.inner_text()
        set_prices("12.5", "11", "15")
        assert "高于" in row.inner_text()
        set_prices("12.5", "14", "11")
        assert "快照已到价" in line.inner_text() and "未持有" in line.inner_text()
        assert "风险待核" in row.inner_text() and "暂不可评估" in page.inner_text('[data-kind=buy]')
        row.locator(".mark").click()
        assert "还需涨 1.5 " + currency in line.inner_text()
        set_prices("12", "12.5", "11")
        assert "还需跌 0.5 " + currency in line.inner_text()
        assert f"止盈 12.5 {currency} · 快照已到价" in line.inner_text()
        set_prices("", "15", "12.5")
        assert f"止损 12.5 {currency} · 快照已到价" in line.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.evaluate("Date.now=()=>0;window.dispatchEvent(new Event('pageshow'))")
        assert "已到价" not in line.inner_text() and "暂停" in line.inner_text()
        assert not errors
        page.close()

    c = example("淘汰")
    save_document(notebook_fragment([c]), path, "合成案例", dark=True)
    page = browser.new_page()
    page.add_init_script("Object.defineProperty(window,'localStorage',{get(){throw Error()}})")
    page.goto(path.as_uri())
    page.locator(".mark").click()
    assert "临时" in page.inner_text("#privacy")
    now = datetime.now(timezone(timedelta(hours=8)))
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    for offset, count in ((-1, "1"), (0, "待核")):
        page.evaluate("""ms => {Date.now=()=>ms;window.dispatchEvent(new Event('pageshow'))}""",
                      int(tomorrow.timestamp() + offset) * 1000)
        assert page.inner_text('[data-kind="sell"] strong') == "1"
        assert ("清仓" in page.inner_text("#actions article")) == (offset < 0)
    assert "跨日" in page.inner_text("#notice")
    assert not page.locator("[data-same-day]:visible").count()
    assert "清仓" not in page.inner_text("#actions article")
    page.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        check(browser, Path(tmp))
        browser.close()
        print("Dashboard browser checks passed")
