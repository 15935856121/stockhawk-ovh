(() => {
  const section = document.querySelector("[data-order-history]");
  const body = section?.querySelector("#local-orders-tbody");
  if (!body) return;

  const select = section.querySelector("[data-history-sort]");
  const toggle = section.querySelector("[data-history-direction]");
  const search = section.querySelector("[data-history-search]");
  const filters = section.querySelector("[data-history-filters]");
  const empty = section.querySelector("[data-history-empty]");
  const rows = [...body.querySelectorAll("[data-order-history-row]")];
  const collator = new Intl.Collator(document.documentElement.lang, {numeric: true, sensitivity: "base"});
  const dims = {state:T('状态'), dc:T('机房'), model:T('型号')};
  const states = {
    notPaid:T('待付款'), checking:T('核查中'), delivering:T('交付中'), delivered:T('已交付'),
    documentsRequested:T('需提交资料'), cancelled:T('已取消'), cancelling:T('取消中'),
    expired:T('已过期未付款'), preview:T('预览'), pending:T('需人工确认')
  };
  const picked = Object.fromEntries(Object.keys(dims).map(key => [key, new Set()]));
  const numeric = new Set(["time", "price", "deadline"]);
  let ascending = false;
  let mode = "all";

  function label(row, key) {
    const value = row.dataset[key];
    if (key === "state") return states[value] || value;
    if (key === "dc") return row.dataset.dcLabel || value;
    return value;
  }

  function updateOptions() {
    filters.replaceChildren();
    for (const [key, title] of Object.entries(dims)) {
      const values = new Map();
      for (const row of rows) {
        const value = row.dataset[key];
        if (!value) continue;
        const item = values.get(value) || {label:label(row, key), count:0};
        item.count++;
        values.set(value, item);
      }
      for (const value of picked[key]) if (!values.has(value)) picked[key].delete(value);
      if (!values.size) continue;
      const fieldset = document.createElement("fieldset");
      fieldset.className = "service-protocols";
      const heading = document.createElement("legend");
      heading.textContent = title;
      const list = document.createElement("div");
      list.className = "row";
      for (const [value, item] of [...values].sort((a,b) => collator.compare(a[1].label, b[1].label))) {
        const option = document.createElement("label");
        option.className = "check";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = picked[key].has(value);
        input.addEventListener("change", () => {
          if (input.checked) picked[key].add(value);
          else picked[key].delete(value);
          render();
        });
        option.append(input, item.label + " (" + item.count + ")");
        list.append(option);
      }
      fieldset.append(heading, list);
      filters.append(fieldset);
    }
  }

  function value(row, key) {
    const raw = row.dataset[key];
    if (!raw) return null;
    if (!numeric.has(key)) return label(row, key);
    const number = key === "price" ? Number(raw) : Date.parse(raw);
    return Number.isFinite(number) ? number : null;
  }

  function render() {
    const key = select.value;
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const order = [...rows].sort((a,b) => {
      const x = value(a, key), y = value(b, key);
      if (x == null || y == null) return x == null && y == null ? 0 : x == null ? 1 : -1;
      return (numeric.has(key) ? x - y : collator.compare(x,y)) * (ascending ? 1 : -1);
    });
    for (const row of order) {
      const kind = (row.dataset.fkind || "").split(/\s+/);
      const content = row.textContent.toLowerCase();
      row.hidden = !(mode === "all" || kind.includes(mode))
        || Object.keys(dims).some(dim => picked[dim].size && !picked[dim].has(row.dataset[dim]))
        || !terms.every(term => content.includes(term));
    }
    body.append(...order);
    empty.hidden = order.some(row => !row.hidden);
    toggle.textContent = ascending ? T('升序') : T('降序');
    toggle.setAttribute("aria-pressed", String(ascending));
    for (const header of section.querySelectorAll("[data-history-header]")) {
      header.closest("th").setAttribute("aria-sort", header.dataset.historyHeader === key ? (ascending ? "ascending" : "descending") : "none");
    }
  }

  function applyState(row, state) {
    if (!state || state === "unknown" || state === row.dataset.state) return false;
    row.dataset.state = state;
    const tag = row.querySelector("[data-history-status-cell] span");
    if (tag) {
      tag.textContent = states[state] || state;
      tag.className = "tag " + ({notPaid:"amber",checking:"amber",documentsRequested:"amber",delivering:"cyan",delivered:"green"}[state] || "gray");
    }
    return true;
  }

  function tick(now = Date.now()) {
    let changed = false;
    for (const row of rows) {
      const deadline = Date.parse(row.dataset.deadline || "");
      const countdown = row.querySelector("[data-history-countdown]");
      const pay = row.querySelector("[data-history-pay]");
      if (row.dataset.state === "notPaid" && Number.isFinite(deadline)) {
        const minutes = Math.ceil((deadline - now) / 60000);
        if (deadline <= now) changed = applyState(row, "expired") || changed;
        else countdown.textContent = T('{0} 小时 {1} 分钟', Math.floor(minutes / 60), minutes % 60);
      } else countdown.textContent = "–";
      if (row.dataset.state === "expired") countdown.textContent = T('已过期未付款');
      if (pay) pay.hidden = ["expired","cancelled","cancelling"].includes(row.dataset.state);
    }
    if (changed) { updateOptions(); render(); }
  }

  document.addEventListener("stockhawk:orders", event => {
    const {endpoint, rows:observable} = event.detail;
    const byID = new Map(observable.map(item => [String(item.orderId), item]));
    for (const row of rows) {
      if (row.dataset.endpoint !== endpoint) continue;
      const item = byID.get(row.dataset.orderId);
      if (!item) continue;
      applyState(row, item.status);
      row.dataset.deadline = !item.paid && ["notPaid","expired"].includes(item.status) ? (item.expiration || "") : "";
    }
    tick();
    updateOptions();
    render();
  });
  section.addEventListener("click", event => {
    const type = event.target.closest("[data-history-kind]");
    const header = event.target.closest("[data-history-header]");
    if (type) {
      mode = type.dataset.historyKind;
      for (const pill of section.querySelectorAll("[data-history-kind]")) {
        pill.classList.toggle("on", pill === type);
        pill.setAttribute("aria-pressed", String(pill === type));
      }
    } else if (header) {
      const key = header.dataset.historyHeader;
      ascending = select.value === key ? !ascending : !numeric.has(key);
      select.value = key;
    } else if (event.target.closest("[data-history-direction]")) ascending = !ascending;
    else return;
    render();
  });
  select.addEventListener("change", () => { ascending = !numeric.has(select.value); render(); });
  search.addEventListener("input", render);
  updateOptions();
  tick();
  render();
  setInterval(tick, 15000);
})();
