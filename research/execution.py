# -*- coding: utf-8 -*-
"""执行层：进出得去吗（流动性门槛）+ 现在相对大盘强不强（相对强度）。

边界（先说清）：这里**不产生买卖点**。流动性是执行保护（strategy-v1
可投资性检查里一直没做的一条），相对强度是市场确认——与「高 beta
双向放大」的诊断（v4）同构，回答「这只票现在比大盘强还是弱」。
它们都是反应式检查，不是预测：预测买卖点的指标在这个仓库里
必须先过十三期基础率检验（regime 的 MA60 过了，别的还没轮到）。
"""

from __future__ import annotations

from functools import lru_cache
from datetime import date, timedelta
from pathlib import Path


# 流动性分级：日均成交额 ÷ 单笔金额的倍数。20 倍以下冲击显著。
LIQUID_DANGER = 20
LIQUID_CAUTION = 100

ACCOUNT_FILE = Path(__file__).resolve().parent.parent / "account.json"


@lru_cache(maxsize=64)
def raw_bars(code, today):
    """东财不复权日线，同时返回价、量、额；同一进程内按日期复用。"""
    import akshare as ak
    start = (today - timedelta(days=120)).replace(day=1).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    try:
        frame = ak.stock_zh_a_hist(symbol=code, start_date=start, end_date=end, adjust="", timeout=10)
        bars = [{"day": str(r["日期"])[:10], "volume": float(r["成交量"]),
                 "close": float(r["收盘"]), "amount": float(r["成交额"]), "low": float(r["最低"]), "high": float(r["最高"]),
                 "source": "东财不复权日线"} for r in frame.to_dict("records")]
    except Exception:
        bars = []
    if len(bars) < 20:
        symbol = ("sh" if code.startswith("6") else "sz") + code
        frame = ak.stock_zh_a_daily(symbol=symbol, start_date=start, end_date=end, adjust="")
        bars = [{"day": str(r["date"])[:10], "volume": float(r["volume"]),
                 "close": float(r["close"]), "amount": float(r["amount"]), "low": float(r["low"]), "high": float(r["high"]),
                 "source": "新浪不复权日线"} for r in frame.to_dict("records")]
    return sorted(bars, key=lambda r: r["day"])


def avg_turnover_a(code: str, window: int = 20) -> dict | None:
    """逐日用成交额/成交量核对股与手，均价必须落在同日高低价区间。"""
    today = date.today()
    bars = raw_bars(code, today)[-window:]
    if len(bars) < window or len({b["day"] for b in bars}) != window:
        return None
    units = {1, 100}
    for b in bars:
        if not b.get("amount") or b["volume"] <= 0:
            return None
        units = {u for u in units if b["low"] - 0.01 <= b["amount"] / (b["volume"] * u)
                 <= b["high"] + 0.01}
    if len(units) != 1:
        return None
    return {"avg_turnover": sum(b["amount"] for b in bars) / window, "window": window,
            "as_of": bars[-1]["day"], "source": bars[-1].get("source"), "verified": True,
            "shares_per_unit": units.pop(), "last_amount": bars[-1]["amount"],
            "last_volume": bars[-1]["volume"]}


def liquidity_gate(avg_turnover: float | None, stake: float | None) -> dict:
    """流动性门槛：日均额 ÷ 单笔金额。stake 未给时只报日均额与规则。"""
    out: dict = {"avg_turnover": avg_turnover, "stake": stake}
    if avg_turnover is None:
        out["level"] = "未知"
        out["note"] = "未取到日均成交额"
        return out
    if stake is None or stake <= 0:
        out["level"] = "未评估"
        out["note"] = f"20 日均成交额 {avg_turnover / 1e8:.2f} 亿；规则：单笔不超过其 5%"
        return out
    ratio = avg_turnover / stake
    out["ratio"] = round(ratio, 1)

    def _mult(value: float) -> str:
        return f"{value / 1e4:.0f} 万倍" if value >= 1e4 else f"{value:.0f} 倍"

    if ratio < LIQUID_DANGER:
        out["level"] = "危险"
        out["note"] = f"日均额仅为单笔的 {_mult(ratio)}：进出冲击显著，别用市价单"
    elif ratio < LIQUID_CAUTION:
        out["level"] = "谨慎"
        out["note"] = f"日均额为单笔的 {_mult(ratio)}：分批挂单，避开开盘半小时"
    else:
        out["level"] = "无忧"
        out["note"] = f"日均额为单笔的 {_mult(ratio)}：仅为量级参考"
    return out


@lru_cache(maxsize=64)
def _sina_adjusted(code, today, start=None):
    import akshare as ak
    symbol = ("sh" if code.startswith("6") else "sz") + code
    frame = ak.stock_zh_a_daily(symbol=symbol, start_date=(start or today - timedelta(days=180)).strftime("%Y%m%d"),
                                end_date=today.strftime("%Y%m%d"), adjust="qfq")
    return sorted([{"day": str(r["date"])[:10], "close": float(r["close"])}
                   for r in frame.to_dict("records")], key=lambda b: b["day"])


def live_history(code, market, start, today):
    """只用于当前观察面。整段替换，避免跨源拼接不同复权基点。"""
    from .backtest import load_prices
    from .freshness import recent
    bars = load_prices(code, start, today)
    if bars and recent(bars[-1]["day"]):
        return bars
    if market == "A":
        bars = _sina_adjusted(code, today)
        if bars and recent(bars[-1]["day"]):
            return bars
    return []


def relative_strength(code: str, market: str, window: int = 60) -> dict | None:
    """个股相对指数的强弱：window 交易日收益之差（前复权口径）。

    与 regime 层同一套价格源（backtest 缓存）。解读规则：
    市场下行时 rs>0 = 抗跌或独立行情；市场上行时 rs<0 = 掉队。
    这是「市场确认」维度，不改写基本面判断。
    """
    from .backtest import hk_index_bars, index_bars

    today = date.today()
    start = today - timedelta(days=int(window * 2.2) + 30)
    prices = live_history(code, market, start, today)
    if len(prices) < window:
        return None
    index = (hk_index_bars if market == "HK" else index_bars)(start, today)
    if len(index) < window:
        return None

    if len(prices) <= window:
        return None
    levels = {b["day"]: b["close"] for b in index}
    a, b = prices[-window - 1], prices[-1]
    if not a["close"] or not levels.get(a["day"]) or not levels.get(b["day"]):
        return None
    stock_ret = b["close"] / a["close"] - 1
    index_ret = levels[b["day"]] / levels[a["day"]] - 1
    rs = stock_ret - index_ret
    return {"window": window, "stock_return": round(stock_ret * 100, 1),
            "index_return": round(index_ret * 100, 1), "rs": round(rs * 100, 1),
            "as_of": prices[-1]["day"],
            "note": ("跑赢大盘" if rs > 0 else "跑输大盘") + f"（{window} 日，前复权）"}


def _stake_from_account() -> float | None:
    """单笔参考金额：account.json 的 capital × 单只上限。

    云端没有 account.json（里面有真实持仓，不进仓库），所以留一个环境变量
    PICKAHK_STAKE_CNY 作为同一口径的入口——不给就还是不猜。
    """
    import json
    import os

    try:
        data = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
        capital = float(data.get("capital_cny") or 0)
        pct = float(data.get("max_position_pct") or 0)
        if capital and pct:
            return capital * pct
    except (OSError, ValueError):
        pass
    try:
        return float(os.environ.get("PICKAHK_STAKE_CNY") or 0) or None
    except ValueError:
        return None


def fill_execution(card) -> dict:
    """把执行层检查写进卡片 execution 字段（deep-dive 调用）。

    流动性门槛、相对强度、RSI 三项各自独立取数，一项取不到不影响其他项。
    """
    stake = _stake_from_account()
    out: dict = {"as_of": date.today().isoformat(), "stake": stake}
    if card.market == "A":
        try:
            turnover = avg_turnover_a(card.code)
        except Exception:
            turnover = None
        liquidity = liquidity_gate(turnover.get("avg_turnover") if turnover else None, stake)
        if turnover:
            liquidity.update(turnover)
    else:
        # 港股无 THS 日线：用快照当日成交额做单日口径，标注清楚
        from .quotes import fetch_snapshots

        snapshot = fetch_snapshots([(card.market, card.code)]).get(card.code)
        turnover = snapshot.turnover if snapshot else None
        # 不把人民币单笔预算当港元。单次快照不等价于日均额。
        liquidity = liquidity_gate(turnover, None)
        liquidity.update(verified=False, as_of=snapshot.as_of if snapshot else "", source="腾讯快照")
        if turnover:
            liquidity["note"] = "单日成交额口径（港股无日线额缓存）：" + liquidity["note"]
    out["liquidity"] = liquidity
    try:
        out["strength"] = relative_strength(card.code, card.market) or {}
    except Exception as exc:
        out["strength"] = {"error": f"{type(exc).__name__}: {exc}"[:120]}
    try:
        out["rsi"] = rsi_current(card.code, card.market)
    except Exception:
        out["rsi"] = None
    card.execution = out
    return out


def rsi_14(closes: list[float]) -> float | None:
    """简单均值 Cutler 14 期 RSI。"""
    if len(closes) < 15:
        return None
    gains, losses = [], []
    for prev, curr in zip(closes[-15:-1], closes[-14:]):
        diff = curr - prev
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains) / 14
    avg_loss = sum(losses) / 14
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def rsi_current(code: str, market: str) -> float | None:
    """当前 RSI（14 期，前复权日线）。"""

    today = date.today()
    start = today - timedelta(days=80)
    bars = live_history(code, market, start, today)
    if len(bars) < 15:
        return None
    return rsi_14([b["close"] for b in bars])
