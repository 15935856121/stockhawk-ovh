(() => {
  const panel = document.querySelector('[data-server-switcher]');
  if (!panel) return;

  const search = panel.querySelector('input');
  const summary = panel.querySelector('summary');
  const status = panel.querySelector('[data-switch-status]');
  const results = panel.querySelector('[data-switch-results]');
  const retry = panel.querySelector('[data-switch-retry]');
  const suffix = panel.dataset.suffix || '';
  let rows = null;
  let failed = false;
  let loading = false;

  function render() {
    if (!rows) return;
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const matched = rows.filter(row => {
      const text = [row.name, row.alias, row.displayName, row.ip, row.model, row.datacenter, row.endpoint].join(' ').toLowerCase();
      return terms.every(term => text.includes(term));
    });

    results.replaceChildren(...matched.map(row => {
      const item = document.createElement('li');
      const link = document.createElement('a');
      link.href = `/servers/${encodeURIComponent(row.endpoint)}/${encodeURIComponent(row.name)}${suffix}`;
      const selected = row.endpoint === panel.dataset.endpoint && row.name === panel.dataset.server;
      if (selected) link.setAttribute('aria-current', 'page');
      const name = document.createElement('span');
      name.dataset.private = '';
      name.textContent = row.alias || row.displayName || row.name;
      link.append(name);
      const info = document.createElement('small');
      if (row.alias) {
        const service = document.createElement('span');
        service.dataset.private = '';
        service.textContent = row.name;
        info.append(service, ' · ');
      }
      if (row.ip) {
        const address = document.createElement('span');
        address.dataset.private = '';
        address.textContent = row.ip;
        info.append(address, ' · ');
      }
      info.append([row.endpoint, row.datacenter, row.model].filter(Boolean).join(' · '));
      link.append(info);
      item.append(link);
      return item;
    }));
    status.textContent = failed ? T('部分区域的服务器清单暂时无法读取。')
      : (matched.length ? '' : T('没有符合条件的服务器。'));
  }

  async function load() {
    if (loading) return;
    loading = true;
    retry.hidden = true;
    status.textContent = T('正在读取服务器清单…');
    results.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch('/api/server-directory', {headers: {Accept: 'application/json'}});
      if (!response.ok) throw new Error();
      const data = await response.json();
      rows = data.rows;
      failed = data.failed.length > 0;
      retry.hidden = !failed;
      render();
    } catch (_) {
      status.textContent = T('暂时无法读取服务器清单。');
      retry.hidden = false;
    } finally {
      loading = false;
      results.removeAttribute('aria-busy');
    }
  }

  panel.addEventListener('toggle', () => {
    if (panel.open && !rows) load();
  });
  panel.addEventListener('keydown', event => {
    if (event.key === 'Escape' && panel.open) {
      panel.open = false;
      summary.focus();
    }
  });
  search.addEventListener('input', render);
  retry.addEventListener('click', load);
})();
