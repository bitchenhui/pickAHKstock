"""独立行情缓存，只在显式刷新时访问腾讯与新浪，不回写研究卡片。"""
from __future__ import annotations
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import json
import math
import re
from statistics import mean, median

from retail_agent.core import Bar, Quote, eligible_quote
from .actions import _timestamp
from .quotes import tencent_symbol, _parse_a, _parse_hk

TZ = timezone(timedelta(hours=8))
CACHE = Path.home() / ".cache/pickahkstock/dashboard-v3"
URL = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={},day,,,240,"


def symbol(card):
    return tencent_symbol(card.market, card.code).replace("r_hk", "hk")


def refresh(cards, directory=CACHE):
    import requests
    import akshare as ak
    directory.mkdir(parents=True, exist_ok=True)

    def fetch(c):
        key = symbol(c)
        try:
            response = requests.get(URL.format(key), timeout=12)
            response.raise_for_status()
            raw = response.json()["data"][key]
            fields = raw["qt"][key]
            if fields[2] != c.code:
                raise ValueError("wrong code")
            frame = (ak.stock_zh_a_daily(symbol=key, adjust="") if c.market == "A"
                     else ak.stock_hk_daily(symbol=c.code, adjust=""))
            daily = frame.tail(245)[["date","open","high","low","close","volume","amount"]]
            data = dict(daily=json.loads(daily.to_json(orient="records",date_format="iso")), fetched=datetime.now(TZ).isoformat(), fields=fields, bars=raw["day"], key=key)
        except Exception as exc:  # 单股数据源失败不能覆盖为有效行情
            data = {"error": type(exc).__name__}
        tmp = directory / (key + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(directory / (key + ".json"))
        print(key, data.get("error") or len(data["bars"]))


    # 先标记本轮未完成，避免中途超时把旧缓存误当成本轮成功。
    for c in cards:
        (directory / (symbol(c) + ".json")).write_text('{"error":"pending"}')
    for c in cards:
        fetch(c)


def closed(data, today):
    # 不假设每个市场的收市竞价时间。最早在下一自然日计入当日线。
    daily = [Bar(date.fromisoformat(b["date"][:10]), *(float(b[k]) for k in
                ("open", "high", "low", "close", "volume", "amount")))
            for b in data["daily"] if b["date"][:10] < today]
    if not data["key"].startswith("hk"):
        return daily
    # 港股用腾讯整根不复权价量，新浪只补成交额，逐日核对日期、收盘和股数。
    by_date = {b.day.isoformat(): b for b in daily}
    out = []
    for row in data["bars"]:
        if row[0] >= today:
            continue
        other = by_date.get(row[0])
        o, c, h, low, vol = map(float, row[1:6])
        if not other or (other.close, other.volume) != (c, vol):
            out.clear()
            continue
        out.append(Bar(other.day, o, h, low, c, vol, other.turnover))
    return out


def pattern(bars, market):
    from retail_agent.core import _atr, price_pattern
    b = bars[-80:]
    if len(b) < 80 or any(x.day >= y.day for x, y in zip(b, b[1:])):
        raise ValueError("不足 80 根连续有序日线")
    for x in b:
        if not (all(math.isfinite(v) and v > 0 for v in
                    (x.open, x.high, x.low, x.close, x.volume, x.turnover))
                and x.low <= min(x.open, x.close) <= max(x.open, x.close) <= x.high):
            raise ValueError("日线价格或量额异常")
    if any(abs(y.close / x.close - 1) > (.3 if market == "A" else .5)
           for x, y in zip(b[-61:], b[-60:])):
        raise ValueError("不复权价格跳变")
    if not all(x.low - .01 <= x.turnover / x.volume <= x.high + .01 for x in b[-20:]):
        raise ValueError("成交额口径待核")
    c = b[-1].close
    ma20 = mean(x.close for x in b[-20:])
    ma60 = mean(x.close for x in b[-60:])
    high = max(x.high for x in b[-21:-1])
    ratio = b[-1].volume / mean(x.volume for x in b[-21:-1])
    atr = _atr(b)
    signal = price_pattern(c, ma20, ma60, high, ratio, atr / c)
    liquid = median(x.turnover for x in b[-20:]) >= (2e7 if market == "A" else 5e6)
    return signal, liquid, ma20, ma60, high, ratio, atr


def old_reference(card, close):
    """仅对明确标为 2ATR 的人民币旧线核对昨收，不推断有效性或历史首次触发。"""
    if card.market != "A":
        return "", False
    found = []
    for text in card.invalidation:
        match = re.search(r"(?:股价(?:收盘价?)?|收盘价)\s*(≤|跌破|低于)\s*(\d+(?:\.\d+)?)\s*元", text)
        if match and "2ATR" in text:
            found.append((match[1], float(match[2])))
    if len(found) != 1:
        return "", False
    op, line = found[0]
    below = close <= line if op == "≤" else close < line
    return f"昨收相对卡片旧线 {line:g} 元 {close-line:+.3f} · 旧线仅待核", below


def inspect(card, data, now):
    from .sentinel import NEAR_STOP_PCT, PULLBACK_TOL
    today = now.date().isoformat()
    fields = data["fields"]
    snap = (_parse_a if card.market == "A" else _parse_hk)(card.code, "~".join(fields))
    stamp = _timestamp(snap.as_of) if snap else ""
    fetched = datetime.fromisoformat(data["fetched"])
    if (data["key"] != symbol(card) or fields[2] != card.code or not snap or not stamp
            or stamp[:10] != today or not math.isfinite(snap.price)
            or not datetime.fromisoformat(stamp).replace(tzinfo=TZ) <= fetched <= now):
        raise ValueError("快照过期或标的异常")
    bars = closed(data, today)
    signal, liquid, m20, m60, high, ratio, atr = pattern(bars, card.market)
    last = bars[-1]
    check = [r for r in data["bars"] if r[0] < today]
    if ((now.date() - last.day).days > 3 or not check or [r[0] for r in check[-80:]] != [b.day.isoformat() for b in bars[-80:]]
            or check[-1][0] != last.day.isoformat() or float(check[-1][2]) != last.close
            or float(fields[4]) != last.close or abs(snap.price / last.close - 1) > .15):
        raise ValueError("昨收或快照口径冲突")
    q = Quote(card.market, card.code, snap.name, snap.price, snap.turnover, snap.market_cap)
    if card.market == "A" and (not snap.market_cap or not math.isfinite(snap.market_cap)):
        raise ValueError("总市值缺失")
    if card.market == "HK" and (not snap.turnover or not math.isfinite(snap.turnover)):
        raise ValueError("港股成交额缺失")
    allowed = eligible_quote(q) and liquid
    near = abs(snap.price / m60 - 1) <= PULLBACK_TOL
    line = last.close - 2 * atr
    if line <= 0:
        raise ValueError("异动线无效")
    distance = (snap.price / line - 1) * 100
    alarm = "触及异动线" if distance <= 0 else "接近异动线" if distance <= NEAR_STOP_PCT else ""
    # 次日突破上沿由含当日收盘的 MA20 方程反解，盘中量不当作全天量。
    prior = max(x.high for x in bars[-20:])
    limit = 1.12 * sum(x.close for x in bars[-19:]) / (20 - 1.12)
    need = 1.2 * mean(x.volume for x in bars[-20:])
    if not snap.volume or not math.isfinite(snap.volume) or snap.volume <= 0:
        raise ValueError("快照量缺失")
    vol = snap.volume * (100 if card.market == "A" else 1)
    gap = prior - snap.price
    diff = f"还差 {gap:.3f} 才到前高" if gap > 0 else "已越前高" if gap < 0 else "持平前高"
    trend = "趋势通过" if last.close > m60 and m20 > m60 else "趋势未过"
    gate = "" if allowed else "快照准入未过" if liquid else "成交额不足"
    pull_low = sum(x.close for x in bars[-19:]) / 19
    pull_high = 1.06 * sum(x.close for x in bars[-19:]) / (20 - 1.06)
    pull_gap = (f"需涨 {pull_low-snap.price:.3f}" if snap.price < pull_low else
                f"需跌 {snap.price-pull_high:.3f}" if snap.price > pull_high else "区间内")
    pull = f"回踩收盘区间 {pull_low:.3f}–{pull_high:.3f}（{pull_gap}） · 量 ≤ {need*1.1/1.2/1e4:.1f} 万股"
    old_line, below = old_reference(card, last.close)
    if below and not alarm:
        alarm = "旧线待核"
    return dict(old_line=old_line, pull=pull, price=snap.price, stamp=stamp, fetched=fetched.strftime("%m-%d %H:%M:%S"),
                signal=signal or "", near=near, alarm=alarm, gate=gate, distance=distance,
                status=f"{last.day:%m-%d} 收 {last.close:g} · {signal or trend} · 量比 {ratio:.2f}×",
                target=f"突破需收 > {prior:g}（{diff}） · 量 {vol/1e4:.1f} / {need/1e4:.1f} 万股",
                support=f"60 日均线 {m60:.3f} · 异动线 {line:.3f}（快照 {distance:+.1f}%）",
                detail=f"20 日均线 {m20:.3f}，ATR 占收盘 {atr/last.close:.2%}。"
                       f"今日突破收盘上限约 {limit:.3f}，还需收盘趋势、波动和流动性同时满足。"
                       f"不复权日线 {len(bars)} 根，截止 {last.day}。")


def load(card, directory=CACHE):
    try:
        data = json.loads((directory / (symbol(card) + ".json")).read_text())
        return inspect(card, data, datetime.now(TZ))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, IndexError, TypeError, ArithmeticError):
        return {"failed": True}


if __name__ == "__main__":
    from .cli import _load_all_cards
    refresh(_load_all_cards())
