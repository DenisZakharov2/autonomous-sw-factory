/* Factory UI JavaScript - extracted from index.html */
// Theme pre-paint (runs before first paint to avoid flash)
(function(){
  var m="auto";
  try{m=localStorage.getItem("ftcs.theme.v1")||"auto"}catch(e){}
  document.documentElement.dataset.theme=(m==="light"||(m==="auto"&&matchMedia("(prefers-color-scheme: light)").matches))?"light":"dark";
})();

"use strict";
const POLL_MS = 2000;                     // §6: один опрос раз в 2 с, вкладка видима
const STORAGE_KEY = "ftcs.layout.v1";
const CUSTOM_KEY = "ftcs.layout.custom.v1";
const PANEL_IDS = ["p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9", "p10"];
const META = {
  p2: { title: "Стадии", badge: "13" },
  p3: { title: "Сейчас", badge: "" },
  p4: { title: "Задачи", badge: "" },
  p5: { title: "Расход", badge: "usage.jsonl" },
  p6: { title: "Трассировка", badge: "REQ" },
  p7: { title: "Журнал", badge: "50" },
  p8: { title: "Метрики", badge: "10" },
  p9: { title: "Time-series", badge: "4" },
  p10: { title: "Надёжность", badge: "check" }
};
const TS_METRIC_LABELS = {
  tokens: "Токены",
  seconds: "Секунды",
  usd: "USD",
  api_calls: "API-вызовов"
};
const TS_METRIC_COLORS = {
  tokens: "#6366F1",
  seconds: "#10B981",
  usd: "#F59E0B",
  api_calls: "#EF4444"
};
const TS_METRICS = Object.keys(TS_METRIC_LABELS);
// Mirrors factory/journal.py VERDICTS; a verdict filter must never send a
// value the server rejects (VETO is an event_type, not a verdict).
const VERDICTS = ["DRAFT", "INIT_OK", "PASS", "FAIL", "PARTIAL", "NEEDS_HUMAN", "ACCEPTED_RISK", "BLOCKED"];
// Compare overlay: fixed distinct colors per run (A indigo, B amber).
const CMP_SERIES_COLORS = ["#6366F1", "#F59E0B"];
const PRESETS = {
  operator: { label: "Оператор", order: ["p2", "p3", "p4", "p7"],
    size: { p2: [12, 3], p3: [4, 4], p4: [8, 4], p7: [12, 4] } },
  finops: { label: "FinOps", order: ["p2", "p5"],
    size: { p2: [12, 3], p5: [12, 4] } },
  audit: { label: "Аудит", order: ["p2", "p6", "p8", "p9", "p10", "p7"],
    size: { p2: [12, 2], p6: [12, 4], p8: [6, 3], p9: [6, 3], p10: [12, 3], p7: [12, 4] } }
};
const STATUS = {
  accepted: { ico: "✓", label: "принято", cls: "ok" },
  approved: { ico: "✓", label: "одобрен", cls: "ok" },
  in_progress: { ico: "●", label: "в работе", cls: "active" },
  review: { ico: "◷", label: "на проверке", cls: "warn" },
  needs_human: { ico: "◷", label: "нужен человек", cls: "warn" },
  blocked: { ico: "✕", label: "вето", cls: "err" },
  escalated: { ico: "✕", label: "эскалация", cls: "err" },
  rejected: { ico: "✕", label: "отклонён", cls: "err" },
  pending: { ico: "○", label: "ожидает", cls: "idle" },
  PASS: { ico: "✓", label: "PASS", cls: "ok" },
  FAIL: { ico: "✕", label: "FAIL", cls: "err" },
  WARN: { ico: "!", label: "WARN", cls: "warn" },
  NEEDS_RECOVERY: { ico: "◷", label: "нужно восстановление", cls: "warn" },
  VETO: { ico: "✕", label: "VETO", cls: "err" },
  ACCEPTED_RISK: { ico: "◷", label: "риск принят", cls: "warn" },
  DRAFT: { ico: "○", label: "draft", cls: "idle" }
};
const getStatus = (k) => (k != null && Object.prototype.hasOwnProperty.call(STATUS, k) ? STATUS[k] : null);

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (value) => String(value == null ? "" : value)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const nf = new Intl.NumberFormat("ru-RU");
const num = (v) => (v == null ? "—" : nf.format(Math.round(v)));

// CSP style-src 'self' blocks every inline style attribute; dynamic sizes and
// colours travel as data-* and are applied through CSSOM after insertion.
function applyDataStyles(root) {
  for (const el of root.querySelectorAll("[data-pct]")) {
    el.style.width = `${Number(el.dataset.pct)}%`;
  }
  for (const el of root.querySelectorAll("[data-height]")) {
    el.style.height = `${Number(el.dataset.height)}px`;
  }
  for (const el of root.querySelectorAll("[data-color]")) {
    el.style.color = el.dataset.color;
  }
}

function statusBadge(value, id) {
  const attr = id ? ` id="${id}"` : "";
  const st = getStatus(value);
  if (!st) return `<span class="badge idle"${attr}><span class="ico">·</span><span>${esc(value || "—")}</span></span>`;
  return `<span class="badge ${st.cls}"${attr}><span class="ico">${st.ico}</span><span>${esc(st.label)}</span></span>`;
}
function numCell(v) {
  if (v == null) return '<span class="muted">не измерено</span>';
  if (typeof v === "number" && !Number.isInteger(v)) return v.toFixed(2);
  return num(v);
}
function secondsLabel(sec) {
  if (sec == null) return "—";
  if (sec < 90) return `${Math.round(sec)} с`;
  if (sec < 5400) return `${Math.round(sec / 60)} мин`;
  const hours = Math.floor(sec / 3600);
  return `${hours} ч ${Math.round((sec % 3600) / 60)} мин`;
}
function ageLabel(sec) {
  if (sec == null) return "—";
  if (sec < 120) return `${Math.round(sec)} с назад`;
  if (sec < 7200) return `${Math.round(sec / 60)} мин назад`;
  if (sec < 172800) return `${Math.round(sec / 3600)} ч назад`;
  return `${Math.round(sec / 86400)} дн назад`;
}
function shortTime(stamp) {
  if (!stamp) return "—";
  const d = new Date(stamp);
  if (Number.isNaN(d.getTime())) return String(stamp);
  return d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// ---------------- layout model ----------------
function defaultSettings() {
  return { p2: { view: "chips" }, p5: { groupBy: "stage" }, p7: { filter: "all", limit: 50 } };
}
function presetLayout(name) {
  const preset = PRESETS[name] || PRESETS.operator;
  const visible = preset.order.slice();
  const rest = PANEL_IDS.filter((id) => !visible.includes(id));
  const size = {};
  for (const id of PANEL_IDS) {
    const spec = preset.size[id] || [6, 3];
    size[id] = [clamp(spec[0], 3, 12), clamp(spec[1], 1, 4)];
  }
  return {
    version: 1, preset: PRESETS[name] ? name : "operator",
    order: visible.concat(rest), hidden: rest.slice(), size, settings: defaultSettings()
  };
}
function sanitizeLayout(raw) {
  if (!raw || typeof raw !== "object" || raw.version !== 1) return null;
  const order = [];
  if (Array.isArray(raw.order)) {
    for (const id of raw.order) if (PANEL_IDS.includes(id) && !order.includes(id)) order.push(id);
  }
  const hidden = Array.isArray(raw.hidden) ? raw.hidden.filter((id) => PANEL_IDS.includes(id)) : [];
  for (const id of PANEL_IDS) {
    if (order.includes(id)) continue;
    order.push(id);
    // a panel this stored layout predates starts hidden, not uninvited
    if (Array.isArray(raw.order) && !hidden.includes(id)) hidden.push(id);
  }
  const size = {};
  for (const id of PANEL_IDS) {
    const spec = raw.size && raw.size[id];
    if (Array.isArray(spec) && spec.length === 2) {
      size[id] = [clamp(Math.round(Number(spec[0])) || 6, 3, 12), clamp(Math.round(Number(spec[1])) || 3, 1, 4)];
    }
  }
  const settings = defaultSettings();
  const given = raw.settings && typeof raw.settings === "object" ? raw.settings : {};
  if (given.p2 && ["chips", "table"].includes(given.p2.view)) settings.p2.view = given.p2.view;
  if (given.p5 && ["stage", "role", "task"].includes(given.p5.groupBy)) settings.p5.groupBy = given.p5.groupBy;
  if (given.p7) {
    if (["all", ...VERDICTS].includes(given.p7.filter)) settings.p7.filter = given.p7.filter;
    if (given.p7.limit != null) settings.p7.limit = clamp(Math.round(Number(given.p7.limit)) || 50, 10, 200);
  }
  const preset = ["operator", "finops", "audit", "custom"].includes(raw.preset) ? raw.preset : "custom";
  return { version: 1, preset, order, hidden, size, settings };
}
function readStored(key) {
  try { return sanitizeLayout(JSON.parse(localStorage.getItem(key) || "null")); }
  catch (err) { return null; }
}
function writeStored(key) {
  try { localStorage.setItem(key, JSON.stringify(layout)); }
  catch (err) { toast("Не удалось сохранить раскладку: " + err.message, true); }
}

let layout = presetLayout("operator");
let payload = null;
let chain = null;
let runId = null;
let etag = null;
let paused = false;
let timer = null;
let ticker = null;
let lastPollAt = 0;
let dragId = null;
let deepLinkOpened = false;

// ---------------- theme (dark/light/auto) ----------------
const THEME_KEY = "ftcs.theme.v1";
const themeMedia = matchMedia("(prefers-color-scheme: light)");
let themeMode = "auto";
try { themeMode = localStorage.getItem(THEME_KEY) || "auto"; } catch (err) { /* localStorage недоступен */ }
function applyTheme() {
  const light = themeMode === "light" || (themeMode === "auto" && themeMedia.matches);
  document.documentElement.dataset.theme = light ? "light" : "dark";
  const label = themeMode === "auto" ? "авто" : light ? "светлая" : "тёмная";
  const icon = themeMode === "auto" ? "💻" : light ? "☀️" : "🌙";
  for (const b of document.querySelectorAll("[data-theme-toggle]")) {
    b.textContent = icon;
    b.setAttribute("aria-label", "Тема: " + label);
    b.title = "Тема: " + label + " — переключить";
  }
}
function cycleTheme() {
  themeMode = themeMode === "auto" ? "dark" : themeMode === "dark" ? "light" : "auto";
  try { localStorage.setItem(THEME_KEY, themeMode); } catch (err) { /* приватный режим */ }
  applyTheme();
  if (payload) applyPayload(payload);              // canvas-графики читают CSS-переменные
  if (lastCompareTs) renderCompareTimeseries(lastCompareTs);
}
themeMedia.addEventListener("change", () => { if (themeMode === "auto") applyTheme(); });
document.addEventListener("click", (ev) => {
  if (ev.target.closest("[data-theme-toggle]")) cycleTheme();
});

// ---------------- panel scaffolding ----------------
function buildPanel(id) {
  const panel = document.createElement("section");
  panel.className = "panel";
  panel.dataset.panel = id;
  panel.tabIndex = 0;
  panel.innerHTML = `
    <div class="panel-head" draggable="true">
      <span class="grip" aria-hidden="true">⠿</span>
      <h2>${esc(META[id].title)}</h2>
      <span class="head-badge">${esc(META[id].badge)}</span>
      <span class="panel-actions" draggable="false">
        <button class="icon-btn" data-act="settings" title="Настройки панели" aria-label="Настройки панели ${esc(META[id].title)}">⋯</button>
        <button class="icon-btn" data-act="hide" title="Скрыть панель" aria-label="Скрыть панель ${esc(META[id].title)}">✕</button>
      </span>
    </div>
    <div class="panel-body"><div class="empty">загрузка…</div></div>
    <div class="panel-settings" hidden></div>
    <div class="resize" title="Изменить размер" role="separator" aria-label="Изменить размер панели ${esc(META[id].title)}"></div>`;
  return panel;
}

function panelNode(id) { return document.querySelector(`.panel[data-panel="${id}"]`); }

function applyLayout() {
  const grid = $("#grid");
  if (!grid) return;
  if (!grid.children.length) for (const id of PANEL_IDS) grid.appendChild(buildPanel(id));
  for (const id of layout.order) {
    const panel = panelNode(id);
    if (!panel) continue;
    const spec = layout.size[id] || [6, 3];
    panel.style.gridColumn = `span ${spec[0]}`;
    panel.style.gridRow = `span ${spec[1]}`;
    panel.hidden = layout.hidden.includes(id);
    grid.appendChild(panel);
  }
  $("#preset").value = layout.preset;
}

function markCustom() {
  layout.preset = "custom";
  writeStored(CUSTOM_KEY);
}
function saveLayout() { writeStored(STORAGE_KEY); applyLayout(); $("#preset").value = layout.preset; }

function movePanel(id, targetId, after) {
  const order = layout.order.filter((item) => item !== id);
  const index = order.indexOf(targetId);
  if (index < 0) return;
  order.splice(after ? index + 1 : index, 0, id);
  layout.order = order;
  markCustom(); saveLayout();
}
function setSize(id, width, height) {
  layout.size[id] = [clamp(width, 3, 12), clamp(height, 1, 4)];
  markCustom(); saveLayout();
}
function toggleHidden(id, hidden) {
  layout.hidden = hidden
    ? Array.from(new Set(layout.hidden.concat([id])))
    : layout.hidden.filter((item) => item !== id);
  markCustom(); saveLayout();
  renderCatalog();
}

// ---------------- runs view ----------------
async function loadRuns() {
  try {
    const headers = {};
    if (runsEtag) headers["If-None-Match"] = runsEtag;
    const res = await fetch("/api/runs", { headers });
    if (res.status === 304) { flashDot("runs-dot"); scheduleRuns(); return; }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    runsEtag = res.headers.get("ETag");
    const data = await res.json();
    runsData = data;
    renderRuns(data);
    flashDot("runs-dot");
  } catch (err) {
    $("#runs-body").innerHTML = `<div class="errbox">Не удалось прочитать список прогонов: ${esc(err.message)}</div>`;
  }
  loadPortfolio();
  scheduleRuns();
}
let runsEtag = null;
let runsTimer = null;
let runsData = null;
let runSel = null;
let portfolioEtag = null;
let portfolioById = null;
// Portfolio (all runs): totals strip + per-run status derived server-side
// (active/complete/blocked). Failure here is non-fatal: the runs list above
// is the source for the table, portfolio only enriches it.
async function loadPortfolio() {
  try {
    const headers = {};
    if (portfolioEtag) headers["If-None-Match"] = portfolioEtag;
    const res = await fetch("/api/portfolio", { headers });
    if (res.status === 304 || !res.ok) return;
    portfolioEtag = res.headers.get("ETag");
    const data = await res.json();
    portfolioById = Object.create(null);
    for (const row of data.runs || []) portfolioById[row.id] = row;
    renderPortfolioSummary(data);
    if (runsData) renderRuns(runsData);
  } catch (err) {
    portfolioById = null;
  }
}
function renderPortfolioSummary(data) {
  const box = $("#portfolio-summary");
  if (!box) return;
  const rows = data.runs || [];
  const summary = data.summary || {};
  const blocked = rows.filter((r) => r.status === "blocked").length;
  const complete = rows.filter((r) => r.status === "complete").length;
  const chip = (label, value) =>
    `<span class="pf-chip"><span class="muted">${esc(label)}</span> <b>${esc(value)}</b></span>`;
  box.hidden = false;
  box.innerHTML =
    chip("всего", summary.total_runs ?? rows.length) +
    chip("активных", summary.active ?? 0) +
    chip("заблокировано", blocked) +
    chip("завершено", complete) +
    chip("токены", num(summary.total_tokens || 0)) +
    chip("стоимость", `$${Number(summary.total_usd || 0).toFixed(2)}`);
}
function scheduleRuns() {
  if (document.visibilityState !== "visible") return;
  clearTimeout(runsTimer);
  runsTimer = setTimeout(loadRuns, POLL_MS);
}
function renderRuns(data) {
  const runs = data.runs || [];
  const params = new URLSearchParams(location.search);
  const qRaw = params.get("q") || "";
  const q = qRaw.toLowerCase();
  const rqInput = $("#runs-q");
  if (rqInput && rqInput.value !== qRaw) rqInput.value = qRaw;
  let filtered = runs;
  if (q) {
    filtered = runs.filter((r) => {
      const haystack = [r.project, r.run_id, r.mode, r.stage, r.stage_status].map((x) => String(x || "").toLowerCase()).join(" ");
      return haystack.includes(q);
    });
  }
  const sortKey = params.get("sort") || "updated_at";
  const dir = params.get("dir") === "asc" ? 1 : -1;
  function cmp(a, b) {
    const av = a[sortKey]; const bv = b[sortKey];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    if (typeof av === "number" && typeof bv === "number") return (av - bv) * dir;
    return String(av).localeCompare(String(bv)) * dir;
  }
  const sorted = filtered.slice().sort((a, b) => cmp(a, b) || String(a.run_id || "").localeCompare(String(b.run_id || "")));
  const rows = sorted.map((run) => {
    if (run.error) {
      return `<tr data-run="${esc(run.run_id)}"><td><input type="checkbox" class="compare-checkbox" data-run="${esc(run.run_id)}" disabled></td><td class="proj">${esc(run.project)}</td><td class="mono">${esc(run.run_id)}</td>
        <td colspan="2"><span class="badge err"><span class="ico">✕</span><span>state.json не читается</span></span></td>
        <td>—</td><td>—</td><td class="muted">${esc(run.error)}</td></tr>`;
    }
    const stageCell = run.stage
      ? `<span class="mono">${esc(run.stage)}</span>`
      : '<span class="muted">завершён</span>';
    const portfolioStatus = portfolioById && portfolioById[run.run_id]
      ? portfolioById[run.run_id].status : null;
    const statusCell = portfolioStatus === "blocked"
      ? '<span class="badge err"><span class="ico">✕</span><span>blocked</span></span>'
      : (run.stage_status ? statusBadge(run.stage_status) : '<span class="badge idle"><span class="ico">○</span><span>завершён</span></span>');
    return `<tr data-run="${esc(run.run_id)}">
      <td><input type="checkbox" class="compare-checkbox" data-run="${esc(run.run_id)}"${compareSelected.includes(run.run_id) ? " checked" : ""}></td>
      <td class="proj" title="${esc(run.project)}">${esc(run.project)}</td>
      <td class="mono">${esc(run.run_id)}</td>
      <td>${esc(run.mode || "—")}</td>
      <td>${stageCell}</td>
      <td>${statusCell}</td>
      <td class="num">${run.tokens == null ? '<span class="muted">не измерено</span>' : num(run.tokens)}</td>
      <td class="nowrap muted">${esc(shortTime(run.updated_at))}</td>
    </tr>`;
  }).join("");
  const header = `<div class="runs-scroll"><table class="runs-table">
    <thead><tr>
      <th class="col-check"></th>
      <th data-sort="project">Проект</th>
      <th data-sort="run_id">run_id</th>
      <th data-sort="mode">Режим</th>
      <th data-sort="stage">Стадия</th>
      <th data-sort="stage_status">Статус</th>
      <th data-sort="tokens" class="num">Токены</th>
      <th data-sort="updated_at">Обновлён</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
  const count = q ? `найдено ${sorted.length} из ${runs.length}` : `${runs.length} прогонов`;
  $("#runs-count").textContent = count;
  updateCompareButton();
  if (!sorted.length) {
    $("#runs-body").innerHTML = `<div class="empty">ничего не найдено — <a href="#" id="runs-reset">сбросить</a></div>`;
    const r = $("#runs-reset");
    if (r) r.addEventListener("click", (e) => { e.preventDefault(); history.replaceState(null, "", location.pathname); if (runsData) renderRuns(runsData); else { runsEtag = null; loadRuns(); } });
    return;
  }
  $("#runs-body").innerHTML = header;
  for (const row of document.querySelectorAll("#runs-body tbody tr")) {
    row.addEventListener("click", (ev) => {
      if (ev.target.matches("input.compare-checkbox")) return;
      location.search = `?run=${encodeURIComponent(row.dataset.run)}`;
    });
  }
  for (const cb of document.querySelectorAll("input.compare-checkbox")) {
    cb.addEventListener("change", () => {
      if (cb.checked) {
        if (!compareSelected.includes(cb.dataset.run)) compareSelected.push(cb.dataset.run);
      } else {
        compareSelected = compareSelected.filter((id) => id !== cb.dataset.run);
      }
      updateCompareButton();
    });
  }
  for (const th of document.querySelectorAll("#runs-body thead th")) {
    if (!th.dataset.sort) continue;
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      const cur = params.get("sort") || "updated_at";
      let ndir = (cur === key && params.get("dir") !== "asc") ? "asc" : "desc";
      if (cur !== key) ndir = (key === "tokens" || key === "updated_at") ? "desc" : "asc";
      const np = new URLSearchParams(location.search);
      np.set("sort", key);
      np.set("dir", ndir);
      if (qRaw) np.set("q", qRaw); else np.delete("q");
      history.replaceState(null, "", "?" + np.toString());
      if (runsData) renderRuns(runsData); else loadRuns();
    });
  }
  if (runSel) {
    const selRow = document.querySelector(`#runs-body tbody tr[data-run="${CSS.escape(runSel)}"]`);
    if (selRow) selRow.classList.add("sel");
  }
}
let compareSelected = [];
function updateCompareButton() {
  const btn = $("#btn-compare");
  if (btn) {
    btn.disabled = compareSelected.length !== 2;
    btn.textContent = compareSelected.length === 2 ? `Сравнить (${compareSelected[0]} → ${compareSelected[1]})` : `Выбрано: ${compareSelected.length} / 2`;
  }
}

// ---------------- payload rendering ----------------
function renderHeader(data) {
  const head = data.header;
  $("#h-project").textContent = head.project;
  $("#h-project").title = head.project;
  $("#h-run").textContent = data.run_id;
  $("#h-mode").textContent = `режим ${head.mode}`;
  $("#h-stage").textContent = head.current_stage ? `${head.current_stage} · ${head.stage_title}` : "прогон завершён";
  $("#h-stage-status").outerHTML = statusBadge(head.stage_status, "h-stage-status");
  $("#h-expected").textContent = `${data.now.expected}${head.gate ? " · гейт " + head.gate + (head.gate_status ? " (" + head.gate_status + ")" : "") : ""}`;
  $("#h-age").textContent = eventAge();
  const status = head.stage_status;
  const gate = head.gate_status;
  document.body.dataset.tone =
    status === "escalated" || status === "blocked" || gate === "rejected" ? "err"
    : status === "review" || gate === "needs_human" ? "warn" : "";
  renderChainBadge();
}

function renderStages(data) {
  const view = layout.settings.p2.view;
  const body = panelNode("p2").querySelector(".panel-body");
  const head = panelNode("p2").querySelector(".head-badge");
  head.textContent = `${data.stages.filter((s) => s.applicable).length}/13`;
  if (!data.stages.length) { body.innerHTML = '<div class="empty">стадий нет</div>'; return; }
  if (view === "table") {
    body.innerHTML = `<table><thead><tr><th>Стадия</th><th>Статус</th><th>Гейт</th><th>Попытки</th>
      <th class="num">Токены</th><th class="num">Секунды</th></tr></thead><tbody>
      ${data.stages.map((stage) => {
        const st = getStatus(stage.status) || { ico: "○", label: stage.status || "—", cls: "idle" };
        const cls = stage.applicable ? st.cls : "idle";
        return `<tr data-stage="${esc(stage.id)}" class="stage-row"><td class="mono">${esc(stage.id)}</td>
          <td>${stage.applicable
            ? `<span class="badge ${cls}"><span class="ico">${st.ico}</span><span>${esc(st.label)}</span></span>`
            : '<span class="badge idle badge-dashed"><span class="ico">–</span><span>не применима</span></span>'}</td>
          <td class="mono">${esc(stage.gate)} ${stage.gate_status ? `<span class="muted">${esc(stage.gate_status)}</span>` : ""}</td>
          <td class="mono">${stage.attempts}/${stage.max_attempts ?? "—"}</td>
          <td class="num">${numCell(stage.tokens)}</td><td class="num">${stage.seconds == null ? "—" : Number(stage.seconds).toFixed(1)}</td></tr>`;
      }).join("")}</tbody></table>`;
    return;
  }
  body.innerHTML = `<div class="chips">${data.stages.map((stage) => {
    const st = getStatus(stage.status) || { ico: "○", label: stage.status || "—", cls: "idle" };
    const active = data.header.current_stage === stage.id;
    const cls = [stage.applicable ? st.cls : "idle na", active ? "active" : ""].join(" ").trim();
    const gate = `${stage.gate}${stage.gate_status ? " · " + stage.gate_status : ""}`;
    const title = `${stage.id} — ${stage.title}\nстатус: ${stage.applicable ? st.label : "не применима"}\nгейт: ${stage.gate}${stage.gate_status ? " (" + stage.gate_status + ")" : ""}\nпопытки: ${stage.attempts}/${stage.max_attempts ?? "—"}\nтокены: ${stage.tokens == null ? "—" : num(stage.tokens)} · ${stage.seconds == null ? "—" : Number(stage.seconds).toFixed(1) + " с"}`;
    return `<div class="chip ${cls}" data-stage="${esc(stage.id)}" title="${esc(title)}">
      <div class="top"><span class="ico" aria-hidden="true">${stage.applicable ? st.ico : "–"}</span>
        <span class="name">${esc(stage.id)}</span>
        <span class="dur">${stage.seconds == null ? "" : secondsLabel(stage.seconds)}</span></div>
      <div class="bottom"><span class="g">${stage.applicable ? esc(gate) : "не применима"}</span>
        <span class="m">${stage.attempts}/${stage.max_attempts ?? "—"}</span></div>
    </div>`;
  }).join("")}</div>`;
}

function renderNow(data) {
  const body = panelNode("p3").querySelector(".panel-body");
  const now = data.now;
  const last = now.last_event;
  const eventHtml = last ? `<div class="now-event">
      <div class="line1"><span class="seq">#${esc(last.seq)}</span>
        <span class="mono">${esc(last.event_type)}</span>
        ${last.verdict ? `<span class="badge ${(getStatus(last.verdict) || {}).cls || "idle"}"><span class="ico">${(getStatus(last.verdict) || {}).ico || "·"}</span><span>${esc(last.verdict)}</span></span>` : ""}
        <span class="muted nowrap ml-auto">${esc(shortTime(last.timestamp_utc))}</span></div>
      <div class="meaning">${esc(last.meaning || "—")}</div>
      <div class="meta">роль <span class="mono">${esc(last.role || "—")}</span>
        · стадия <span class="mono">${esc(last.stage || "—")}</span>
        · ${ageLabel(data.header.seconds_since_event)}</div>
      ${last.action ? `<div class="meta">действие: ${esc(last.action)}</div>` : ""}
    </div>` : '<div class="empty">событий пока нет</div>';
  const counters = Object.entries(now.task_counts).sort().map(([status, count]) => {
    const st = getStatus(status) || { ico: "·", cls: "idle" };
    return `<span class="counter ${st.cls}"><span>${st.ico}</span><span class="muted">${esc(status)}</span><b>${count}</b></span>`;
  }).join("");
  body.innerHTML = `<div class="now-grid">
    <div class="now-line"><span class="now-title">ожидаемое действие</span><span class="value">${esc(now.expected)}</span></div>
    ${eventHtml}
    <div><div class="now-title mb-4">задачи (${now.task_total})</div>
      <div class="counters">${counters || '<span class="muted">задач нет</span>'}</div></div>
  </div>`;
  panelNode("p3").querySelector(".head-badge").textContent = last ? `#${last.seq}` : "";
}

function renderTasks(data) {
  const body = panelNode("p4").querySelector(".panel-body");
  panelNode("p4").querySelector(".head-badge").textContent = String(data.tasks.length);
  if (!data.tasks.length) { body.innerHTML = '<div class="empty">задач пока нет</div>'; return; }
  body.innerHTML = `<table><thead><tr><th>Задача</th><th>Владелец</th><th>REQ</th><th>Статус</th>
    <th class="num">Попытки</th><th>Lease</th><th>Отказы</th><th>Файлы</th></tr></thead><tbody>
    ${data.tasks.map((task) => {
      const st = getStatus(task.status) || { ico: "○", label: task.status, cls: "idle" };
      const files = task.allowed_files || [];
      const shown = files.slice(0, 2).map((f) => `<span class="tag" title="${esc(f)}">${esc(f)}</span>`).join("");
      const more = files.length > 2 ? `<span class="tag">+${files.length - 2}</span>` : "";
      const reasons = (task.reject_reasons || []).map((r) => `<div class="tag err">${esc(r)}</div>`).join("");
      return `<tr data-task="${esc(task.task_id)}"><td class="mono">${esc(task.task_id)}</td>
        <td class="mono wrap w-owner">${esc(task.owner)}</td>
        <td class="reqs">${(task.reqs || []).map((r) => `<span class="tag">${esc(r)}</span>`).join("")}</td>
        <td><span class="badge ${st.cls}"><span class="ico">${st.ico}</span><span>${esc(st.label)}</span></span></td>
        <td class="mono num">${esc(task.attempts)}</td>
        <td class="mono muted">${task.lease ? esc(String(task.lease).slice(0, 16)) : "—"}</td>
        <td class="wrap">${reasons || '<span class="muted">—</span>'}</td>
        <td class="wrap w-files"><span class="tags">${shown}${more}</span>${files.length ? `<span class="muted" title="${esc(files.join("\n"))}">ⓘ</span>` : ""}</td></tr>`;
    }).join("")}</tbody></table>`;
}

function usageGroup(data, groupBy) {
  if (groupBy === "role") return data.usage.by_role;
  if (groupBy === "task") return data.usage.by_task;
  return data.usage.by_stage;
}

function renderUsage(data) {
  const body = panelNode("p5").querySelector(".panel-body");
  const totals = data.usage.totals || {};
  const groupBy = layout.settings.p5.groupBy;
  const groups = usageGroup(data, groupBy) || [];
  const budget = data.usage.budget || {};
  const budgetRow = (label, used, limit, fmt) => {
    if (limit == null) return "";
    const ratio = limit ? clamp(used / limit, 0, 1) : 0;
    const cls = ratio > 0.95 ? "err" : ratio > 0.8 ? "warn" : "";
    return `<div class="budget"><div class="row"><span>${label}</span><span class="mono">${fmt(used)} / ${fmt(limit)}</span></div>
      <div class="bar"><span class="${cls}" data-pct="${(ratio * 100).toFixed(1)}"></span></div></div>`;
  };
  const cells = [
    ["tokens_in", "вход"], ["cache_read", "из кэша"], ["tokens_out", "выход"],
    ["tokens_billable", "к оплате"], ["tokens", "всего токенов"], ["seconds", "секунды"]
  ].map(([key, label]) =>
    `<div class="stat"><div class="k">${label}</div><div class="v">${key === "seconds" ? secondsLabel(totals[key]) : numCell(totals[key])}</div></div>`).join("");
  const usd = totals.usd == null ? '<span class="muted">не измерено</span>' : `$${Number(totals.usd).toFixed(4)}`;
  body.innerHTML = `
    ${budgetRow("лимит токенов", totals.tokens || 0, budget.tokens, (v) => num(v))}
    ${budgetRow("лимит минут", (totals.seconds || 0) / 60, budget.minutes, (v) => Number(v).toFixed(0))}
    <div class="stats">${cells}<div class="stat"><div class="k">USD</div><div class="v">${usd}</div></div>
      <div class="stat"><div class="k">шагов</div><div class="v">${numCell(totals.steps)}</div></div>
      <div class="stat"><div class="k">API-вызовов</div><div class="v">${numCell(totals.api_calls)}</div></div></div>
    <table><thead><tr><th>${groupBy === "role" ? "роль" : groupBy === "task" ? "задача" : "стадия"}</th>
      <th class="num">шаги</th><th class="num">вход</th><th class="num">кэш</th><th class="num">выход</th>
      <th class="num">к оплате</th><th class="num">секунды</th></tr></thead><tbody>
      ${groups.length ? groups.map((g) => `<tr><td class="mono">${esc(g.key)}</td><td class="num">${g.steps}</td>
        <td class="num">${numCell(g.tokens_in)}</td><td class="num">${numCell(g.cache_read)}</td>
        <td class="num">${numCell(g.tokens_out)}</td><td class="num">${numCell(g.tokens_billable)}</td>
        <td class="num">${g.seconds == null ? "—" : Number(g.seconds).toFixed(1)}</td></tr>`).join("")
        : '<tr><td colspan="7" class="empty">в usage.jsonl нет записей</td></tr>'}
    </tbody></table>`;
  applyDataStyles(body);
  panelNode("p5").querySelector(".head-badge").textContent = groupBy;
}

function renderMetrics(data) {
  const body = panelNode("p8").querySelector(".panel-body");
  const metrics = data.metrics;
  if (!metrics) { body.innerHTML = '<div class="empty">метрик нет</div>'; return; }
  if (metrics.error) {
    body.innerHTML = `<div class="warnbox">метрики не посчитались: ${esc(metrics.error)}</div>`;
    return;
  }
  const pct = (value) => (value == null ? "не измерено" : `${Math.round(value * 100)}%`);
  const minutes = (value) => (value == null ? "не измерено" : `${Number(value).toFixed(1)} мин`);
  const usd = (value) => (value == null ? "не измерено" : `$${Number(value).toFixed(2)}`);
  const reasons = (metrics.top_reject_reasons || []).slice(0, 3)
    .map((row) => `${esc(row.reason_code)} × ${esc(row.count)}`).join("<br>") || "нет отказов";
  const cells = [
    ["первый проход", pct(metrics.first_pass_rate)],
    ["переделки", pct(metrics.rework_rate)],
    ["утекшие дефекты", pct(metrics.escaped_defect_rate)],
    ["время цикла p50", minutes(metrics.cycle_time_p50_minutes)],
    ["время цикла p90", minutes(metrics.cycle_time_p90_minutes)],
    ["цена артефакта", usd(metrics.cost_per_artifact_usd)],
    ["частые отказы", reasons],
    ["покрытие проверкой", pct(metrics.verification_coverage)],
    ["покрытие трассировкой", pct(metrics.traceability_coverage)],
    ["восстановление задач", pct(metrics.recovery_success_rate)]
  ];
  body.innerHTML = `<div class="stats">${cells.map(([label, value]) =>
    `<div class="stat"><div class="k">${label}</div>
      <div class="v${label === "частые отказы" ? " multi" : ""}">${value}</div></div>`).join("")}</div>`;
}

function renderReliability(data) {
  const body = panelNode("p10").querySelector(".panel-body");
  const rel = data.reliability;
  if (!rel) {
    body.innerHTML = `<div class="warnbox">проверка надёжности недоступна: ${esc(data.reliability_error || "нет данных")}</div>`;
    panelNode("p10").querySelector(".head-badge").textContent = "";
    return;
  }
  const checks = (rel.checks || []).map((c) =>
    `<tr><td class="mono">${esc(c.name)}</td><td>${statusBadge(c.status)}</td><td>${esc(c.details)}</td></tr>`).join("");
  const budget = data.budget_summary || {};
  const remaining = budget.remaining_pct;
  const fmtSpent = (spent, cap) =>
    (spent == null ? "не измерено" : `${num(spent)}${cap != null ? ` / ${num(cap)}` : ""}`);
  const budgetBar = remaining == null
    ? '<div class="muted">расход не измерен (ledger пуст или мониторинг недоступен)</div>'
    : `<div class="budget"><div class="row"><span>остаток бюджета</span><span class="mono">${remaining}%</span></div>
       <div class="bar"><span class="${remaining < 15 ? "err" : remaining < 40 ? "warn" : ""}" data-pct="${remaining}"></span></div></div>`;
  const alert = budget.alert === "budget_low"
    ? '<span class="badge err"><span class="ico">!</span><span>budget_low</span></span>' : "";
  body.innerHTML = `
    <div class="rel-head">${statusBadge(rel.overall_status)} <span class="muted">${esc(rel.stage || "")}</span> ${alert}</div>
    ${rel.next_recommended_action ? `<div class="muted">${esc(rel.next_recommended_action)}</div>` : ""}
    <table><thead><tr><th>проверка</th><th>статус</th><th>детали</th></tr></thead>
    <tbody>${checks}</tbody></table>
    ${budgetBar}
    <div class="stats">
      <div class="stat"><div class="k">токены</div><div class="v">${fmtSpent(budget.tokens_spent, budget.tokens_cap)}</div></div>
      <div class="stat"><div class="k">usd</div><div class="v">${budget.usd_spent == null ? "не измерено" : `$${Number(budget.usd_spent).toFixed(4)}${budget.usd_cap != null ? ` / $${Number(budget.usd_cap).toFixed(2)}` : ""}`}</div></div>
      <div class="stat"><div class="k">минуты</div><div class="v">${fmtSpent(budget.minutes_spent, budget.minutes_cap)}</div></div>
    </div>`;
  applyDataStyles(body);
  panelNode("p10").querySelector(".head-badge").textContent = rel.overall_status || "";
}

function renderTimeseries(data) {
  const body = panelNode("p9").querySelector(".panel-body");
  if (!data.timeseries) {
    body.innerHTML = '<div class="empty">time-series данных нет</div>';
    return;
  }
  const ts = data.timeseries;
  const points = ts.points || [];
  const bucket = ts.bucket || "stage";

  // Group points by metric
  const byMetric = Object.create(null);
  for (const p of points) {
    if (!byMetric[p.metric]) byMetric[p.metric] = [];
    byMetric[p.metric].push(p);
  }

  // Tabs always come from the fixed metric list: requesting one metric must
  // not make the other three tabs disappear.
  const params = new URLSearchParams(location.search);
  let currentMetric = params.get("ts") || TS_METRICS[0];
  if (!TS_METRICS.includes(currentMetric)) currentMetric = TS_METRICS[0];
  let currentBucket = params.get("bucket") || bucket;

  // Build tabs
  const tabsHtml = TS_METRICS.map(m => `
    <button class="btn flex-1${m === currentMetric ? " primary" : ""}" data-ts-metric="${esc(m)}">${esc(TS_METRIC_LABELS[m] || m)}</button>
  `).join("");

  // Build bucket selector
  const buckets = ["stage", "event", "minute"];
  const bucketHtml = buckets.map(b => `
    <option value="${b}"${b === currentBucket ? " selected" : ""}>${b}</option>
  `).join("");

  // Render chart for current metric
  const chartData = byMetric[currentMetric] || [];

  body.innerHTML = `
    <div class="ts-row">
      <div class="ts-tabs">${tabsHtml}</div>
      <div class="ts-bucket-row">
        <span class="muted fs-11">Bucket:</span>
        <select id="ts-bucket" class="input ts-bucket-select">${bucketHtml}</select>
      </div>
    </div>
    <canvas id="ts-chart" width="600" height="200"></canvas>
    ${chartData.length === 0 ? '<div class="empty mt-8">нет точек для этой метрики/bucket</div>' : ""}
  `;

  // Draw chart
  const canvas = document.getElementById("ts-chart");
  if (canvas && chartData.length > 0) {
    drawChart(canvas, [{ name: currentMetric, points: chartData, color: TS_METRIC_COLORS[currentMetric] }], currentMetric);
  }

  // Wire tabs
  for (const btn of body.querySelectorAll("[data-ts-metric]")) {
    btn.addEventListener("click", () => {
      const metric = btn.dataset.tsMetric;
      const q = new URLSearchParams(location.search);
      q.set("ts", metric);
      history.replaceState(null, "", "?" + q.toString());
      renderTimeseries(data);
    });
  }

  // Wire bucket selector
  const bucketSelect = body.querySelector("#ts-bucket");
  if (bucketSelect) {
    bucketSelect.addEventListener("change", () => {
      const q = new URLSearchParams(location.search);
      q.set("bucket", bucketSelect.value);
      history.replaceState(null, "", "?" + q.toString());
      // Need to re-fetch data for new bucket: drop the ETag so a 304 from the
      // unchanged journal cannot skip the timeseries request.
      etag = null;
      poll();
    });
  }
}

function drawChart(canvas, seriesList, metric) {
  const ctx = canvas.getContext("2d");
  const css = getComputedStyle(document.documentElement);
  const gridColor = css.getPropertyValue("--line").trim() || "#232837";
  const mutedColor = css.getPropertyValue("--muted").trim() || "#8B91A5";
  const fgColor = css.getPropertyValue("--fg").trim() || "#E7E9F0";
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return;
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  ctx.scale(dpr, dpr);

  const width = rect.width;
  const height = rect.height;
  const padding = { top: 20, right: 10, bottom: 30, left: 50 };
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  if (plotWidth <= 0 || plotHeight <= 0) return;

  // Per-series relative X (seconds since the series' first point) on a shared
  // scale: runs started at different wall-clock times overlay honestly.
  const allValues = [];
  let maxRel = 0;
  const series = seriesList.map(s => {
    // Unmeasured/non-finite buckets are skipped instead of poisoning the scale.
    const points = (s.points || []).filter(p => typeof p.value === "number" && Number.isFinite(p.value));
    const times = points.map(p => {
      const t = new Date(p.t).getTime();
      return Number.isNaN(t) ? 0 : t;
    });
    let t0 = times.length ? times[0] : 0;
    for (let i = 1; i < times.length; i++) if (times[i] < t0) t0 = times[i];
    const rel = times.map(t => (t - t0) / 1000);
    for (let i = 0; i < rel.length; i++) if (rel[i] > maxRel) maxRel = rel[i];
    for (const p of points) allValues.push(p.value);
    return { color: s.color, points, rel };
  });
  const relRange = maxRel || 1;
  let minVal = 0;
  let maxVal = 1;
  if (allValues.length) {
    minVal = allValues[0];
    maxVal = allValues[0];
    for (const v of allValues) {
      if (v < minVal) minVal = v;
      if (v > maxVal) maxVal = v;
    }
  }
  const valRange = maxVal - minVal || 1;

  // Clear
  ctx.clearRect(0, 0, width, height);

  // Grid lines + Y labels
  ctx.strokeStyle = gridColor;
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = padding.top + (plotHeight * i) / 4;
    ctx.beginPath();
    ctx.moveTo(padding.left, y);
    ctx.lineTo(width - padding.right, y);
    ctx.stroke();
    const val = maxVal - (valRange * i) / 4;
    ctx.fillStyle = mutedColor;
    ctx.font = "10px var(--mono)";
    ctx.textAlign = "right";
    ctx.fillText(val >= 1000 ? (val/1000).toFixed(1) + "k" : val.toFixed(val < 1 ? 2 : 0), padding.left - 8, y + 3);
  }

  // X axis labels (relative time)
  ctx.fillStyle = mutedColor;
  ctx.font = "10px var(--mono)";
  ctx.textAlign = "center";
  for (let i = 0; i <= 4; i++) {
    const x = padding.left + (plotWidth * i) / 4;
    ctx.fillText("+" + secondsLabel((relRange * i) / 4), x, height - padding.bottom + 18);
  }

  for (const s of series) {
    if (!s.points.length) continue;
    const xAt = (i) => padding.left + (s.rel[i] / relRange) * plotWidth;
    const yAt = (i) => padding.top + plotHeight - ((s.points[i].value - minVal) / valRange) * plotHeight;
    // Line
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.beginPath();
    for (let i = 0; i < s.points.length; i++) {
      if (i === 0) ctx.moveTo(xAt(i), yAt(i));
      else ctx.lineTo(xAt(i), yAt(i));
    }
    ctx.stroke();
    // Points
    ctx.fillStyle = s.color;
    for (let i = 0; i < s.points.length; i++) {
      ctx.beginPath();
      ctx.arc(xAt(i), yAt(i), 3, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  // Metric label
  ctx.fillStyle = fgColor;
  ctx.font = "11px var(--mono)";
  ctx.textAlign = "left";
  ctx.fillText(metric, padding.left, padding.top - 4);
}

function qualityLine(metrics) {
  if (!metrics) return "";
  if (metrics.error) return `<div class="warnbox">метрики не посчитались: ${esc(metrics.error)}</div>`;
  const pct = (value) => (value == null ? "—" : `${Math.round(value * 100)}%`);
  const worst = (metrics.top_reject_reasons || [])[0];
  return `<div class="muted mt-8">качество: first-pass ${pct(metrics.first_pass_rate)}
    · покрытие стадий ${pct(metrics.verification_coverage)}
    · частый отказ ${worst ? esc(worst.reason_code) + " × " + esc(worst.count) : "—"}</div>`;
}

function renderTrace(data) {
  const body = panelNode("p6").querySelector(".panel-body");
  const trace = data.trace;
  if (!trace.available) {
    body.innerHTML = `<div class="warnbox">матрица не собрана: ${esc(trace.error)}</div>`;
    return;
  }
  const pct = Math.round((trace.coverage || 0) * 100);
  body.innerHTML = `
    <div class="cover"><div class="big">${pct}%</div>
      <div class="bar"><span class="${pct === 100 ? "" : pct === 0 ? "err" : "warn"}" data-pct="${pct}"></span></div>
      <div class="muted nowrap">${trace.covered} из ${trace.total} REQ</div></div>
    ${trace.uncovered.length ? `<div class="mb-8"><span class="muted">не покрыты:</span> ${trace.uncovered.map((r) => `<span class="tag err">${esc(r)}</span>`).join("")}</div>` : ""}
    <table><thead><tr><th>REQ</th><th>задачи</th><th>тесты</th><th>приёмка</th><th>проблемы</th></tr></thead><tbody>
    ${trace.rows.map((row) => `<tr><td class="mono">${esc(row.req)}</td>
      <td>${row.tasks_ok ? '<span class="tag ok">ok</span>' : '<span class="tag err">нет</span>'}</td>
      <td>${row.tests_ok ? '<span class="tag ok">ok</span>' : '<span class="tag err">нет</span>'}</td>
      <td>${row.acceptance_ok ? '<span class="tag ok">ok</span>' : '<span class="tag err">нет</span>'}</td>
      <td class="reqs">${(row.test_problems || []).map((p) => `<div class="tag err">${esc(p)}</div>`).join("") || '<span class="muted">—</span>'}</td></tr>`).join("")}
    </tbody></table>
    ${qualityLine(data.metrics)}`;
  applyDataStyles(body);
  panelNode("p6").querySelector(".head-badge").textContent = `${pct}%`;
}

function renderChainBadge() {
  const badge = $("#h-chain");
  if (!chain) {
    badge.className = "badge idle";
    badge.innerHTML = '<span class="ico">◇</span><span>цепочка не проверена</span>';
    return;
  }
  const ok = chain.status === "OK";
  badge.className = "badge " + (ok ? "ok" : "err");
  badge.innerHTML = `<span class="ico">${ok ? "✓" : "✕"}</span><span>${ok ? "цепочка цела" : "TAMPERED · seq " + esc(chain.seq ?? "?")}</span>`;
}

// ---------------- journal store + virtualization ----------------
// Источник строк — клиентское хранилище: хвост из payload + полный реплей
// журнала по SSE (?from_seq=0). Рендерится только видимое окно ± J_OVER строк,
// остальное — две распорки, держащие высоту скроллбара.
const J_OVER = 50;
let jEvents = [];        // по возрастанию seq
let jSeqs = new Set();
let jDirty = false;      // есть несортированные добавления
let jRows = [];          // после фильтров, новые сверху
let jSel = null;         // seq выбранной строки
let jRowH = 31;          // скользящее среднее по отрисованным строкам
let jTick = false;

function eventRow(e) {
  // payload отдаёт плоские строки; сырые события из SSE несут verdict-объект
  const v = e.verdict && typeof e.verdict === "object" ? e.verdict : {};
  return {
    seq: e.seq,
    timestamp_utc: e.timestamp_utc,
    stage: e.stage,
    role: e.role,
    event_type: e.event_type,
    verdict: typeof e.verdict === "string" ? e.verdict : (v.status || null),
    meaning: e.meaning || e.for_what || e.why || e.action || "",
  };
}
function ingestJournal(events) {
  for (const raw of events || []) {
    const seq = raw && raw.seq;
    if (typeof seq !== "number" || jSeqs.has(seq)) continue;
    jSeqs.add(seq);
    jEvents.push(eventRow(raw));
    jDirty = true;
  }
}

function renderJournal(data) {
  const panel = panelNode("p7");
  const body = panel.querySelector(".panel-body");
  const journal = data.journal || {};
  ingestJournal(journal.events);
  if (jDirty) { jEvents.sort((a, b) => (a.seq || 0) - (b.seq || 0)); jDirty = false; }
  const params = new URLSearchParams(location.search);
  const rawVerdict = params.get("verdict") || "";
  const settingFilter = layout.settings.p7.filter || "all";
  let filterVerdict = rawVerdict || (settingFilter !== "all" ? settingFilter : "all");
  const filterStage = params.get("stage") || "";
  let filterType = params.get("event_type") || "";
  // VETO is an event_type, not a verdict: old layouts/links that ask for
  // ?verdict=VETO are translated instead of being sent to the server (400).
  if (rawVerdict === "VETO") { filterVerdict = "all"; filterType = filterType || "VETO"; }
  const q = params.get("q") || "";
  const active = filterVerdict !== "all" || filterStage || filterType || q;
  let rows = jEvents;
  if (filterVerdict !== "all") rows = rows.filter((e) => e.verdict === filterVerdict);
  if (filterStage) rows = rows.filter((e) => (e.stage || "") === filterStage);
  if (filterType) rows = rows.filter((e) => (e.event_type || "") === filterType);
  if (q) {
    const needle = q.toLowerCase();
    rows = rows.filter((e) => (`${e.seq} ${e.event_type || ""} ${e.stage || ""} ${e.role || ""} ${e.verdict || ""} ${e.meaning || ""}`).toLowerCase().includes(needle));
  }
  jRows = rows.slice().reverse();
  if (!body.querySelector(".p7-scroll")) {
    body.innerHTML = `
      <div class="p7-tools">
        <button class="btn" id="btn-chain">Проверить цепочку</button>
        <select id="p7-filter" title="Фильтр по вердикту" aria-label="Фильтр по вердикту">
          <option value="all">все вердикты</option>
          ${VERDICTS.map((v) => `<option value="${esc(v)}">только ${esc(v)}</option>`).join("")}
        </select>
        <select id="p7-filter-stage" title="Фильтр по стадии" aria-label="Фильтр по стадии">
          <option value="">любая стадия</option>
          ${(data.stages || []).map((s) => `<option value="${esc(s.id)}">${esc(s.id)}</option>`).join("")}
        </select>
        <select id="p7-filter-type" title="Фильтр по типу события" aria-label="Фильтр по типу события">
          <option value="">любой тип</option>
          ${(journal.event_types || []).map((t) => `<option value="${esc(t)}">тип ${esc(t)}</option>`).join("")}
        </select>
        <input class="input p7-filter-text" id="p7-filter-text" type="search" placeholder="фильтр · /" aria-label="Текстовый фильтр журнала">
        <button class="btn btn-sm" id="btn-filter-reset">сбросить фильтры</button>
        <span class="muted" id="p7-count"></span>
      </div>
      <div id="p7-chain"></div>
      <div class="p7-scroll" tabindex="0" aria-label="Журнал событий">
        <table class="journal-table"><colgroup><col class="col-seq"><col class="col-time"><col class="col-stage"><col class="col-role"><col class="col-type"><col class="col-verdict"><col></colgroup><thead><tr><th class="num">seq</th><th>время</th><th>стадия</th><th>роль</th><th>тип</th><th>вердикт</th><th>смысл</th></tr></thead><tbody></tbody></table>
      </div>`;
    const filter = body.querySelector("#p7-filter");
    const filterStageEl = body.querySelector("#p7-filter-stage");
    const filterTypeEl = body.querySelector("#p7-filter-type");
    const textFilter = body.querySelector("#p7-filter-text");
    body.querySelector("#btn-chain").addEventListener("click", checkChain);
    const onFilter = () => applyJournalFilter(filter.value, filterStageEl.value, filterTypeEl.value, textFilter.value);
    filter.addEventListener("change", onFilter);
    filterStageEl.addEventListener("change", onFilter);
    filterTypeEl.addEventListener("change", onFilter);
    textFilter.addEventListener("input", onFilter);
    body.querySelector("#btn-filter-reset").addEventListener("click", resetJournalFilters);
    body.querySelector(".p7-scroll").addEventListener("scroll", () => {
      if (jTick) return;
      jTick = true;
      requestAnimationFrame(() => { jTick = false; renderJournalWindow(); });
    }, { passive: true });
  }
  // Синхронизируем контролы с URL (deep link, кнопка «назад»).
  const filter = body.querySelector("#p7-filter");
  const filterStageEl = body.querySelector("#p7-filter-stage");
  const filterTypeEl = body.querySelector("#p7-filter-type");
  const textFilter = body.querySelector("#p7-filter-text");
  if (filter.value !== filterVerdict) filter.value = VERDICTS.includes(filterVerdict) || filterVerdict === "all" ? filterVerdict : "all";
  if (filterStageEl.value !== filterStage) filterStageEl.value = filterStage;
  if (filterTypeEl.value !== filterType) filterTypeEl.value = filterType;
  if (textFilter.value !== q) textFilter.value = q;
  const total = Math.max(jEvents.length, journal.total || 0);
  body.querySelector("#p7-count").textContent = active ? `найдено ${jRows.length} из ${total}` : `всего ${total}`;
  body.querySelector("#p7-chain").innerHTML = chain ? `<div class="${chain.status === "OK" ? "okbox" : "errbox"}">
      цепочка: <b>${esc(chain.status || "—")}</b>${chain.seq != null ? ` · первая ошибка в seq ${esc(chain.seq)}` : ""}
      <div class="muted mt-4">${esc(chain.checked_at || "")}</div>
      ${(chain.errors || []).slice(0, 5).map((e) => `<div class="mono fs-11">${esc(e)}</div>`).join("")}
    </div>` : "";
  panel.querySelector(".head-badge").textContent = String(jRows.length);
  renderJournalWindow();
}

function journalRowHtml(event) {
  const sel = event.seq === jSel ? " sel" : "";
  return `<tr data-seq="${esc(event.seq)}" class="journal-row${sel}"><td class="mono num">${esc(event.seq)}</td>
    <td class="mono nowrap">${esc(shortTime(event.timestamp_utc))}</td>
    <td class="mono">${esc(event.stage || "—")}</td>
    <td class="mono">${esc(event.role || "—")}</td>
    <td class="mono">${esc(event.event_type)}</td>
    <td>${event.verdict ? `<span class="badge ${(getStatus(event.verdict) || {}).cls || "idle"}"><span class="ico">${(getStatus(event.verdict) || {}).ico || "·"}</span><span>${esc(event.verdict)}</span></span>` : '<span class="muted">—</span>'}</td>
    <td><span class="cut-text" title="${esc(event.meaning || "")}">${esc(event.meaning || "")}</span></td></tr>`;
}

function renderJournalWindow() {
  const panel = panelNode("p7");
  if (!panel) return;
  const sc = panel.querySelector(".p7-scroll");
  const tb = panel.querySelector(".journal-table tbody");
  if (!sc || !tb) return;
  const total = jRows.length;
  if (!total) {
    const params = new URLSearchParams(location.search);
    const active = params.get("verdict") || params.get("stage") || params.get("event_type") || params.get("q");
    tb.innerHTML = `<tr><td colspan="7" class="empty">${active ? "под фильтр ничего не попало — нажмите «сбросить фильтры»" : "событий пока нет"}</td></tr>`;
    return;
  }
  const first = clamp(Math.floor(sc.scrollTop / jRowH) - J_OVER, 0, Math.max(total - 1, 0));
  const last = clamp(Math.ceil((sc.scrollTop + sc.clientHeight) / jRowH) + J_OVER, first, total);
  let html = "";
  if (first > 0) html += `<tr class="vsp" aria-hidden="true"><td colspan="7" data-height="${first * jRowH}"></td></tr>`;
  for (let i = first; i < last; i++) html += journalRowHtml(jRows[i]);
  if (last < total) html += `<tr class="vsp" aria-hidden="true"><td colspan="7" data-height="${(total - last) * jRowH}"></td></tr>`;
  tb.innerHTML = html;
  applyDataStyles(tb);
  // Высота строки гуляет на ±1px (бейджи): jRowH — скользящее среднее,
  // чтобы распорки и прокрутка к seq оставались точными на длинном журнале.
  const trs = tb.querySelectorAll("tr.journal-row");
  if (trs.length) {
    let sum = 0;
    const n = Math.min(trs.length, 10);
    for (let i = 0; i < n; i++) sum += trs[i].getBoundingClientRect().height;
    const avg = sum / n;
    if (avg > 20 && Math.abs(avg - jRowH) > 0.05) jRowH = avg;
  }
}

function applyJournalFilter(verdict, stage, type, q = "") {
  const params = new URLSearchParams(location.search);
  if (verdict === "VETO") {
    params.set("verdict", "");
    params.set("event_type", type || "VETO");
  } else {
    params.set("verdict", verdict === "all" ? "" : verdict);
    params.set("event_type", type || "");
  }
  params.set("stage", stage || "");
  params.set("q", q || "");
  history.replaceState(null, "", "?" + params.toString());
  jSel = null;
  const panel = panelNode("p7");
  const sc = panel && panel.querySelector(".p7-scroll");
  if (sc) sc.scrollTop = 0;
  if (payload) renderJournal(payload);
}
function resetJournalFilters() {
  const params = new URLSearchParams(location.search);
  for (const k of ["verdict", "stage", "event_type", "q"]) params.delete(k);
  const qs = params.toString();
  history.replaceState(null, "", qs ? "?" + qs : location.pathname);
  jSel = null;
  if (payload) renderJournal(payload);
}

async function checkChain() {
  const btn = $("#btn-chain");
  if (btn) { btn.disabled = true; btn.textContent = "Проверяю…"; }
  try {
    const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/chain?refresh=1`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    chain = data;
  } catch (err) {
    toast("Проверка цепочки не удалась: " + err.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Проверить цепочку"; }
  }
  renderChainBadge();
  if (payload) renderJournal(payload);
}

function renderSettings(id) {
  const box = panelNode(id).querySelector(".panel-settings");
  const settings = layout.settings;
  let html = "";
  if (id === "p2") {
    html = `<label>вид<select data-setting="p2.view">
      <option value="chips"${settings.p2.view === "chips" ? " selected" : ""}>чипы</option>
      <option value="table"${settings.p2.view === "table" ? " selected" : ""}>таблица</option></select></label>`;
  } else if (id === "p5") {
    html = `<label>группировка<select data-setting="p5.groupBy">
      <option value="stage"${settings.p5.groupBy === "stage" ? " selected" : ""}>стадии</option>
      <option value="role"${settings.p5.groupBy === "role" ? " selected" : ""}>роли</option>
      <option value="task"${settings.p5.groupBy === "task" ? " selected" : ""}>задачи</option></select></label>`;
  } else if (id === "p7") {
    html = `<label>вердикт<select data-setting="p7.filter">
      <option value="all"${settings.p7.filter === "all" ? " selected" : ""}>все</option>
      ${VERDICTS.map((v) => `<option value="${esc(v)}"${settings.p7.filter === v ? " selected" : ""}>${esc(v)}</option>`).join("")}</select></label>`;
  } else {
    html = '<div class="muted">у этой панели настроек нет</div>';
  }
  box.innerHTML = html;
  box.hidden = false;
}

// ---------------- wiring ----------------
function buildCatalog() {
  const box = $("#catalog");
  box.innerHTML = PANEL_IDS.map((id) => `<label><input type="checkbox" data-cat="${id}"
    ${layout.hidden.includes(id) ? "" : "checked"}> ${esc(META[id].title)}</label>`).join("") +
    '<div class="hint">P1 «шапка» закреплена</div>';
  for (const input of box.querySelectorAll("input[data-cat]")) {
    input.addEventListener("change", () => toggleHidden(input.dataset.cat, !input.checked));
  }
}
function renderCatalog() { if (!$("#catalog").hidden) buildCatalog(); }

function flashDot(id) {
  const dot = document.getElementById(id);
  if (!dot) return;
  dot.classList.remove("fresh");
  void dot.offsetWidth;
  dot.classList.add("fresh");
}

function applyPayload(data) {
  payload = data;
  renderHeader(data);
  renderStages(data);
  renderNow(data);
  renderTasks(data);
  renderUsage(data);
  renderMetrics(data);
  renderReliability(data);
  renderTrace(data);
  renderJournal(data);
  renderTimeseries(data);
  lastPollAt = Date.now();
}

async function poll() {
  clearTimeout(timer);
  if (paused) return;
  if (document.visibilityState !== "visible") { schedule(); return; }
  try {
    const headers = etag ? { "If-None-Match": etag } : {};
    const url = new URL(`/api/runs/${encodeURIComponent(runId)}`, location.origin);
    const _sp = new URLSearchParams(location.search);
    for (const k of ["verdict", "stage", "event_type", "limit"]) {
      const v = _sp.get(k);
      if (!v) continue;
      if (k === "verdict" && v === "VETO") { url.searchParams.set("event_type", "VETO"); continue; }
      url.searchParams.set(k, v);
    }
    const res = await fetch(url.pathname + url.search, { headers });
    if (res.status === 304) {
      lastPollAt = Date.now();
      $("#live-dot").classList.remove("paused");
      flashDot("live-dot");
    } else if (res.ok) {
      etag = res.headers.get("ETag");
      const payloadData = await res.json();

      // Fetch timeseries data: all metrics every poll so switching the metric
      // tab is instant and the tab strip never shrinks to the selected one.
      const tsParams = new URLSearchParams(location.search);
      const tsBucket = tsParams.get("bucket") || "stage";
      const tsUrl = `/api/runs/${encodeURIComponent(runId)}/timeseries?metrics=${TS_METRICS.join(",")}&bucket=${encodeURIComponent(tsBucket)}`;
      try {
        const tsRes = await fetch(tsUrl);
        if (tsRes.ok) {
          payloadData.timeseries = await tsRes.json();
        }
      } catch (tsErr) {
        // Timeseries fetch failed, continue without it
        console.warn("Timeseries fetch failed:", tsErr);
      }

      applyPayload(payloadData);
      if (!deepLinkOpened) {
        const evSeq = new URLSearchParams(location.search).get("event");
        if (evSeq) {
          deepLinkOpened = true;
          showDrawerEvent(Number(evSeq));
        }
      }
      $("#live-dot").classList.remove("paused");
      flashDot("live-dot");
    } else {
      const text = await res.text();
      throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
    }
  } catch (err) {
    $("#live-text").textContent = "ошибка обновления: " + err.message;
    $("#live-dot").classList.add("paused");
  }
  schedule();
}
function schedule() {
  if (paused) return;
  clearTimeout(timer);
  timer = setTimeout(poll, POLL_MS);
}

// Live updates: the server pushes journal appends over SSE; each frame just
// triggers an immediate poll, so the ETag/304 path stays the only data path
// and a dead stream degrades to the plain 2 s polling above.
let eventSource = null;
let esDebounce = null;
function startEventStream() {
  if (!runId || typeof EventSource === "undefined") return;
  if (eventSource) eventSource.close();
  eventSource = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events/stream?from_seq=0`);
  eventSource.onmessage = (msg) => {
    if (paused) return;
    // Кадр — полное событие журнала: пополняем хранилище панели «Журнал».
    try { ingestJournal([JSON.parse(msg.data)]); } catch (err) { /* не JSON — пропускаем */ }
    clearTimeout(esDebounce);
    esDebounce = setTimeout(() => { if (!paused) { if (payload) renderJournal(payload); poll(); } }, 150);
  };
  eventSource.onopen = () => { $("#live-dot").classList.remove("paused"); };
  eventSource.onerror = () => { $("#live-dot").classList.add("paused"); };
}

function eventAge() {
  const last = payload && payload.now && payload.now.last_event;
  if (!last || !last.timestamp_utc) return "событий нет";
  const when = Date.parse(last.timestamp_utc);
  if (Number.isNaN(when)) return "—";
  return "событие " + ageLabel((Date.now() - when) / 1000);
}

function tick() {
  if (!payload || !payload.header) return;
  const age = document.getElementById("h-age");
  if (age) age.textContent = eventAge();
  const live = $("#live-text");
  if (paused) { live.textContent = "пауза"; return; }
  if (!lastPollAt) { live.textContent = "—"; return; }
  const ago = Math.round((Date.now() - lastPollAt) / 1000);
  live.textContent = ago < 1 ? "только что" : `${ago} с назад`;
}

function toast(message, isError) {
  const box = $("#toast");
  box.textContent = message;
  box.className = "show" + (isError ? " err" : "");
  clearTimeout(box._timer);
  box._timer = setTimeout(() => { box.className = ""; }, 4000);
}

function download(url) {
  // No `download` attribute: the server's Content-Disposition names the file,
  // and an attachment response saves instead of navigating away.
  const link = document.createElement("a");
  link.href = url;
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Plain HTTP URLs are not object URLs; nothing to revoke.
}

// The CSV export must match the screen: carry the active journal filters and
// the usage grouping (by=role|task) in the URL the server already supports.
function exportUrl(kind, base) {
  const page = new URLSearchParams(location.search);
  const params = new URLSearchParams();
  if (kind === "journal") {
    const verdict = page.get("verdict") || "";
    if (verdict && verdict !== "VETO") params.set("verdict", verdict);
    if (verdict === "VETO" && !page.get("event_type")) params.set("event_type", "VETO");
    for (const k of ["stage", "event_type", "limit"]) {
      const v = page.get(k);
      if (v) params.set(k, v);
    }
  } else if (kind === "usage") {
    params.set("by", layout.settings.p5.groupBy || "stage");
  }
  const qs = params.toString();
  return `${base}/export/${kind}.csv${qs ? "?" + qs : ""}`;
}

function exportLayout() {
  const blob = new Blob([JSON.stringify(layout, null, 2)], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "factory-layout.json";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  toast("раскладка выгружена");
}

function importLayout(file) {
  const reader = new FileReader();
  reader.onload = () => {
    let parsed;
    try {
      parsed = JSON.parse(String(reader.result));
    } catch (err) {
      toast("битый JSON: " + err.message, true);
      return;
    }
    const clean = sanitizeLayout(parsed);
    if (!clean) { toast("это не раскладка dashboard (нет version: 1)", true); return; }
    layout = clean;
    saveLayout();
    buildCatalog();
    if (payload) applyPayload(payload);
    toast("раскладка импортирована");
  };
  reader.onerror = () => toast("файл не прочитался", true);
  reader.readAsText(file);
}

function switchPreset(name) {
  if (name === "custom") {
    const custom = readStored(CUSTOM_KEY);
    if (!custom) { toast("своя раскладка ещё не сохранена"); $("#preset").value = layout.preset; return; }
    layout = custom;
  } else {
    const next = presetLayout(name);
    next.settings = layout.settings;   // настройки панелей — предпочтение, не раскладка
    layout = next;
  }
  saveLayout();
  buildCatalog();
  if (payload) applyPayload(payload);
  toast("пресет применён");
}

function runsWiring() {
  const btn = $("#btn-compare");
  if (btn) {
    btn.addEventListener("click", () => {
      if (compareSelected.length === 2) {
        location.search = `?compare=${encodeURIComponent(compareSelected[0])},${encodeURIComponent(compareSelected[1])}`;
      }
    });
  }
}

function compareWiring() {
  const pause = $("#c-pause");
  if (pause) {
    pause.addEventListener("click", () => {
      comparePaused = !comparePaused;
      pause.textContent = comparePaused ? "Продолжить" : "Пауза";
      pause.setAttribute("aria-pressed", String(comparePaused));
      $("#c-dot").classList.toggle("paused", comparePaused);
      if (!comparePaused) loadCompare();
    });
  }
  const back = $("#c-back");
  if (back) {
    back.addEventListener("click", (ev) => {
      ev.preventDefault();
      location.search = "";
    });
  }
}

function editionWiring() {
  $("#preset").addEventListener("change", (ev) => switchPreset(ev.target.value));
  $("#btn-catalog").addEventListener("click", () => {
    const box = $("#catalog");
    box.hidden = !box.hidden;
    $("#btn-catalog").setAttribute("aria-expanded", String(!box.hidden));
    if (!box.hidden) buildCatalog();
  });
  $("#btn-pause").addEventListener("click", () => {
    paused = !paused;
    $("#btn-pause").textContent = paused ? "Продолжить" : "Пауза";
    $("#btn-pause").setAttribute("aria-pressed", String(paused));
    $("#live-dot").classList.toggle("paused", paused);
    if (paused) {
      clearTimeout(timer);
      clearTimeout(esDebounce);
      // A paused dashboard must not keep consuming the live stream.
      if (eventSource) { eventSource.close(); eventSource = null; }
      tick();
    }
    else { startEventStream(); poll(); }
  });
  $("#btn-layout").addEventListener("click", () => {
    const menu = $("#menu-layout");
    menu.hidden = !menu.hidden;
    $("#btn-layout").setAttribute("aria-expanded", String(!menu.hidden));
    if (!menu.hidden) { $("#menu-export").hidden = true; $("#btn-export").setAttribute("aria-expanded", "false"); }
  });
  $("#btn-export").addEventListener("click", () => {
    const menu = $("#menu-export");
    menu.hidden = !menu.hidden;
    $("#btn-export").setAttribute("aria-expanded", String(!menu.hidden));
    if (!menu.hidden) { $("#menu-layout").hidden = true; $("#btn-layout").setAttribute("aria-expanded", "false"); }
  });
  for (const item of document.querySelectorAll("#menu-export [data-export]")) {
    item.addEventListener("click", () => {
      $("#menu-export").hidden = true;
      $("#btn-export").setAttribute("aria-expanded", "false");
      const kind = item.dataset.export;
      if (kind === "runs") { download("/api/export/runs.csv"); return; }
      if (!payload) { toast("прогон ещё не загружен", true); return; }
      const base = "/api/runs/" + encodeURIComponent(payload.run_id);
      if (kind === "xlsx") { download(base + "/export.xlsx"); toast("книга .xlsx собирается"); }
      else { download(exportUrl(kind, base)); toast("скачивается CSV"); }
    });
  }
  for (const item of document.querySelectorAll("#menu-layout [data-layout]")) {
    item.addEventListener("click", () => {
      $("#menu-layout").hidden = true;
      $("#btn-layout").setAttribute("aria-expanded", "false");
      if (item.dataset.layout === "export") exportLayout();
      else if (item.dataset.layout === "import") $("#import-file").click();
      else resetLayout();
    });
  }
  function resetLayout() {
    layout = presetLayout("operator");
    saveLayout();
    buildCatalog();
    if (payload) applyPayload(payload);
    toast("раскладка по умолчанию");
  }
  $("#import-file").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (file) importLayout(file);
    ev.target.value = "";
  });
  document.addEventListener("click", (ev) => {
    if (!ev.target.closest(".rel")) {
      $("#catalog").hidden = true;
      $("#btn-catalog").setAttribute("aria-expanded", "false");
    }
    if (!ev.target.closest("#layout-wrap")) {
      $("#menu-layout").hidden = true;
      $("#btn-layout").setAttribute("aria-expanded", "false");
    }
    if (!ev.target.closest("#export-wrap")) {
      $("#menu-export").hidden = true;
      $("#btn-export").setAttribute("aria-expanded", "false");
    }
    if (!ev.target.closest(".panel-settings") && !ev.target.closest('[data-act="settings"]')) {
      for (const box of document.querySelectorAll(".panel-settings")) box.hidden = true;
    }
  });
}

function panelWiring() {
  const grid = $("#grid");
  grid.addEventListener("click", (ev) => {
    if (ev.target.closest("button, a, input, select, label")) return;
    const stage = ev.target.closest("[data-stage]");
    if (stage) { showDrawerStage(stage.dataset.stage); return; }
    const task = ev.target.closest("[data-task]");
    if (task) { showDrawerTask(task.dataset.task); return; }
    const row = ev.target.closest(".journal-row[data-seq]");
    if (row) { showDrawerEvent(Number(row.dataset.seq)); }
  });
  // Run-view panels only: the compare view ships static .panel markup without
  // hide/settings controls, and it has no layout of its own.
  for (const panel of grid.querySelectorAll(".panel")) {
    const id = panel.dataset.panel;
    const header = panel.querySelector(".panel-head");
    header.addEventListener("dragstart", (ev) => {
      dragId = id;
      panel.classList.add("dragging");
      ev.dataTransfer.effectAllowed = "move";
      try { ev.dataTransfer.setData("text/plain", id); } catch (err) { /* Firefox needs a payload */ }
    });
    header.addEventListener("dragend", () => {
      dragId = null;
      panel.classList.remove("dragging");
      for (const node of document.querySelectorAll(".panel")) node.classList.remove("drop-before", "drop-after");
    });
    panel.addEventListener("dragover", (ev) => {
      if (!dragId || dragId === id) return;
      ev.preventDefault();
      ev.dataTransfer.dropEffect = "move";
      const box = panel.getBoundingClientRect();
      const after = ev.clientY > box.top + box.height / 2;
      panel.classList.toggle("drop-after", after);
      panel.classList.toggle("drop-before", !after);
    });
    panel.addEventListener("dragleave", () => panel.classList.remove("drop-before", "drop-after"));
    panel.addEventListener("drop", (ev) => {
      if (!dragId || dragId === id) return;
      ev.preventDefault();
      const box = panel.getBoundingClientRect();
      const after = ev.clientY > box.top + box.height / 2;
      const source = dragId;
      panel.classList.remove("drop-before", "drop-after");
      movePanel(source, id, after);
    });

    panel.querySelector('[data-act="hide"]').addEventListener("click", (ev) => {
      ev.stopPropagation();
      toggleHidden(id, true);
    });
    panel.querySelector('[data-act="settings"]').addEventListener("click", (ev) => {
      ev.stopPropagation();
      const box = panel.querySelector(".panel-settings");
      const wasHidden = box.hidden;
      for (const other of document.querySelectorAll(".panel-settings")) other.hidden = true;
      if (wasHidden) renderSettings(id);
    });
    panel.querySelector(".panel-settings").addEventListener("change", (ev) => {
      const key = ev.target.dataset.setting;
      if (!key) return;
      const [panelId, name] = key.split(".");
      let value = ev.target.value;
      if (name === "limit") value = clamp(Math.round(Number(value)) || 50, 10, 200);
      layout.settings[panelId][name] = value;
      markCustom(); saveLayout();
      if (payload) {
        if (panelId === "p2") renderStages(payload);
        if (panelId === "p5") renderUsage(payload);
        if (panelId === "p7") renderJournal(payload);
      }
    });

    // resize
    const handle = panel.querySelector(".resize");
    handle.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      try { handle.setPointerCapture(ev.pointerId); } catch (err) { /* synthetic or stale pointer */ }
      const box = panel.getBoundingClientRect();
      const gridBox = grid.getBoundingClientRect();
      const gridStyle = getComputedStyle(grid);
      const content = gridBox.width - parseFloat(gridStyle.paddingLeft) - parseFloat(gridStyle.paddingRight);
      const gap = parseFloat(gridStyle.columnGap) || 12;
      const colUnit = (content - 11 * gap) / 12 + gap;
      const rowUnit = parseFloat(gridStyle.gridAutoRows) + gap;
      const startX = ev.clientX;
      const startY = ev.clientY;
      const startW = box.width;
      const startH = box.height;
      const [curW, curH] = layout.size[id] || [6, 3];
      let next = [curW, curH];
      const onMove = (moveEv) => {
        const width = startW + (moveEv.clientX - startX);
        const height = startH + (moveEv.clientY - startY);
        const cols = clamp(Math.round((width + 12) / colUnit), 3, 12);
        const rows = clamp(Math.round((height + 12) / rowUnit), 1, 4);
        next = [cols, rows];
        panel.style.gridColumn = `span ${cols}`;
        panel.style.gridRow = `span ${rows}`;
      };
      const onUp = () => {
        handle.removeEventListener("pointermove", onMove);
        handle.removeEventListener("pointerup", onUp);
        handle.removeEventListener("pointercancel", onUp);
        if (next[0] !== curW || next[1] !== curH) setSize(id, next[0], next[1]);
      };
      handle.addEventListener("pointermove", onMove);
      handle.addEventListener("pointerup", onUp);
      handle.addEventListener("pointercancel", onUp);
    });

    panel.addEventListener("keydown", (ev) => {
      if (!ev.altKey) return;
      const [width, height] = layout.size[id] || [6, 3];
      if (ev.key === "ArrowUp" && !ev.shiftKey) { reorderBy(id, -1); }
      else if (ev.key === "ArrowDown" && !ev.shiftKey) { reorderBy(id, 1); }
      else if (ev.key === "ArrowLeft") { setSize(id, width - 1, height); }
      else if (ev.key === "ArrowRight") { setSize(id, width + 1, height); }
      else if (ev.key === "ArrowUp" && ev.shiftKey) { setSize(id, width, height - 1); }
      else if (ev.key === "ArrowDown" && ev.shiftKey) { setSize(id, width, height + 1); }
      else return;
      ev.preventDefault();
    });
  }
}

function reorderBy(id, delta) {
  const order = layout.order.slice();
  const index = order.indexOf(id);
  const target = index + delta;
  if (target < 0 || target >= order.length) return;
  order.splice(index, 1);
  order.splice(target, 0, id);
  layout.order = order;
  markCustom(); saveLayout();
  panelNode(id).focus();
}

let compareIdA = null;
let compareIdB = null;
let compareEtag = null;
let comparePaused = false;
let compareTimer = null;

// Higher is better unless the metric measures cost, latency or defects.
const LOWER_IS_BETTER = new Set([
  "rework_rate", "escaped_defect_rate", "cycle_time_p50_minutes",
  "cycle_time_p90_minutes", "cost_per_artifact_usd",
  "tokens", "seconds", "usd", "api_calls", "steps",
]);

function deltaBadge(delta, deltaPct, lowerIsBetter) {
  if (delta == null && deltaPct == null) return '<span class="muted">—</span>';
  if (delta == null) return '<span class="muted">—</span>';
  const isPositive = delta > 0;
  const good = lowerIsBetter ? !isPositive : isPositive;
  const cls = delta === 0 ? "" : good ? "ok" : "err";
  const sign = isPositive ? "+" : "";
  const pct = deltaPct != null ? ` <span class="muted">(${sign}${deltaPct}%)</span>` : "";
  return `<span class="badge ${cls}"><span class="ico">${isPositive ? "▲" : delta < 0 ? "▼" : "●"}</span><span>${sign}${delta}</span></span>${pct}`;
}

async function loadCompare() {
  try {
    const headers = {};
    if (compareEtag) headers["If-None-Match"] = compareEtag;
    const res = await fetch(`/api/compare?a=${encodeURIComponent(compareIdA)}&b=${encodeURIComponent(compareIdB)}`, { headers });
    if (res.status === 304) {
      flashDot("c-dot");
      loadCompareTimeseries();
      scheduleCompare();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    compareEtag = res.headers.get("ETag");
    const data = await res.json();
    renderCompare(data);
    flashDot("c-dot");
  } catch (err) {
    $("#c-metrics-body").innerHTML = `<div class="errbox">Не удалось загрузить сравнение: ${esc(err.message)}</div>`;
  }
  loadCompareTimeseries();
  scheduleCompare();
}
function scheduleCompare() {
  if (document.visibilityState !== "visible" || comparePaused) return;
  clearTimeout(compareTimer);
  compareTimer = setTimeout(loadCompare, POLL_MS);
}

function renderCompare(data) {
  $("#c-title").textContent = `Сравнение: ${data.a.run_id} → ${data.b.run_id}`;
  renderCompareMetrics(data.metrics);
  renderCompareTotals(data.totals);
  renderCompareStages(data.stages);
  renderCompareTrace(data.trace);
}

function renderCompareMetrics(metrics) {
  const body = $("#c-metrics-body");
  if (!metrics || Object.keys(metrics).length === 0) {
    body.innerHTML = '<div class="empty">метрик нет</div>';
    return;
  }
  const pct = (v) => v == null ? "не измерено" : `${Math.round(v * 100)}%`;
  const minutes = (v) => v == null ? "не измерено" : `${Number(v).toFixed(1)} мин`;
  const usd = (v) => v == null ? "не измерено" : `$${Number(v).toFixed(2)}`;
  const reasons = (v) => {
    if (v == null) return "не измерено";
    if (!Array.isArray(v)) return String(v);
    return v.map((r) => (r && typeof r === "object" ? `${r.reason_code ?? ""} × ${r.count ?? ""}` : String(r))).join(", ");
  };
  const fmt = {
    first_pass_rate: pct,
    rework_rate: pct,
    escaped_defect_rate: pct,
    recovery_success_rate: pct,
    cycle_time_p50_minutes: minutes,
    cycle_time_p90_minutes: minutes,
    cost_per_artifact_usd: usd,
    verification_coverage: pct,
    traceability_coverage: pct,
    top_reject_reasons: reasons,
  };
  const labels = {
    first_pass_rate: "первый проход",
    rework_rate: "переделки",
    escaped_defect_rate: "утекшие дефекты",
    recovery_success_rate: "восстановление задач",
    cycle_time_p50_minutes: "время цикла p50",
    cycle_time_p90_minutes: "время цикла p90",
    cost_per_artifact_usd: "цена артефакта",
    verification_coverage: "покрытие проверкой",
    traceability_coverage: "покрытие трассировкой",
  };
  body.innerHTML = `<div class="stats">${Object.entries(metrics).map(([key, d]) => {
    const a = d.a;
    const b = d.b;
    const delta = d.delta;
    const deltaPct = d.delta_pct;
    const hasOwn = (obj, k) => Object.prototype.hasOwnProperty.call(obj, k);
    const fn = hasOwn(fmt, key) ? fmt[key] : null;
    const valueA = fn ? fn(a) : (a == null ? "не измерено" : a);
    const valueB = fn ? fn(b) : (b == null ? "не измерено" : b);
    return `<div class="stat"><div class="k">${esc(hasOwn(labels, key) ? labels[key] : key)}</div>
      <div class="v"><span class="mono">${esc(valueA)}</span> → <span class="mono">${esc(valueB)}</span> ${deltaBadge(delta, deltaPct, LOWER_IS_BETTER.has(key))}</div></div>`;
  }).join("")}</div>`;
}

function renderCompareTotals(totals) {
  const body = $("#c-totals-body");
  if (!totals || Object.keys(totals).length === 0) {
    body.innerHTML = '<div class="empty">итогов нет</div>';
    return;
  }
  const fmt = {
    tokens: (v) => num(v),
    seconds: (v) => secondsLabel(v),
    usd: (v) => v == null ? "не измерено" : `$${Number(v).toFixed(4)}`,
    api_calls: (v) => num(v),
    steps: (v) => num(v),
  };
  const labels = {
    tokens: "токены",
    seconds: "секунды",
    usd: "USD",
    api_calls: "API-вызовов",
    steps: "шагов",
  };
  body.innerHTML = `<div class="stats">${Object.entries(totals).map(([key, d]) => {
    const a = d.a;
    const b = d.b;
    const delta = d.delta;
    const deltaPct = d.delta_pct;
    const hasOwn = (obj, k) => Object.prototype.hasOwnProperty.call(obj, k);
    const fn = hasOwn(fmt, key) ? fmt[key] : null;
    const valueA = fn ? fn(a) : (a == null ? "не измерено" : a);
    const valueB = fn ? fn(b) : (b == null ? "не измерено" : b);
    return `<div class="stat"><div class="k">${esc(hasOwn(labels, key) ? labels[key] : key)}</div>
      <div class="v"><span class="mono">${esc(valueA)}</span> → <span class="mono">${esc(valueB)}</span> ${deltaBadge(delta, deltaPct, LOWER_IS_BETTER.has(key))}</div></div>`;
  }).join("")}</div>`;
}

function renderCompareStages(stages) {
  const body = $("#c-stages-body");
  if (!stages || !stages.length) {
    body.innerHTML = '<div class="empty">стадий нет</div>';
    return;
  }
  body.innerHTML = `<table><thead><tr>
    <th>Стадия</th><th>Статус A</th><th>Статус B</th><th>Гейт A</th><th>Гейт B</th>
    <th class="num">Токены A</th><th class="num">Токены B</th><th class="num">Δ токены</th>
    <th class="num">Секунды A</th><th class="num">Секунды B</th><th class="num">Δ сек</th>
    <th class="num">Попытки A</th><th class="num">Попытки B</th><th class="num">Δ попыток</th>
  </tr></thead><tbody>
  ${stages.map((s) => {
    const aStatus = s.a_status || "—";
    const bStatus = s.b_status || "—";
    const aGate = s.a_gate_status || "—";
    const bGate = s.b_gate_status || "—";
    const aTokens = s.a_tokens;
    const bTokens = s.b_tokens;
    const aSec = s.a_seconds;
    const bSec = s.b_seconds;
    const aAtt = s.a_attempts;
    const bAtt = s.b_attempts;
    const dTokens = s.delta_tokens;
    const dTokensPct = s.delta_tokens_pct;
    const dSec = s.delta_seconds;
    const dSecPct = s.delta_seconds_pct;
    const dAtt = s.delta_attempts;
    const dAttPct = s.delta_attempts_pct;
    const aSt = getStatus(aStatus) || { ico: "○", cls: "idle" };
    const bSt = getStatus(bStatus) || { ico: "○", cls: "idle" };
    return `<tr>
      <td class="mono">${esc(s.stage_id)}</td>
      <td><span class="badge ${aSt.cls}"><span class="ico">${aSt.ico}</span><span>${esc(aStatus)}</span></span></td>
      <td><span class="badge ${bSt.cls}"><span class="ico">${bSt.ico}</span><span>${esc(bStatus)}</span></span></td>
      <td class="muted">${esc(aGate)}</td>
      <td class="muted">${esc(bGate)}</td>
      <td class="num">${aTokens == null ? '<span class="muted">—</span>' : num(aTokens)}</td>
      <td class="num">${bTokens == null ? '<span class="muted">—</span>' : num(bTokens)}</td>
      <td class="num">${deltaBadge(dTokens, dTokensPct, true)}</td>
      <td class="num">${aSec == null ? '<span class="muted">—</span>' : Number(aSec).toFixed(1)}</td>
      <td class="num">${bSec == null ? '<span class="muted">—</span>' : Number(bSec).toFixed(1)}</td>
      <td class="num">${deltaBadge(dSec, dSecPct, true)}</td>
      <td class="num">${aAtt == null ? '<span class="muted">—</span>' : aAtt}</td>
      <td class="num">${bAtt == null ? '<span class="muted">—</span>' : bAtt}</td>
      <td class="num">${deltaBadge(dAtt, dAttPct, true)}</td>
    </tr>`;
  }).join("")}
  </tbody></table>`;
}

function renderCompareTrace(trace) {
  const body = $("#c-trace-body");
  const a = trace.a || {};
  const b = trace.b || {};
  const aCov = a.coverage == null ? "—" : `${Math.round(a.coverage * 100)}%`;
  const bCov = b.coverage == null ? "—" : `${Math.round(b.coverage * 100)}%`;
  const dCov = trace.delta_coverage;
  const dCovPct = trace.delta_coverage_pct;
  const dCovered = trace.delta_covered;
  const dCoveredPct = trace.delta_covered_pct;
  const dTotal = trace.delta_total;
  const dTotalPct = trace.delta_total_pct;
  body.innerHTML = `
    <div class="cover trace-cover">
      <div class="muted fs-11 mb-4">покрытие REQ</div>
      <div class="trace-row">
        <div><div class="muted fs-11">A</div><div class="big">${esc(aCov)}</div></div>
        <div class="bar"><span data-pct="${a.coverage ? (a.coverage * 100) : 0}"></span></div>
        <div><div class="muted fs-11">B</div><div class="big">${esc(bCov)}</div></div>
        <div class="muted fs-12">${deltaBadge(dCov == null ? null : Math.round(dCov * 1000) / 10, dCovPct)}</div>
      </div>
      <div class="muted mt-4">${esc(a.covered || 0)} из ${esc(a.total || 0)} → ${esc(b.covered || 0)} из ${esc(b.total || 0)} ${deltaBadge(dCovered, dCoveredPct)} · всего ${deltaBadge(dTotal, dTotalPct)}</div>
    </div>
    <div class="muted fs-11 mb-8">непокрытые A: ${(a.uncovered || []).map((r) => `<span class="tag err">${esc(r)}</span>`).join(" ") || "—"}</div>
    <div class="muted fs-11">непокрытые B: ${(b.uncovered || []).map((r) => `<span class="tag err">${esc(r)}</span>`).join(" ") || "—"}</div>
  `;
  applyDataStyles(body);
}

// ---------------- compare timeseries ----------------
let compareTsEtag = null;
let compareTsReqId = 0;
let lastCompareTs = null;

async function loadCompareTimeseries() {
  const reqId = ++compareTsReqId;
  try {
    const headers = {};
    if (compareTsEtag) headers["If-None-Match"] = compareTsEtag;
    const params = new URLSearchParams(location.search);
    const bucket = params.get("bucket") || "stage";
    const url = `/api/compare/timeseries?a=${encodeURIComponent(compareIdA)}&b=${encodeURIComponent(compareIdB)}` +
      `&metrics=tokens,seconds,usd,api_calls&bucket=${encodeURIComponent(bucket)}`;
    const res = await fetch(url, { headers });
    if (reqId !== compareTsReqId) return;
    if (res.status === 304) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    compareTsEtag = res.headers.get("ETag");
    const data = await res.json();
    if (reqId !== compareTsReqId) return;
    renderCompareTimeseries(data);
  } catch (err) {
    if (reqId !== compareTsReqId) return;
    $("#c-ts-body").innerHTML = `<div class="errbox">Не удалось загрузить time-series: ${esc(err.message)}</div>`;
  }
}

function renderCompareTimeseries(data) {
  lastCompareTs = data;
  const body = $("#c-ts-body");
  if (!data || !data.a || !data.b) {
    body.innerHTML = '<div class="empty">time-series данных нет</div>';
    return;
  }
  const metrics = TS_METRICS;
  const bucket = data.bucket || "stage";
  const params = new URLSearchParams(location.search);
  let currentMetric = params.get("ts") || metrics[0];
  if (!metrics.includes(currentMetric)) currentMetric = metrics[0];

  const pick = (run) => (run.points || []).filter(p => p.metric === currentMetric);
  const series = [
    { name: data.a.run_id, points: pick(data.a), color: CMP_SERIES_COLORS[0] },
    { name: data.b.run_id, points: pick(data.b), color: CMP_SERIES_COLORS[1] },
  ];
  const total = series[0].points.length + series[1].points.length;

  const tabsHtml = TS_METRICS.map(m => `
    <button class="btn flex-1${m === currentMetric ? " primary" : ""}" data-cmp-ts-metric="${esc(m)}">${esc(TS_METRIC_LABELS[m] || m)}</button>
  `).join("");
  const buckets = ["stage", "event", "minute"];
  const bucketHtml = buckets.map(b => `
    <option value="${b}"${b === bucket ? " selected" : ""}>${b}</option>
  `).join("");
  const legendHtml = series.map(s =>
    `<span class="muted legend-item"><span data-color="${esc(s.color)}">■</span> ${esc(s.name)}</span>`
  ).join(" · ");

  body.innerHTML = `
    <div class="ts-row">
      <div class="ts-tabs">${tabsHtml}</div>
      <div class="ts-bucket-row">
        <span class="muted fs-11">Bucket:</span>
        <select id="c-ts-bucket" class="input ts-bucket-select">${bucketHtml}</select>
      </div>
    </div>
    <div class="legend-row">${legendHtml}</div>
    <canvas id="c-ts-chart" width="600" height="220"></canvas>
    ${total === 0 ? '<div class="empty mt-8">нет точек для этой метрики/bucket</div>' : ""}
  `;
  applyDataStyles(body);

  const canvas = document.getElementById("c-ts-chart");
  if (canvas && total > 0) drawChart(canvas, series, currentMetric);

  for (const btn of body.querySelectorAll("[data-cmp-ts-metric]")) {
    btn.addEventListener("click", () => {
      const params = new URLSearchParams(location.search);
      params.set("ts", btn.dataset.cmpTsMetric);
      history.replaceState(null, "", "?" + params.toString());
      renderCompareTimeseries(data);
    });
  }
  const bucketSelect = body.querySelector("#c-ts-bucket");
  if (bucketSelect) {
    bucketSelect.addEventListener("change", () => {
      const params = new URLSearchParams(location.search);
      params.set("bucket", bucketSelect.value);
      history.replaceState(null, "", "?" + params.toString());
      compareTsEtag = null;
      loadCompareTimeseries();  // the bucket is aggregated server-side
    });
  }
}

// ---------------- compare artifacts --------------------
const ARTIFACT_NAMES = ["spec", "acceptance", "plan"];
let compareArtifactsEtag = null;
let compareArtifactsReqId = 0;
let compareArtifactsName = "spec";

async function loadCompareArtifacts() {
  const reqId = ++compareArtifactsReqId;
  try {
    const headers = {};
    if (compareArtifactsEtag) headers["If-None-Match"] = compareArtifactsEtag;
    const params = new URLSearchParams(location.search);
    const name = params.get("artifact") || "spec";
    compareArtifactsName = name;
    const url = `/api/compare/artifact?a=${encodeURIComponent(compareIdA)}&b=${encodeURIComponent(compareIdB)}&name=${encodeURIComponent(name)}`;
    const res = await fetch(url, { headers });
    if (reqId !== compareArtifactsReqId) return;
    if (res.status === 304) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    compareArtifactsEtag = res.headers.get("ETag");
    const data = await res.json();
    if (reqId !== compareArtifactsReqId) return;
    renderCompareArtifacts(data);
  } catch (err) {
    if (reqId !== compareArtifactsReqId) return;
    $("#c-artifacts-body").innerHTML = `<div class="errbox">Не удалось загрузить дифф артефактов: ${esc(err.message)}</div>`;
  }
}

function renderCompareArtifacts(data) {
  const body = $("#c-artifacts-body");
  if (!data || !data.rows) {
    body.innerHTML = '<div class="empty">дифф недоступен</div>';
    return;
  }
  const name = data.name || compareArtifactsName;
  const a = data.a || { run_id: compareIdA, present: false, lines: null };
  const b = data.b || { run_id: compareIdB, present: false, lines: null };
  const rows = data.rows || [];

  // Build artifact selector tabs
  const tabsHtml = ARTIFACT_NAMES.map(n => `
    <button class="btn flex-1${n === name ? " primary" : ""}" data-cmp-artifact="${n}">${n}</button>
  `).join("");

  // Build diff rows
  let rowsHtml = "";
  for (const row of rows) {
    const tag = row.tag;
    const left = row.left == null ? "" : esc(row.left);
    const right = row.right == null ? "" : esc(row.right);
    if (tag === "equal") {
      rowsHtml += `<tr class="diff-equal"><td class="mono">${left}</td><td class="mono">${right}</td></tr>`;
    } else if (tag === "delete") {
      rowsHtml += `<tr class="diff-delete"><td class="mono">${left}</td><td class="muted">—</td></tr>`;
    } else if (tag === "insert") {
      rowsHtml += `<tr class="diff-insert"><td class="muted">—</td><td class="mono">${right}</td></tr>`;
    } else if (tag === "replace") {
      rowsHtml += `<tr class="diff-replace"><td class="mono">${left}</td><td class="mono">${right}</td></tr>`;
    }
  }

  // Missing artifact message
  const aMissing = !a.present ? `<div class="warnbox">A (${esc(a.run_id)}): артефакт не создан</div>` : "";
  const bMissing = !b.present ? `<div class="warnbox">B (${esc(b.run_id)}): артефакт не создан</div>` : "";

  body.innerHTML = `
    <div class="ts-row">
      <div class="ts-tabs">${tabsHtml}</div>
    </div>
    ${aMissing}${bMissing}
    <div class="scroll-x">
      <table class="diff-table">
        <thead>
          <tr>
            <th class="col-half">A: ${esc(a.run_id)}</th>
            <th class="col-half">B: ${esc(b.run_id)}</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
    ${rows.length === 0 ? '<div class="empty mt-8">артефакты идентичны</div>' : ""}
  `;

  // Wire tabs
  for (const btn of body.querySelectorAll("[data-cmp-artifact]")) {
    btn.addEventListener("click", () => {
      const params = new URLSearchParams(location.search);
      params.set("artifact", btn.dataset.cmpArtifact);
      history.replaceState(null, "", "?" + params.toString());
      compareArtifactsEtag = null;
      loadCompareArtifacts();
    });
  }
}

// ---------------- boot ----------------
function boot() {
  applyTheme();
  const params = new URLSearchParams(location.search);
  runId = params.get("run");
  const compare = params.get("compare");
  if (compare) {
    const [a, b] = compare.split(",");
    if (a && b) {
      compareIdA = a;
      compareIdB = b;
      $("#view-compare").hidden = false;
      compareWiring();
      loadCompare();
      loadCompareArtifacts();
      loadCompareTimeseries();
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible" && !comparePaused) {
          loadCompare();
          loadCompareArtifacts();
          loadCompareTimeseries();
        }
      });
      return;
    }
  }
  if (!runId) {
    $("#view-runs").hidden = false;
    runsWiring();
    const rq = $("#runs-q");
    if (rq) rq.addEventListener("input", () => {
      const p = new URLSearchParams(location.search);
      p.set("q", rq.value || "");
      history.replaceState(null, "", "?" + p.toString());
      if (runsData) renderRuns(runsData);
    });
    loadRuns();
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") loadRuns();
    });
    return;
  }
  $("#view-run").hidden = false;
  const stored = readStored(STORAGE_KEY);
  if (stored) {
    layout = stored;
  } else {
    const preset = params.get("preset");
    layout = presetLayout(PRESETS[preset] ? preset : "operator");
    writeStored(STORAGE_KEY);
  }
  applyLayout();
  editionWiring();
  panelWiring();
  buildCatalog();
  poll();
  startEventStream();
  ticker = setInterval(tick, 1000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      if (eventSource) { eventSource.close(); eventSource = null; }
    } else if (document.visibilityState === "visible" && !paused) {
      startEventStream();
      poll();
    }
  });
}

// ---------------- drawer wiring ----------------
let lastFocused = null;
let drawerReqId = 0;
function openDrawer(title, html) {
  const drawer = $("#drawer");
  const overlay = $("#drawer-overlay");
  const body = $("#drawer-body");
  const titleEl = $("#drawer-title");
  if (!drawer || !overlay || !body) return;
  const wasHidden = drawer.hidden;
  if (wasHidden) lastFocused = document.activeElement;
  titleEl.textContent = title;
  body.innerHTML = html;
  drawer.hidden = false;
  overlay.hidden = false;
  document.body.style.overflow = "hidden";
  if (wasHidden) {
    const closeBtn = $("#drawer-close");
    if (closeBtn) closeBtn.focus();
  }
}
function closeDrawer() {
  const drawer = $("#drawer");
  const overlay = $("#drawer-overlay");
  if (!drawer || !overlay) return;
  drawerReqId++;
  drawer.hidden = true;
  overlay.hidden = true;
  document.body.style.overflow = "";
  if (lastFocused && typeof lastFocused.focus === "function") lastFocused.focus();
  lastFocused = null;
  const params = new URLSearchParams(location.search);
  params.delete("event");
  const qs = params.toString();
  history.replaceState(null, "", qs ? ("?" + qs) : location.pathname);
}

function escHtml(s) { return esc(s == null ? "" : String(s)); }

async function showDrawerStage(stageId) {
  drawerReqId++;
  const stage = (payload && payload.stages) ? payload.stages.find((s) => s.id === stageId) : null;
  if (!stage) { toast("стадию не удалось найти", true); return; }
  const stageTasks = payload && payload.tasks ? payload.tasks.filter((t) => t.stage === stageId) : [];
  const gateHtml = stage.gate
    ? `<h3>Гейт</h3>
       <div class="kv"><span class="k">гейт</span><span class="v">${escHtml(stage.gate)}</span></div>
       <div class="kv"><span class="k">статус</span><span class="v">${escHtml(stage.gate_status || "—")}</span></div>
       <div class="kv"><span class="k">кто принял</span><span class="v">${escHtml(stage.gate_decided_by || "—")}</span></div>
       <div class="kv"><span class="k">когда</span><span class="v">${escHtml(stage.gate_decided_at || "—")}</span></div>` : "";
  const evidenceHtml = stage.gate_evidence ? `<h3>Evidence гейта</h3><div class="evidence">${escHtml(Array.isArray(stage.gate_evidence) ? stage.gate_evidence.join("\n") : stage.gate_evidence)}</div>` : "";
  const attemptsHtml = `<div class="kv"><span class="k">попытки</span><span class="v">${stage.attempts}/${stage.max_attempts || "—"}</span></div>`;
  const tasksHtml = stageTasks.length
    ? `<h3>Задачи стадии (${stageTasks.length})</h3><table><thead><tr><th>Задача</th><th>Статус</th><th>Попытки</th><th>Отказы</th></tr></thead><tbody>
      ${stageTasks.map((t) => `<tr class="drawer-link" data-task="${escHtml(t.task_id)}"><td class="mono">${escHtml(t.task_id)}</td>
        <td>${escHtml(t.status || "—")}</td><td class="num">${escHtml(t.attempts || 0)}</td><td>${escHtml((t.reject_reasons || []).length ? t.reject_reasons.join("; ") : "—")}</td></tr>`).join("")}
      </tbody></table>` : "";
  openDrawer(`Стадия ${stageId}`, `
    <div class="kv"><span class="k">id</span><span class="v">${escHtml(stage.id)}</span></div>
    <div class="kv"><span class="k">заголовок</span><span class="v">${escHtml(stage.title || "—")}</span></div>
    <div class="kv"><span class="k">статус</span><span class="v">${escHtml(stage.status || "—")}</span></div>
    ${attemptsHtml}${gateHtml}${evidenceHtml}${tasksHtml}
  `);
  const drawer = $("#drawer");
  for (const tr of drawer.querySelectorAll("tr.drawer-link")) {
    tr.addEventListener("click", () => showDrawerTask(tr.dataset.task));
  }
}

async function showDrawerTask(taskId) {
  drawerReqId++;
  const task = (payload && payload.tasks) ? payload.tasks.find((t) => t.task_id === taskId) : null;
  if (!task) { toast("задачу не удалось найти", true); return; }
  const artifactsHtml = (task.artifacts || []).length
    ? `<h3>Артефакты (${task.artifacts.length})</h3><ul class="tag-row">
      ${task.artifacts.map((a) => `<li class="tag">${escHtml(a)}</li>`).join("")}
    </ul>` : "<p class=\"drawer-empty\">артефактов нет</p>";
  const reasonsHtml = (task.reject_reasons || []).length
    ? `<h3>Отказы</h3><div class="tag-row">
      ${task.reject_reasons.map((r) => `<div class="tag err">${escHtml(r)}</div>`).join("")}
    </div>` : "<p class=\"drawer-empty\">отказов нет</p>";
  openDrawer(`Задача ${taskId}`, `
    <div class="kv"><span class="k">id</span><span class="v">${escHtml(task.task_id)}</span></div>
    <div class="kv"><span class="k">стадия</span><span class="v">${escHtml(task.stage || "—")}</span></div>
    <div class="kv"><span class="k">владелец</span><span class="v">${escHtml(task.owner || "—")}</span></div>
    <div class="kv"><span class="k">статус</span><span class="v">${escHtml(task.status || "—")}</span></div>
    <div class="kv"><span class="k">попытки</span><span class="v">${escHtml(task.attempts || 0)}</span></div>
    <div class="kv"><span class="k">lease</span><span class="v">${escHtml(task.lease || "—")}</span></div>
    <div class="kv"><span class="k">REQ</span><span class="v">${escHtml((task.reqs || []).join(", ") || "—")}</span></div>
    <div class="kv"><span class="k">разрешенные файлы</span><span class="v">${escHtml((task.allowed_files || []).join("\n") || "—")}</span></div>
    ${artifactsHtml}${reasonsHtml}
  `);
}

async function showDrawerEvent(seq) {
  if (!Number.isInteger(seq) || seq < 1) {
    openDrawer("Событие", '<div class="errbox">некорректный номер события</div>');
    toast("некорректный номер события", true);
    return;
  }
  const reqId = ++drawerReqId;
  openDrawer(`Событие #${seq}`, '<div class="muted drawer-loading">загружаю…</div>');
  try {
    const activeRunId = (payload && payload.run_id) || runId;
    if (!activeRunId) throw new Error("прогон не выбран");
    const res = await fetch(`/api/runs/${encodeURIComponent(activeRunId)}/events/${seq}`);
    if (reqId !== drawerReqId) return;
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || `HTTP ${res.status}`);
    }
    const ev = await res.json();
    if (reqId !== drawerReqId) return;
    const verdict = ev.verdict || {};
    const arts = ev.artifacts || [];
    const evidence = Array.isArray(verdict.evidence)
      ? verdict.evidence.join("\n")
      : (verdict.evidence == null ? "" : String(verdict.evidence));
    const evidenceHtml = evidence ? `<h3>Evidence</h3><div class="evidence">${escHtml(evidence)}</div>` : "";
    const artifactsHtml = arts.length
      ? `<h3>Артефакты (${arts.length})</h3><table><thead><tr><th>Путь</th><th>Байт</th><th>SHA-256</th></tr></thead><tbody>
      ${arts.map((a) => `<tr><td class="mono">${escHtml(a.path || "—")}</td>
        <td class="num">${escHtml(a.bytes || "—")}</td><td class="mono">${escHtml(a.sha256 || "—")}</td></tr>`).join("")}
      </tbody></table>` : "<p class=\"drawer-empty\">артефактов нет</p>";
    openDrawer(`Событие #${seq}`, `
      <div class="kv"><span class="k">seq</span><span class="v">${escHtml(ev.seq)}</span></div>
      <div class="kv"><span class="k">event_id</span><span class="v mono">${escHtml(ev.event_id || "—")}</span></div>
      <div class="kv"><span class="k">время</span><span class="v">${escHtml(ev.timestamp_utc || "—")}</span></div>
      <div class="kv"><span class="k">стадия</span><span class="v mono">${escHtml(ev.stage || "—")}</span></div>
      <div class="kv"><span class="k">задача</span><span class="v mono">${escHtml(ev.task_id || "—")}</span></div>
      <div class="kv"><span class="k">роль</span><span class="v mono">${escHtml(ev.role || "—")}</span></div>
      <div class="kv"><span class="k">тип</span><span class="v mono">${escHtml(ev.event_type)}</span></div>
      <div class="kv"><span class="k">действие</span><span class="v">${escHtml(ev.action || "—")}</span></div>
      <div class="kv"><span class="k">why</span><span class="v">${escHtml(ev.why || "—")}</span></div>
      <div class="kv"><span class="k">for_what</span><span class="v">${escHtml(ev.for_what || "—")}</span></div>
      <div class="kv"><span class="k">вердикт</span><span class="v">${escHtml(verdict.status || "—")}</span></div>
      <div class="kv"><span class="k">кто верифицировал</span><span class="v">${escHtml(verdict.verified_by || "—")}</span></div>
      <div class="kv"><span class="k">код причины</span><span class="v mono">${escHtml(verdict.reason_code || "—")}</span></div>
      ${evidenceHtml}
      <div class="kv"><span class="k">хэш</span><span class="v mono">${escHtml(ev.hash || "—")}</span></div>
      <div class="kv"><span class="k">prev_hash</span><span class="v mono">${escHtml(ev.prev_hash || "—")}</span></div>
      ${artifactsHtml}
    `);
  } catch (err) {
    if (reqId !== drawerReqId) return;
    openDrawer(`Событие #${seq}`, `<div class="errbox">событие не загрузилось: ${escHtml(err.message)}</div>`);
    toast("событие не загрузилось: " + err.message, true);
  }
}

// ---------------- keyboard shortcuts ----------------
let gPressedAt = 0;
function currentJournalScroll() {
  const panel = panelNode("p7");
  return panel ? panel.querySelector(".p7-scroll") : null;
}
function scrollJournalTo(index) {
  const sc = currentJournalScroll();
  if (!sc) return;
  const top = index * jRowH;
  if (top < sc.scrollTop) sc.scrollTop = top;
  else if (top + jRowH > sc.scrollTop + sc.clientHeight) sc.scrollTop = top + jRowH - sc.clientHeight;
}
function journalStep(delta) {
  if (!jRows.length) return;
  let idx = jRows.findIndex((e) => e.seq === jSel);
  idx = idx < 0 ? (delta > 0 ? 0 : jRows.length - 1) : clamp(idx + delta, 0, jRows.length - 1);
  jSel = jRows[idx].seq;
  scrollJournalTo(idx);
  renderJournalWindow();
  scrollSelectedIntoView();
}
// Точная поправка по реальному DOM: высоты строк гуляют, расчёт по jRowH — нет.
function scrollSelectedIntoView() {
  const sc = currentJournalScroll();
  const el = sc && sc.querySelector(".journal-row.sel");
  if (!el) return;
  const scBox = sc.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  if (r.top < scBox.top) sc.scrollTop -= scBox.top - r.top;
  else if (r.bottom > scBox.bottom) sc.scrollTop += r.bottom - scBox.bottom;
}
function journalJump(toLast) {
  if (!jRows.length) return;
  const idx = toLast ? jRows.length - 1 : 0;
  jSel = jRows[idx].seq;
  const sc = currentJournalScroll();
  if (sc) sc.scrollTop = toLast ? jRows.length * jRowH : 0;
  renderJournalWindow();
  scrollSelectedIntoView();
}
function runsStep(delta) {
  const rows = Array.from(document.querySelectorAll("#runs-body tbody tr"));
  if (!rows.length) return;
  let idx = rows.findIndex((r) => r.dataset.run === runSel);
  idx = idx < 0 ? (delta > 0 ? 0 : rows.length - 1) : clamp(idx + delta, 0, rows.length - 1);
  runSel = rows[idx].dataset.run;
  for (const r of rows) r.classList.toggle("sel", r.dataset.run === runSel);
  rows[idx].scrollIntoView({ block: "nearest" });
}
function toggleHelp(show) {
  const help = $("#help");
  if (!help) return;
  help.hidden = show == null ? !help.hidden : !show;
}
document.addEventListener("keydown", (ev) => {
  const field = ev.target && ev.target.closest ? ev.target.closest("input,select,textarea,[contenteditable]") : null;
  if (ev.key === "Escape") {
    const help = $("#help");
    if (help && !help.hidden) { toggleHelp(false); return; }
    const drawer = $("#drawer");
    if (drawer && !drawer.hidden) { closeDrawer(); return; }
    if (field) { field.blur(); return; }
    if (jSel !== null) { jSel = null; renderJournalWindow(); }
    if (runSel !== null) {
      runSel = null;
      for (const r of document.querySelectorAll("#runs-body tbody tr.sel")) r.classList.remove("sel");
    }
    return;
  }
  if (field || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const onRun = !$("#view-run").hidden;
  const onRuns = !$("#view-runs").hidden;
  if (ev.key === "?") { toggleHelp(); return; }
  if (ev.key === "/") {
    const input = onRun ? $("#p7-filter-text") : onRuns ? $("#runs-q") : null;
    if (input) { ev.preventDefault(); input.focus(); input.select(); }
    return;
  }
  if (ev.key === "j" || ev.key === "k") {
    if (onRun) { ev.preventDefault(); journalStep(ev.key === "j" ? 1 : -1); }
    else if (onRuns) { ev.preventDefault(); runsStep(ev.key === "j" ? 1 : -1); }
    return;
  }
  if (ev.key === "Enter") {
    if (onRun && jSel != null) { ev.preventDefault(); showDrawerEvent(jSel); }
    else if (onRuns && runSel) { ev.preventDefault(); location.search = `?run=${encodeURIComponent(runSel)}`; }
    return;
  }
  if (ev.key === "g") {
    const now = Date.now();
    if (now - gPressedAt < 500 && onRun) journalJump(false);
    gPressedAt = now;
    return;
  }
  if (ev.key === "G") { if (onRun) journalJump(true); return; }
  if (ev.key === "r") {
    if (onRun) { etag = null; poll(); }
    else if (onRuns) { runsEtag = null; loadRuns(); }
  }
});

// #view-compare and the drawer markup live after this script in the document,
// so boot has to wait for the parser to reach them.
document.addEventListener("DOMContentLoaded", () => {
  boot();
  // Drawer wiring: overlay and close button must be bound after markup exists.
  const overlayEl = $("#drawer-overlay");
  if (overlayEl) overlayEl.addEventListener("click", closeDrawer);
  const closeBtn = $("#drawer-close");
  if (closeBtn) closeBtn.addEventListener("click", closeDrawer);
  const help = $("#help");
  if (help) help.addEventListener("click", (ev) => { if (ev.target === help) help.hidden = true; });
});