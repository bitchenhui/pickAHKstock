"""按时间顺序回放量价形态，不使用当下市值、评级或后续价格。"""
from collections import Counter
import csv
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research.cli import _load_all_cards
from research.tape import CACHE, TZ, closed, pattern, symbol


def replay(bars, market):
    for end in range(80, len(bars)+1):
        day = bars[end-1].day
        try:
            signal, liquid, *_ = pattern(bars[end-80:end], market)
        except ValueError:
            yield day, "无法评估"
            continue
        yield day, (signal or "未触发") if liquid else "成交额拦截"


if __name__ == "__main__":
    writer = csv.writer(sys.stdout)
    writer.writerow(["市场", "代码", "股票", "收盘日", "量价回放"])
    counts = Counter()
    for card in _load_all_cards():
        data = json.loads((CACHE / (symbol(card) + ".json")).read_text())
        bars = closed(data, datetime.fromisoformat(data["fetched"]).astimezone(TZ).date().isoformat())
        for stamp, result in replay(bars, card.market):
            writer.writerow([card.market, card.code, card.name, stamp, result])
            counts[result] += 1
    print(counts, file=sys.stderr)
