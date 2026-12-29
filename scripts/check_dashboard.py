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
        assert rows.count() == 0 and panel.locator("#empty").is_visible()
        panel.locator('[data-kind="all"]').click()
        if panel.locator("#expand").is_visible():
            panel.locator("#expand").click()
        assert rows.count() == len(cards)
        rows.first.locator(".mark").click()
        page.reload()
        panel.locator("input").check()
        assert rows.count() == 1
        with page.expect_download() as export:
            page.locator("[data-export-xhs]").click()
        doc = export.value.path().read_text()
        assert "data-clock" in doc and "localStorage" not in doc and "data-key=" not in doc
        rows.first.locator(".mark").click()
        assert rows.count() == 0
        assert not errors, errors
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
    for offset, count in ((-1, "1"), (0, "0")):
        page.evaluate("""ms => {Date.now=()=>ms;window.dispatchEvent(new Event('pageshow'))}""",
                      int(tomorrow.timestamp() + offset) * 1000)
        assert page.inner_text('[data-kind="sell"] strong') == count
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
