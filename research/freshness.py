"""披露窗口与数据时钟。线上任务统一使用北京时间。"""
from datetime import date, datetime, timedelta
from calendar import monthrange
import re


def periods(today=None):
    today = today or date.today()
    return sorted((d.isoformat() for year in (today.year - 1, today.year, today.year + 1)
                   for month in (3, 6, 9, 12)
                   for d in [date(year, month, monthrange(year, month)[1])]
                   if -45 <= (today - d).days <= 150), reverse=True)


def cached_today(path):
    return path.exists() and datetime.fromtimestamp(path.stat().st_mtime).date() == date.today()


def parse_day(value):
    match = re.match(r"(\d{4})[/-]?(\d{2})[/-]?(\d{2})", str(value or ""))
    try:
        return date(*map(int, match.groups())) if match else None
    except ValueError:
        return None


def recent(value, days=3):
    day = parse_day(value)
    return day is not None and timedelta() <= date.today() - day <= timedelta(days=days)


def source_problems(card):
    """看有效数据行日期，抓取时间不能替代成交日。供清单、页面和 health 共用。"""
    from .commodity import WATCHLIST
    context = card.market_context or {}
    problems = []
    if context.get("refresh_pending"):
        problems.append("整卡刷新未完成，停在 " + str(context["refresh_pending"]))
    if context.get("refresh_failures"):
        problems.append("刷新失败，旧值待核 " + "、".join(context["refresh_failures"]))
    if card.market == "A":
        for label, stamp in (
            ("参考线", context.get("bars_as_of")),
            ("行业共振", (context.get("refreshed") or {}).get("行业共振")),
            ("量能", ((card.inputs or {}).get("volume") or {}).get("as_of")),
            ("成交额", ((card.execution or {}).get("liquidity") or {}).get("as_of")),
        ):
            if not recent(stamp):
                problems.append(f"{label}过期或缺失 {stamp or '未知'}")
        coverage = (card.industry_context or {}).get("coverage") or {}
        if coverage and (not recent(coverage.get("quote_day")) or not recent(coverage.get("fetched"))
                         or coverage.get("missing") or coverage.get("mapped") != coverage.get("pool")):
            problems.append("申万成分覆盖不足或指数核对过期")
        if ((card.execution or {}).get("liquidity") or {}).get("verified") is not True:
            problems.append("成交额单位未核")
    scans = (card.scans or {}).get("segment_as_of") or {}
    for key in ("risks", "holders", "governance" if card.market == "A" else "business"):
        if not recent(scans.get(key)):
            label = {"risks": "风险公告", "holders": "增减持", "governance": "治理", "business": "经营回顾"}[key]
            problems.append(f"{label}过期或缺失 {scans.get(key) or '未知'}")
    items = (card.commodities or {}).get("items") or {}
    for spec in WATCHLIST.get(card.code, []):
        symbol = spec["symbol"]
        item = items.get(symbol) or {}
        day = item.get("day")
        if not recent(day) or not item.get("latest"):
            problems.append(f"商品 {symbol} 过期或缺失 {day or '未知'}")
    return problems
