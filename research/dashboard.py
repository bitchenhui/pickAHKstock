"""研究台首页。样式与脚本内联，离线打开不依赖其他服务。"""
from html import escape
from pathlib import Path
import re

from .actions import reviews
from .publish import fingerprint
from .tape import load, URL, symbol


def _row(item, directory, tape):
    c = item.card
    key = f"{c.market}_{c.code}"
    name = escape(c.name)
    if re.fullmatch(r"(A_\d{6}|HK_\d{5})", key) and (directory / f"{key}.html").is_file():
        name = f'<a href="{key}.html">{name} ↗</a>'
    risk = item.priority <= 3
    label = "风险待核" if risk else "继续观察"
    issues = " · ".join(item.blockers) or "无其他阻塞"
    trigger = " / ".join(c.invalidation) or "未记录"
    currency = {"A": "CNY", "HK": "HKD"}.get(c.market, "币种未知")
    price = (c.market_context or {}).get("price") if item.usable else ""
    quote, stamp, fetched = item.quote, item.timestamp, item.refreshed
    setup = alarm = info = gate = ""
    metrics = '<small>量价无法评估 · 日线或快照待核</small>'
    if tape.get("failed"):
        price = ""
    if tape.get("price"):
        price, stamp, fetched = tape["price"], tape["stamp"], tape["fetched"]
        quote = f"{price:g} {currency} · 快照"
        setup = tape["signal"] or ("接近 60 日线" if tape["near"] else "")
        alarm = tape["alarm"]
        gate = tape["gate"]
        block = gate or ("风险拦截" if item.blockers else "")
        heading = " · ".join(filter(None, (alarm, setup, block if setup or gate else "")))
        reference = f"<small>{tape['old_line']}</small>" if tape["old_line"] else ""
        metrics = f"""<div class="levels"><strong>{heading}</strong>
          <small>{tape['status']}</small><small>{tape['target']}</small>
          <small>{tape['pull']}</small><small>{tape['support']}</small>{reference}</div>"""
        info = f'<p>{tape["detail"]} {tape["gate"]} <a rel="noreferrer" href="{escape(URL.format(symbol(c)))}">腾讯原始行情</a></p>'
    fields = "".join(
        f'<label>{title}<input type="text" inputmode="decimal" autocomplete="off" '
        f'data-price="{keyname}" placeholder="未设置"></label>'
        for keyname, title in (("buy", "关注买价 ≤"), ("take", "止盈 ≥"), ("stop", "止损 ≤")))
    return f"""
    <article data-key="{escape(key)}" data-risk="{int(risk)}" data-exit="{item.exit_action}"
      data-pending-exit="{int(item.priority == 1)}" data-currency="{currency}"
      data-gate="{gate}" data-setup="{setup}" data-alarm="{alarm}" data-known="{int(bool(tape.get('price')))}" data-time="{escape(stamp)}" data-value="{price}">
      <div class="identity"><strong>{name}</strong><small>{escape(c.market)} · {escape(c.code)}</small></div>
      <div class="ticker-price">{escape(quote)}
        <small>报价 {escape(stamp)}</small><small>刷新 {escape(fetched)}</small></div>
      <div class="diagnosis">{metrics}<b>{label}</b> {escape(item.reason)}
        <small>{escape(item.next_step)}</small>
        <details><summary>条件与依据</summary>{info}
          <p>历史假设，价格与口径待核<br>{escape(trigger)}</p>
          <p>核查项　{escape(issues)}</p>
        </details>
      </div>
      <div class="tools">
        <button class="mark" type="button" aria-label="标记持有 {escape(c.name)}" aria-pressed="false">＋ 持有</button>
        <button class="edit" type="button" aria-expanded="false">设提醒</button>
      </div>
      <div class="personal" hidden></div>
      <div class="editor" hidden>
        <strong>个人提醒 · {currency}</strong>
        <small>仅核对当日快照，不自动刷新或下单。止盈、止损仅在标记持有后生效。</small>
        <div class="fields">{fields}</div>
        <button class="save">保存提醒</button> <button class="clear">清除本股提醒</button>
        <output role="alert"></output>
      </div>
    </article>"""


def dashboard(cards, directory, day):
    items = reviews(cards, day[:10])
    down = sorted({c.market for c in cards if
                   ((c.market_context or {}).get("market_regime") or {}).get("state") == "下行"})
    context = "、".join(down) + " 原卡指数下行，限制新增。" if down else ""
    pairs = [(item, load(item.card)) for item in items]
    def order(pair):
        item, t = pair
        if item.exit_action or (t.get("alarm") and t["alarm"] != "旧线待核"):
            return 0
        if t.get("signal") or t.get("near"):
            return 1
        return 2 if t.get("alarm") else 3
    rows = "".join(_row(i, directory, t) for i, t in sorted(pairs, key=order))
    css = Path(__file__).with_name("dashboard.css").read_text(encoding="utf8")
    js = Path(__file__).with_name("dashboard.js").read_text(encoding="utf8")
    return f"""
    <style>{css}</style>
    <section id="actions" data-cards="{fingerprint(cards)}" data-date="{day[:10]}" data-context="{escape(context)}">
      <header><h1>买卖与观察</h1><span>生成于 {day} 北京时间 · 非投资建议</span></header>
      <div class="choices">
        <button data-kind="buy">买入观察<strong>—</strong><small>等收盘确认</small></button>
        <button data-kind="sell">退出复核<strong>—</strong><small>若持有 · 非卖出</small></button>
        <button data-kind="watch">继续等待<strong>{len(items)}</strong><small>未触发或待核</small></button>
      </div>
      <div id="notice" role="status"></div>
      <details class="method"><summary>腾讯快照 · 新浪 / 腾讯不复权日线 · 规则与时效</summary>
        <p>仅供研究，未验证交易优势。按北京时间，快照可能延迟，量为当日累计。只用今天以前的日线，盘中跨线不算收盘触发。新行情不更新研究证据和大盘判断，下方笔记沿用原卡快照。A 股价量额来自新浪，港股价量来自腾讯，成交额按日匹配新浪。</p>
        <p>至少 80 根。收盘和 20 日均线均高于 60 日均线，14 日 ATR 占比不超过 8%。放量突破要求收盘高于前 20 日最高价、量比 ≥ 1.2、收盘 ≤ 20 日均线的 112%。趋势回踩要求收在 20 日均线至其 106% 之间且量比 ≤ 1.1。量比以此前 20 日均量为基准。20 日成交额中位数至少为 A 股 2000 万元或港股 500 万港元。快照另核主板、价格和 A 股市值或港股成交额。次日区间按含当日收盘的均线反解，显示值有舍入。</p>
        <p>接近 60 日均线指快照位于 ±2% 内。异动线为昨收减 2 倍 ATR，线上 3% 内或触线只提示复核。历史降级与淘汰需查失效依据。卡片状态、冲突、时效、流动性和市场限制仍有效。</p>
      </details>
      <div class="filters">
        <button data-kind="all" aria-pressed="true">全部</button>
        <button data-kind="risk">风险待核 <em></em></button>
        <button data-kind="local">个人提醒 <em></em></button>
        <label><input id="held-only" type="checkbox">只看持有</label>
        <span id="privacy">未接账户 · 持有与提醒仅存本机，不导出</span>
      </div>
      <noscript>脚本未启用，仅展示历史观察记录。请核对生成日期。</noscript>
      <div id="empty" hidden></div>
{rows}
      <button id="expand" hidden>查看更多</button>
    </section>
    <script>{js}</script>"""
