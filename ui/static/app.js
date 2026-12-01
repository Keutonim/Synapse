/* Synapse SPA — explorer shell over the stdlib UI server.
   Backend contract is unchanged: /api/search, /api/node, /api/neighbors, /api/graph, /api/stats.
   Visual language: dark dev-tool shell, graph-first, mono accents. */
"use strict";

/* ---------------------------------------------------------------- data model */

const TYPES = [
  { key: "Pattern",   ru: "Паттерн",    ns: "pat",   color: "#f59e0b" },
  { key: "Tech",      ru: "Технология", ns: "tech",  color: "#10b981" },
  { key: "Component", ru: "Компонент",  ns: "comp",  color: "#14b8a6" },
  { key: "Project",   ru: "Проект",     ns: "proj",  color: "#6366f1" },
  { key: "Server",    ru: "Сервер",     ns: "srv",   color: "#3b82f6" },
  { key: "Dossier",   ru: "Досье",      ns: "dos",   color: "#ec4899" },
  { key: "Finding",   ru: "Находка",    ns: "find",  color: "#ef4444" },
  { key: "Asset",     ru: "Актив",      ns: "asset", color: "#22d3ee" },
  { key: "Runbook",   ru: "Runbook",    ns: "rb",    color: "#6b7280" },
];
const TYPE_BY_KEY = Object.fromEntries(TYPES.map((t) => [t.key, t]));
const NS_TO_TYPE = Object.fromEntries(TYPES.map((t) => [t.ns, t.key]));

const PROP_RU = {
  kind: "Вид", problem: "Проблема", solution: "Решение", caveats: "Оговорки",
  steps: "Шаги", path: "Путь", domain: "Домен", owner: "Владелец",
  status: "Статус", source: "Источник", tags: "Теги", version: "Версия",
  stack: "Стек", url: "Адрес", note: "Заметка",
};

const API = {
  search: (q) => `/api/search?q=${encodeURIComponent(q)}`,
  node: (id) => `/api/node?id=${encodeURIComponent(id)}`,
  neighbors: (id, depth) => `/api/neighbors?id=${encodeURIComponent(id)}&depth=${depth}`,
  graph: () => `/api/graph`,
  stats: () => `/api/stats`,
};

/* ---------------------------------------------------------------- helpers */

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmt(n) {
  return typeof n === "number" && isFinite(n) ? n.toLocaleString("ru-RU") : "—";
}

function rgba(hex, a) {
  const h = hex.replace("#", "");
  const v = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
  const n = parseInt(v, 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

function nsOf(id) { return String(id ?? "").split(":")[0] || ""; }

function typeOfId(id) { return NS_TO_TYPE[nsOf(id)] || null; }

function typeColor(type, id) {
  const t = TYPE_BY_KEY[type] || TYPE_BY_KEY[typeOfId(id)] || null;
  return t ? t.color : "#6b7280";
}

function typeLabel(type, id) {
  const t = TYPE_BY_KEY[type] || TYPE_BY_KEY[typeOfId(id)] || null;
  return t ? t.ru : "Узел";
}

function chipHtml(id, type) {
  const ns = nsOf(id);
  const c = typeColor(type, id);
  return `<span class="ns-chip" style="--c:${c};--c-soft:${rgba(c, 0.14)}">${esc(ns || "node")}</span>`;
}

function el(tag, cls, html) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html != null) n.innerHTML = html;
  return n;
}

/* ---------------------------------------------------------------- state */

const state = {
  depth: 1,                           // 1 | 2 | "all"
  enabled: new Set(TYPES.map((t) => t.key)),
  results: [],
  query: "",
  selected: null,
  searchToken: 0,
  busy: false,
};

let cy = null;

/* ---------------------------------------------------------------- cytoscape */

const CY_STYLE = [
  {
    selector: "node",
    style: {
      "background-color": (e) => typeColor(e.data("type"), e.data("id")),
      "width": 9, "height": 9,
      "border-width": 1, "border-color": "#0a0a10",
      "label": "",
      "font-family": "JetBrains Mono, Cascadia Mono, Consolas, monospace",
      "font-size": 10, "font-weight": 500,
      "color": "#8888a0",
      "text-valign": "bottom", "text-halign": "center", "text-margin-y": 9,
      "text-max-width": "180px", "text-wrap": "ellipsis",
      "text-background-opacity": 0,
    },
  },
  {
    selector: "node.lab",
    style: {
      "label": (e) => e.data("label") || "",
      "color": "#8888a0",
    },
  },
  {
    selector: "node.nbr",
    style: {
      "label": (e) => e.data("label") || "",
      "color": "#e4e4ed",
      "width": 10, "height": 10,
      "text-background-color": "#12121c",
      "text-background-opacity": 1,
      "text-background-padding": 4,
      "text-background-shape": "roundrectangle",
      "text-border-width": 1,
      "text-border-color": (e) => typeColor(e.data("type"), e.data("id")),
    },
  },
  {
    selector: "node.sel",
    style: {
      "label": (e) => e.data("label") || "",
      "color": "#f5f5f7",
      "width": 13, "height": 13,
      "border-width": 2, "border-color": "#7c3aed",
      "text-background-color": "#12121c",
      "text-background-opacity": 1,
      "text-background-padding": 5,
      "text-background-shape": "roundrectangle",
      "text-border-width": 2, "text-border-color": "#7c3aed",
    },
  },
  {
    selector: "edge",
    style: {
      "width": 1, "line-color": "#2a2a3a", "curve-style": "bezier",
      "target-arrow-shape": "triangle", "target-arrow-color": "#2a2a3a",
      "arrow-scale": 0.8,
      "label": "", "font-size": 9, "color": "#5a5a70",
      "text-rotation": "autorotate", "text-background-opacity": 0,
    },
  },
  {
    selector: "edge.sel",
    style: { "width": 1.4, "line-color": "#3d3d52", "target-arrow-color": "#3d3d52" },
  },
];

function initCy() {
  cy = cytoscape({
    container: $("cy"),
    minZoom: 0.04,
    maxZoom: 4,
    style: CY_STYLE,
  });
  cy.on("tap", "node", (ev) => onCanvasNodeTap(ev.target.data("id")));
}

function labelOf(n) {
  const name = (n && n.name) || "";
  return name.length > 26 ? name.slice(0, 25) + "…" : name || String(n.id || "");
}

function mergeGraph(data) {
  if (!data) return;
  cy.batch(() => {
    for (const n of data.nodes || []) {
      if (!n || !n.id) continue;
      const id = String(n.id);
      const type = n.type || typeOfId(id) || "Runbook";
      const existing = cy.getElementById(id);
      if (existing.length) {
        existing.data("label", labelOf(n));
        continue;
      }
      cy.add({
        group: "nodes",
        data: { id, label: labelOf(n), type, name: n.name || "", summary: n.summary || "" },
      });
    }
    for (const e of data.edges || []) {
      if (!e || !e.src || !e.dst) continue;
      const id = `${e.src}|${e.type}|${e.dst}`;
      if (cy.getElementById(id).length) continue;
      if (!cy.getElementById(e.src).length || !cy.getElementById(e.dst).length) continue;
      cy.add({ group: "edges", data: { id, source: e.src, target: e.dst, rel: e.type } });
    }
  });
}

function nextFrame() {
  return new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
}

// Deterministic hub-and-spoke placement for small neighbourhoods: a force layout
// collapses tiny graphs into a blob and makes the labels unreadable.
function layoutHub(centerId) {
  const center = centerId ? cy.getElementById(centerId) : null;
  const centerKey = center && center.length ? center.id() : null;
  const others = cy.nodes().filter((n) => n.id() !== centerKey);
  if (center && center.length) center.position({ x: 0, y: 0 });
  const R = 170;
  others.forEach((n, i) => {
    const a = (i / Math.max(1, others.length)) * Math.PI * 2 - Math.PI / 2;
    n.position({ x: Math.cos(a) * R, y: Math.sin(a) * R });
  });
  cy.fit(undefined, 72);
}

async function layoutGraph(centerId) {
  // let the busy state paint before a long synchronous layout blocks the thread
  await nextFrame();
  // labels are applied before the fit, so the camera accounts for their width
  applyLabelBudget(centerId);
  const count = cy.nodes().length;
  const dense = count > 400;
  const tiny = count <= 30;
  if (tiny) {
    layoutHub(centerId);
  } else {
    cy.layout({
      name: "cose",
      animate: false,
      fit: true,
      padding: 64,
      nodeRepulsion: dense ? 8000 : 9000,
      idealEdgeLength: dense ? 80 : 150,
      edgeElasticity: dense ? 100 : 300,
      nodeOverlap: 18,
      gravity: dense ? 0.35 : 0.2,
      numIter: dense ? 120 : 1500,
    }).run();
  }
  // cytoscape scales labels with the zoom, so a tight fit would blow them up
  const z = Math.min(cy.zoom(), 1.25);
  if (z < cy.zoom()) {
    cy.zoom({ level: z, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
  }
  if (centerId) focusNode(centerId);
}

function applyLabelBudget(focusId) {
  // label budget: a dense canvas shows names only for the most connected nodes
  const total = cy.nodes().length;
  const budget = total <= 30 ? total : total <= 120 ? 18 : 24;
  cy.nodes().removeClass("lab nbr sel");
  cy.edges().removeClass("sel");
  cy.nodes().sort((a, b) => b.degree() - a.degree()).slice(0, budget).addClass("lab");
  if (!focusId) return;
  const t = cy.getElementById(focusId);
  if (!t.length) return;
  t.addClass("sel lab");
  t.connectedEdges().addClass("sel");
  t.neighborhood("node").addClass("lab nbr");
}

function selectInGraph(id) {
  state.selected = id;
  applyLabelBudget(id);
}

function focusNode(id) {
  const t = cy.getElementById(id);
  if (!t.length) return;
  const zoom = Math.min(Math.max(cy.zoom(), 0.8), 1.25);
  cy.animate({
    center: { eles: t },
    zoom: zoom,
    duration: 220,
    easing: "ease-out",
  });
}

function applyTypeFilter() {
  if (!cy) return;
  cy.batch(() => {
    cy.nodes().forEach((n) => {
      const on = state.enabled.has(n.data("type"));
      n.style("display", on ? "element" : "none");
      if (!on) n.removeClass("nbr");
    });
  });
  updateTypeCounts();
}

function updateTypeCounts() {
  const counts = {};
  if (cy) cy.nodes().forEach((n) => { counts[n.data("type")] = (counts[n.data("type")] || 0) + 1; });
  document.querySelectorAll("#typelist .type-btn").forEach((b) => {
    const c = counts[b.dataset.type];
    b.querySelector(".type-count").textContent = c ? fmt(c) : "—";
  });
}

/* ---------------------------------------------------------------- api */

async function api(path) {
  const r = await fetch(path, { headers: { Accept: "application/json" } });
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    try { const j = await r.json(); msg = j.error || msg; } catch (_) { /* keep status */ }
    const e = new Error(msg);
    e.status = r.status;
    throw e;
  }
  return r.json();
}

function errText(e) {
  if (e.status === 503) return "Хранилище недоступно — проверьте, что SurrealDB и Neo4j запущены";
  if (e.status === 502) return `Ошибка хранилища: ${e.message}`;
  if (e.status === 404) return "Узел не найден в базе";
  if (e.status === 400) return e.message;
  return e.message || "Неизвестная ошибка";
}

/* ---------------------------------------------------------------- chrome state */

function setStatus(kind, text) {
  $("status-dot").dataset.state = kind;
  $("status-text").textContent = text;
}

function setNote(html, kind) {
  const n = $("search-note");
  n.className = "panel-note" + (kind ? " is-" + kind : "");
  n.innerHTML = html || "";
}

function setBusy(on, label) {
  state.busy = on;
  const box = $("canvas-status");
  box.hidden = !on;
  $("canvas-status-text").textContent = label || "Загрузка";
  if (on) setStatus("busy", label || "Загрузка");
  else setStatus("ready", "Готово");
}

function showBanner(text) {
  const b = $("canvas-banner");
  if (!text) { b.hidden = true; return; }
  $("canvas-banner-text").textContent = text;
  b.hidden = false;
}

function setMeta(text) {
  $("canvas-meta").textContent = text || "";
}

function setHasGraph(on) {
  $("canvas").classList.toggle("has-graph", !!on);
}

/* ---------------------------------------------------------------- search */

let searchTimer = null;

function onQueryInput() {
  clearTimeout(searchTimer);
  const q = $("q").value.trim();
  state.query = q;
  $("q-clear").hidden = !q;
  if (q.length < 3) {
    state.searchToken++;
    state.results = [];
    setNote("");
    renderResults();
    return;
  }
  searchTimer = setTimeout(() => runSearch(q), 320);
}

async function runSearch(q) {
  const token = ++state.searchToken;
  setNote("Поиск…");
  renderSkeleton();
  try {
    const data = await api(API.search(q));
    if (token !== state.searchToken) return;
    state.results = data.results || [];
    renderResults();
    const n = state.results.length;
    if (!n) {
      setNote("Ничего не нашлось");
    } else if (data.contains_fallback) {
      setNote(`Найдено: ${fmt(n)} · CONTAINS вместо BM25`, "warn");
    } else {
      setNote(`Найдено: ${fmt(n)}`);
    }
    $("results-count").textContent = n ? fmt(n) : "";
  } catch (e) {
    if (token !== state.searchToken) return;
    state.results = [];
    renderResults();
    setNote("Ошибка поиска", "error");
    renderError("Поиск не выполнен", errText(e));
  }
}

function renderSkeleton() {
  const box = $("results");
  box.innerHTML = "";
  for (let i = 0; i < 3; i++) {
    const s = el("div", "skeleton-row");
    s.innerHTML = '<div class="skeleton-bar" style="width:42%"></div><div class="skeleton-bar"></div><div class="skeleton-bar"></div>';
    box.appendChild(s);
  }
}

function renderError(title, text) {
  const box = $("results");
  box.innerHTML = "";
  const c = el("div", "error-card");
  c.innerHTML =
    `<div class="error-head"><svg class="ic" aria-hidden="true"><use href="#i-alert"/></svg><span>${esc(title)}</span></div>` +
    `<div class="error-text">${esc(text)}</div>`;
  box.appendChild(c);
}

function renderResults() {
  const box = $("results");
  box.innerHTML = "";
  const q = state.query;

  if (!state.results.length) {
    const wrap = el("div", "empty-state");
    if (!q) {
      wrap.innerHTML =
        '<svg class="ic ic-lg" aria-hidden="true"><use href="#i-search"/></svg>' +
        '<p>Введите запрос — например, «пример», «example» или «миграция».</p>';
    } else if (q.length < 3) {
      wrap.innerHTML =
        '<svg class="ic ic-lg" aria-hidden="true"><use href="#i-search"/></svg>' +
        '<p>Нужно минимум 3 символа.</p>';
    } else {
      wrap.innerHTML =
        '<svg class="ic ic-lg" aria-hidden="true"><use href="#i-search"/></svg>' +
        '<p>По этому запросу узлов нет. Попробуйте другую формулировку или загрузите весь граф.</p>';
    }
    box.appendChild(wrap);
    return;
  }

  for (const r of state.results) {
    const b = el("button", "res");
    b.type = "button";
    b.setAttribute("role", "option");
    b.setAttribute("aria-selected", "false");
    b.dataset.id = r.id;
    const scores = `ft ${Number(r.ft || 0).toFixed(3)} · vec ${Number(r.vec || 0).toFixed(3)}`;
    b.innerHTML =
      `<span class="res-top">${chipHtml(r.id, r.type)}<span class="res-name">${esc(r.name || r.id)}</span></span>` +
      (r.summary ? `<span class="res-text">${esc(String(r.summary).slice(0, 180))}</span>` : "") +
      `<span class="res-foot"><span class="res-meta">${esc(r.confidence || "")}</span>` +
      `<span class="res-meta">${esc(scores)}${r.contains ? " · contains" : ""}</span></span>` +
      `<span class="res-id">${esc(r.id)}</span>`;
    b.addEventListener("click", () => openNode(r.id));
    box.appendChild(b);
  }
}

/* ---------------------------------------------------------------- node detail */

function detailEmpty() {
  return (
    '<div class="detail-empty">' +
    '<svg class="ic ic-lg" aria-hidden="true"><use href="#i-branch"/></svg>' +
    "<p>Выберите узел в графе или в выдаче — здесь появятся его поля, связи и источники.</p></div>"
  );
}

function renderDetail(node, nb) {
  const box = $("detail");
  if (!node) { box.innerHTML = detailEmpty(); $("node-chip").hidden = true; return; }

  const key = node.key || node.id || "";
  const type = (node.labels || [])[0] || typeOfId(key);
  const c = typeColor(type, key);
  const ns = nsOf(key);

  const chip = $("node-chip");
  chip.hidden = false;
  chip.textContent = ns || "node";
  chip.style.setProperty("--c", c);
  chip.style.setProperty("--c-soft", rgba(c, 0.14));

  const fields = [];
  fields.push(["Идентификатор", `<span class="mono">${esc(key)}</span>`]);
  fields.push(["Тип", esc(typeLabel(type, key))]);
  if (node.confidence) fields.push(["Уверенность", esc(node.confidence)]);
  if (node.summary) fields.push(["Сводка", esc(node.summary)]);
  if (node.embedding_sha) {
    fields.push(["Отпечаток", `<span class="mono">${esc(String(node.embedding_sha).slice(0, 16))}…</span>`]);
  }

  const props = Object.entries(node.props || {}).filter(([k]) => k !== "name");
  const propHtml = props.map(([k, v]) => {
    const label = PROP_RU[k] || k;
    if (Array.isArray(v)) {
      return `<div class="prop"><div class="prop-label">${esc(label)}</div>` +
        `<ul class="prop-steps">${v.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
    }
    const isMono = typeof v === "string" && (v.includes("/") || v.includes("::") || /^[a-z0-9_.-]+$/.test(v));
    return `<div class="prop"><div class="prop-label">${esc(label)}</div>` +
      `<div class="prop-value${isMono ? " mono" : ""}">${esc(v)}</div></div>`;
  }).join("");

  // relations touching this node
  const nameById = new Map(((nb && nb.nodes) || []).map((n) => [n.id, n.name || n.id]));
  const rels = ((nb && nb.edges) || []).filter((e) => e.src === key || e.dst === key);
  const relHtml = rels.length
    ? '<ul class="rel-list">' + rels.map((e) => {
        const out = e.src === key;
        const other = out ? e.dst : e.src;
        return `<li><button class="rel" type="button" data-id="${esc(other)}">` +
          `<svg class="ic ic-sm rel-dir${out ? "" : " is-in"}" aria-hidden="true"><use href="#i-arrow-right"/></svg>` +
          `<span class="rel-type">${esc(e.type)}</span>` +
          `<span class="rel-target">${esc(nameById.get(other) || other)}</span></button></li>`;
      }).join("") + "</ul>"
    : '<p class="prop-value">Связей нет</p>';

  const ev = (node.evidence || []).map((e) => (typeof e === "string" ? e : e.src)).filter(Boolean);
  const evHtml = ev.length
    ? `<ul class="src-list">${ev.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>`
    : '<p class="prop-value">Источники не указаны</p>';

  box.innerHTML =
    `<div class="detail-head">${chipHtml(key, type)}<h3 class="detail-title">${esc(node.name || key)}</h3></div>` +
    `<dl class="detail-fields">${fields.map(([k, v]) =>
      `<div class="detail-field"><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("")}</dl>` +
    (propHtml ? `<section class="detail-section"><h3>Свойства</h3>${propHtml}</section>` : "") +
    `<section class="detail-section"><h3>Связи (${fmt(rels.length)})</h3>${relHtml}</section>` +
    `<section class="detail-section"><h3>Источники</h3>${evHtml}</section>`;

  box.querySelectorAll(".rel").forEach((b) =>
    b.addEventListener("click", () => openNode(b.dataset.id)));
}

/* ---------------------------------------------------------------- graph loading */

async function openNode(id) {
  if (state.busy) return;
  state.selected = id;
  markSelectedRow(id);
  if (state.depth === "all" && cy.getElementById(id).length) {
    selectInGraph(id);
    focusNode(id);
    await loadDetail(id);
    return;
  }
  setBusy(true, "Загрузка узла");
  showBanner(null);
  try {
    if (state.depth === 2) {
      const g = await api(API.neighbors(id, 2));
      cy.elements().remove();
      mergeGraph(g);
    } else {
      const d = await api(API.node(id));
      cy.elements().remove();
      mergeGraph(d.neighbors || {});
      renderDetail(d.node, d.neighbors || {});
    }
    await layoutGraph(id);
    selectInGraph(id);
    applyTypeFilter();
    setHasGraph(cy.nodes().length > 0);
    setMeta(`${fmt(cy.nodes().length)} узлов · ${fmt(cy.edges().length)} связей`);
    if (state.depth === 2) await loadDetail(id);
  } catch (e) {
    showBanner(errText(e));
    renderDetail(null);
  } finally {
    setBusy(false);
  }
}

async function onCanvasNodeTap(id) {
  if (state.busy || !id) return;
  if (state.depth === "all") {
    selectInGraph(id);
    focusNode(id);
    markSelectedRow(id);
    await loadDetail(id);
    return;
  }
  await openNode(id);
}

async function loadDetail(id) {
  try {
    const d = await api(API.node(id));
    renderDetail(d.node, d.neighbors || {});
  } catch (e) {
    renderDetail(null);
    showBanner(errText(e));
  }
}

async function loadFullGraph() {
  if (state.busy) return;
  setBusy(true, "Загрузка графа");
  showBanner(null);
  try {
    const g = await api(API.graph());
    cy.elements().remove();
    mergeGraph(g);
    await layoutGraph(null);
    applyTypeFilter();
    setHasGraph(cy.nodes().length > 0);
    setMeta(`${fmt(cy.nodes().length)} узлов · ${fmt(cy.edges().length)} связей`);
    setStatus("ready", "Готово");
  } catch (e) {
    showBanner(errText(e));
  } finally {
    setBusy(false);
  }
}

/* ---------------------------------------------------------------- stats */

async function loadStats() {
  try {
    const s = await api(API.stats());
    const sur = Object.values(s.surreal || {}).reduce((a, b) => a + (b || 0), 0);
    const n = s.neo4j && s.neo4j.nodes != null ? s.neo4j.nodes : null;
    const e = s.neo4j && s.neo4j.edges != null ? s.neo4j.edges : null;
    $("status-stats").textContent =
      `Surreal ${fmt(sur)} · Neo4j ${fmt(n)}/${fmt(e)} · Ollama ${s.ollama ? "ок" : "нет"}`;
    if (!state.busy) setStatus("ready", "Готово");
  } catch (e) {
    $("status-stats").textContent = "Хранилища недоступны";
    setStatus("error", "Ошибка соединения");
  }
}

/* ---------------------------------------------------------------- filters */

function renderTypeList() {
  const ul = $("typelist");
  ul.innerHTML = "";
  for (const t of TYPES) {
    const li = el("li");
    const b = el("button", "type-btn");
    b.type = "button";
    b.dataset.type = t.key;
    b.setAttribute("aria-pressed", state.enabled.has(t.key) ? "true" : "false");
    b.style.setProperty("--c", t.color);
    b.innerHTML = '<span class="type-dot"></span><span class="type-name"></span><span class="type-count"></span>';
    b.querySelector(".type-name").textContent = t.ru;
    b.addEventListener("click", () => {
      if (state.enabled.has(t.key)) state.enabled.delete(t.key);
      else state.enabled.add(t.key);
      b.setAttribute("aria-pressed", state.enabled.has(t.key) ? "true" : "false");
      applyTypeFilter();
    });
    li.appendChild(b);
    ul.appendChild(li);
  }
  updateTypeCounts();
}

function setDepth(depth) {
  state.depth = depth;
  document.querySelectorAll("#depth-seg .seg-btn").forEach((b) =>
    b.classList.toggle("is-active", b.dataset.depth === String(depth)));
  if (depth === "all") {
    loadFullGraph();
  } else {
    cy.elements().remove();
    setHasGraph(false);
    setMeta("");
    updateTypeCounts();
    if (state.selected) openNode(state.selected);
  }
}

function markSelectedRow(id) {
  document.querySelectorAll("#results .res").forEach((b) => {
    const on = b.dataset.id === id;
    b.classList.toggle("is-selected", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
}

/* ---------------------------------------------------------------- panels & controls */

function togglePanel(side) {
  const shell = $("shell");
  const cls = side === "left" ? "no-left" : "no-right";
  const btn = side === "left" ? $("btn-left") : $("btn-right");
  const closed = shell.classList.toggle(cls);
  btn.setAttribute("aria-pressed", closed ? "false" : "true");
}

function zoomBy(factor) {
  if (!cy) return;
  const pos = { x: cy.width() / 2, y: cy.height() / 2 };
  cy.zoom({ level: Math.min(4, Math.max(0.04, cy.zoom() * factor)), renderedPosition: pos });
}

function fitGraph() {
  if (!cy || !cy.nodes().length) return;
  cy.fit(undefined, 48);
}

/* ---------------------------------------------------------------- wiring */

function wire() {
  $("q").addEventListener("input", onQueryInput);
  $("q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      clearTimeout(searchTimer);
      const q = $("q").value.trim();
      if (q.length >= 3) runSearch(q);
    }
    if (e.key === "Escape") {
      $("q").value = "";
      onQueryInput();
      $("q").blur();
    }
  });
  $("q-clear").addEventListener("click", () => {
    $("q").value = "";
    onQueryInput();
    $("q").focus();
  });

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      $("q").focus();
      $("q").select();
    }
  });

  $("results").addEventListener("keydown", (e) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const rows = Array.from(document.querySelectorAll("#results .res"));
    if (!rows.length) return;
    e.preventDefault();
    const i = rows.indexOf(document.activeElement);
    const next = e.key === "ArrowDown"
      ? Math.min(rows.length - 1, i + 1)
      : Math.max(0, i - 1);
    rows[next === -1 ? 0 : next].focus();
  });

  $("btn-full").addEventListener("click", () => {
    setDepth("all");
  });
  $("btn-empty-full").addEventListener("click", () => {
    setDepth("all");
  });
  $("btn-reload").addEventListener("click", loadStats);
  $("btn-banner-retry").addEventListener("click", () => {
    showBanner(null);
    if (state.depth === "all") loadFullGraph();
    else if (state.selected) openNode(state.selected);
  });

  $("depth-seg").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    setDepth(btn.dataset.depth === "all" ? "all" : Number(btn.dataset.depth));
  });

  $("btn-left").addEventListener("click", () => togglePanel("left"));
  $("btn-right").addEventListener("click", () => togglePanel("right"));
  $("btn-fit").addEventListener("click", fitGraph);
  $("btn-fit2").addEventListener("click", fitGraph);
  $("btn-zoom-in").addEventListener("click", () => zoomBy(1.25));
  $("btn-zoom-out").addEventListener("click", () => zoomBy(0.8));
}

/* ---------------------------------------------------------------- boot */

initCy();
renderTypeList();
wire();
renderResults();
renderDetail(null);
loadStats();
setStatus("ready", "Готово");
