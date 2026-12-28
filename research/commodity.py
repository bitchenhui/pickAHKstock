# -*- coding: utf-8 -*-
"""盯的价格：行业共振判了「行业给的」，就要盯行业价格本身。

行业共振层的结论（如石大胜华 4/4 同向 = 电池行业给的）指向的是价格变量
（碳酸锂、工业硅……），但工具一直拿不到价格序列——判断只能停在定性。
按生意社现期表的固定品种和现货列，读取期货品种对应的
**现货价**日频序列（免登录），按卡片代码映射到该盯的品种。

诚实边界：
- 映射表是人工维护的（WATCHLIST），没映射的票明确跳过，不猜；
- 六氟磷酸锂等无公开日频现货的品种，用成本端/上游期货品种做**代理**，
  代理关系在名称里写明，不冒充该商品本身的价格；
- 水泥等无期货品种的，用建材链品种做代理并标注。
"""

from __future__ import annotations

import json
import warnings
import subprocess
import sys
import time
import math
from datetime import date, timedelta
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "pickahkstock" / "commodity"

# 代码 → 盯什么价。名称里写明口径：直接的写商品名，代理的写「（代理）」。
WATCHLIST: dict[str, list[dict]] = {
    "603026": [{"symbol": "LC", "name": "碳酸锂（六氟磷酸锂成本端代理）"}],
    "09696": [{"symbol": "LC", "name": "碳酸锂"}],
    "605358": [{"symbol": "SI", "name": "工业硅（硅片上游）"}],
    "002132": [{"symbol": "SI", "name": "工业硅（有机硅 DMC 上游代理）"}],
    "03323": [{"symbol": "SA", "name": "纯碱（建材链代理）"},
              {"symbol": "FG", "name": "玻璃（建材链代理）"}],
}

SOURCE = "生意社商品现货与期货价格对比表 · 现货列（元/吨）"


def _fetch_daily(start: str, end: str, symbols: list[str]) -> list[dict]:
    """兼容老版导入，自动刷新改用经核对的生意社原表。"""
    import akshare as ak

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        call = ak.futures_spot_price_daily
        try:
            frame = call(start, end, vars_list=symbols)
        except TypeError:
            # akshare 新版改了这个参数名（云端装到 1.20 时报 unexpected keyword）。
            # 退回「取全部品种再按代码筛」，不让整个盯价面挂掉。
            frame = call(start, end)
    rows = []
    for record in frame.to_dict("records"):
        day = str(record.get("date") or "")
        price = record.get("spot_price")
        symbol = str(record.get("symbol") or "")
        if day and price is not None and symbol in set(symbols):
            rows.append({"day": f"{day[:4]}-{day[4:6]}-{day[6:8]}", "symbol": symbol,
                         "price": float(price)})
    rows.sort(key=lambda row: row["day"])
    return rows


def _bounded_daily(start, end, symbol):
    """用子进程设置抓取硬上限，不让个别缺失日期阻塞后续卡片。"""
    marker = CACHE_DIR / f"{symbol}.failed"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if marker.exists() and 0 <= time.time() - marker.stat().st_mtime < 1800:
        raise RuntimeError(f"{symbol} 近期抓取失败，冷却中")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "research.commodity", start, end, symbol],
            capture_output=True, text=True, timeout=25, check=True)
        rows = json.loads(result.stdout)
        if not rows or not all(r["symbol"] == symbol and math.isfinite(r["price"])
                               and r["price"] > 0 and start <= r["day"].replace("-", "") <= end
                               for r in rows):
            raise RuntimeError(f"{symbol} 现货价缺失或异常")
        latest = date.fromisoformat(rows[-1]["day"])
        if latest > date.today() or (date.today() - latest).days > 3:
            raise RuntimeError(f"{symbol} 现货价过期")
    except Exception:
        marker.touch()
        raise
    marker.unlink(missing_ok=True)
    return rows


def series(symbol: str, lookback_days: int = 400) -> list[dict]:
    """某品种的现货价序列（保留历史，增量仅抓最近数日）。

    缓存存全量并集：下次只取「缓存最后一天 → 今天」的增量，
    避免每次都逐日重拉（akshare 这个接口对区间内每个交易日各请求一次）。
    """
    cache_file = CACHE_DIR / f"spot_{symbol}.json"
    cached: list[dict] = []
    if cache_file.exists():
        try:
            cached = [row for row in json.loads(cache_file.read_text(encoding="utf-8"))
                      if row.get("symbol") == symbol]
        except (ValueError, OSError):
            cached = []
    # 倒序取最新行，再有界回补最多 50 天，避免全历史堵住当天更新。
    start = date.today() - timedelta(days=min(lookback_days, 49))
    if cached:
        last = date.fromisoformat(cached[-1]["day"])
        latest_weekday = date.today() - timedelta(days=max(0, date.today().weekday() - 4))
        if latest_weekday <= last <= date.today():
            return cached
        if last > date.today():
            raise RuntimeError(f"{symbol} 缓存日期异常")
        if (len(cached) >= 31 and (last - date.fromisoformat(cached[-31]["day"])).days <= 49):
            start = max(start, last + timedelta(days=1))
    # 盘中今日原表尚未发布时，也复核上一交易日，不能因增量区间为空判整个品种失败。
    if cached:
        start = min(start, last)
    fresh = _bounded_daily(start.strftime("%Y%m%d"), date.today().strftime("%Y%m%d"), symbol)
    if cached and fresh[-1]["day"] < cached[-1]["day"]:
        raise RuntimeError(f"{symbol} 新抓取只返回更早的记录")
    merged = {row["day"]: row for row in cached}
    for row in fresh:
        merged[row["day"]] = row
    out = [merged[key] for key in sorted(merged)]
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", dir=CACHE_DIR, delete=False) as tmp:
        json.dump(out, tmp)
    Path(tmp.name).replace(cache_file)
    return out


def changes(rows: list[dict]) -> dict:
    """最新价、近 30/250 交易日涨跌幅、一年区间位置（0%=最低，100%=最高）。

    窗口不足时用可得窗口并标注（short_window=True），不冒充满窗口读数。
    """
    if not rows:
        return {}
    # 长断档之前的历史仍在缓存，不能拼成连续的 30/250 日窗口。
    for i in range(len(rows) - 1, 0, -1):
        if (date.fromisoformat(rows[i]["day"]) - date.fromisoformat(rows[i-1]["day"])).days > 5:
            rows = rows[i:]
            break
    prices = [row["price"] for row in rows]
    latest_day, latest = rows[-1]["day"], prices[-1]

    def _chg(window: int) -> tuple[float | None, bool]:
        if len(prices) <= 1:
            return None, False
        actual = min(window, len(prices) - 1)
        base = prices[-1 - actual]
        if base <= 0:
            return None, False
        return (latest / base) - 1, actual < window

    chg_30, short_30 = _chg(30)
    chg_250, short_250 = _chg(250)
    year = prices[-min(250, len(prices)):]
    low, high = min(year), max(year)
    position = (latest - low) / (high - low) if high > low else None
    return {"day": latest_day, "latest": latest,
            "chg_30d": chg_30, "chg_30d_short": short_30,
            "chg_250d": chg_250, "chg_250d_short": short_250,
            "low_250d": low, "high_250d": high,
            "position_250d": position}


def fill_commodities(card) -> dict:
    """把该盯的价格写进卡片 commodities 字段；无映射的票抛 KeyError 由调用方记 skip。"""
    watch = WATCHLIST.get(card.code)
    if not watch:
        raise KeyError(f"{card.code} 不在价格映射表（WATCHLIST），该盯什么价需要人定")
    from datetime import date as _date

    out: dict = {"as_of": _date.today().isoformat(), "source": SOURCE, "items": {}}
    failures = []
    for item in watch:
        try:
            rows = series(item["symbol"])
        except Exception as exc:
            failures.append(f"{item['symbol']} {type(exc).__name__}")
            previous = ((card.commodities or {}).get("items") or {}).get(item["symbol"])
            if previous:
                out["items"][item["symbol"]] = previous
            continue
        stats = changes(rows)
        stats["quote_status"] = "当日" if stats["day"] == _date.today().isoformat() else "最近可用，非当日报价"
        stats["name"] = item["name"]
        stats["url"] = "https://www.100ppi.com/sf/day-" + stats["day"] + ".html"
        stats["unit"] = "元/吨"
        stats["basis"] = {
            "FG": "玻璃现货，原表元/平方米 × 80 折吨",
            "SA": "纯碱现期表现货列",
            "LC": "碳酸锂现期表现货列，未区分工业级与电池级",
            "SI": "工业硅现期表现货列",
        }[item["symbol"]]
        stats["symbol"] = item["symbol"]
        stats["series_tail"] = rows[-10:]     # 最近 10 个点，供渲染画迷你走势
        out["items"][item["symbol"]] = stats
    out["as_of"] = min((item.get("day") or "" for item in out["items"].values()), default="")
    if failures:
        if len(out["items"]) < len(watch):
            out["as_of"] = ""
        out["failures"] = failures
        card.commodities = out
        raise RuntimeError("现货价未刷新，保留已有报价：" + "、".join(failures))
    card.commodities = out
    return out


if __name__ == "__main__":
    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        from .public_tables import spot_window
        from datetime import datetime
        start, end = (datetime.strptime(value, "%Y%m%d").date() for value in sys.argv[1:3])
        result = [r for r in spot_window(start, end, CACHE_DIR) if r["symbol"] == sys.argv[3]]
    print(json.dumps(result))
