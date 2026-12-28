"""按原站发布的表头、日期和代码校验公开数据。用独立浏览器会话加载动态页面。"""
from contextlib import contextmanager
from datetime import date, timedelta
import json
import math
import re
import time

from .freshness import recent


@contextmanager
def public_page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as api:
        browser = api.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(8000)
            yield page
        finally:
            browser.close()


SW = "https://www.swsresearch.com/institute-sw/api/index_publish/"
LEVEL = {"first": "一级行业", "second": "二级行业"}


def sw_rows(payload):
    data = payload["data"]
    if (str(payload["code"]) != "200" or data.get("next") or not data["results"]
            or len(data["results"]) != data["count"]):
        raise ValueError("申万返回分页或缺行")
    return data["results"]


def sw_members(indices, components, day):
    """官方已发布指数的成分，不推断未发布的小行业。"""
    mapping, counts = {}, {}
    for index in indices:
        code, name = index["swindexcode"], index["swindexname"].strip()
        if not name or code in counts or not re.fullmatch(r"8\d{5}", code):
            raise ValueError("申万指数代码或名称异常")
        rows = sw_rows(components[code])
        counts[code] = len(rows)
        for row in rows:
            stock = row["stockcode"]
            since = date.fromisoformat(row["beginningdate"][:10])
            if stock in mapping or not re.fullmatch(r"\d{6}", stock) or since > day:
                raise ValueError(f"申万成分重复、无效或未生效 {stock}")
            mapping[stock] = name
    if len(set(mapping.values())) != len(indices):
        raise ValueError("行业名称冲突")
    return mapping, counts


def match_close(anchor, last, today):
    """盘中现价和上一交易日的收盘不能混比。保留真实日线日期。"""
    day = last["bargaindate"][:10]
    if not recent(day) or last["swindexcode"] != anchor["swindexcode"]:
        raise ValueError("申万日线过期或代码不一致")
    close = float(last["closeindex"])
    if math.isclose(float(anchor["l8"]), close, abs_tol=.01):
        return day, "最新价"
    if day < today.isoformat() and math.isclose(float(anchor["l3"]), close, abs_tol=.01):
        return day, "昨收"
    raise ValueError("申万日线与目录价格不一致")


def sw_snapshot(level):
    url = SW + "current/?page=1&page_size=500&indextype=" + LEVEL[level]
    with public_page() as page:
        page.goto(url, wait_until="domcontentloaded")
        def get(endpoint):
            return page.evaluate("""async url => {
                const response = await fetch(url, {headers:{Accept:'application/json'},
                    signal:AbortSignal.timeout(8000)});
                if (!response.ok) throw Error(response.status);
                return response.json();
            }""", endpoint)

        indices = sw_rows(get(url))
        if len(indices) < (120 if level == "second" else 31):
            raise ValueError("申万已发布行业数量异常")
        # 成分接口只给计入日期。单独核对发布批次的指数日线，不能把抓取日当成交日。
        anchor = indices[0]
        code = anchor["swindexcode"]
        last = get(SW + f"trend/?swindexcode={code}&period=DAY")["data"][-1]
        day, basis = match_close(anchor, last, date.today())
        if basis == "昨收":
            other = indices[1]
            second = get(SW + f"trend/?swindexcode={other['swindexcode']}&period=DAY")["data"][-1]
            if match_close(other, second, date.today()) != (day, basis):
                raise ValueError("申万昨收交叉核对不一致")
        components = {}
        for start in range(0, len(indices), 4):
            keys = [idx["swindexcode"] for idx in indices[start:start + 4]]
            endpoints = [SW + f"details/component_stocks/?swindexcode={key}&page=1&page_size=10000"
                         for key in keys]
            batch = page.evaluate("""urls => Promise.all(urls.map(async url => {
                try {
                    const r = await fetch(url, {signal:AbortSignal.timeout(8000)});
                    if (r.ok) return await r.json();
                } catch {}
                return null;
            }))""", endpoints)
            for key, endpoint, payload in zip(keys, endpoints, batch):
                try:
                    sw_rows(payload)
                except (ValueError, TypeError, KeyError):
                    time.sleep(.5)
                    payload = get(endpoint)
                    sw_rows(payload)
                components[key] = payload
            time.sleep(.3)
    mapping, counts = sw_members(indices, components, date.today())
    if len(mapping) < 5000:
        raise ValueError("申万证券覆盖异常")
    return dict(mapping=mapping, counts=counts, quote_day=day, anchor=code, basis=basis,
                fetched=date.today().isoformat(), url=url)


PPI = "https://www.100ppi.com/sf/"
PRODUCTS = {"SI": ("工业硅", "238"), "LC": ("碳酸锂", "1162"),
            "SA": ("纯碱", "737"), "FG": ("玻璃", "959")}


def spot_rows(html, day):
    from bs4 import BeautifulSoup
    doc = BeautifulSoup(html, "lxml")
    stamp = rf"{day.year}年0?{day.month}月0?{day.day}日"
    text = re.sub(r"\s+", "", doc.get_text())
    if (not doc.title or not re.match(stamp + "商品现货与期货价格对比表", doc.title.get_text())
            or not re.search(stamp + r"\d{1,2}:\d{2}来源：生意社", text)
            or "商品现货最近合约主力合约" not in text or "其余元/吨" not in text):
        raise ValueError("生意社日期、单位或表头不匹配")
    out = {}
    for symbol, (name, code) in PRODUCTS.items():
        for link in doc.select(f'a[href$="/sf/{code}.html"]'):
            if link.get_text(strip=True) != name:
                continue
            cells = link.find_parent("tr").find_all("td", recursive=False)
            if len(cells) != 8 or cells[0].get_text(strip=True) != name:
                continue
            try:
                raw = float(cells[1].get_text(strip=True))
                if symbol == "FG" and "玻璃现货为元/平方米" not in text:
                    continue
                price = round(raw * (80 if symbol == "FG" else 1), 4)
                # 最近合约和主力的现期差只做量纲核验，绝不填进现货列。
                for col in (3, 6):
                    futures = float(cells[col].get_text(strip=True))
                    spread = float(cells[col+1].find("td").get_text(strip=True))
                    if not math.isfinite(spread) or not math.isfinite(futures) or abs(price-futures-spread) > 1:
                        raise ValueError("现期差对账失败")
            except (ValueError, AttributeError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue
            if symbol in out:
                raise ValueError("重复品种")
            out[symbol] = dict(symbol=symbol, day=day.isoformat(), price=price,
                               raw=raw, unit="元/平方米" if symbol == "FG" else "元/吨")
    return out


def spot_window(start, end, cache):
    """最新交易日优先，单日失败不阻断其它日，四品种共享原站表格。"""
    cache.mkdir(parents=True, exist_ok=True)
    rows = []
    day = end
    deadline = time.monotonic() + 18
    with public_page() as page:
        while day >= start and time.monotonic() < deadline:
            current = day
            day -= timedelta(days=1)
            if current.weekday() >= 5:
                continue
            path = cache / f"ppi-{current}.json"
            try:
                if path.exists():
                    parsed = json.loads(path.read_text())
                else:
                    page.goto(PPI + f"day-{current}.html", wait_until="domcontentloaded", timeout=4500)
                    page.locator(".xqb-tit").first.wait_for(state="attached", timeout=3500)
                    parsed = spot_rows(page.content(), current)
                    if len(parsed) == len(PRODUCTS):
                        tmp = path.with_suffix(".tmp")
                        tmp.write_text(json.dumps(parsed))
                        tmp.replace(path)
                    time.sleep(.15)
                rows.extend(parsed.values())
            except Exception as exc:
                import sys
                print(f"生意社 {current} 无有效原表 {type(exc).__name__}", file=sys.stderr)
                continue
    return sorted(rows, key=lambda r: r["day"])


if __name__ == "__main__":
    import sys
    print(json.dumps(sw_snapshot(sys.argv[1])))
