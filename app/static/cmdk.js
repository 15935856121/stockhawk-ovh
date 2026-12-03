(() => {
  const dialog = document.querySelector('[data-cmdk]');
  if (!dialog) return;
  const field = dialog.querySelector('input');
  const results = dialog.querySelector('[role=listbox]');
  const message = dialog.querySelector('[data-cmdk-message]');
  const actions = [
    {kind: 'action', title: T('切换到浅色'), action: '[data-theme-set="light"]'},
    {kind: 'action', title: T('切换到深色'), action: '[data-theme-set="dark"]'},
    {kind: 'action', title: T('切换隐私打码'), action: '[data-privacy-toggle]'},
  ];
  let items = [];
  let visible = [];
  let index = 0;
  let fetched = 0;
  let loading = false;
  let failed = false;
  let opener;

  function select(value) {
    index = value;
    [...results.children].forEach((option, i) => option.setAttribute('aria-selected', String(i === index)));
    if (visible.length) {
      field.setAttribute('aria-activedescendant', results.children[index].id);
      results.children[index].scrollIntoView({block: 'nearest'});
    } else {
      field.removeAttribute('aria-activedescendant');
    }
  }

  function render() {
    const terms = field.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const pool = terms.length ? [...items, ...actions] : [...items.filter(item => item.kind === 'page'), ...actions];
    visible = pool.filter(item => terms.every(term =>
      [item.title, item.subtitle, item.url, item.kind].join(' ').toLowerCase().includes(term))).slice(0, 18);
    results.replaceChildren(...visible.map((item, i) => {
      const option = document.createElement('div');
      option.id = 'cmdk-option-' + i;
      option.setAttribute('role', 'option');
      const title = document.createElement('strong');
      title.textContent = item.title;
      const note = document.createElement('small');
      note.textContent = item.subtitle || '';
      if (['dedicated', 'vps', 'order'].includes(item.kind)) {
        note.dataset.private = '';
        if (item.kind !== 'order') title.dataset.private = '';
      }
      option.append(title, note);
      option.addEventListener('click', () => activate(item));
      return option;
    }));
    select(0);
    message.textContent = loading ? T('加载中…') : failed ? T('暂时无法读取搜索结果。')
      : visible.length ? '' : T('没有符合条件的结果。');
  }

  function activate(item) {
    if (!item) return;
    dialog.close();
    if (item.action) document.querySelector(item.action)?.click();
    else window.location.assign(item.url);
  }

  async function open() {
    if (dialog.open) return;
    opener = document.activeElement;
    field.value = '';
    dialog.showModal();
    field.focus();
    if (Date.now() - fetched < 30000 || loading) { render(); return; }
    loading = true;
    failed = false;
    render();
    try {
      const result = await fetch('/api/cmdk', {headers: {Accept: 'application/json'}});
      if (!result.ok) throw new Error();
      items = (await result.json()).items;
      fetched = Date.now();
    } catch (_) {
      failed = true;
    } finally {
      loading = false;
      render();
    }
  }

  document.querySelector('[data-cmdk-open]').addEventListener('click', open);
  document.addEventListener('keydown', event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      open();
    }
  });
  dialog.addEventListener('close', () => opener?.focus());
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  field.addEventListener('input', render);
  field.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      dialog.close();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      activate(visible[index]);
    } else if (visible.length && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
      event.preventDefault();
      select((index + (event.key === 'ArrowDown' ? 1 : -1) + visible.length) % visible.length);
    }
  });
})();
