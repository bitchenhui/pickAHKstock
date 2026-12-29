(() => {
  const panel = document.querySelector('#actions');
  const rows = Array.from(panel.querySelectorAll('article'));
  const buttons = Array.from(panel.querySelectorAll('[data-kind]'));
  const only = panel.querySelector('input');
  const more = panel.querySelector('#expand');
  const key = 'pickAHKstock.holdings.v1';
  let held = new Set(), mode = 'all', expanded = false;
  function temporary() {
    panel.querySelector('#privacy').textContent = '存储不可用 · 标记仅本页临时有效';
  }
  try {
    const ids = JSON.parse(localStorage.getItem(key) || '[]');
    if (Array.isArray(ids)) held = new Set(ids.filter(id => typeof id === 'string'));
  } catch { temporary(); }

  function render() {
    const today = new Date(Date.now()+8*3600000).toISOString().slice(0,10);
    const old = today !== panel.dataset.date;
    const scoped = rows.filter(r => !only.checked || held.has(r.dataset.key));
    const sell = scoped.filter(r => !old && r.dataset.exit);
    const watch = scoped.filter(r => !sell.includes(r));
    const risk = watch.filter(r => r.dataset.risk === '1');
    const groups = {all: scoped, buy: [], sell, watch, risk};
    for (const b of buttons) {
      b.setAttribute('aria-pressed', String(mode === b.dataset.kind));
      const count = b.querySelector('strong,em');
      if (count) count.textContent = groups[b.dataset.kind].length;
    }
    panel.querySelector('[data-kind=sell] small').textContent = sell.length ? '若持有' : '若持有 · 暂无';
    const visible = groups[mode];
    const empty = panel.querySelector('#empty');
    empty.hidden = visible.length > 0;
    empty.textContent = only.checked && !scoped.length ? '暂无持有标记。取消筛选后可在股票旁标记。'
      : mode === 'buy' ? '暂无买入候选。先核对证据、市场与账户风险。研究准入和 AI 观点不能触发买入。'
      : mode === 'sell' ? '暂无可核验的卖出提醒。若持有，先查最新公告与状态变更依据。'
      : '暂无符合条件的股票';
    const notice = panel.querySelector('#notice');
    notice.textContent = (old ? '已跨日或日期异常，清单失效，仅供观察。' : '')
      + panel.dataset.context + '暂无经验证的入场规则。'
      + (sell.length ? '若持有，请优先复核退出依据。' : '暂无已确认退出。')
      + '降级或淘汰须有当日失效证据，才提示减仓或清仓。';
    more.hidden = expanded || visible.length <= 5;
    more.textContent = '展开其余 ' + Math.max(0, visible.length - 5) + ' 只 ↓';
    rows.forEach(r => {
      const marked = held.has(r.dataset.key);
      const btn = r.querySelector('.mark');
      btn.setAttribute('aria-pressed', String(marked));
      btn.textContent = marked ? '✓ 已持有' : '＋ 持有';
      r.hidden = !visible.includes(r) || (!expanded && visible.indexOf(r) >= 5);
      r.querySelector('b').textContent = sell.includes(r) ? '若持有 · ' + r.dataset.exit
        : r.dataset.risk === '1' ? '风险待核' : '继续观察';
      r.querySelector('.diagnosis small').hidden = old && !!r.dataset.exit;
    });
  }
  rows.forEach(r => r.querySelector('.mark').addEventListener('click', () => {
    const id = r.dataset.key;
    if (held.has(id)) held.delete(id); else held.add(id);
    try { localStorage.setItem(key, JSON.stringify([...held])); } catch { temporary(); }
    render();
  }));
  buttons.forEach(b => b.addEventListener('click', () => {
    mode = b.dataset.kind;
    expanded = false;
    render();
  }));
  only.addEventListener('change', render);
  more.addEventListener('click', () => { expanded = true; render(); });
  render();
  setInterval(render, 30000);
  window.addEventListener('pageshow', render);
  document.addEventListener('visibilitychange', render);
})();
