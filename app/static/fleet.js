(() => {
  const root = document.querySelector('[data-fleet]');
  if (!root) return;
  const filters = [...root.querySelectorAll('[data-fleet-filter]')];
  const region = filters.find(field => field.dataset.fleetFilter === 'endpoint');
  const sort = root.querySelector('[data-fleet-sort]');
  const search = root.querySelector('[data-fleet-search]');
  const tbody = root.querySelector('[data-fleet-rows]');
  const grid = root.querySelector('[data-fleet-layout="grid"]');
  const table = root.querySelector('[data-fleet-layout="table"]');
  const empty = root.querySelector('[data-fleet-empty]');
  const count = root.querySelector('[data-fleet-count]');
  const notices = root.querySelector('[data-fleet-notices]');
  const toggles = [...document.querySelectorAll('[data-fleet-view]')];
  const exportButton = document.querySelector('[data-fleet-export]');
  const money = new Intl.NumberFormat(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  let data = JSON.parse(document.querySelector('#fleet-data').textContent);
  let shown = [];
  let layout = 'table';
  try { layout = localStorage.getItem('ovhsn.fleetView') === 'grid' ? 'grid' : 'table'; } catch (_) {}

  function node(tag, content, className) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (content instanceof Node) element.append(content);
    else if (content != null) element.textContent = content;
    return element;
  }

  const label = row => row.alias || row.display || row.name;
  const kindText = row => row.kind === 'vps' ? 'VPS' : T('独立服务器');
  const modeText = row => row.cancelling ? T('到期取消') : row.mode === 'automatic' ? T('自动续费')
    : row.mode === 'manual' ? T('手动续费') : '–';
  const priceText = row => row.monthly == null ? '–' : money.format(row.monthly) + ' ' + row.price.currency;
  const dcText = row => row.dcLabel || row.dc || '–';

  function serverName(row) {
    const wrapper = node('div', null, 'fleet-name');
    const link = node('a', label(row));
    link.href = row.url;
    link.dataset.private = '';
    wrapper.append(link, node('small', [kindText(row), row.model, row.endpoint].filter(Boolean).join(' · '), 'muted'));
    const identifying = [row.name === label(row) ? '' : row.name, ...row.ips].filter(Boolean).join(' · ');
    if (identifying) {
      const info = node('small', identifying, 'mono muted');
      info.dataset.private = '';
      wrapper.append(info);
    }
    return wrapper;
  }

  function price(row) {
    const value = node('div', priceText(row));
    if (row.monthlyCnyText) value.append(node('small', row.monthlyCnyText, 'muted workspace-secondary'));
    if (row.price.partial) value.append(node('small', T('部分报价'), 'muted workspace-secondary'));
    return value;
  }

  function renewal(row) {
    const value = node('div', modeText(row));
    if (row.period) value.append(node('small', row.period, 'muted mono workspace-secondary'));
    return value;
  }

  function expiration(row) {
    const value = node('div', row.expiration?.slice(0, 10) || '–');
    if (row.daysLeft != null && row.daysLeft >= 0)
      value.append(node('small', T('剩余 {0} 天', row.daysLeft), 'muted workspace-secondary'));
    return value;
  }

  function state(row) {
    const value = node('div', row.stateLabel || row.state || '–');
    if (row.comparison) value.append(node('small', row.comparison.label, 'muted workspace-secondary'));
    return value;
  }

  function card(row) {
    const body = node('dl', null, 'kv');
    for (const [title, value] of [[T('机房'), dcText(row)], [T('状态'), state(row)],
      [T('续费方式'), renewal(row)], [T('月均续费'), price(row)], [T('到期时间'), expiration(row)]]) {
      body.append(node('dt', title), node('dd', value));
    }
    const item = node('article', null, 'fleet-item');
    item.append(serverName(row), body);
    return item;
  }

  function by(a, b) {
    let field = sort.value;
    if (field === 'monthly') field = 'monthlyCny';
    if (field === 'daysLeft' || field === 'monthlyCny')
      return (a[field] ?? Infinity) - (b[field] ?? Infinity) || label(a).localeCompare(label(b));
    if (field === 'name') return label(a).localeCompare(label(b));
    return (a[field] || '').localeCompare(b[field] || '') || label(a).localeCompare(label(b));
  }

  function render() {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const choice = Object.fromEntries(filters.map(field => [field.dataset.fleetFilter, field.value]));
    shown = data.rows.filter(row => (!choice.kind || row.kind === choice.kind)
      && (!choice.mode || row.mode === choice.mode)
      && (!choice.endpoint || row.endpoint === choice.endpoint)
      && (!choice.upgrade || row.comparison?.upgrades?.length || ['upgrade', 'reported_upgrade'].includes(row.comparison?.result))
      && terms.every(term => [label(row), row.name, ...row.ips, row.cpu].join(' ').toLowerCase().includes(term))).sort(by);
    table.hidden = layout !== 'table' || !shown.length;
    grid.hidden = layout !== 'grid' || !shown.length;
    if (!table.hidden) tbody.replaceChildren(...shown.map(row => {
      const tr = node('tr');
      tr.append(node('td', serverName(row)), node('td', dcText(row)), node('td', state(row)),
        node('td', renewal(row)), node('td', price(row), 'num'), node('td', expiration(row), 'mono'));
      return tr;
    }));
    if (!grid.hidden) grid.replaceChildren(...shown.map(card));
    empty.hidden = shown.length > 0;
    empty.textContent = data.loading ? T('正在读取服务器清单…') : data.rows.length
      ? T('没有符合条件的服务器。') : T('暂无可显示的服务器资产。');
    count.textContent = T('显示 {0} 台，共 {1} 台', shown.length, data.rows.length);
    exportButton.disabled = !shown.length;
    for (const button of toggles) {
      const selected = button.dataset.fleetView === layout;
      button.classList.toggle('on', selected);
      button.setAttribute('aria-pressed', String(selected));
    }
  }

  function renderLedger() {
    const ledger = data.ledger;
    const panel = root.querySelector('[data-fleet-ledger]');
    panel.hidden = !ledger || !data.rows.length;
    if (panel.hidden) return;
    const lines = ledger.monthly.map(line => [line.endpoint, money.format(line.monthly) + ' ' + line.currency]);
    if (ledger.monthlyCny != null)
      lines.push([T('人民币月均估算'), '¥' + money.format(ledger.monthlyCny)]);
    const summary = node('dl', null, 'fleet-mrr');
    for (const [title, value] of lines) {
      const item = node('div');
      item.append(node('dt', title), node('dd', value));
      summary.append(item);
    }
    const incomplete = [];
    if (ledger.missingPrice) incomplete.push(T('{0} 台缺少价格', ledger.missingPrice));
    if (ledger.partialPrice) incomplete.push(T('{0} 台只有部分报价', ledger.partialPrice));
    if (ledger.missingExchange.length) incomplete.push(T('暂无汇率：{0}', ledger.missingExchange.join(', ')));
    const total = root.querySelector('[data-fleet-mrr]');
    total.replaceChildren(summary);
    if (incomplete.length) total.append(node('p', incomplete.join(' · '), 'small muted'));

    const due = root.querySelector('[data-fleet-calendar]');
    due.replaceChildren(...ledger.upcoming.map(row => {
      const link = node('a', row.alias || row.name);
      link.href = row.url;
      link.dataset.private = '';
      const tr = node('tr');
      const charge = row.amount == null ? '–' : money.format(row.amount) + ' ' + row.currency;
      const mode = node('span', row.mode === 'automatic' ? T('自动扣款') : T('需手动续费'),
        'tag ' + (row.mode === 'automatic' ? 'gray' : 'amber'));
      tr.append(node('td', row.expiration, 'mono'), node('td', link), node('td', mode),
        node('td', charge + (row.partial ? ' · ' + T('部分报价') : ''), 'num'));
      return tr;
    }));
    const totals = Object.entries(ledger.upcomingTotals).map(([currency, amount]) => money.format(amount) + ' ' + currency);
    root.querySelector('[data-fleet-due-count]').textContent = T('（{0} 台）', ledger.upcoming.length);
    root.querySelector('[data-fleet-cashflow]').textContent = totals.length ? T('已知应付合计：{0}', totals.join(' · '))
      : (ledger.upcoming.length ? T('暂无可核对的续费报价。') : T('未来 30 天没有待续费服务。'));
    due.closest('.tablewrap').hidden = ledger.upcoming.length === 0;
  }

  function show(payload) {
    data = payload;
    renderLedger();
    const current = region.value;
    region.replaceChildren(region.options[0], ...[...new Set(data.rows.map(row => row.endpoint))].sort().map(endpoint => {
      const option = node('option', endpoint);
      option.value = endpoint;
      return option;
    }));
    region.value = [...region.options].some(option => option.value === current) ? current : '';
    notices.replaceChildren(...data.notices.map(notice => node('p', notice, 'flash err')));
    render();
    if (data.loading) setTimeout(refresh, 1000);
  }

  async function refresh() {
    try {
      const response = await fetch('/api/fleet', {headers: {Accept: 'application/json'}});
      if (!response.ok) throw new Error();
      show(await response.json());
    } catch (_) {
      show({...data, loading: false, notices: [...data.notices, T('暂时无法读取服务器清单。')]});
    }
  }

  function csvCell(value) {
    let text = String(value ?? '');
    if (/^\s*[=+@-]/.test(text) && text !== '–') text = "'" + text;
    return '"' + text.replaceAll('"', '""') + '"';
  }

  exportButton.addEventListener('click', () => {
    const privateView = document.documentElement.dataset.privacy === 'on';
    const mask = T('已隐藏');
    const headings = [T('资产类型'), T('区域'), T('主机名'), T('别名'), 'IP', 'CPU', T('机房'), T('状态'),
      T('续费方式'), T('当前续费周期'), T('月均续费'), T('到期时间')];
    const lines = [headings, ...shown.map(row => [kindText(row), row.endpoint, privateView ? mask : row.name,
      privateView && row.alias ? mask : row.alias, privateView ? mask : row.ips.join(' '), row.cpu, dcText(row),
      row.stateLabel, modeText(row), row.period, priceText(row), row.expiration])];
    const csv = lines.map(line => line.map(csvCell).join(',')).join('\r\n');
    const url = URL.createObjectURL(new Blob(['\uFEFF', csv], {type: 'text/csv;charset=utf-8'}));
    const link = node('a');
    link.href = url;
    link.download = 'stockhawk-fleet.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  });
  for (const button of toggles) button.addEventListener('click', () => {
    layout = button.dataset.fleetView;
    try { localStorage.setItem('ovhsn.fleetView', layout); } catch (_) {}
    render();
  });
  for (const field of [...filters, sort]) field.addEventListener('change', render);
  search.addEventListener('input', render);
  show(data);
})();
