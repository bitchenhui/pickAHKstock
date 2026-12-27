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
