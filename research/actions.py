"""公开快照只读复核，不加载私人账户。未配置经验证的入场规则，不能评估买入。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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
    timestamp: str = ""
    usable: bool = False


def _timestamp(raw):
    """行情来源同时存在紧凑日期和斜线日期，禁止从抓取时间补行情时间。"""
    text = str(raw or "")
    for fmt in ("%Y%m%d%H%M%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            stamp = datetime.strptime(text, fmt)
            if stamp.strftime(fmt) == text:
                return stamp.isoformat(sep=" ")
        except ValueError:
            continue
    return ""


def _iso_day(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def _confirmed_exit(card, today):
    # 状态变更须明确标注失效依据[证据编号]或失效依据[原文链接]，
    # 旧卡也可通过完全一致的事实关联。只映射账户已有规则，不解析价格或预测。
    changes = [log for log in card.log if log.to_status != log.from_status]
    if not changes or card.status not in EXIT_ACTIONS:
        return ""
    change = changes[-1]
    if (not _iso_day(change.at) or change.at > today or change.to_status != card.status
            or change.from_status not in ("观察", "持仓研究", "降级")
            or not change.event.strip() or not card.invalidation):
        return ""
    for e in card.evidence:
        try:
            source = urlsplit(e.url or "")
        except ValueError:
            continue
        cited = (bool(e.id) and f"失效依据[{e.id}]" in change.event
                 or bool(e.url) and f"失效依据[{e.url}]" in change.event
                 or e.claim == change.event and change.event in card.invalidation)
        # 当日重新复核的状态可依据较早的正式披露。旧变更需有明确未到期的复核日。
        current = change.at == today or (_iso_day(e.next_check) and today <= e.next_check)
        if (cited and current and e.is_verified() and e.kind in ("披露", "财务")
                and _iso_day(e.published) and _iso_day(e.observed)
                and e.age_days(date.fromisoformat(today)) <= 365
                and e.published <= e.observed <= change.at and (e.value or "").strip()
                and (not e.next_check or _iso_day(e.next_check) and today <= e.next_check)
                and source.scheme in ("http", "https") and source.hostname):
            return EXIT_ACTIONS[card.status]
    return ""


def reviews(cards, today=None):
    now = datetime.now(timezone(timedelta(hours=8)))
    today = today or now.date().isoformat()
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
        timestamp = _timestamp(ctx.get("as_of"))
        quote = f"{price} {currency}" if valid else "行情待核"
        usable = bool(valid and timestamp and timestamp[:10] == today
                      and timestamp <= now.strftime("%Y-%m-%d %H:%M:%S")
                      and success and success.isoformat() == today
                      and not ctx.get("refresh_pending") and not ctx.get("refresh_failures"))
        issues = [s for s in review_reasons(c) if s != c.status]
        if len(regimes[c.market]) > 1:
            issues.insert(0, "同市场指数日期或方向不一致")
        if not valid or not success or day > success or success.isoformat() > today:
            issues.insert(0, "行情价格或刷新日期异常")
        elif day.isoformat() != today or success.isoformat() != today:
            issues.append("非今日行情，需刷新")
        elif not usable:
            issues.append("行情时间异常或刷新未完成")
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
            why = why.removesuffix("，从观察降级")
            priority, reason = 1, f"{stamp} {c.status} · {why}"
            step = "查最新公告，确认降级原因是否仍成立" if c.status == "降级" else "查淘汰依据是否仍有效"
        elif suspect or conflict:
            priority = 2 if suspect else 3
            reason = "疑似失效" if suspect else "证据冲突"
            detail = next((s.split("仅供观察。")[-1] for s in issues if "对辩引用冲突" in s), "")
            if detail:
                sentences = detail.rstrip("。").split("。")
                why = next((s for s in sentences if any(t in s for t in
                            ("不一致", "不符", "不能", "不适用", "不足", "不成立", "不可采信"))), sentences[-1])
                reason += " · " + why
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
                             reason, step, tuple(issues), action,
                             timestamp or (str(day) if day else "时间未知"), usable))
    return sorted(result, key=lambda x: (x.priority, x.card.market, x.card.code))
