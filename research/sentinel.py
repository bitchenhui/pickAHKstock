# -*- coding: utf-8 -*-
"""哨兵：高频地检查低频数据，触发器命中才发声。

定位（先说边界）：这不是高频行情系统——数据仍是日频/快照级，但检查
频率可以是每小时。它把卡片上的「行动条件区」从静态清单变成活的：
异动线、相对强度转向、催化剂到期、盯价接近一年极值，命中即推
通知。不预测、不产生买卖点，只说「条件到了，该你动手看」。

通知渠道配置（环境变量，CI 里走 Secrets；配哪个用哪个，可多个）：
  SENTINEL_SERVERCHAN_KEY   Server酱 SendKey（微信推送）
  SENTINEL_BARK_KEY         Bark key（iPhone 推送）
  SENTINEL_DINGTALK_WEBHOOK 钉钉群机器人 webhook（可选 SENTINEL_DINGTALK_SECRET 加签）
  SENTINEL_WECOM_WEBHOOK    企业微信群机器人 webhook
  SENTINEL_FEISHU_WEBHOOK   飞书群机器人 webhook
  SENTINEL_SMTP_HOST/PORT/USER/PASS/TO   邮件
"""

from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import requests

from .card import Card
from .quotes import fetch_snapshots

# 相对强度翻转的确认幅度：|rs| 双侧都超过它才算真转向，避免 0 附近抖动
RS_FLIP_MARGIN = 2.0
POSITION_EXTREME = 0.10     # 盯价一年区间位置 ≤10% 或 ≥90% 视为接近极值
# 催化剂到期后这么多天内才提醒。到期更久、一直没人核对的是积压事项，不是新闻：
# 装好哨兵第一次试跑时，它要一次推 9 条「催化剂到期」，最老的一条 7 月就到期了——
# 那种提醒只会让人把通知关掉。积压的催化剂仍在页面和卡片上显示为「已过期 N 天，还没核对」。
CATALYST_GRACE_DAYS = 14

# —— 盘中三层价格触发（用户 2026-11-12 认可）——
NEAR_STOP_PCT = 3.0        # ① 现价距 2ATR 异动线不到 3% → 该准备了
PULLBACK_TOL = 0.02        # ② 回踩 60 日线 ±2% → 进入你研究过的区域
SURGE_PCT = 5.0            # ③ 日内涨跌幅超 5% 且放量 → 有事情发生
SURGE_VOLUME = 1.5         # 到此刻的成交量 ÷ 近 20 日日均量（盘中累计口径，所以门槛低于 2）

# 去重状态文件：状态型触发器（价格持续破线、盯价持续在极值区）只在
# 状态变化时推一次，否则每小时重复推送等于轰炸。CI 靠数据缓存跨轮持久。
STATE_FILE = Path.home() / ".cache" / "pickahkstock" / "sentinel_state.json"
# 状态文件里不是「触发器指纹」的键：清单对比用的清单本身
RESERVED_KEYS = {"shortlist"}
LIST_FINGERPRINT = "shortlist:change"


@dataclass
class Alert:
    market: str
    code: str
    name: str
    kind: str                  # 异动线 / 强度转向 / 催化剂到期 / 盯价极值 / 清单变化
    detail: str
    action_hint: str
    fingerprint: str = ""      # 去重指纹：同指纹已推过且仍持续 → 静默

    def line(self) -> str:
        return (f"【{self.kind}】{self.name}（{self.market} {self.code}）：{self.detail}"
                f" → {self.action_hint}")


def _as_of_day(text) -> date | None:
    """行情时间戳 → 日期。A 股是 20261123161430，港股是 2026/11/11 16:08:14。"""
    import re

    match = re.match(r"(\d{4})[/-]?(\d{2})[/-]?(\d{2})", str(text or ""))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _read_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def shortlist_alert(cards: list[Card]) -> Alert | None:
    """清单变化：有新面孔进来或有人掉出 → 推一条汇总。

    清单里的票所在市场都在下行时，这条叫「观察清单」而不是「推荐清单」。
    """
    from .shortlist import build_shortlist, is_down, market_regimes

    shortlist = build_shortlist(cards)
    regimes = market_regimes(cards)
    all_down = bool(shortlist) and all(is_down(entry.card, regimes) for entry in shortlist)
    label = "观察清单" if all_down else "研究清单"
    state = _read_state()
    previous = state.get("shortlist") or {}
    if not isinstance(previous, dict):
        previous = {}
    current = {entry.card.code: entry.card.name for entry in shortlist}
    if previous == current:
        return None    # 清单没变，安静
    entered = [code for code in current if code not in previous]
    exited = [code for code in previous if code not in current]
    parts = []
    if entered:
        parts.append("新进：" + "、".join(current[code] for code in entered))
    if exited:
        parts.append("掉出：" + "、".join(previous[code] for code in exited))
    state["shortlist"] = current
    _write_state(state)
    if not parts:
        return None
    hint = ("大盘下行：这是观察名单，不是买入推荐。打开汇总页看清单与依据"
            if all_down else "打开汇总页核对证据与风险")
    return Alert("A", "INDEX", label, "清单变化", "；".join(parts), hint,
                 fingerprint=LIST_FINGERPRINT)


_DAILY_MEM: dict = {}


def _daily_bars(code: str) -> list[dict]:
    """到昨天为止的日线（含成交量），一次运行里每只股票只取一次。

    用同花顺分年日线：backtest 的日线缓存不存成交量。今天这根还没走完，
    剔掉——异动线和量比的基准都应该是「今天之前」的。
    """
    if code not in _DAILY_MEM:
        from .ths import fetch_daily_history

        today = date.today()
        try:
            _DAILY_MEM[code] = [bar for bar in fetch_daily_history(code, [today.year - 1, today.year])
                                if bar.get("volume") and bar["day"] < today.isoformat()]
        except Exception:
            _DAILY_MEM[code] = []
    return _DAILY_MEM[code]


def _avg_volume_20(code: str) -> float | None:
    """近 20 个交易日的日均成交量（手）。"""
    bars = _daily_bars(code)
    if len(bars) < 20:
        return None
    return sum(float(bar["volume"]) for bar in bars[-20:]) / 20


def _fresh_stop(code: str) -> float | None:
    """现算的 2ATR 异动线：昨天收盘价 − 2 × 近 14 日平均真实波幅。

    卡片里存的那条是上一次刷新时算的，盘中拿来比会偏。取不到就返回 None，
    调用方退回用卡片里存的。
    """
    from .ths import atr

    bars = _daily_bars(code)
    if len(bars) < 21:
        return None
    value = atr(bars)
    if not value:
        return None
    return round(bars[-1]["close"] - 2 * value, 3)


def check_cards(cards: list[Card]) -> tuple[list[Alert], int]:
    """对照触发器检查全部卡片。返回 (alerts, 实际检查的卡片数)。

    今天还没有新行情（休市、或还没开盘）时返回 ([], 0)，调用方据此不推送。
    每张卡都走完全部检查——之前有一版把几项检查缩进到了「最后一张卡」
    的分支里，结果只有列表里的最后一张被检查。
    """
    from datetime import timedelta

    from .backtest import prefetch_prices
    from .commodity import changes as commodity_changes
    from .commodity import series as commodity_series
    from .execution import relative_strength

    if not cards:
        return [], 0
    # 冷缓存时逐只串行取价会拖垮整轮检查：先并行预取全部日线
    prefetch_prices([card.code for card in cards],
                    date.today() - timedelta(days=170), date.today(), workers=6)
    snapshots = fetch_snapshots([(card.market, card.code) for card in cards])
    if snapshots and all(_as_of_day(snapshot.as_of) != date.today()
                         for snapshot in snapshots.values()):
        return [], 0          # 休市或还没开盘：没有新行情就不检查
    today = date.today().isoformat()
    alerts: list[Alert] = []

    for card in cards:
        snapshot = snapshots.get(card.code)
        price = snapshot.price if snapshot else None
        context = card.market_context or {}
        stop = context.get("stop_reference")
        if card.market == "A":
            stop = _fresh_stop(card.code) or stop      # 盘中用现算的线，不用卡片里存的旧线

        if price and stop and price <= float(stop):
            alerts.append(Alert(
                card.market, card.code, card.name, "异动线",
                f"现价 {price} 跌破 2ATR 异动线 {stop}：单日跌幅超过近期日均波动的两倍",
                "打开卡片核对失效条件，决定撤或留（异动线每天跟着收盘价重算，不是固定止损位）",
                fingerprint=f"stop:{card.market}:{card.code}"))

        alerts.extend(intraday_triggers(card, price, snapshot, stop))

        previous_rs = ((card.execution or {}).get("strength") or {}).get("rs")
        if previous_rs is not None:
            try:
                strength = relative_strength(card.code, card.market)
            except Exception:
                strength = None
            now_rs = (strength or {}).get("rs")
            if now_rs is not None and (previous_rs * now_rs < 0
                                       and abs(previous_rs) > RS_FLIP_MARGIN
                                       and abs(now_rs) > RS_FLIP_MARGIN):
                direction = "转强" if now_rs > 0 else "转弱"
                alerts.append(Alert(
                    card.market, card.code, card.name, "强度转向",
                    f"相对大盘{direction}：{previous_rs:+.1f} 个点 → {now_rs:+.1f} 个点",
                    "核对判断是否还成立",
                    fingerprint=f"rs:{card.market}:{card.code}:{direction}"))

        for catalyst in card.catalysts:
            due = _as_of_day(catalyst.date)
            if catalyst.status != "待验证" or due is None:
                continue
            overdue = (date.today() - due).days
            if not 0 <= overdue <= CATALYST_GRACE_DAYS:
                continue                      # 还没到期，或早已过期成了积压事项
            alerts.append(Alert(
                card.market, card.code, card.name, "催化剂到期",
                f"{catalyst.event}（{catalyst.date}）已到验证窗口",
                "按卡片失效条件核对兑现情况，该写结论了",
                fingerprint=f"cat:{card.market}:{card.code}:{catalyst.event[:24]}"))

        for item in ((card.commodities or {}).get("items") or {}).values():
            try:
                stats = commodity_changes(commodity_series(item["symbol"]))
            except Exception:
                continue
            position = stats.get("position_250d")
            if position is None or stats.get("chg_250d_short") is not False:
                continue
            if position <= POSITION_EXTREME or position >= 1 - POSITION_EXTREME:
                edge = "一年最低附近" if position <= POSITION_EXTREME else "一年最高附近"
                band = ("<5%" if position <= 0.05 else
                        "5-10%" if position <= POSITION_EXTREME else
                        ">95%" if position >= 0.95 else "90-95%")
                alerts.append(Alert(
                    card.market, card.code, card.name, "盯价极值",
                    f"{item['name']} {stats['latest']}，处于{edge}"
                    f"（近一年区间位置 {position * 100:.0f}%）",
                    "对照卡片的失效条件（如价格线）",
                    fingerprint=f"ext:{item['symbol']}:{band}"))

    list_alert = shortlist_alert(cards)
    if list_alert:
        alerts.append(list_alert)
    return _merge_shared(alerts), len(cards)


def _merge_shared(alerts: list[Alert]) -> list[Alert]:
    """被多张卡共用的同一条提醒合成一条：名字并列，其余取第一张卡的。

    盯价极值是按商品算指纹的，两只票盯同一个商品（碳酸锂）会各出一条、推两遍。
    """
    merged: list[Alert] = []
    firsts: dict[str, Alert] = {}
    for alert in alerts:
        first = firsts.get(alert.fingerprint) if alert.fingerprint else None
        if first is None:
            merged.append(alert)
            if alert.fingerprint:
                firsts[alert.fingerprint] = alert
        elif alert.name not in first.name.split("、"):
            first.name = f"{first.name}、{alert.name}"
    return merged


def intraday_triggers(card: Card, price: float | None, snapshot=None,
                      stop: float | None = None) -> list[Alert]:
    """盘中三层价格触发：接近异动线 / 回踩 60 日线 / 异动放量。

    这不是「买卖点预测」——它只回答「现在是不是该看一眼了」：
    ① 现价距 2ATR 异动线不到 3%：单日大跌快要触及两倍日均波动，提前准备；
    ② 现价回到 60 日线 ±2%：进入你研究过的区域，是观察点不是买点；
    ③ 当日涨跌超过 5%，且到此刻的成交量已是近 20 日日均的 1.5 倍：
       有事情发生了，去看是什么事。
    """
    from datetime import timedelta

    from .backtest import load_prices

    alerts: list[Alert] = []
    if price and stop:
        distance = (price - float(stop)) / float(stop) * 100
        if 0 < distance <= NEAR_STOP_PCT:
            alerts.append(Alert(
                card.market, card.code, card.name, "接近异动线",
                f"现价 {price}，距 2ATR 异动线 {stop} 只剩 {distance:.1f}%",
                "今天跌幅已经很大：打开卡片核对失效条件，别等跌破才想",
                fingerprint=f"nearstop:{card.market}:{card.code}"))

    try:
        bars = load_prices(card.code, date.today() - timedelta(days=220), date.today())
    except Exception:
        bars = []
    closes = [bar["close"] for bar in bars if bar.get("close")]
    if len(closes) >= 61 and price:
        ma60 = sum(closes[-60:]) / 60
        if abs(price - ma60) / ma60 <= PULLBACK_TOL:
            alerts.append(Alert(
                card.market, card.code, card.name, "回踩 60 日线",
                f"现价 {price}，60 日线 {ma60:.2f}（在 ±2% 区域内）",
                "进入你研究过的区域：看基本面结论是否仍成立，别自动买",
                fingerprint=f"pullback:{card.market}:{card.code}"))

    change = getattr(snapshot, "change_pct", None)
    volume = getattr(snapshot, "volume", None)
    if card.market == "A" and change is not None and volume:
        try:
            average = _avg_volume_20(card.code)
        except Exception:
            average = None
        if average and abs(change) >= SURGE_PCT and volume / average >= SURGE_VOLUME:
            direction = "大涨" if change > 0 else "大跌"
            alerts.append(Alert(
                card.market, card.code, card.name, "异动放量",
                f"{direction} {change:+.1f}%，到此刻的成交量是近 20 日日均的 "
                f"{volume / average:.1f} 倍",
                "有事情发生了：去公告与新闻确认是什么事，别按价格反应",
                fingerprint=f"surge:{card.market}:{card.code}:{direction}:{date.today().isoformat()}"))
    return alerts


# ---------------------------------------------------------------- 通知渠道


def _send_webhook(url: str, payload: dict) -> str:
    response = requests.post(url, json=payload, timeout=15)
    response.raise_for_status()
    return response.text[:80]


def _send_dingtalk(title: str, body: str) -> str:
    url = os.environ["SENTINEL_DINGTALK_WEBHOOK"]
    secret = os.environ.get("SENTINEL_DINGTALK_SECRET")
    if secret:
        import hashlib
        import hmac
        import time

        timestamp = str(round(time.time() * 1000))
        sign = urllib.parse.quote_plus(base64_hmac(secret, timestamp))
        url += f"&timestamp={timestamp}&sign={sign}"
    return _send_webhook(url, {"msgtype": "markdown",
                               "markdown": {"title": title, "text": f"# {title}\n{body}"}})


def base64_hmac(secret: str, timestamp: str) -> str:
    import base64
    import hashlib
    import hmac as _hmac

    digest = _hmac.new(secret.encode(), f"{timestamp}\n{secret}".encode(),
                       hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _send_wecom(title: str, body: str) -> str:
    return _send_webhook(os.environ["SENTINEL_WECOM_WEBHOOK"],
                         {"msgtype": "markdown", "markdown": {"content": f"## {title}\n{body}"}})


def _send_feishu(title: str, body: str) -> str:
    return _send_webhook(os.environ["SENTINEL_FEISHU_WEBHOOK"],
                         {"msg_type": "text", "content": {"text": f"{title}\n{body}"}})


def _send_serverchan(title: str, body: str) -> str:
    key = os.environ["SENTINEL_SERVERCHAN_KEY"]
    response = requests.post(f"https://sctapi.ftqq.com/{key}.send",
                             data={"title": title, "desp": body}, timeout=15)
    response.raise_for_status()
    return response.text[:80]


def _send_smtp(title: str, body: str) -> str:
    import smtplib
    from email.mime.text import MIMEText

    host = os.environ["SENTINEL_SMTP_HOST"]
    port = int(os.environ.get("SENTINEL_SMTP_PORT", "465"))
    user = os.environ["SENTINEL_SMTP_USER"]
    password = os.environ["SENTINEL_SMTP_PASS"]
    to = os.environ["SENTINEL_SMTP_TO"]
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = title
    message["From"] = user
    message["To"] = to
    with smtplib.SMTP_SSL(host, port, timeout=20) as server:
        server.login(user, password)
        server.sendmail(user, [to], message.as_string())
    return "sent"


PAGE_URL = "https://bitchenhui.github.io/pickAHKstock"
BARK_GROUP = "研究台哨兵"
# 关键触发用时效性通知（iPhone 可穿专注模式），其余普通通知
TIME_SENSITIVE = ("异动线", "接近异动线", "催化剂到期")
BARK_MAX_PUSH = 8              # 防轰炸：逐条上限，超出并入一条汇总


def _bark_push(item: dict) -> str:
    """Bark POST /push：device_key 放 JSON 里，支持分组/铃声/跳转/等级。"""
    item = {"device_key": os.environ["SENTINEL_BARK_KEY"], **item}
    response = requests.post("https://api.day.app/push", json=item, timeout=15)
    response.raise_for_status()
    return response.text[:60]


def _bark_alert_item(alert: Alert) -> dict:
    return {
        "title": f"【{alert.kind}】{alert.name}",
        "body": f"{alert.detail}\n→ {alert.action_hint}",
        "group": BARK_GROUP,
        "sound": "minima",
        "level": "timeSensitive" if alert.kind in TIME_SENSITIVE else "active",
        # 点通知直达这张卡的线上笔记页（清单类通知没有单独的卡，直达汇总页）
        "url": (f"{PAGE_URL}/" if alert.code == "INDEX"
                else f"{PAGE_URL}/{alert.market}_{alert.code}.html"),
    }


def _plain_hint(card_code: str, market: str, cards_by_key: dict) -> str:
    """从卡片的人话版结论里取一句短的，附在推送里（手机上一眼看懂）。"""
    card = cards_by_key.get((market, card_code))
    if not card:
        return ""
    plain = card.plain or {}
    one_line = plain.get("one_line") or ""
    if not one_line:
        return ""
    return one_line[:60] + ("…" if len(one_line) > 60 else "")


def notify_alerts(alerts: list[Alert]) -> list[str]:
    """按渠道发触发器。Bark 走 iPhone 原生体验：逐条推送、分组折叠、
    点击直达对应卡片；其余渠道汇总一条长文。"""
    results: list[str] = []
    if os.environ.get("SENTINEL_BARK_KEY"):
        for alert in alerts[:BARK_MAX_PUSH]:
            try:
                results.append(f"Bark[{alert.kind}]: {_bark_push(_bark_alert_item(alert))}")
            except Exception as exc:
                results.append(f"Bark[{alert.kind}]: 失败 {type(exc).__name__}: {str(exc)[:60]}")
        if len(alerts) > BARK_MAX_PUSH:
            extra = len(alerts) - BARK_MAX_PUSH
            summary = {"title": f"研究台哨兵：还有 {extra} 条触发",
                       "body": "点击打开汇总页查看全部",
                       "group": BARK_GROUP, "sound": "minima", "level": "active",
                       "url": f"{PAGE_URL}/"}
            try:
                results.append(f"Bark[汇总]: {_bark_push(summary)}")
            except Exception as exc:
                results.append(f"Bark[汇总]: 失败 {str(exc)[:60]}")
    title = f"研究台哨兵：{len(alerts)} 条触发"
    body = "\n".join(alert.line() for alert in alerts)
    results.extend(_notify_text_channels(title, body))
    return results


def _notify_text_channels(title: str, body: str) -> list[str]:
    """文本汇总类渠道（Bark 之外，长文友好）。"""
    senders = {
        "Server酱": ("SENTINEL_SERVERCHAN_KEY", _send_serverchan),
        "钉钉": ("SENTINEL_DINGTALK_WEBHOOK", _send_dingtalk),
        "企业微信": ("SENTINEL_WECOM_WEBHOOK", _send_wecom),
        "飞书": ("SENTINEL_FEISHU_WEBHOOK", _send_feishu),
        "邮件": ("SENTINEL_SMTP_HOST", _send_smtp),
    }
    results = []
    for name, (env_key, sender) in senders.items():
        if not os.environ.get(env_key):
            continue
        try:
            results.append(f"{name}: {sender(title, body)}")
        except Exception as exc:      # 单渠道失败不挡其他渠道
            results.append(f"{name}: 失败 {type(exc).__name__}: {str(exc)[:80]}")
    return results


def notify(title: str, body: str) -> list[str]:
    """兼容入口：只发文本汇总渠道（Bark 的逐条体验走 notify_alerts）。"""
    return _notify_text_channels(title, body)


def dedupe(alerts: list[Alert]) -> tuple[list[Alert], list[Alert]]:
    """状态型触发器的去重：同指纹已推过且仍持续 → 静默；状态消失即重置。

    盯价极值/异动线是状态不是事件——碳酸锂天天在一年最低位，不重置
    就是每小时轰炸。指纹持续存在则静默，从本轮消失（价格离开极值区/
    涨回异动线之上）就删记录，下次再触发会重新推。
    """
    today = date.today().isoformat()
    state: dict[str, str] = {}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    fresh: list[Alert] = []
    silent: list[Alert] = []
    seen = {alert.fingerprint for alert in alerts}
    for alert in alerts:
        if alert.fingerprint in state:
            silent.append(alert)
        else:
            fresh.append(alert)
    # 只保留本轮仍存在的指纹。状态文件里还存着清单（reserved 键），不能冲掉——
    # 冲掉之后下一轮会把「清单从空变成现在这些」当成变化，每轮都推一次。
    state = {key: value for key, value in state.items() if key in RESERVED_KEYS}
    state.update({fp: today for fp in seen if fp and fp not in RESERVED_KEYS})
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return fresh, silent
