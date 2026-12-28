# -*- coding: utf-8 -*-
"""多空对辩：让模型对同一组事实分别站在两边攻击，再合成结论。

设计原则（与仓库整体一致）：
- 模型**只读卡片里已有的事实**，不允许引入外部数字（提示词明确禁止，
  且输出里出现的数字必须能在卡片中找到）；
- 多空两方独立生成，互不可见，避免一方被另一方带偏；
- 合成方给出结论 + 反证 + 失效条件，结论必须落到卡片已写的失效条件上；
- 不产生买卖指令、不给概率、不给目标价（与仓库边界一致）。

配置（环境变量或 GitHub Secrets）：
  LLM_API_KEY     MiniMax 开放平台 key（必填）
  LLM_BASE_URL    默认 https://api.minimaxi.com/anthropic（Anthropic 兼容）
                  或 https://api.minimaxi.com/v1（OpenAI 兼容）
  LLM_MODEL       默认 MiniMax-M3.1
  LLM_PROTOCOL    anthropic（默认） | openai
"""

from __future__ import annotations

import json
import time
from contextvars import ContextVar
import os
import re
from dataclasses import dataclass
from datetime import date

import requests

from .card import Card
from .plain import plain_conclusion

DEFAULT_BASE_URL = "https://api.minimaxi.com/v1"
DEFAULT_MODEL = "MiniMax-M3.1-Flash"
TIMEOUT = 120
deadline = ContextVar("debate_deadline", default=None)


def request_timeout():
    end = deadline.get()
    if end is None:
        return TIMEOUT
    remaining = end - time.monotonic()
    if remaining < 1:
        raise TimeoutError("本张对辩时间已用完")
    return min(TIMEOUT, remaining)


class LLMError(RuntimeError):
    pass


@dataclass
class Debate:
    bull: str = ""          # 多方论证
    bear: str = ""          # 空方论证
    verdict: str = ""       # 合成结论
    checks: list[str] = None  # 合成方列出的待核实项
    source: str = ""        # 模型与协议，便于留痕
    as_of: str = ""         # 对辩那天的日期：卡片数据每天在变，结论会过期

    def to_dict(self) -> dict:
        return {"bull": self.bull, "bear": self.bear, "verdict": self.verdict,
                "checks": self.checks or [], "source": self.source,
                "as_of": self.as_of}


def configured() -> bool:
    return bool(os.environ.get("LLM_API_KEY"))


# 对辩结论超过这么多天就重跑。卡片里的相对强度、盯价、失效线每天都会变，
# 而对辩是读这些数得出的结论；三天是「够新」和「模型调用次数」之间的折中。
DEBATE_MAX_AGE_DAYS = 3


def debate_state(card: Card, max_age_days: int = DEBATE_MAX_AGE_DAYS,
                 today: str = "") -> str:
    """这张卡的对辩处于哪种状态：fresh（在有效期内）/ stale（过期）/ missing（没有）。

    判「有没有对辩」必须读 ``debate.verdict``。不能在卡片文件里搜 "verdict"——
    行业共振那一段也有一个同名的 verdict 字段（值是「行业共振」「单点不可辨」），
    搜索会把它当成对辩结论。线上的对辩步骤就这样被整段跳过过：16 张卡里
    11 张没有对辩，流水线却以为都有。
    """
    debate = card.debate or {}
    if not (debate.get("verdict") or "").strip():
        return "missing"
    # 旧版本写的对辩没有日期，无从判断新旧，当作过期重跑一次
    as_of = debate.get("as_of") or ""
    if not as_of:
        return "stale"
    try:
        age = (date.fromisoformat(today or date.today().isoformat())
               - date.fromisoformat(as_of)).days
    except (TypeError, ValueError):
        return "stale"
    return "fresh" if 0 <= age <= max_age_days else "stale"


def cards_needing_debate(cards, max_age_days: int = DEBATE_MAX_AGE_DAYS,
                         today: str = "") -> list:
    """需要跑对辩的卡片：没降级、且对辩缺失或过期。

    降级的卡片已经出局，不为它们花模型调用。顺序是缺失的先跑，其余最旧的先跑，
    这样时间预算不够时先补上的是缺口最大的。
    """
    picked = []
    for card in cards:
        state = debate_state(card, max_age_days, today)
        if state == "fresh" or card.status in ("降级", "淘汰"):
            continue
        picked.append((0 if state == "missing" else 1,
                       (card.debate or {}).get("as_of") or "", card))
    # 让未获预算的卡先于反复失败的卡。同一组内仍优先缺失、再按最旧日期。
    picked.sort(key=lambda item: (
        (getattr(item[2], "market_context", None) or {}).get("debate_failed_at", ""),
        item[0], item[1]))
    return [item[2] for item in picked]


def ai_stance(verdict_text: str) -> int:
    """从对辩结论里读出对「进不进持仓」的表态：1 正面、-1 负面、0 没表态。

    只认这一种表态，别的一句话不猜。负面优先：一句话里两种说法都有时
    （「暂不可进持仓，验证后可进」），按当下结论算负面。
    实测模型写的否定说法有「不进持仓」「暂不进入持仓研究」「暂不可进持仓」，
    只匹配「不进持仓」会把后两种漏成中性。
    """
    text = verdict_text or ""
    if re.search(r"不(可|能|宜|建议|应)?(以)?(能)?进(入)?持仓", text):
        return -1
    if re.search(r"(可|可以|值得|适合|同意)进(入)?持仓", text):
        return 1
    return 0


def debate_stamp(debate) -> str:
    """对辩日期的短写（「11-24」），用于页面和清单；没有或格式不对就返回空串。"""
    as_of = str((debate or {}).get("as_of") or "")
    return as_of[5:] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of) else ""


def _card_facts(card: Card) -> str:
    """给模型的事实清单：只含卡片里已有的内容，附数值。"""
    from .note import quarterly

    lines = [f"标的：{card.name}（{card.market} {card.code}）",
             "旧判断、主线、情景、反证和失效条件仅为历史假设。禁止沿用其中的行情、估值、"
             "同业统计、涨跌幅或商品数字。仅引用下列独立更新字段，缺失勿推算，"
             "不同币种不可直接相除，区分单日与均值、累计与单季。",
             f"历史判断：{card.view or '（未写）'}",
             f"研究主线：{card.horizon or '（未写）'}"]
    track = card.financials
    if track.path:
        lines.append(f"盈利路径：{track.path}")
    if track.recurring_judgment:
        lines.append(f"收入/毛利变化是否可持续：{track.recurring_judgment}")
    if track.cyclical_judgment:
        lines.append(f"周期性判断：{track.cyclical_judgment}")
    quarters = quarterly(track, "净利润") if track.metrics else []
    if quarters:
        lines.append("单季净利润：" + "、".join(f"{q} {v / 1e8:.2f} 亿" for q, v in quarters))
    capital = card.capital or {}
    if capital:
        lines.append(f"资本轨迹：截至 {(capital.get('periods') or ['未核'])[0]} 年初累计，经营现金流 {capital.get('operating_cf_label', '—')}、"
                     f"自由现金流 {capital.get('fcf_label', '—')}、"
                     f"资本开支 {capital.get('capex_label', '—')}")
    resonance = card.industry_context or {}
    from .freshness import recent
    if resonance and recent(((card.market_context or {}).get("refreshed") or {}).get("行业共振")):
        lines.append(f"行业共振判定：{resonance.get('verdict', '—')}"
                     f"（{resonance.get('industry', '—')}，同行业 "
                     f"{resonance.get('peers_with_forecast', 0)} 家发预告，"
                     f"同向 {resonance.get('peers_same_sign', 0)} 家）")
    execution = card.execution or {}
    strength = execution.get("strength") or {}
    if strength.get("rs") is not None:
        lines.append(f"相对强度（60 日 vs 指数，截至 {strength.get('as_of', '未核')}）：{strength['rs']:+.1f} pct")
    liquidity = execution.get("liquidity") or {}
    if liquidity and not liquidity.get("verified"):
        lines.append("流动性：成交额口径未核，不可推算日均或仓位")
    elif liquidity.get("level"):
        lines.append(f"流动性：{liquidity['level']}（{liquidity.get('note', '')}）")
    for item in ((card.commodities or {}).get("items") or {}).values():
        if not recent(item.get("day")):
            lines.append(f"盯的价格：{item.get('name', '')} 过期或缺失，不能作当前依据")
            continue
        change = item.get("chg_30d")
        trend = "" if change is None or item.get("chg_30d_short") else f"（30 日 {change * 100:+.1f}%）"
        lines.append(f"盯的价格：{item.get('name', '')} {item['day']} {item.get('latest', '—')}"
                     f"{item.get('unit', '')}{trend} {item.get('basis', '')}")
    context = card.market_context or {}
    if recent(context.get("as_of")) and context.get("price"):
        unit = "港元" if card.market == "HK" else "元"
        lines.append(f"行情时点 {context['as_of']}，股价 {context['price']} {unit}，"
                     f"市值 {context.get('market_cap') or '待核'} {unit}")
    if context.get("stop_reference") and recent(context.get("bars_as_of")):
        lines.append(f"2ATR 参考失效线：{context['stop_reference']}"
                     f"（现价 {context.get('price', '—')}）")
    regime = context.get("market_regime") or {}
    if regime.get("state"):
        lines.append(f"市场状态：{regime.get('state')}（{regime.get('index', '')} "
                     f"{regime.get('close', '')}）")
    expectations = card.expectations or {}
    if expectations:
        lines.append(f"机构覆盖：{expectations.get('coverage', '—')} 家，"
                     f"评级 {expectations.get('latest_rating') or '—'}")
    for scenario in card.scenarios:
        if scenario.narrative:
            lines.append(f"情景·{scenario.name}：{scenario.narrative}"
                         f"（驱动：{'、'.join(scenario.drivers)}）")
    if card.counter.strongest_failure:
        lines.append(f"最强反证（已写）：{card.counter.strongest_failure}")
    if card.counter.exit_trigger:
        lines.append(f"退出触发（已写）：{card.counter.exit_trigger}")
    for line in card.invalidation:
        lines.append(f"失效条件：{line}")
    risks = (card.scans or {}).get("risks") or []
    if risks:
        lines.append("风险公告（标题层，需回原文核对）："
                     + "；".join(f"{r.get('published', '')} {r.get('title', '')}"
                                for r in risks[:6]))
    governance = [g for g in ((card.scans or {}).get("governance") or [])
                  if g.get("severity") == "高"]
    from .governance import governance_detail
    for item in governance:
        lines.append(f"高危治理：{item.get('category', '')}：{governance_detail(item)}")
    return "\n".join(lines)


BULL_PROMPT = """你是一位只看多方的资深买方分析师。基于下面的事实，写出这只股票最有力的
看多论证。要求：
1. 只使用事实清单里出现的信息与数字，不得引入任何外部数据、传闻或假设数字；
2. 直接给论据，不寒暄、不重复事实清单；
3. 结尾给出一句「多头最怕的是：<一句话>」——这是空方最该攻击的地方；
4. 全文不超过 260 字，中文。

事实清单：
{facts}"""

BEAR_PROMPT = """你是一位只看空方的资深卖方分析师。基于下面的事实，写出这只股票最有力的
看空论证。要求：
1. 只使用事实清单里出现的信息与数字，不得引入任何外部数据、传闻或假设数字；
2. 攻击面要具体：现金流与利润背离、需求端证据缺失、价格趋势、治理与合规、
   行业beta、估值与流动性，事实清单里有什么就打什么；
3. 直接给论据，不寒暄；
4. 全文不超过 260 字，中文。

事实清单：
{facts}"""

SYNTH_PROMPT = """你是最终决策者，面前有两份对同一组事实的相反论证。请输出：
1. 一句结论（不超过 60 字）：这只票现在是什么状态、能不能进持仓研究、还差什么；
2. 三到五条「最值得你亲自核对的事实」（每条都要指向事实清单里的具体内容）；
3. 一句「什么情况出现就该放弃这只」（要具体到数字或事件，若事实清单里已有失效条件
   就直接引用它）；
4. 一句提醒：这个结论在什么情况下不成立。

硬约束：不得引入事实清单之外的任何数字或事实；不写买入/卖出指令，不给概率、不给
目标价；结论必须落在事实清单给出的证据上。

事实清单：
{facts}

多方论证：
{bull}

空方论证：
{bear}

按以下 JSON 输出（不要 markdown 代码块）：
{{"conclusion": "...", "checks": ["...", "...", "..."], "abandon_if": "...", "caveat": "..."}}"""


def _call_anthropic(base_url: str, api_key: str, model: str, system: str,
                     user: str) -> str:
    response = requests.post(
        f"{base_url.rstrip('/')}/v1/messages",
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                 "Content-Type": "application/json"},
        json={"model": model, "max_tokens": 4096, "temperature": 0.3,
              "system": system, "messages": [{"role": "user", "content": user}]},
        timeout=request_timeout())
    response.raise_for_status()
    payload = response.json()
    parts = []
    for block in payload.get("content", []):
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts).strip()


def _call_openai(base_url: str, api_key: str, model: str, system: str,
                  user: str) -> str:
    import time as _time
    for attempt in range(3):
        response = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json={"model": model, "max_tokens": 8192, "temperature": 0.3,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            timeout=request_timeout())
        response.raise_for_status()
        payload = response.json()
        choices = payload.get("choices") or []
        if not choices:
            print("模型空答：无候选")
            _time.sleep(3)
            continue
        content = (choices[0].get("message") or {}).get("content") or ""
        content = content.strip()
        if content:              # 推理模型可能首轮 content 为空（token 耗在推理）
            return content
        reason = choices[0].get("finish_reason")
        print("模型空答：", reason if reason in ("stop", "length", "content_filter") else "原因未知")
        _time.sleep(3)           # 空结果 → 等几秒重试
    return ""


def _call(system: str, user: str) -> str:
    api_key = os.environ["LLM_API_KEY"]
    base_url = os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL)
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    protocol = os.environ.get("LLM_PROTOCOL", "anthropic").lower()
    if protocol == "openai":
        return _call_openai(base_url, api_key, model, system, user)
    return _call_anthropic(base_url, api_key, model, system, user)


def _compact_facts(facts: str) -> str:
    """空答恢复时仅保留更新字段和明确标注的待核假设。"""
    keep = ("标的：", "盈利路径：", "行业共振判定：", "相对强度", "盯的价格：",
            "行情时点", "市场状态：", "失效条件：", "风险公告", "单季净利润：", "资本轨迹：")
    lines = [line.split("（上年同期")[0] for line in facts.splitlines() if line.startswith(keep)]
    lines.append("每项须按自己的日期引用，勿将累计现金视作单季，勿用历史摘录作已核实依据。")
    for line in facts.splitlines():
        if line.startswith(("研究主线：", "收入/毛利变化是否可持续：")):
            lines.append("历史研究摘录（未经复核，不可作为已证事实）" + line)
    return "\n".join(lines)


def debate(card: Card, *, compact=False) -> Debate:
    """跑一轮多空对辩。任一环节失败、或模型返回空内容，即抛错（调用方决定回落）。

    推理型模型有时把输出额度都花在推理上，正文返回空字符串（_call 重试三次仍空时
    返回 ""）。空内容不能当成功：实测出现过「命令显示成功、结论却是空的」，还把
    卡片上原来完整的对辩覆盖掉了。
    """
    if not configured():
        raise LLMError("未配置 LLM_API_KEY")
    facts = _card_facts(card)
    if compact:
        facts = _compact_facts(facts)
    bull = _call("你是有经验的买方分析师，只用给定事实。", BULL_PROMPT.format(facts=facts)).strip()
    if not bull:
        raise LLMError("多方论证为空")
    bear = _call("你是有经验的卖方分析师，只用给定事实。", BEAR_PROMPT.format(facts=facts)).strip()
    if not bear:
        raise LLMError("空方论证为空")
    raw = _call("你是最终决策者，只用给定事实。",
                SYNTH_PROMPT.format(facts=facts, bull=bull, bear=bear)).strip()
    verdict: dict = {}
    try:
        start, end = raw.find("{"), raw.rfind("}")
        verdict = json.loads(raw[start:end + 1]) if start >= 0 and end > start else {}
        if not isinstance(verdict, dict):
            verdict = {"conclusion": raw[:300]}
    except ValueError:
        verdict = {"conclusion": raw[:300]}
    conclusion = str(verdict.get("conclusion") or "").strip()
    if not conclusion:
        raise LLMError("合成结论是空的（模型没有返回结论）")
    checks = [str(item).strip() for item in verdict.get("checks") or []
              if str(item).strip()]
    return Debate(
        bull=bull, bear=bear, verdict=conclusion,
        checks=checks + (
            [str(verdict["abandon_if"]).strip()] if verdict.get("abandon_if") else []) + (
            [str(verdict["caveat"]).strip()] if verdict.get("caveat") else []),
        source=f"{os.environ.get('LLM_MODEL', DEFAULT_MODEL)}/{os.environ.get('LLM_PROTOCOL', 'anthropic')}",
        as_of=date.today().isoformat())


JUDGE_PROMPT = """基于下面的事实清单，为这只股票写出研究卡片的全部判断字段。

要求：
1. 只使用事实清单里的信息与数字；如果事实清单没给某个字段需要的信息，
   就写「数据缺失，待补」——不编造
2. 情景必须三个都填（基准/乐观/失败），每个有叙述和驱动因素
3. 失效条件必须含数字或日期（如「跌破 X 元」「Q4 转负」「应收超 X 天」）
4. 最强反证必须具体（有数字），不能泛泛写「有风险」
5. 判断语气：直接说结论，不写「建议关注」这类废话

按以下 JSON 输出（不要 markdown 代码块）：
{{
  "view": "一句话当前判断",
  "horizon": "以什么事件为主线",
  "scenarios": [
    {{"name": "基准", "narrative": "...", "drivers": ["驱动1", "驱动2"]}},
    {{"name": "乐观", "narrative": "...", "drivers": ["驱动1", "驱动2"]}},
    {{"name": "失败", "narrative": "...", "drivers": ["驱动1", "驱动2"]}}
  ],
  "strongest_failure": "最强反证（含数字）",
  "exit_trigger": "退出触发（什么事实出现就放弃）",
  "where_wrong": "我可能错在哪",
  "invalidation": ["失效条件1（含数字/日期）", "失效条件2", "失效条件3"],
  "path": "已盈利",
  "recurring_judgment": "收入/毛利变化是否可持续",
  "cyclical_judgment": "景气反弹还是竞争力提升",
  "catalyst_event": "最近该验证的事",
  "catalyst_date": "YYYY-MM-DD"
}}

事实清单：
{facts}"""


def auto_judge(card: Card) -> dict:
    """用 LLM 自动生成判断字段。拆成多次短调用（长 JSON 不稳定）。"""
    if not configured():
        raise LLMError("未配置 LLM_API_KEY")
    facts = _card_facts(card)
    sys = "你是严谨的买方分析师，只用给定事实写判断。判断必须具体、含数字、不含模糊语言。"

    def ask(prompt: str) -> str:
        raw = _call(sys, prompt + "\n\n事实清单：\n" + facts)
        if not raw:
            raise LLMError("LLM 返回为空")
        return raw.strip()

    result: dict = {}
    result["view"] = ask("写一句当前判断（60字内，直接说结论）")
    result["horizon"] = ask("写一句研究主线：以什么事件或数据为轴验证（30字内）")
    result["strongest_failure"] = ask("写最强反证：最有力的反对理由，必须含数字（80字内）")
    result["exit_trigger"] = ask("写退出触发条件：什么事实出现就放弃这只（含数字，30字内）")
    result["where_wrong"] = ask("写「我可能错在哪」：最脆弱的一个假设（50字内）")
    result["path"] = ask("这家公司是已盈利还是未盈利？只回答「已盈利」或「未盈利」")
    result["recurring_judgment"] = ask("收入/毛利的变化是否可重复？由什么驱动？（50字内）")
    result["cyclical_judgment"] = ask("是景气周期反弹还是竞争力提升？（50字内）")

    # 三情景：一次调用，逐条提取
    sc = ask("写三个情景（基准/乐观/失败），每个一句话+一个驱动因素。格式：\n"
             "基准：叙述 | 驱动\n乐观：叙述 | 驱动\n失败：叙述 | 驱动")
    scenarios = []
    for name in ("基准", "乐观", "失败"):
        import re as _re
        match = _re.search(rf"{name}[：:]\s*(.+)", sc)
        if match:
            parts = match.group(1).split("|")
            scenarios.append({"name": name, "narrative": parts[0].strip(),
                              "drivers": [parts[1].strip()] if len(parts) > 1 else []})
        else:
            scenarios.append({"name": name, "narrative": "", "drivers": []})
    result["scenarios"] = scenarios

    # 失效条件：一次调用，按行拆
    inv = ask("写三条失效条件（每条含数字或日期，一行一条）")
    result["invalidation"] = [line.strip() for line in inv.split("\n")
                              if line.strip() and len(line.strip()) > 5][:5]

    # 催化剂
    cat = ask("最近该验证的一件事是什么？预计什么时候？（格式：事件描述 | YYYY-MM-DD）")
    parts = cat.split("|")
    result["catalyst_event"] = parts[0].strip()
    result["catalyst_date"] = parts[1].strip() if len(parts) > 1 else ""

    return result


def _normalize_path(text) -> str:
    """模型的回答可能是整句话（「已盈利：Q1–Q3 净利润分别为…」）。

    卡片的 path 字段只接受「已盈利 / 未盈利」两个词——质量门按这两个词判断
    财务路径有没有写完，写进整句话的卡片永远只能停在「部分证据」。
    """
    text = str(text or "")
    if "未盈利" in text:
        return "未盈利"
    if "已盈利" in text:
        return "已盈利"
    return "未分类"


def fill_judgment(card: Card) -> bool:
    """自动写入判断字段（只在卡片判断不完整时写，不覆盖已写的）。

    返回 True 表示写入成功。写完后 quality gate 会自动判定是否过门。
    log 里留痕「AI 自动判断」，用户可复核可改。
    """
    from .card import Catalyst, LogEntry, Scenario

    # 已有完整判断就不覆盖
    if (card.view.strip() and card.scenarios and card.counter.strongest_failure
            and card.invalidation):
        return False

    try:
        judgment = auto_judge(card)
    except Exception as exc:
        card.gaps = list(card.gaps or []) + [f"AI 自动判断失败：{exc}"]
        card.save()
        return False

    from datetime import date as _date
    today = _date.today().isoformat()

    if not card.view.strip():
        card.view = judgment.get("view", "")
    if not card.horizon.strip():
        card.horizon = judgment.get("horizon", "")
    if not card.scenarios or not all(s.narrative for s in card.scenarios):
        raw_scenarios = judgment.get("scenarios", [])
        card.scenarios = []
        for i, name in enumerate(("基准", "乐观", "失败")):
            data = raw_scenarios[i] if i < len(raw_scenarios) else {}
            card.scenarios.append(Scenario(
                name=data.get("name", name),
                narrative=data.get("narrative", ""),
                drivers=data.get("drivers", [])))
    if not card.counter.strongest_failure:
        card.counter.strongest_failure = judgment.get("strongest_failure", "")
    if not card.counter.exit_trigger:
        card.counter.exit_trigger = judgment.get("exit_trigger", "")
    if not card.counter.where_wrong:
        card.counter.where_wrong = judgment.get("where_wrong", "")
    if not card.invalidation:
        card.invalidation = judgment.get("invalidation", [])
    if card.financials.path == "未分类":
        card.financials.path = _normalize_path(judgment.get("path", ""))
    if not card.financials.recurring_judgment:
        card.financials.recurring_judgment = judgment.get("recurring_judgment", "")
    if not card.financials.cyclical_judgment:
        card.financials.cyclical_judgment = judgment.get("cyclical_judgment", "")
    if not card.catalysts:
        event = judgment.get("catalyst_event", "")
        due = judgment.get("catalyst_date", "")
        if event and due:
            card.catalysts = [Catalyst(event=event, date=due)]

    card.log.append(LogEntry(
        at=today, event="AI 自动判断（LLM 生成，用户可改可否决）",
        from_status=card.status, to_status=card.status))
    card.updated = today
    card.save()
    return True


def analyze(card: Card, *, compact=False) -> dict:
    """完整分析：人话版结论 + （若配置了 LLM）多空对辩。

    返回 {plain: {...}, debate: {...} | None}
    """
    result = {"plain": plain_conclusion(card), "debate": None}
    if configured():
        try:
            result["debate"] = debate(card, compact=compact).to_dict()
        except Exception as exc:
            result["debate_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return result
