"""在隔离缓存中只读探测，不打印外部错误正文，不保存研究卡。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from . import analysts, commodity, context, industry


def check_sw():
    return industry.industry_map(refresh=True).audit


def check_spot():
    missing = []
    for symbol in ("SI", "LC"):
        try:
            rows = commodity.series(symbol)
            print(symbol, rows[-1]["day"], rows[-1]["price"], len(rows))
        except Exception as exc:
            print(symbol, type(exc).__name__)
            missing.append(symbol)
    if missing:
        raise RuntimeError("未取得完整现货")
    return "已校验现货原表"


def check_f10():
    failures = []
    for code in ("600409", "600888", "603026"):
        track = context.fetch_capital(code)
        print(code, "资本轨迹", track.periods[:1])
        if not track.periods:
            failures.append(code)
    forecast = analysts.fetch("600409")
    print("600409 预期", forecast.coverage)
    if failures or any("取不到" in n for n in forecast.notes):
        raise RuntimeError("部分数据不完整")
    return "三张资本与一张预期完整"


if __name__ == "__main__":
    failed = False
    with ThreadPoolExecutor(3) as pool:
        jobs = {f.__name__: pool.submit(f) for f in (check_sw, check_spot, check_f10)}
        for name, job in jobs.items():
            try:
                print(date.today(), name, job.result())
            except Exception as exc:
                failed = True
                print(name, type(exc).__name__, str(exc) if isinstance(exc, industry.IndustryError) else "")
    raise SystemExit(int(failed))
