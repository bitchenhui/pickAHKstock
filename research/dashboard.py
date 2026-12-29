"""研究台首页。样式与脚本内联，离线打开不依赖其他服务。"""
from html import escape
from pathlib import Path
import re

from .actions import reviews


def _row(item, directory):
    c = item.card
    key = f"{c.market}_{c.code}"
    name = escape(c.name)
    if re.fullmatch(r"(A_\d{6}|HK_\d{5})", key) and (directory / f"{key}.html").is_file():
        name = f'<a href="{key}.html">{name} ↗</a>'
    risk = item.priority <= 3
    label = "风险待核" if risk else "继续观察"
    issues = " · ".join(item.blockers) or "无其他阻塞"
    trigger = " / ".join(c.invalidation) or "未记录"
    return f"""
    <article data-key="{escape(key)}" data-risk="{int(risk)}" data-exit="{item.exit_action}">
      <div class="identity"><strong>{name}</strong><small>{escape(c.market)} · {escape(c.code)}</small></div>
      <div class="ticker-price">{escape(item.quote)}<small>行情最后成功刷新 {escape(item.refreshed)}</small></div>
      <div class="diagnosis"><b>{label}</b> {escape(item.reason)}
        <small>下一步　{escape(item.next_step)}</small>
        <details><summary>查看失效条件与核查项</summary>
          <p>卡片原文（历史假设，价格与口径待核）<br>{escape(trigger)}</p>
          <p>核查项　{escape(issues)}</p>
        </details>
      </div>
      <button class="mark" type="button" aria-label="标记持有 {escape(c.name)}" aria-pressed="false">＋ 持有</button>
    </article>"""


def dashboard(cards, directory, day):
    items = reviews(cards, day[:10])
    down = sorted({c.market for c in cards if
                   ((c.market_context or {}).get("market_regime") or {}).get("state") == "下行"})
    context = "、".join(down) + " 指数快照下行，限制新增。" if down else ""
    rows = "".join(_row(item, directory) for item in items)
    css = Path(__file__).with_name("dashboard.css").read_text(encoding="utf8")
    js = Path(__file__).with_name("dashboard.js").read_text(encoding="utf8")
    return f"""
    <style>{css}</style>
    <section id="actions" data-date="{day[:10]}" data-context="{escape(context)}">
      <header><h1>买卖与观察</h1><span>生成于 {day} 北京时间 · 非投资建议</span></header>
      <div class="choices">
        <button data-kind="buy">买入候选<strong>0</strong><small>暂无</small></button>
        <button data-kind="sell">卖出 / 减仓<strong>0</strong><small>若持有</small></button>
        <button data-kind="watch">继续观察<strong>{len(items)}</strong><small>含风险待核</small></button>
      </div>
      <div id="notice" role="status"></div>
      <div class="filters">
        <button data-kind="all" aria-pressed="true">全部</button>
        <button data-kind="risk">风险待核 <em></em></button>
        <label><input type="checkbox">只看持有</label>
        <span id="privacy">未接账户 · 标记仅存本机浏览器，不导出</span>
      </div>
      <noscript>脚本未启用，仅展示历史观察记录。请核对生成日期。</noscript>
      <div id="empty" hidden></div>
      {rows}
      <button id="expand" hidden>查看更多</button>
    </section>
    <script>{js}</script>"""
