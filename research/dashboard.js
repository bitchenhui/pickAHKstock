(() => {
  const panel = document.querySelector('#actions');
  const rows = Array.from(panel.querySelectorAll('article'));
  const buttons = Array.from(panel.querySelectorAll('[data-kind]'));
  const only = panel.querySelector('#held-only');
  const more = panel.querySelector('#expand');
  const holdingsKey = 'pickAHKstock.holdings.v1';
  const pricesKey = 'pickAHKstock.prices.v1';
  const labels = {buy: '关注买价', take: '止盈', stop: '止损'};
  let mode = 'all', expanded = false;
  function temporary() {
    panel.querySelector('#privacy').textContent = '存储不可用 · 标记与提醒仅本页临时有效';
  }
  function load(key) {
    try {
      const values = JSON.parse(localStorage.getItem(key) || '[]');
      if (Array.isArray(values)) return values;
    } catch { temporary(); }
    return [];
  }
  function persist(key, values) {
    try { localStorage.setItem(key, JSON.stringify([...values])); } catch { temporary(); }
  }
  const held = new Set(load(holdingsKey).filter(id => typeof id === 'string'));
  const prices = new Map();
  function valid(value) {
    return typeof value === 'string' && /^\d{1,10}(\.\d{1,6})?$/.test(value) && Number(value) > 0;
  }
  function coherent(rule) {
    return rule && Object.keys(rule).length > 0 &&
      Object.entries(rule).every(([k,v]) => Object.keys(labels).includes(k) && valid(v)) &&
      (!rule.take || !rule.stop || +rule.take > +rule.stop);
  }
  for (const pair of load(pricesKey)) {
    if (Array.isArray(pair) && coherent(pair[1])) prices.set(pair[0], pair[1]);
  }

  function personal(row, usable) {
    const {key, currency, value} = row.dataset;
    const rule = prices.get(key);
    const line = row.querySelector('.personal');
    line.hidden = !rule;
    row.querySelector('.edit').textContent = rule ? '改提醒' : '设提醒';
    if (!rule) return false;
    let hit = false;
    const parts = Object.entries(rule).map(([kind, target]) => {
      const label = labels[kind] + ' ' + target + ' ' + currency;
      if (kind !== 'buy' && !held.has(key)) return label + ' · 未持有，暂停';
      if (!usable) return label + ' · 行情过期或无效，暂停';
      const gap = kind === 'take' ? target - value : value - target;
      if (gap <= 0) {
        hit = true;
        return label + ' · 快照已到价';
      }
      const delta = Number(gap.toFixed(6));
      return label + (kind === 'take' ? ' · 还需涨 ' : ' · 还需跌 ') +
        (delta || '<0.000001') + ' ' + currency;
    });
    line.classList.toggle('hit', hit);
    line.textContent = '个人条件　' + parts.join('　｜　') + (hit ? '　仅提醒，策略与风险另核' : '');
    return hit;
  }

  function render() {
    const now = new Date(Date.now()+8*3600000).toISOString().slice(0,19).replace('T',' ');
    const old = now.slice(0,10) !== panel.dataset.date;
    const usable = r => !old && !!r.dataset.value && r.dataset.time <= now;
    const scoped = rows.filter(r => !only.checked || held.has(r.dataset.key));
    const sell = scoped.filter(r => usable(r) && r.dataset.exit);
    const pending = scoped.filter(r => r.dataset.pendingExit === '1' || (r.dataset.exit && !usable(r)));
    const watch = scoped.filter(r => !sell.includes(r));
    const risk = watch.filter(r => r.dataset.risk === '1');
    const local = scoped.filter(r => prices.has(r.dataset.key));
    const hits = scoped.filter(r => personal(r, usable(r)));
    const groups = {all: scoped, buy: [], sell: [...sell, ...pending], watch, risk, local};
    const visible = groups[mode];
    for (const b of buttons) {
      const kind = b.dataset.kind;
      b.setAttribute('aria-pressed', String(mode === kind));
      if (kind === 'sell') {
        b.querySelector('strong').textContent = sell.length || (pending.length ? '待核' : '—');
        b.querySelector('small').textContent = pending.length ? '若持有 · 待核 ' + pending.length : '若持有 · 条件提示';
      } else if (kind !== 'buy' && kind !== 'all') {
        b.querySelector('strong,em').textContent = groups[kind].length;
      }
    }
    const empty = panel.querySelector('#empty');
    empty.hidden = visible.length > 0;
    empty.textContent = only.checked && !scoped.length ? '暂无持有标记。取消筛选后可在股票旁标记。'
      : mode === 'buy' ? '尚未配置经验证的买入条件。趋势筛选缺完整日线，研究准入和 AI 观点不能触发买入。可在股票旁设置个人关注买价。'
      : mode === 'sell' ? '没有可核验的退出变更。若持有，核对最新公告和失效条件。'
      : mode === 'local' ? '尚未设置提醒。返回全部，点股票旁的「设提醒」。'
      : '暂无符合条件的股票';
    const stale = scoped.filter(r => !usable(r)).length;
    const names = list => list.map(r => r.querySelector('strong').textContent.replace(' ↗','')).join('、');
    const alert = hits.length ? '个人到价 ' + names(hits) + '。' : '';
    const priority = pending.length && ['all','risk','watch'].includes(mode)
      ? '若持有，先查' + names(pending.slice(0,3)) + '的降级或淘汰依据。' : '';
    panel.querySelector('#notice').textContent = (old ? '已跨日或日期异常，清单失效，仅供观察。' : '')
      + alert + (stale ? stale + ' 只行情过期或无效，暂停比价。' : '') + panel.dataset.context
      + (mode === 'sell' ? '降级对应减仓，淘汰对应清仓。须核实状态变更证据，待核不代表触发。'
        : priority);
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
      r.querySelector('.diagnosis small').hidden = !usable(r) && !!r.dataset.exit;
    });
  }
  rows.forEach(r => {
    const id = r.dataset.key;
    const editor = r.querySelector('.editor');
    const fields = [...editor.querySelectorAll('input')];
    const edit = r.querySelector('.edit');
    function toggle(open) {
      editor.hidden = !open;
      edit.setAttribute('aria-expanded', String(open));
      editor.querySelector('output').textContent = '';
      if (open) fields.forEach(f => f.value = (prices.get(id) || {})[f.dataset.price] || '');
    }
    function save(rule) {
      if (rule) prices.set(id, rule); else prices.delete(id);
      persist(pricesKey, prices);
      fields.forEach(f => f.value = '');
      toggle(false);
      render();
    }
    edit.addEventListener('click', () => toggle(editor.hidden));
    editor.querySelector('.clear').addEventListener('click', () => save(null));
    editor.querySelector('.save').addEventListener('click', () => {
      const rule = {};
      for (const field of fields) {
        if (field.value.trim()) rule[field.dataset.price] = field.value.trim();
      }
      if (!coherent(rule)) {
        editor.querySelector('output').textContent = '请填写正数，最多 6 位小数。止盈须高于止损。';
        return;
      }
      save(rule);
    });
    r.querySelector('.mark').addEventListener('click', () => {
      if (held.has(id)) held.delete(id); else held.add(id);
      persist(holdingsKey, held);
      render();
    });
  });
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
