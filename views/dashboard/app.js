/* DailyLimit plugin page.
   Data flows through the shared host bridge only; dynamic values reach the
   DOM exclusively via text APIs (textContent / createElement). Static SVG
   icon markup is the sole innerHTML use and never interpolates user data.
   Writes go through POST /config (server-side whitelist + audit). */
const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const state = {
  tab: "overview",
  usersPage: 1,
  groupsPage: 1,
  requestSeq: 0,
  settings: null,
};

const $ = (id) => document.getElementById(id);

/* ---------------- icons (static markup only) ---------------- */

const ICONS = {
  logo: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 4 6v6c0 5 3.4 8.6 8 10 4.6-1.4 8-5 8-10V6l-8-4Z"/><path d="M12 8v4"/><circle cx="12" cy="16" r="1"/></svg>',
  gauge: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 14 16 9"/><circle cx="12" cy="14" r="1"/><path d="M3.5 18a9 9 0 1 1 17 0"/></svg>',
  send: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>',
  users: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  chat: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  peak: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17l6-6 4 4 8-8"/><path d="M14 7h7v7"/></svg>',
  clock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/></svg>',
  shield: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 4 6v6c0 5 3.4 8.6 8 10 4.6-1.4 8-5 8-10V6l-8-4Z"/></svg>',
  block: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="m5.5 5.5 13 13"/></svg>',
  refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
  plus: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  minus: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M5 12h14"/></svg>',
  x: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>',
  check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m4 12 5 5L20 6"/></svg>',
  zap: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h6l-1 8 9-12h-6l1-8Z"/></svg>',
  trash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/></svg>',
  download: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>',
  reset: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg>',
  alert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4"/><circle cx="12" cy="17" r="1"/></svg>',
};

function icon(name, cls = "") {
  const span = document.createElement("span");
  span.className = cls;
  span.innerHTML = ICONS[name] || "";
  return span;
}

/* ---------------- tiny dom helpers ---------------- */

function el(tag, cls = "", textContent = "") {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (textContent) node.textContent = textContent;
  return node;
}

function text(parent, value) {
  parent.textContent = value;
}

function badge(kind, label) {
  return el("span", `dl-badge ${kind}`, label);
}

function kvRow(key, valueNode) {
  const row = el("div", "dl-kv-row");
  row.append(el("span", "dl-kv-key", key), valueNode);
  return row;
}

function kvText(key, value) {
  return kvRow(key, el("span", "dl-kv-value", String(value)));
}

/* ---------------- toasts ---------------- */

function toast(message, kind = "ok") {
  const host = $("dl-toasts");
  const node = el("div", `dl-toast${kind === "error" ? " is-error" : ""}`);
  node.append(icon(kind === "error" ? "x" : "check"), el("span", "", message));
  host.append(node);
  setTimeout(() => {
    node.classList.add("is-fading");
    setTimeout(() => node.remove(), 350);
  }, 3200);
}

/* ---------------- confirm modal ---------------- */

let modalResolve = null;

function formatDiffValue(value) {
  if (value === undefined || value === null) return "—";
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  return String(value);
}

function confirmModal({ title, message, danger = false, diff = null }) {
  return new Promise((resolve) => {
    const dialog = $("dl-modal");
    if (modalResolve) {
      modalResolve(false);
      modalResolve = null;
    }
    modalResolve = resolve;
    text($("modal-title"), title);
    const body = $("modal-body");
    body.replaceChildren();
    if (message) body.append(el("p", "", message));
    if (diff && diff.length) {
      const table = el("table", "dl-diff-table");
      const thead = el("thead");
      const hr = el("tr");
      for (const head of ["设置项", "当前", "预设"]) {
        hr.append(el("th", "", head));
      }
      thead.append(hr);
      table.append(thead);
      const tbody = el("tbody");
      for (const [label, current, next] of diff) {
        const tr = el("tr");
        tr.append(
          el("td", "", label),
          el("td", "", formatDiffValue(current)),
          el("td", "dl-diff-new", formatDiffValue(next)),
        );
        tbody.append(tr);
      }
      table.append(tbody);
      body.append(table);
    }
    const cancelBtn = $("modal-cancel");
    const confirmBtn = $("modal-confirm");
    confirmBtn.className = `dl-btn dl-btn-primary${danger ? " is-danger" : ""}`;
    text(confirmBtn, danger ? "确认执行" : "确认");
    // Focus safe action on destructive confirmations; primary action otherwise.
    cancelBtn.autofocus = danger;
    confirmBtn.autofocus = !danger;
    dialog.returnValue = "";
    dialog.showModal();
    (danger ? cancelBtn : confirmBtn).focus();
  });
}

/* ---------------- theme ---------------- */

function applyTheme(context) {
  if (!context) return;
  const theme = context.theme || (context.dark ? "dark" : "light");
  if (theme === "dark" || theme === "light") {
    document.documentElement.dataset.theme = theme;
  }
}

/* ---------------- api ---------------- */

async function postAction(payload, { title, message, danger, diff } = {}) {
  if (title) {
    const yes = await confirmModal({ title, message, danger, diff });
    if (!yes) return null;
  }
  let result;
  try {
    result = await bridge.apiPost("config", payload);
    toast(result && result.message ? result.message : "操作成功");
  } catch (error) {
    toast(describeError(error), "error");
    return null;
  }
  try {
    await loadSettings();
  } catch (error) {
    toast(`刷新设置失败：${error && error.message ? error.message : error}`, "error");
  }
  return result;
}

function describeError(error) {
  return `操作失败：${error && error.message ? error.message : error}`;
}

function setBusy(control, busy) {
  if (!control) return;
  control.disabled = busy;
  control.style.opacity = busy ? "0.55" : "";
}

/* ---------------- overview ---------------- */

function statCard({ icon: iconName, tone, label, value, sub }) {
  const card = el("div", "dl-card");
  const top = el("div", "dl-card-top");
  const iconWrap = el("span", `dl-card-icon tone-${tone}`);
  iconWrap.innerHTML = ICONS[iconName] || "";
  top.append(iconWrap, el("span", "dl-card-label", label));
  card.append(top, el("div", "dl-card-value", value));
  if (sub) card.append(el("div", "dl-card-sub", sub));
  return card;
}

function migrationBadge(stateText) {
  if (stateText === "fresh_confirmed") return badge("ok", "已确认全新开始");
  if (stateText === "imported") return badge("ok", "已导入历史快照");
  return badge("danger", "待迁移确认");
}

function syncMigrationBanner(migrationState) {
  const banner = $("dl-migration-banner");
  if (migrationState === "pending") {
    banner.replaceChildren();
    banner.append(
      icon("alert"),
      el("span", "", "历史额度数据尚未迁移确认：非豁免请求暂不放行。请通过聊天指令 /limit migration import 导入快照，或"),
    );
    const freshBtn = el("button", "dl-btn dl-btn-sm", "确认全新开始");
    freshBtn.addEventListener("click", () => {
      postAction(
        { action: "migration_fresh" },
        {
          title: "确认全新开始？",
          message: "将从零开始记录额度（不删除任何数据，操作会被审计记录）。若需保留旧 Redis 数据，请改用导出导入流程。",
          danger: true,
        },
      ).then(() => loadTab("overview"));
    });
    banner.append(freshBtn, el("span", "", "。"));
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

async function renderOverview(data) {
  text($("dl-version"), data.plugin_version || "");
  const cycleChip = $("dl-cycle-chip");
  if (data.cycle) {
    text(cycleChip, `周期 ${data.cycle}`);
    cycleChip.hidden = false;
  } else {
    cycleChip.hidden = true;
  }
  const totals = data.totals || {};
  const cards = [
    { icon: "send", tone: "", label: "放行请求", value: String(totals.total ?? 0), sub: "本期已记账" },
    { icon: "users", tone: "", label: "活跃用户", value: String(totals.active_users ?? 0), sub: "本期去重" },
    { icon: "chat", tone: "", label: "活跃群组", value: String(totals.active_groups ?? 0), sub: "本期去重" },
    { icon: "peak", tone: "warn", label: "单小时峰值", value: String(totals.peak_hour ?? 0), sub: "本期" },
    { icon: "gauge", tone: "dim", label: "默认限额", value: `${data.default_daily_limit ?? "—"} 次`, sub: `重置 ${data.reset_time || "—"}` },
    { icon: "block", tone: (data.blocks || []).length ? "danger" : "dim", label: "生效封禁", value: String((data.blocks || []).length), sub: data.anti_abuse_enabled ? "防刷已启用" : "防刷未启用" },
  ];
  const wrap = $("ov-cards");
  wrap.replaceChildren(...cards.map(statCard));

  const migration = $("ov-migration");
  migration.replaceChildren(
    kvRow("迁移状态", migrationBadge(data.migration_state)),
    kvText("存储", "本地 SQLite（插件数据目录）"),
    kvText("下次重置", data.next_reset || "—"),
    kvText("豁免 / 优先用户", `${data.exempt_users} / ${data.priority_users}`),
    kvText("专属限制", `用户 ${data.user_limits} 项 · 群组 ${data.group_limits} 项 · 模式 ${data.group_modes} 项`),
    kvText("忽略模式", (data.skip_patterns || []).map((p) => `"${p}"`).join(" ") || "无"),
  );

  const windows = $("ov-windows");
  windows.replaceChildren();
  const list = data.time_windows || [];
  if (list.length === 0) {
    windows.append(el("div", "dl-section-note", "未配置时间段限制"));
  } else {
    windows.append(buildTable(
      ["时间", "限制", "状态"],
      list.map((w) => [
        `${w.start_time} - ${w.end_time}`,
        `${w.limit} 次`,
        w.enabled ? badge("ok", "启用") : badge("danger", "禁用"),
      ]),
    ));
  }

  renderWarnings($("ov-warning-section"), $("ov-warnings"), data.warnings);
  syncMigrationBanner(data.migration_state);
}

function renderWarnings(section, list, warnings) {
  warnings = warnings || [];
  section.hidden = warnings.length === 0;
  list.replaceChildren(...warnings.map((w) => el("li", "", w)));
}

/* ---------------- tables ---------------- */

function buildTable(headers, rows) {
  const wrap = el("table");
  const thead = el("thead");
  const headRow = el("tr");
  for (const header of headers) {
    const th = el("th", "", header);
    th.scope = "col";
    headRow.append(th);
  }
  thead.append(headRow);
  wrap.append(thead);
  const tbody = el("tbody");
  if (rows.length === 0) {
    const tr = el("tr");
    const td = el("td", "dl-empty");
    td.colSpan = headers.length;
    const emptyIcon = el("span", "dl-empty-icon", "🫧");
    td.append(emptyIcon, document.createTextNode("暂无数据"));
    tr.append(td);
    tbody.append(tr);
  }
  for (const row of rows) {
    const tr = el("tr");
    for (const cell of row) {
      const td = el("td");
      if (cell instanceof Node) td.append(cell);
      else td.textContent = String(cell);
      tr.append(td);
    }
    tbody.append(tr);
  }
  wrap.append(tbody);
  return wrap;
}

function scopeLabel(scope) {
  return { private: "私聊", individual: "群内独立", shared: "群共享" }[scope] || scope;
}

function usageCell(used, limit) {
  const span = el("span");
  if (limit === null || limit === undefined) {
    span.textContent = `${used} / 无阈值`;
    return span;
  }
  const bar = el("span", "dl-progress");
  const fill = el("span");
  const ratio = limit > 0 ? Math.min(1, used / limit) : 1;
  fill.style.width = `${(ratio * 100).toFixed(1)}%`;
  fill.classList.add(ratio >= 1 ? "is-high" : ratio >= 0.6 ? "is-mid" : "is-low");
  bar.append(fill);
  span.append(bar, document.createTextNode(`${used} / ${limit}`));
  return span;
}

function bucketTableRows(rows, quickReset) {
  return rows.map((row) => {
    const actions = el("div", "dl-row-actions");
    if (quickReset && (row.scope === "private" || row.scope === "individual") && row.user_id) {
      const resetBtn = el("button", "dl-btn dl-btn-sm dl-btn-danger", "清额度");
      resetBtn.addEventListener("click", () => {
        postAction(
          { action: "reset_quota_user", user_id: row.user_id },
          { title: `重置用户 ${row.user_id} 的当期额度？`, message: "只清当期额度桶，不影响使用统计。", danger: true },
        ).then((result) => { if (result) loadTab(state.tab); });
      });
      actions.append(resetBtn);
    }
    if (quickReset && row.scope === "shared" && row.group_id) {
      const resetBtn = el("button", "dl-btn dl-btn-sm dl-btn-danger", "清额度");
      resetBtn.addEventListener("click", () => {
        postAction(
          { action: "reset_quota_group", group_id: row.group_id },
          { title: `重置群组 ${row.group_id} 的当期额度？`, message: "将清空该群共享桶与成员独立桶，不影响使用统计。", danger: true },
        ).then((result) => { if (result) loadTab(state.tab); });
      });
      actions.append(resetBtn);
    }
    return [
      badge(row.scope === "shared" ? "primary" : "", scopeLabel(row.scope)),
      row.group_id || "—",
      row.user_id || "—",
      row.window_id ? "时段桶" : "日额度桶",
      usageCell(row.used, row.limit),
      row.limit_source || "—",
      actions.childNodes.length ? actions : "—",
    ];
  });
}

async function renderUsers(data) {
  $("users-table").replaceChildren(buildTable(
    ["范围", "群组 ID", "用户 ID", "桶类型", "已用 / 阈值", "阈值来源", "操作"],
    bucketTableRows(data.rows || [], true),
  ));
  text($("users-meta"), `共 ${data.total} 条 · 周期 ${data.cycle}`);
  text($("users-page"), `第 ${data.page} / ${data.pages} 页`);
  $("users-prev").disabled = data.page <= 1;
  $("users-next").disabled = data.page >= data.pages;
}

async function renderGroups(data) {
  $("groups-table").replaceChildren(buildTable(
    ["范围", "群组 ID", "用户 ID", "桶类型", "已用 / 阈值", "阈值来源", "操作"],
    bucketTableRows(data.rows || [], true),
  ));
  const modes = data.modes || {};
  const modeText = Object.keys(modes).length
    ? "模式: " + Object.entries(modes).map(([gid, m]) => `${gid}=${m === "shared" ? "共享" : "独立"}`).join(", ")
    : "未配置群组模式（默认共享）";
  text($("groups-meta"), `共 ${data.total} 条 · ${modeText}`);
  text($("groups-page"), `第 ${data.page} / ${data.pages} 页`);
  $("groups-prev").disabled = data.page <= 1;
  $("groups-next").disabled = data.page >= data.pages;
}

/* ---------------- trends ---------------- */

function renderTrendChart(rows) {
  const host = $("trend-chart");
  host.replaceChildren();
  if (!rows.some((row) => row.total > 0)) {
    const empty = el("div", "dl-empty");
    empty.append(el("span", "dl-empty-icon", "📈"), document.createTextNode("暂无趋势数据"));
    host.append(empty);
    return;
  }
  const svgNS = "http://www.w3.org/2000/svg";
  const width = 720;
  const height = 200;
  const padding = { top: 14, right: 10, bottom: 26, left: 10 };
  const maxTotal = Math.max(...rows.map((row) => row.total), 1);
  const maxUsers = Math.max(...rows.map((row) => row.active_users), 1);
  const innerW = width - padding.left - padding.right;
  const innerH = height - padding.top - padding.bottom;
  const step = innerW / rows.length;

  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("preserveAspectRatio", "none");

  for (let level = 0; level <= 4; level += 1) {
    const y = padding.top + (innerH * level) / 4;
    const line = document.createElementNS(svgNS, "line");
    line.setAttribute("class", "dl-grid-line");
    line.setAttribute("x1", padding.left);
    line.setAttribute("x2", width - padding.right);
    line.setAttribute("y1", y.toFixed(1));
    line.setAttribute("y2", y.toFixed(1));
    svg.append(line);
    const label = document.createElementNS(svgNS, "text");
    label.setAttribute("class", "dl-axis-text");
    label.setAttribute("x", padding.left + 2);
    label.setAttribute("y", (y - 2).toFixed(1));
    label.textContent = String(Math.round(maxTotal * (1 - level / 4)));
    svg.append(label);
  }

  let userPoints = "";
  rows.forEach((row, i) => {
    const x = padding.left + i * step + step / 2;
    userPoints += `${x.toFixed(1)},${(padding.top + innerH - (row.active_users / maxUsers) * innerH).toFixed(1)} `;
    if (row.total <= 0) return;
    const barHeight = Math.max(2, (row.total / maxTotal) * innerH);
    const rect = document.createElementNS(svgNS, "rect");
    rect.setAttribute("class", "dl-bar");
    rect.setAttribute("x", (padding.left + i * step + step * 0.14).toFixed(2));
    rect.setAttribute("y", (padding.top + innerH - barHeight).toFixed(2));
    rect.setAttribute("width", Math.max(1, step * 0.72).toFixed(2));
    rect.setAttribute("height", barHeight.toFixed(2));
    rect.setAttribute("rx", "1.5");
    const title = document.createElementNS(svgNS, "title");
    title.textContent = `${row.date}: ${row.total} 次请求，活跃用户 ${row.active_users}`;
    rect.append(title);
    svg.append(rect);
  });
  const polyline = document.createElementNS(svgNS, "polyline");
  polyline.setAttribute("fill", "none");
  polyline.setAttribute("stroke", "var(--dl-ok)");
  polyline.setAttribute("stroke-width", "1.6");
  polyline.setAttribute("stroke-linejoin", "round");
  polyline.setAttribute("points", userPoints.trim());
  svg.append(polyline);

  const legend = el("div", "dl-chart-legend");
  const barLegend = el("span");
  const barDot = el("span", "dl-legend-dot");
  barLegend.append(barDot, document.createTextNode("请求数"));
  const userLegend = el("span");
  const userDot = el("span", "dl-legend-dot alt");
  userLegend.append(userDot, document.createTextNode("活跃用户（趋势线）"));
  legend.append(barLegend, userLegend);

  const xLabels = el("div", "dl-chart-legend");
  const sparse = Math.max(1, Math.floor(rows.length / 8));
  rows.forEach((row, i) => {
    if (i % sparse === 0) xLabels.append(el("span", "", row.date.slice(5)));
  });

  host.append(svg, legend, xLabels);
}

async function renderTrends(data) {
  text($("trend-note"), data.note || "");
  const rows = data.rows || [];
  const total = rows.reduce((sum, row) => sum + row.total, 0);
  const activeDays = rows.filter((row) => row.total > 0).length;
  const maxTotal = rows.reduce((max, row) => Math.max(max, row.total), 0);
  const summary = $("trend-summary");
  summary.replaceChildren(
    trendStat("区间请求总数", String(total)),
    trendStat("有记录天数", `${activeDays} / ${rows.length}`),
    trendStat("单日峰值", String(maxTotal)),
  );
  renderTrendChart(rows);
  $("trend-table").replaceChildren(buildTable(
    ["日期", "请求数", "活跃用户", "活跃群组"],
    rows.map((row) => [row.date, String(row.total), String(row.active_users), String(row.active_groups)]),
  ));
}

function trendStat(label, value) {
  const wrap = el("div", "dl-trend-stat");
  wrap.append(el("div", "dl-trend-label", label), el("div", "dl-trend-value", value));
  return wrap;
}

async function exportCsv(days) {
  try {
    const data = await bridge.apiGet("export", { days });
    const blob = new Blob([data.csv || ""], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = data.filename || "dailylimit-trend.csv";
    link.click();
    URL.revokeObjectURL(url);
    toast("已导出 CSV");
  } catch (error) {
    toast(describeError(error), "error");
  }
}

/* ---------------- config panel ---------------- */

async function loadSettings() {
  state.settings = await bridge.apiGet("settings");
  if (state.tab === "config") renderConfigPanel(state.settings);
  syncMigrationBanner(state.settings.migration_state);
}

function fieldSpec(key) {
  return (state.settings && state.settings.field_specs[key]) || { label: key, type: "text" };
}

function renderConfigPanel(data) {
  renderPresets(data);
  renderBasicSettings(data);
  renderDisplaySettings(data);
  renderSecuritySettings(data);
  renderLists(data);
  renderWindowsEditor(data);
  renderRulesEditor(data);
  renderAudit(data);
  renderWarnings($("cf-warning-section"), $("cf-warnings"), data.warnings);
}

function settingsRow({ name, desc, control }) {
  const row = el("div", "dl-setting-row");
  const info = el("div", "dl-setting-info");
  info.append(el("div", "dl-setting-name", name));
  if (desc) info.append(el("div", "dl-setting-desc", desc));
  const controlWrap = el("div", "dl-setting-control");
  controlWrap.append(control);
  row.append(info, controlWrap);
  return row;
}

function makeToggle(checked, onToggle) {
  const wrap = el("label", "dl-toggle");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  const track = el("span", "dl-toggle-track");
  input.addEventListener("change", () => {
    const next = input.checked;
    input.disabled = true;
    Promise.resolve(onToggle(next, input))
      .then((res) => { if (!res) input.checked = !next; })
      .finally(() => { input.disabled = false; });
  });
  wrap.append(input, track);
  return wrap;
}

function makeStepper(value, { min, max, onCommit, width }) {
  const wrap = el("span", "dl-stepper");
  const dec = el("button", "", "−");
  dec.type = "button";
  const input = document.createElement("input");
  input.type = "number";
  input.value = String(value);
  if (width) input.style.width = `${width}px`;
  const inc = el("button", "", "+");
  inc.type = "button";
  const commit = (next) => {
    next = Math.max(min, Math.min(max, Math.round(next)));
    if (next === value) {
      input.value = String(value);
      return;
    }
    input.value = String(next);
    setBusy(dec, true);
    setBusy(inc, true);
    Promise.resolve(onCommit(next))
      .then((res) => { if (!res) input.value = String(value); })
      .finally(() => {
        setBusy(dec, false);
        setBusy(inc, false);
      });
  };
  dec.addEventListener("click", () => commit(Number(input.value) - 1));
  inc.addEventListener("click", () => commit(Number(input.value) + 1));
  input.addEventListener("change", () => {
    const parsed = Number(input.value);
    if (Number.isNaN(parsed)) {
      input.value = String(value);
      return;
    }
    commit(parsed);
  });
  wrap.append(dec, input, inc);
  return wrap;
}

function setField(key, value, options = {}) {
  const payload = { action: "set_field", key, value };
  return postAction(payload, options);
}

function renderPresets(data) {
  const wrap = $("cf-presets");
  wrap.replaceChildren();
  const presets = data.presets || {};
  for (const [key, preset] of Object.entries(presets)) {
    const card = el("div", "dl-preset");
    card.setAttribute("role", "button");
    card.setAttribute("tabindex", "0");
    const name = el("div", "dl-preset-name");
    name.append(icon("zap"), el("span", "", preset.label));
    card.append(
      name,
      el("div", "dl-preset-desc", preset.description),
      el("div", "dl-preset-hint", "点击一键应用"),
    );
    const apply = () => {
      const diff = Object.entries(preset.fields).map(([fieldKey, next]) => {
        const label = fieldSpec(fieldKey).label || fieldKey;
        const current = data.fields[fieldKey];
        return [label, current === undefined ? "—" : current, next];
      });
      postAction(
        { action: "apply_preset", preset: key },
        { title: `应用「${preset.label}」预设？`, diff },
      );
    };
    card.addEventListener("click", apply);
    card.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        apply();
      }
    });
    wrap.append(card);
  }
}

function renderBasicSettings(data) {
  const wrap = $("cf-basic");
  wrap.replaceChildren();
  const fields = data.fields;

  wrap.append(settingsRow({
    name: fieldSpec("default_daily_limit").label,
    desc: "每个没有专属限额的用户每周期可用次数",
    control: makeStepper(Number(fields.default_daily_limit ?? 20), {
      min: 0, max: 1000000, width: 64,
      onCommit: (value) => setField("default_daily_limit", value),
    }),
  }));

  const resetInput = el("input", "dl-input-small");
  resetInput.type = "text";
  resetInput.value = String(fields.daily_reset_time ?? "00:00");
  resetInput.placeholder = "HH:MM";
  const applyReset = () => {
    const value = resetInput.value.trim();
    if (value === fields.daily_reset_time) return;
    postAction(
      { action: "set_field", key: "daily_reset_time", value },
      {
        title: "修改每日重置时间？",
        message: "重置时刻变化会影响当期额度桶的归属：可能立即切换到新的统计周期。建议在靠近当前重置点时修改，或让其在下一周期自然生效。",
        danger: true,
      },
    ).then((result) => { if (!result) resetInput.value = String(fields.daily_reset_time ?? "00:00"); });
  };
  resetInput.addEventListener("change", applyReset);
  const resetControl = el("span", "dl-setting-control");
  resetControl.append(resetInput);
  for (const presetTime of ["00:00", "06:00", "12:00"]) {
    const chip = el("button", "dl-btn dl-btn-sm", presetTime);
    chip.addEventListener("click", () => {
      resetInput.value = presetTime;
      applyReset();
    });
    resetControl.append(chip);
  }
  wrap.append(settingsRow({
    name: fieldSpec("daily_reset_time").label,
    desc: "宿主本地时间；修改请谨慎，见弹窗说明",
    control: resetControl,
  }));

  wrap.append(settingsRow({
    name: fieldSpec("stats_retention_days").label,
    desc: "用量历史保留天数（1-365），超期分批清理",
    control: makeStepper(Number(fields.stats_retention_days ?? 30), {
      min: 1, max: 365, width: 56,
      onCommit: (value) => setField("stats_retention_days", value),
    }),
  }));

  wrap.append(settingsRow({
    name: fieldSpec("allow_normal_users_check_limit").label,
    desc: "关闭后仅 AstrBot 管理员可用 /limit_status",
    control: makeToggle(!!fields.allow_normal_users_check_limit, (checked) => setField("allow_normal_users_check_limit", checked)),
  }));
}

function renderDisplaySettings(data) {
  const wrap = $("cf-display");
  wrap.replaceChildren();
  const fields = data.fields;

  wrap.append(settingsRow({
    name: fieldSpec("show_remaining_count").label,
    desc: "状态消息中显示剩余次数",
    control: makeToggle(!!fields.show_remaining_count, (checked) => setField("show_remaining_count", checked)),
  }));

  wrap.append(settingsRow({
    name: fieldSpec("show_progress_bar").label,
    desc: "状态消息中显示进度条",
    control: makeToggle(!!fields.show_progress_bar, (checked) => setField("show_progress_bar", checked)),
  }));

  const tipInput = el("input", "dl-input");
  tipInput.type = "text";
  tipInput.value = String(fields.usage_tip ?? "");
  tipInput.addEventListener("change", () => {
    const previous = String(fields.usage_tip ?? "");
    postAction({ action: "set_field", key: "usage_tip", value: tipInput.value })
      .then((result) => { if (!result) tipInput.value = previous; });
  });
  wrap.append(settingsRow({
    name: fieldSpec("usage_tip").label,
    desc: "状态消息底部的提示文本",
    control: tipInput,
  }));
}

function renderSecuritySettings(data) {
  const wrap = $("cf-security");
  wrap.replaceChildren();
  const fields = data.fields;

  wrap.append(settingsRow({
    name: fieldSpec("anti_abuse_enabled").label,
    desc: "关闭只停止新封禁，已生效封禁仍按到期执行",
    control: makeToggle(!!fields.anti_abuse_enabled, (checked) => setField("anti_abuse_enabled", checked)),
  }));

  const intFields = [
    ["rapid_request_threshold", "窗口内请求数达到该值判定为快速请求异常"],
    ["rapid_request_window", "快速请求检测窗口（秒）"],
    ["consecutive_request_threshold", "连续请求达到该值判定为异常"],
    ["consecutive_request_window", "连续请求最大间隔（秒）"],
    ["auto_block_duration", "触发后自动限制时长（秒）"],
    ["notification_cooldown", "重复触发时的通知冷却（秒）"],
  ];
  for (const [key, desc] of intFields) {
    const spec = fieldSpec(key);
    const min = typeof spec.min === "number" ? spec.min : 1;
    const max = typeof spec.max === "number" ? spec.max : 604800;
    wrap.append(settingsRow({
      name: spec.label,
      desc,
      control: makeStepper(Number(fields[key] ?? min), {
        min, max, width: 64,
        onCommit: (value) => setField(key, value),
      }),
    }));
  }

  wrap.append(settingsRow({
    name: fieldSpec("admin_notification_enabled").label,
    desc: "触发封禁时向 security.admin_notify 中的会话发通知",
    control: makeToggle(!!fields.admin_notification_enabled, (checked) => setField("admin_notification_enabled", checked)),
  }));
}

function chipList(items, { removeTitle, onRemove }) {
  const wrap = el("div", "dl-chip-row");
  if (items.length === 0) {
    wrap.append(el("span", "dl-section-note", "暂无条目"));
    return wrap;
  }
  for (const item of items) {
    const chip = el("span", "dl-chip");
    chip.append(el("span", "dl-chip-text", String(item)));
    const removeBtn = el("button", "dl-chip-x");
    removeBtn.title = removeTitle;
    removeBtn.innerHTML = ICONS.x;
    removeBtn.addEventListener("click", () => onRemove(item));
    chip.append(removeBtn);
    wrap.append(chip);
  }
  return wrap;
}

function addInputRow(placeholder, onAdd) {
  const wrap = el("div", "dl-add-row");
  const input = el("input", "dl-input");
  input.placeholder = placeholder;
  const button = el("button", "dl-btn");
  button.append(icon("plus"), document.createTextNode("添加"));
  const submit = () => {
    if (!input.value.trim()) return;
    onAdd(input.value.trim());
    input.value = "";
  };
  button.addEventListener("click", submit);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submit();
  });
  wrap.append(input, button);
  return wrap;
}

function renderLists(data) {
  const wrap = $("cf-lists");
  wrap.replaceChildren();

  const exemptBlock = el("div");
  exemptBlock.append(
    el("div", "dl-setting-name", "豁免用户"),
    el("div", "dl-setting-desc", "不限、不计数、不受防刷"),
    chipList(data.exempt_users || [], {
      removeTitle: "移出豁免名单",
      onRemove: (item) => postAction({ action: "remove_list_item", key: "exempt_users", item }),
    }),
    addInputRow("输入用户 ID", (item) => postAction({ action: "add_list_item", key: "exempt_users", item })),
  );

  const priorityBlock = el("div");
  priorityBlock.style.marginTop = "14px";
  priorityBlock.append(
    el("div", "dl-setting-name", "优先用户"),
    el("div", "dl-setting-desc", "使用个人限额（无则默认限额），不用群组限额"),
    chipList(data.priority_users || [], {
      removeTitle: "移出优先名单",
      onRemove: (item) => postAction({ action: "remove_list_item", key: "priority_users", item }),
    }),
    addInputRow("输入用户 ID", (item) => postAction({ action: "add_list_item", key: "priority_users", item })),
  );

  const skipBlock = el("div");
  skipBlock.style.marginTop = "14px";
  skipBlock.append(
    el("div", "dl-setting-name", "忽略模式"),
    el("div", "dl-setting-desc", "消息以这些前缀开头时拦截且不计数"),
    chipList(data.skip_patterns || [], {
      removeTitle: "移除忽略模式",
      onRemove: (item) => postAction({ action: "remove_list_item", key: "skip_patterns", item }),
    }),
    addInputRow("输入前缀（如 ##）", (item) => postAction({ action: "add_list_item", key: "skip_patterns", item })),
  );

  wrap.append(exemptBlock, priorityBlock, skipBlock);
}

function renderWindowsEditor(data) {
  const wrap = $("cf-windows");
  wrap.replaceChildren();
  const windows = data.time_windows || [];
  const table = buildTable(
    ["#", "时间", "限制", "启用", ""],
    windows.map((window, index) => {
      const toggle = makeToggle(window.enabled, (checked) => {
        postAction({ action: "set_window_enabled", index: index + 1, enabled: checked });
      });
      const removeBtn = el("button", "dl-chip-x");
      removeBtn.title = "删除该时段";
      removeBtn.innerHTML = ICONS.trash;
      removeBtn.style.width = "26px";
      removeBtn.style.height = "26px";
      removeBtn.addEventListener("click", () => {
        postAction(
          { action: "remove_window", index: index + 1 },
          { title: `删除时段 ${window.start_time}-${window.end_time}？`, danger: true },
        );
      });
      return [
        String(index + 1),
        `${window.start_time} - ${window.end_time}`,
        `${window.limit} 次`,
        toggle,
        removeBtn,
      ];
    }),
  );
  wrap.append(table);

  const start = el("input", "dl-input-small");
  start.type = "text";
  start.placeholder = "09:00";
  const end = el("input", "dl-input-small");
  end.type = "text";
  end.placeholder = "12:00";
  const limit = el("input", "dl-input-small");
  limit.type = "number";
  limit.placeholder = "次数";
  const addBtn = el("button", "dl-btn");
  addBtn.append(icon("plus"), document.createTextNode("添加时段"));
  addBtn.addEventListener("click", () => {
    postAction({
      action: "add_window",
      start_time: start.value.trim(),
      end_time: end.value.trim(),
      limit: Number(limit.value),
    }).then((result) => {
      if (result) {
        start.value = "";
        end.value = "";
        limit.value = "";
      }
    });
  });
  const addRow = el("div", "dl-add-row");
  addRow.append(start, end, limit, addBtn);
  wrap.append(addRow);
  wrap.append(el("div", "dl-section-note", "支持跨午夜（如 22:00-02:00）；修改起止时间视为新时段。时区内使用时段额度，不再扣当日次数。"));
}

function renderRulesEditor(data) {
  const wrap = $("cf-rules");
  wrap.replaceChildren();

  const userBlock = el("div");
  userBlock.append(
    el("div", "dl-setting-name", "用户专属限额"),
    buildTable(
      ["用户 ID", "限额（次）", ""],
      Object.entries(data.user_limits || {}).map(([userId, limit]) => {
        const input = el("input", "dl-input-small");
        input.type = "number";
        input.value = String(limit);
        input.min = "0";
        input.addEventListener("change", () => {
          const value = Number(input.value);
          if (Number.isNaN(value) || value < 0) {
            input.value = String(limit);
            return;
          }
          postAction({ action: "set_user_limit", user_id: userId, limit: value });
        });
        const removeBtn = el("button", "dl-btn dl-btn-sm dl-btn-danger", "移除");
        removeBtn.addEventListener("click", () => {
          postAction(
            { action: "remove_user_limit", user_id: userId },
            { title: `移除用户 ${userId} 的专属限额？`, message: "该用户将回落到群组/默认限额。", danger: true },
          );
        });
        return [userId, input, removeBtn];
      }),
    ),
    addInputRow("用户 ID", (userId) => {
      const def = Number(data.fields.default_daily_limit ?? 20);
      postAction(
        { action: "set_user_limit", user_id: userId, limit: def },
        { title: `为用户 ${userId} 设置专属限额`, message: `将以默认限额 ${def} 次创建，可在表格中继续调整。` },
      );
    }),
  );

  const groupBlock = el("div");
  groupBlock.append(
    el("div", "dl-setting-name", "群组限额与模式"),
    buildTable(
      ["群组 ID", "限额（次）", "模式", ""],
      mergeGroupRows(data).map((row) => {
        const input = el("input", "dl-input-small");
        input.type = "number";
        input.value = row.limit === null ? "" : String(row.limit);
        input.placeholder = "默认";
        input.min = "0";
        input.addEventListener("change", () => {
          const value = Number(input.value);
          if (Number.isNaN(value) || value < 0) {
            input.value = row.limit === null ? "" : String(row.limit);
            return;
          }
          postAction({ action: "set_group_limit", group_id: row.group_id, limit: value });
        });
        const control = el("div", "dl-segmented");
        const effectiveMode = row.mode || "shared";
        for (const [value, label] of [["shared", "共享"], ["individual", "独立"]]) {
          const seg = el("button", `dl-seg${effectiveMode === value ? " is-active" : ""}`, label);
          seg.type = "button";
          seg.addEventListener("click", () => {
            postAction({ action: "set_group_mode", group_id: row.group_id, mode: value });
          });
          control.append(seg);
        }
        const clearBtn = el("button", "dl-btn dl-btn-sm dl-btn-danger", "移除限额");
        clearBtn.addEventListener("click", () => {
          postAction(
            { action: "remove_group_limit", group_id: row.group_id },
            { title: `移除群组 ${row.group_id} 的专属限额？`, message: "该群组将回落到默认限额；模式设置保留。", danger: true },
          );
        });
        return [row.group_id, input, control, clearBtn];
      }),
    ),
    addInputRow("群组 ID", (groupId) => {
      const def = Number(data.fields.default_daily_limit ?? 20);
      postAction(
        { action: "set_group_limit", group_id: groupId, limit: def },
        { title: `为群组 ${groupId} 设置限额`, message: `将以默认限额 ${def} 次创建（共享模式），可在表格中继续调整。` },
      );
    }),
  );

  wrap.append(userBlock, groupBlock);
}

function mergeGroupRows(data) {
  const ids = new Set([
    ...Object.keys(data.group_limits || {}),
    ...Object.keys(data.group_modes || {}),
  ]);
  return [...ids].sort().map((groupId) => ({
    group_id: groupId,
    limit: data.group_limits[groupId] ?? null,
    mode: data.group_modes[groupId] ?? null,
  }));
}

function renderAudit(data) {
  const wrap = $("cf-audit");
  wrap.replaceChildren();
  const entries = data.recent_audit || [];
  if (entries.length === 0) {
    wrap.append(el("div", "dl-section-note", "暂无操作记录"));
    return;
  }
  const list = el("div", "dl-audit-list");
  for (const entry of entries) {
    const row = el("div", `dl-audit-row${entry.ok ? "" : " is-fail"}`);
    const detail = (() => {
      try {
        const parsed = JSON.parse(entry.detail || "{}");
        const parts = [];
        for (const [key, value] of Object.entries(parsed)) {
          if (key === "_username") continue;
          parts.push(`${key}=${typeof value === "object" ? JSON.stringify(value) : value}`);
        }
        return parts.join("，");
      } catch {
        return entry.detail || "";
      }
    })();
    row.append(
      el("span", "dl-audit-at", entry.at || ""),
      el("span", "dl-audit-user", `@${entry.username || "unknown"}`),
      el("span", "dl-audit-text", `${entry.ok ? "" : "失败 · "}${entry.action}${detail ? `（${detail}）` : ""}`),
    );
    list.append(row);
  }
  wrap.append(list);
}

/* ---------------- tab framework ---------------- */

const loaders = {
  overview: async (seq) => {
    const data = await bridge.apiGet("overview");
    if (seq !== state.requestSeq) return;
    await renderOverview(data);
  },
  users: async (seq) => {
    const params = {
      page: state.usersPage,
      page_size: 20,
      scope: activeSegment("users-scope"),
      group: $("users-group").value.trim(),
    };
    const data = await bridge.apiGet("users", params);
    if (seq !== state.requestSeq) return;
    await renderUsers(data);
  },
  groups: async (seq) => {
    const params = {
      page: state.groupsPage,
      scope: "shared",
      group: $("groups-group").value.trim(),
    };
    const data = await bridge.apiGet("groups", params);
    if (seq !== state.requestSeq) return;
    await renderGroups(data);
  },
  trends: async (seq) => {
    const data = await bridge.apiGet("trends", { days: Number(activeSegment("trend-days")) });
    if (seq !== state.requestSeq) return;
    await renderTrends(data);
  },
  config: async (seq) => {
    const data = await bridge.apiGet("settings");
    if (seq !== state.requestSeq) return;
    state.settings = data;
    renderConfigPanel(data);
    syncMigrationBanner(data.migration_state);
  },
};

function activeSegment(id) {
  const active = $(id).querySelector(".dl-seg.is-active");
  return active ? active.dataset.value : "";
}

function showSkeleton(panel) {
  panel.querySelectorAll(".dl-cards, .dl-settings, .dl-card-block > .dl-kv").forEach((elNode) => {
    if (!elNode.hasChildNodes()) {
      for (let i = 0; i < 3; i += 1) {
        elNode.append(el("div", "dl-skeleton"));
      }
    }
  });
}

async function loadTab(tab) {
  clearError();
  const seq = ++state.requestSeq;
  const panel = $(`panel-${tab}`);
  showSkeleton(panel);
  try {
    await loaders[tab](seq);
  } catch (error) {
    if (seq !== state.requestSeq) return;
    showError(`加载失败：${error && error.message ? error.message : error}`);
  }
}

function switchTab(tab) {
  state.tab = tab;
  for (const button of document.querySelectorAll(".dl-tab")) {
    const active = button.dataset.tab === tab;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-selected", active ? "true" : "false");
  }
  for (const panel of document.querySelectorAll(".dl-panel")) {
    panel.hidden = panel.id !== `panel-${tab}`;
  }
  loadTab(tab);
}

function showError(message) {
  const banner = $("dl-banner");
  banner.replaceChildren(icon("x"), el("span", "", message));
  banner.hidden = false;
}

function clearError() {
  $("dl-banner").hidden = true;
}

/* ---------------- events ---------------- */

function bindPager(prefix, stateKey, load) {
  $(`${prefix}-prev`).addEventListener("click", () => {
    if (state[stateKey] > 1) {
      state[stateKey] -= 1;
      load();
    }
  });
  $(`${prefix}-next`).addEventListener("click", () => {
    state[stateKey] += 1;
    load();
  });
}

function wireEvents() {
  for (const button of document.querySelectorAll(".dl-tab")) {
    button.addEventListener("click", () => switchTab(button.dataset.tab));
  }
  for (const group of document.querySelectorAll(".dl-segmented")) {
    group.addEventListener("click", (event) => {
      const seg = event.target.closest(".dl-seg");
      if (!seg) return;
      for (const other of group.querySelectorAll(".dl-seg")) {
        other.classList.toggle("is-active", other === seg);
      }
      if (group.id === "users-scope") {
        state.usersPage = 1;
        loadTab("users");
      } else if (group.id === "trend-days") {
        loadTab("trends");
      }
    });
  }
  $("users-refresh").innerHTML = ICONS.refresh;
  $("users-refresh").addEventListener("click", () => {
    state.usersPage = 1;
    loadTab("users");
  });
  $("groups-refresh").innerHTML = ICONS.refresh;
  $("groups-refresh").addEventListener("click", () => {
    state.groupsPage = 1;
    loadTab("groups");
  });
  $("users-group").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      state.usersPage = 1;
      loadTab("users");
    }
  });
  $("groups-group").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      state.groupsPage = 1;
      loadTab("groups");
    }
  });
  bindPager("users", "usersPage", () => loadTab("users"));
  bindPager("groups", "groupsPage", () => loadTab("groups"));
  $("trend-export").replaceChildren(icon("download"), document.createTextNode("导出 CSV"));
  $("trend-export").addEventListener("click", () => exportCsv(Number(activeSegment("trend-days"))));

  const dialog = $("dl-modal");
  dialog.addEventListener("close", () => {
    const confirmed = dialog.returnValue === "confirm";
    dialog.returnValue = "";
    if (modalResolve) {
      const resolve = modalResolve;
      modalResolve = null;
      resolve(confirmed);
    }
  });
  // Fallback light-dismiss when native closedby="any" is unsupported (e.g. Safari).
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outside = (e) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => { pressedOutside = outside(e); });
    dialog.addEventListener("pointerup", (e) => { if (pressedOutside && outside(e)) dialog.close("cancel"); });
  }
}

async function main() {
  if (!bridge) {
    showError("页面需要在 AstrBot WebUI 中打开（插件页入口）。");
    return;
  }
  $("dl-logo").innerHTML = ICONS.logo;
  wireEvents();
  try {
    await bridge.ready();
  } catch (error) {
    showError(`桥接初始化失败：${error && error.message ? error.message : error}`);
    return;
  }
  try {
    const context = typeof bridge.getContext === "function" ? bridge.getContext() : null;
    applyTheme(context);
    if (typeof bridge.onContext === "function") {
      bridge.onContext(applyTheme);
    }
  } catch {
    /* older bridge without context: local fallbacks apply */
  }
  switchTab("overview");
}

main();
