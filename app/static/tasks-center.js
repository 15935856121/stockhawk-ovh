(() => {
  const drawer = document.querySelector('#task-import');
  const importButton = document.querySelector('[data-task-import]');
  importButton?.addEventListener('click', () => {
    drawer.hidden = false;
    drawer.open = !drawer.open;
    if (drawer.open) drawer.querySelector('input[type=file]').focus();
  });
  if (drawer && importButton) {
    importButton.setAttribute('aria-expanded', String(drawer.open));
    drawer.addEventListener('toggle', () => {
      drawer.hidden = !drawer.open;
      importButton.setAttribute('aria-expanded', String(drawer.open));
      if (!drawer.open) importButton.focus();
    });
  }

  const page = document.querySelector('[data-tasks-center]');
  if (!page) return;
  const filters = [...page.querySelectorAll('[data-task-status]')];
  const mode = page.querySelector('[data-task-mode]');
  const search = page.querySelector('[data-task-search]');
  const empty = page.querySelector('[data-tasks-empty]');
  const all = page.querySelector('[data-task-all]');
  const batch = page.querySelector('#tasks-batch');
  const count = batch.querySelector('[data-task-count]');
  const download = batch.querySelector('[data-tasks-export]');
  const rows = [...page.querySelectorAll('[data-task-row]')].map(row => ({
    row, box: row.querySelector('input[type=checkbox]'),
  }));
  let status = '';

  function updateSelection() {
    const visible = rows.filter(({row}) => !row.hidden);
    const selected = rows.filter(({box}) => box.checked).map(({box}) => box.value);
    const checkedVisible = visible.filter(({box}) => box.checked).length;
    all.disabled = visible.length === 0;
    all.checked = checkedVisible > 0 && checkedVisible === visible.length;
    all.indeterminate = checkedVisible > 0 && !all.checked;
    batch.hidden = selected.length === 0;
    count.textContent = T('已选 {0} 个任务', selected.length);
    download.href = '/tasks/export?' + new URLSearchParams({ids: selected.join(',')});
  }

  function filter() {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    for (const {row} of rows) {
      row.hidden = (!!status && row.dataset.status !== status)
        || (!!mode.value && row.dataset.mode !== mode.value)
        || !terms.every(term => row.dataset.search.toLowerCase().includes(term));
    }
    empty.hidden = rows.some(({row}) => !row.hidden);
    updateSelection();
  }

  for (const button of filters) {
    button.addEventListener('click', () => {
      status = button.dataset.taskStatus;
      for (const item of filters) {
        item.classList.toggle('on', item === button);
        item.setAttribute('aria-pressed', String(item === button));
      }
      filter();
    });
  }
  mode.addEventListener('change', filter);
  search.addEventListener('input', filter);
  all.addEventListener('change', () => {
    for (const {row, box} of rows) if (!row.hidden) box.checked = all.checked;
    updateSelection();
  });
  for (const {box} of rows) box.addEventListener('change', updateSelection);
  filter();
})();
