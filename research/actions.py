"""公开快照只读复核，不加载私人账户。没有验证过的入场规则，买入保持空集。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from urllib.parse import urlsplit

from .account import EXIT_ACTIONS
from .card import Card, blocking, validate
from .freshness import parse_day
from .llm import debate_state
from .shortlist import review_reasons


@dataclass(frozen=True)
class Review:
    card: Card
    quote: str
    refreshed: str
    priority: int
    reason: str
    next_step: str
    blockers: tuple
    exit_action: str = ""


def _confirmed_exit(card, today):
    # 只认可当日状态变更、预设条件和已核实事实逐字对应的情况。
    # 不解析阈值、从文字猜测触发或拿盘中价当收盘价。
    changes = [log for log in card.log if log.to_status != log.from_status]
    if not changes or card.status not in EXIT_ACTIONS:
        return ""
    change = changes[-1]
    if (change.at != today or change.to_status != card.status
            or change.from_status not in ("观察", "持仓研究", "降级")
            or not change.event.strip() or change.event not in card.invalidation):
        return ""
    for e in card.evidence:
        try:
            source = urlsplit(e.url or "")
        except ValueError:
            continue
        if (e.is_verified() and e.claim == change.event and e.kind in ("披露", "财务")
                and e.observed == e.published == today and (e.value or "").strip()
                and source.scheme in ("http", "https") and source.hostname):
            return EXIT_ACTIONS[card.status]
    return ""


def reviews(cards, today=None):
    today = today or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    regimes = {}
    for c in cards:
        r = (c.market_context or {}).get("market_regime") or {}
        regimes.setdefault(c.market, set()).add((r.get("day"), r.get("state")))
    result = []
    for c in cards:
        ctx = c.market_context or {}
        day = parse_day(ctx.get("as_of"))
        success = parse_day((ctx.get("refreshed") or {}).get("行情快照"))
        price = ctx.get("price")
        currency = {"A": "CNY", "HK": "HKD"}.get(c.market)
        valid = (day and day.isoformat() <= today and currency and type(price) in (int, float)
                 and isfinite(price) and price > 0)
        quote = f"{price} {currency} · {day}" if valid else "行情待核"
        issues = [s for s in review_reasons(c) if s != c.status]
        if len(regimes[c.market]) > 1:
            issues.insert(0, "同市场指数日期或方向不一致")
        if not valid or not success or day > success or success.isoformat() > today:
            issues.insert(0, "行情价格或刷新日期异常")
        elif day.isoformat() != today or success.isoformat() != today:
            issues.append("非今日行情，需刷新")
        if c.status in EXIT_ACTIONS and (c.debate or {}).get("verdict"):
            if debate_state(c, today=today) != "fresh":
                issues.append("对辩过期或日期异常")
        issues.extend(f.message for f in blocking(validate(c)))
        conflict = any("冲突" in s or "不一致" in s for s in issues)
        suspect = any("疑似失效" in s or "已证伪" in s for s in issues)
        action = "" if issues else _confirmed_exit(c, today)
        if action:
            priority, reason = 0, "已核实 · " + next(
                l.event for l in reversed(c.log) if l.from_status != l.to_status)
            step = "若持有，核对公告与可交易性。证据撤回或状态恢复时解除"
        elif c.status in EXIT_ACTIONS:
            changes = [l for l in c.log if l.to_status == c.status and l.from_status != c.status]
            why = changes[-1].event if changes else "缺少状态变更记录"
            stamp = changes[-1].at if changes else ""
            priority, reason = 1, f"{stamp} {c.status} · {why}"
            step = "查最新公告，确认原失效条件是否仍成立"
        elif suspect or conflict:
            priority = 2 if suspect else 3
            reason = "疑似失效" if suspect else "证据冲突"
            detail = next((s.split("仅供观察。")[-1] for s in issues if "对辩引用冲突" in s), "")
            if detail:
                sentences = detail.rstrip("。").split("。")
                why = next((s for s in sentences if any(t in s for t in
                            ("不一致", "不符", "不能", "不适用", "不足", "不成立", "不可采信"))), sentences[-1])
                reason += " · 对辩复核记录称" + why
            step = "回查原文，核对失效条件" if suspect else "对照原文修正引用，重做对辩"
        elif issues:
            priority, reason = 4, issues[0]
            step = "补齐数据并重跑准入检查"
        else:
            priority, reason = 5, "尚无经验证的买入规则"
            step = "核对催化剂、证据与账户风险"
        if c.status not in EXIT_ACTIONS and c.status != "持仓研究":
            issues.append("尚未进入持仓研究")
        if not c.account_checks or any(x.result != "通过" for x in c.account_checks):
            issues.append("新增仓位的账户检查未完成或未通过")
        if (ctx.get("market_regime") or {}).get("state") == "下行":
            issues.append("大盘下行，限制新增")
        result.append(Review(c, quote, str(success) if success else "未知", priority,
                             reason, step, tuple(issues), action))
    return sorted(result, key=lambda x: (x.priority, x.card.market, x.card.code))
