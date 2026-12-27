"""前瞻观察档案。按首次可见时间冻结事实，不回填早期预测。"""
from datetime import date, datetime
from hashlib import sha256
import json
from .card import CARD_DIR


def freeze(cards, root=CARD_DIR):
    folder = root / "_observations"
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    rows = []
    for c in cards:
        exp = c.expectations or {}
        ctx = c.market_context or {}
        rows.append(dict(market=c.market, code=c.code, status=c.status, quote=ctx.get("as_of"),
                         industry=ctx.get("industry"), cap=ctx.get("market_cap"),
                         turnover=ctx.get("turnover"), updated=c.updated,
                         sources=[dict(url=e.url, published=e.published, observed=e.observed)
                                  for e in c.evidence if e.url and e.url.startswith(("https://", "http://"))],
                         thesis_hash=sha256(str((c.view, c.invalidation)).encode()).hexdigest(),
                         financial_source=c.financials.source, quarters=c.financials.quarter_metrics,
                         eps=exp.get("eps_forecast") if exp.get("as_of") == now.date().isoformat() else None,
                         eps_source=exp.get("source"), fetched=exp.get("as_of")))
    rows.sort(key=lambda row: (row["market"], row["code"]))
    previous = max(folder.glob(now.strftime("%Y%m%d-*.json")), default=None)
    if previous and json.loads(previous.read_text())["rows"] == rows:
        return
    path = folder / (now.strftime("%Y%m%d-%H%M%S-%f") + ".json")
    with path.open("x") as out:
        json.dump(dict(at=now.isoformat(), rows=rows), out, ensure_ascii=False, indent=2)


def baseline(market, code, announcement, root=CARD_DIR):
    """只取严格早于公告日的已冻结快照，保留预测年度。"""
    date.fromisoformat(announcement)
    for path in sorted((root / "_observations").glob("*.json"), reverse=True):
        data = json.loads(path.read_text())
        if data["at"][:10] >= announcement:
            continue
        for row in data["rows"]:
            if row["market"] == market and row["code"] == code and row["eps"]:
                return row
    return None


def first_samples(root=CARD_DIR):
    seen = set()
    for path in sorted((root / "_intake").glob("*/*.json"), key=lambda p: p.name):
        data = json.loads(path.read_text())
        if data["status"] != "完成":
            continue
        for row in data["rows"]:
            key = data["market"], row["code"]
            if key in seen or row["reason"] == "重复":
                continue
            seen.add(key)
            yield dict(row, market=key[0], day=data["at"][:10])


def evaluate(samples, prices, indices):
    """按市场、首次入样批次、入选状态分层，缺价和未满窗保留分母。"""
    from .backtest import aligned_return, forward_return
    from statistics import median
    groups = {}
    for row in samples:
        m, code, day = row["market"], row["code"], row["day"]
        bars = prices.get((m, code), [])
        for hold in (20, 60):
            key = m, day, row["reason"], hold
            group = groups.setdefault(key, {"n": 0, "excess": []})
            group["n"] += 1
            r = forward_return(bars, day, hold)
            b = aligned_return(bars, indices.get(m, []), day, hold)
            if r is not None and b is not None:
                group["excess"].append(r - b)
    for key, group in groups.items():
        values = group["excess"]
        yield (*key, group["n"], len(values), median(values) if values else None)


if __name__ == "__main__":
    from .backtest import hk_index_bars, index_bars, load_prices
    samples = list(first_samples())
    today = date.today()
    start = min((date.fromisoformat(r["day"]) for r in samples), default=today)
    prices = {(r["market"], r["code"]): load_prices(r["code"], start, today)
              for r in samples if (today - date.fromisoformat(r["day"])).days >= 21}
    indices = {m: (hk_index_bars if m == "HK" else index_bars)(start, today)
               for m in {k[0] for k in prices}}
    print("市场 首次观察日 分组 窗口 总数 满窗且指数匹配 中位超额(小数)")
    for line in evaluate(samples, prices, indices):
        print(*line)
