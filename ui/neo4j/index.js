// Neo4j 控制台：Cypher 查询、标签/节点浏览、属性编辑，以及图谱可视化。
// 表格与图谱共用同一个标签过滤；图谱使用纯前端力导向布局（无第三方依赖）。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  confirmDialog, emptyState, esc, openDrawer, openModal, showError, spinner, toast,
} from "../assets/ui.js";

const state = {
  root: null, ctx: null, labels: [], relTypes: [], counts: {}, nodes: [],
  label: "", query: "MATCH (n) RETURN n LIMIT 25", result: null,
  view: "table", graph: null, graphLoading: false,
  graphTransform: { x: 0, y: 0, k: 1 }, graphRaf: null,
};

const LABEL_COLORS = [
  "#2563eb", "#0f9d6e", "#d97706", "#7c3aed", "#db2777",
  "#0891b2", "#65a30d", "#dc2626", "#4f46e5", "#0d9488",
];

export async function render(root, ctx) {
  state.root = root; state.ctx = ctx;
  const data = await api.get("/api/neo4j/overview");
  state.labels = data.labels || [];
  state.relTypes = data.relTypes || [];
  state.counts = data.counts || {};
  if (state.label && !state.labels.includes(state.label)) state.label = "";
  drawFrame();
  await renderBody();
  return { refresh: () => render(root, ctx), title: "Neo4j" };
}

function drawFrame() {
  const root = state.root;
  const labelOptions = `<option value="">${esc(t("neo4j.allLabels"))}</option>` + state.labels.map((label) =>
    `<option value="${esc(label)}" ${state.label === label ? "selected" : ""}>${esc(label)}</option>`).join("");
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Neo4j</h1>
        <p class="page-sub">${esc(t("neo4j.sub"))}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn btn-primary" data-new-node>${icon("plus", 16)} ${esc(t("neo4j.newNode"))}</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("neo4j.statNodes"))}</span><span class="stat-icon">${icon("circle-dot", 17)}</span></div>
        <div class="stat-value">${state.counts.nodes ?? state.counts.nodes_created ?? 0}</div><div class="stat-hint">${esc(t("neo4j.allLabels"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("neo4j.statRels"))}</span><span class="stat-icon">${icon("waypoints", 17)}</span></div>
        <div class="stat-value">${state.counts.relationships ?? state.counts.rels ?? 0}</div><div class="stat-hint">${esc(t("neo4j.allTypes"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("neo4j.statLabels"))}</span><span class="stat-icon">${icon("tag", 17)}</span></div>
        <div class="stat-value">${state.labels.length}</div><div class="stat-hint">${state.labels.slice(0, 3).join(" / ") || "—"}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("neo4j.statRelTypes"))}</span><span class="stat-icon">${icon("share-2", 17)}</span></div>
        <div class="stat-value">${state.relTypes.length}</div><div class="stat-hint">${state.relTypes.slice(0, 3).join(" / ") || "—"}</div></div>
    </div>
    <div class="card" style="margin-bottom:16px">
      <div class="card-head"><div><h2 class="card-title">Cypher</h2>
        <p class="card-sub">${esc(t("neo4j.cypherSub"))}</p></div>
        <button class="btn btn-primary btn-sm" data-run>${icon("play", 15)} ${esc(t("common.run"))}</button></div>
      <div class="card-body">
        <textarea class="textarea" id="neo-query" style="min-height:150px" spellcheck="false">${esc(state.query)}</textarea>
        <div id="neo-result" style="margin-top:12px"></div>
      </div>
    </div>
    <div class="card">
      <div class="card-head">
        <div><h2 class="card-title">${esc(t("neo4j.statNodes"))}</h2>
          <p class="card-sub">${esc(t("neo4j.nodesSub"))}</p></div>
        <div class="actions">
          <div class="segmented" role="tablist" aria-label="${esc(t("neo4j.viewModeAria"))}">
            <button class="seg ${state.view === "table" ? "active" : ""}" data-view="table">${icon("list-filter", 14)} ${esc(t("neo4j.viewTable"))}</button>
            <button class="seg ${state.view === "graph" ? "active" : ""}" data-view="graph">${icon("git-branch", 14)} ${esc(t("neo4j.viewGraph"))}</button>
          </div>
          <select class="select" id="neo-label" style="min-width:150px">${labelOptions}</select>
          <span class="muted" style="font-size:12px" id="neo-count"></span>
        </div>
      </div>
      <div id="neo-body">${spinner(t("neo4j.loadingNodes"))}</div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  root.querySelector("[data-new-node]").addEventListener("click", createNode);
  root.querySelector("[data-run]").addEventListener("click", runQuery);
  root.querySelector("#neo-label").addEventListener("change", (event) => {
    state.label = event.target.value;
    renderBody();
  });
  root.querySelectorAll("[data-view]").forEach((node) => {
    node.addEventListener("click", () => {
      if (state.view === node.dataset.view) return;
      state.view = node.dataset.view;
      root.querySelectorAll("[data-view]").forEach((item) => {
        item.classList.toggle("active", item.dataset.view === state.view);
      });
      renderBody();
    });
  });
  if (state.result) renderResult(state.result);
  bindDemo(root, "neo4j", { onChange: () => render(state.root, state.ctx) });
}

async function renderBody() {
  const holder = document.getElementById("neo-body");
  if (!holder) return;
  if (state.view === "graph") {
    holder.innerHTML = `
      <div class="graph-toolbar">
        <span class="muted" id="neo-graph-meta">${esc(t("neo4j.loadingGraph"))}</span>
        <div class="actions">
          <button class="btn btn-sm" data-graph-fit>${icon("mouse-pointer-click", 14)} ${esc(t("neo4j.fitView"))}</button>
          <button class="btn btn-sm" data-graph-relayout>${icon("refresh-cw", 14)} ${esc(t("neo4j.relayout"))}</button>
        </div>
      </div>
      <div class="graph-wrap" id="neo-graph">
        <svg class="graph-svg" id="neo-svg" role="img" aria-label="${esc(t("neo4j.graphAria"))}"></svg>
        <div class="graph-hint">${esc(t("neo4j.graphHint"))}</div>
        <div class="graph-legend" id="neo-legend"></div>
      </div>`;
    holder.querySelector("[data-graph-fit]").addEventListener("click", () => fitGraph());
    holder.querySelector("[data-graph-relayout]").addEventListener("click", () => loadGraph());
    await loadGraph();
  } else {
    holder.innerHTML = `
      <div class="table-wrap"><table class="table">
        <thead><tr><th style="width:70px">id</th><th>${esc(t("neo4j.statLabels"))}</th><th>${esc(t("neo4j.colProps"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
        <tbody id="neo-rows"></tbody></table></div>
      <div id="neo-empty"></div>`;
    await loadNodes();
  }
}

async function loadNodes() {
  const rows = document.getElementById("neo-rows");
  const empty = document.getElementById("neo-empty");
  if (!rows) return;
  rows.innerHTML = `<tr><td colspan="4">${spinner(t("neo4j.loadingNodes"))}</td></tr>`;
  try {
    const data = await api.get(`/api/neo4j/nodes${qs({ label: state.label, limit: 200 })}`);
    state.nodes = data.nodes || [];
    const count = document.getElementById("neo-count");
    if (count) count.textContent = t("neo4j.nodeCount", { count: data.total });
    rows.innerHTML = state.nodes.map((node) => `
      <tr class="row-click" data-node="${node.id}">
        <td class="mono">${node.id}</td>
        <td>${(node.labels || []).map((label) => `<span class="badge accent">${esc(label)}</span>`).join(" ")}</td>
        <td class="mono muted" style="max-width:640px;overflow:hidden;text-overflow:ellipsis">${esc(JSON.stringify(node.properties || {}))}</td>
        <td class="actions-cell">
          <button class="btn btn-sm" data-detail="${node.id}">${esc(t("common.detail"))} ${icon("chevron-right", 13)}</button>
          <button class="icon-btn danger" data-del="${node.id}" title="${esc(t("common.delete"))}">${icon("trash-2", 16)}</button>
        </td></tr>`).join("");
    rows.querySelectorAll("[data-node]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target.closest("button")) return;
        showNode(Number(row.dataset.node));
      });
    });
    rows.querySelectorAll("[data-detail]").forEach((node) => {
      node.addEventListener("click", () => showNode(Number(node.dataset.detail)));
    });
    rows.querySelectorAll("[data-del]").forEach((node) => {
      node.addEventListener("click", (event) => { event.stopPropagation(); deleteNode(Number(node.dataset.del)); });
    });
    if (empty) empty.innerHTML = state.nodes.length ? "" : emptyState({
      iconName: "git-branch", title: t("neo4j.emptyTitle"),
      text: state.label ? t("neo4j.emptyLabel", { label: state.label }) : t("neo4j.emptyAll"),
    });
  } catch (error) { rows.innerHTML = ""; showError(error); }
}

async function loadGraph() {
  const svg = document.getElementById("neo-svg");
  const meta = document.getElementById("neo-graph-meta");
  if (!svg) return;
  state.graphLoading = true;
  svg.innerHTML = `<text x="50%" y="50%" text-anchor="middle" class="graph-loading">${esc(t("neo4j.loadingGraph"))}</text>`;
  try {
    const data = await api.get(`/api/neo4j/graph${qs({ label: state.label, limit: 300 })}`);
    state.graph = data;
    state.graphLoading = false;
    const count = document.getElementById("neo-count");
    if (count) count.textContent = t("neo4j.graphCount", { nodes: data.totalNodes, rels: data.totalRelationships });
    if (meta) {
      meta.textContent = t(data.truncated ? "neo4j.graphMetaTruncated" : "neo4j.graphMeta", {
        shown: data.nodes.length,
        total: data.totalNodes,
        limit: data.limit,
      });
    }
    if (!data.nodes.length) {
      svg.innerHTML = "";
      const holder = document.getElementById("neo-graph");
      if (holder) {
        holder.innerHTML = `<div class="empty" style="margin:40px auto">
          <div class="empty-icon">${icon("git-branch", 24)}</div>
          <h3>${esc(t("neo4j.graphEmptyTitle"))}</h3>
          <p>${esc(state.label ? t("neo4j.emptyLabel", { label: state.label }) : t("neo4j.graphEmptyAll"))}</p>
        </div>`;
      }
      return;
    }
    buildGraph(svg, data);
  } catch (error) {
    state.graphLoading = false;
    svg.innerHTML = "";
    showError(error);
  }
}

function labelColor(labels) {
  const usable = (labels || []).filter((label) => label !== "Demo");
  const key = usable[0] || (labels || [])[0] || "";
  let hash = 0;
  for (const char of key) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return LABEL_COLORS[hash % LABEL_COLORS.length];
}

function nodeTitle(node) {
  const props = node.properties || {};
  return String(props.name || props.title || props.id || `#${node.id}`);
}

function buildGraph(svg, data) {
  if (state.graphRaf) {
    cancelAnimationFrame(state.graphRaf);
    state.graphRaf = null;
  }
  const width = Math.max(320, svg.clientWidth || 900);
  const height = 520;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("height", height);
  svg.innerHTML = `
    <defs>
      <marker id="neo-arrow" viewBox="0 0 10 10" refX="26" refY="5"
        markerWidth="7" markerHeight="7" orient="auto-start-reverse">
        <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--text-muted)"></path>
      </marker>
    </defs>
    <g id="neo-viewport">
      <g id="neo-edge-layer"></g>
      <g id="neo-node-layer"></g>
    </g>`;
  const viewport = svg.querySelector("#neo-viewport");
  const edgeLayer = svg.querySelector("#neo-edge-layer");
  const nodeLayer = svg.querySelector("#neo-node-layer");

  const nodes = data.nodes.map((node, index) => {
    const count = data.nodes.length;
    const angle = (2 * Math.PI * index) / Math.max(1, count);
    const radius = Math.min(width, height) * 0.31;
    return {
      ...node,
      x: width / 2 + Math.cos(angle) * radius,
      y: height / 2 + Math.sin(angle) * radius,
      vx: 0, vy: 0, degree: 0,
    };
  });
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const links = [];
  for (const rel of data.relationships || []) {
    const source = byId.get(rel.start);
    const target = byId.get(rel.end);
    if (!source || !target) continue;
    source.degree += 1;
    target.degree += 1;
    links.push({ ...rel, source, target });
  }

  const nodeRadius = (node) => 18 + Math.min(12, node.degree * 3);
  for (const node of nodes) node.r = nodeRadius(node);

  const edgeEls = links.map((link) => {
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("class", "graph-edge");
    line.setAttribute("marker-end", "url(#neo-arrow)");
    edgeLayer.appendChild(line);
    const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
    label.setAttribute("class", "graph-edge-label");
    label.textContent = link.type || "";
    edgeLayer.appendChild(label);
    line.addEventListener("click", () => showRelationship(link));
    return { link, line, label };
  });

  const nodeEls = nodes.map((node) => {
    const group = document.createElementNS("http://www.w3.org/2000/svg", "g");
    group.setAttribute("class", "graph-node");
    group.dataset.id = String(node.id);
    const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    circle.setAttribute("r", node.r);
    circle.setAttribute("fill", labelColor(node.labels));
    circle.setAttribute("stroke", "rgba(255,255,255,.75)");
    circle.setAttribute("stroke-width", "2");
    const text = document.createElementNS("http://www.w3.org/2000/svg", "text");
    text.setAttribute("text-anchor", "middle");
    text.setAttribute("y", node.r + 15);
    text.setAttribute("class", "graph-node-label");
    text.textContent = truncateLabel(nodeTitle(node), 14);
    const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
    title.textContent = `${(node.labels || []).join(" : ")}\n${JSON.stringify(node.properties || {})}`;
    group.appendChild(circle);
    group.appendChild(text);
    group.appendChild(title);
    nodeLayer.appendChild(group);
    group.addEventListener("click", (event) => {
      if (dragMoved) return;
      event.stopPropagation();
      showNode(node.id);
    });
    group.addEventListener("pointerdown", (event) => startNodeDrag(event, node, group));
    return { node, group };
  });

  const legend = document.getElementById("neo-legend");
  if (legend) {
    const labels = [...new Set(nodes.flatMap((node) => node.labels || []))]
      .filter((label) => label !== "Demo").sort();
    const hasDemo = nodes.some((node) => (node.labels || []).includes("Demo"));
    legend.innerHTML = labels.map((label) =>
      `<span class="legend-item"><i style="background:${labelColor([label])}"></i>${esc(label)}</span>`).join("")
      + (hasDemo ? `<span class="legend-item"><i class="legend-demo"></i>${esc(t("neo4j.legendDemo"))}</span>` : "");
  }

  let alpha = 1;
  const centerX = width / 2;
  const centerY = height / 2;
  const ideal = Math.max(80, Math.min(150, 900 / Math.sqrt(Math.max(1, nodes.length))));
  function tick() {
    for (let i = 0; i < nodes.length; i += 1) {
      const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j += 1) {
        const b = nodes[j];
        let dx = a.x - b.x;
        let dy = a.y - b.y;
        let dist2 = dx * dx + dy * dy;
        if (dist2 < 1) { dx = (Math.random() - 0.5) * 2; dy = (Math.random() - 0.5) * 2; dist2 = 1; }
        const dist = Math.sqrt(dist2);
        const force = (2600 * alpha) / dist2;
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        a.vx += fx; a.vy += fy;
        b.vx -= fx; b.vy -= fy;
      }
    }
    for (const link of links) {
      const dx = link.target.x - link.source.x;
      const dy = link.target.y - link.source.y;
      const dist = Math.sqrt(dx * dx + dy * dy) || 1;
      const force = (dist - ideal) * 0.012 * alpha;
      const fx = (dx / dist) * force;
      const fy = (dy / dist) * force;
      link.source.vx += fx; link.source.vy += fy;
      link.target.vx -= fx; link.target.vy -= fy;
    }
    for (const node of nodes) {
      node.vx += (centerX - node.x) * 0.0025 * alpha;
      node.vy += (centerY - node.y) * 0.0025 * alpha;
      node.vx *= 0.86;
      node.vy *= 0.86;
      node.x += node.vx;
      node.y += node.vy;
      const margin = node.r + 8;
      node.x = Math.max(margin, Math.min(width - margin, node.x));
      node.y = Math.max(margin, Math.min(height - margin, node.y));
    }
    alpha *= 0.985;
    drawPositions();
    if (alpha > 0.02) {
      state.graphRaf = requestAnimationFrame(tick);
    } else {
      state.graphRaf = null;
      fitGraph();
    }
  }

  function drawPositions() {
    for (const { link, line, label } of edgeEls) {
      line.setAttribute("x1", link.source.x);
      line.setAttribute("y1", link.source.y);
      line.setAttribute("x2", link.target.x);
      line.setAttribute("y2", link.target.y);
      const showLabel = links.length <= 45 && state.graphTransform.k > 0.6;
      label.setAttribute("x", (link.source.x + link.target.x) / 2);
      label.setAttribute("y", (link.source.y + link.target.y) / 2);
      label.style.display = showLabel ? "" : "none";
    }
    for (const { node, group } of nodeEls) {
      group.setAttribute("transform", `translate(${node.x} ${node.y})`);
    }
  }

  function applyTransform() {
    const { x, y, k } = state.graphTransform;
    viewport.setAttribute("transform", `translate(${x} ${y}) scale(${k})`);
  }

  let dragMoved = false;
  function startNodeDrag(event, node, group) {
    event.stopPropagation();
    event.preventDefault();
    const pt = toGraphPoint(event, svg);
    const startX = pt.x;
    const startY = pt.y;
    group.setPointerCapture?.(event.pointerId);
    group.onpointermove = (moveEvent) => {
      const next = toGraphPoint(moveEvent, svg);
      const dx = next.x - startX;
      const dy = next.y - startY;
      if (Math.abs(dx) + Math.abs(dy) > 3) dragMoved = true;
      node.x = startX + dx;
      node.y = startY + dy;
      drawPositions();
    };
    group.onpointerup = () => {
      group.onpointermove = null;
      group.onpointerup = null;
      setTimeout(() => { dragMoved = false; }, 0);
    };
  }

  let pan = null;
  svg.onpointerdown = (event) => {
    if (event.target.closest(".graph-node")) return;
    pan = { x: event.clientX, y: event.clientY,
            tx: state.graphTransform.x, ty: state.graphTransform.y };
    svg.setPointerCapture?.(event.pointerId);
  };
  svg.onpointermove = (event) => {
    if (!pan) return;
    state.graphTransform.x = pan.tx + (event.clientX - pan.x);
    state.graphTransform.y = pan.ty + (event.clientY - pan.y);
    applyTransform();
  };
  svg.onpointerup = () => { pan = null; };
  svg.onwheel = (event) => {
    event.preventDefault();
    const rect = svg.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    const old = state.graphTransform.k;
    const next = Math.max(0.25, Math.min(3, old * (event.deltaY < 0 ? 1.12 : 0.89)));
    state.graphTransform.x = mx - ((mx - state.graphTransform.x) * next) / old;
    state.graphTransform.y = my - ((my - state.graphTransform.y) * next) / old;
    state.graphTransform.k = next;
    applyTransform();
    drawPositions();
  };

  graphFit = () => {
    const points = nodes;
    if (!points.length) return;
    const minX = Math.min(...points.map((n) => n.x - n.r));
    const maxX = Math.max(...points.map((n) => n.x + n.r));
    const minY = Math.min(...points.map((n) => n.y - n.r));
    const maxY = Math.max(...points.map((n) => n.y + n.r));
    const pad = 36;
    const k = Math.max(0.3, Math.min(2.2,
      Math.min((width - pad * 2) / Math.max(1, maxX - minX),
               (height - pad * 2) / Math.max(1, maxY - minY))));
    state.graphTransform.k = k;
    state.graphTransform.x = (width - (maxX - minX) * k) / 2 - minX * k;
    state.graphTransform.y = (height - (maxY - minY) * k) / 2 - minY * k;
    applyTransform();
    drawPositions();
  };

  state.graphTransform = { x: 0, y: 0, k: 1 };
  applyTransform();
  state.graphRaf = requestAnimationFrame(tick);
}

let graphFit = null;

function fitGraph() {
  if (graphFit) graphFit();
}

function toGraphPoint(event, svg) {
  const rect = svg.getBoundingClientRect();
  const { x, y, k } = state.graphTransform;
  return {
    x: (event.clientX - rect.left - x) / k,
    y: (event.clientY - rect.top - y) / k,
  };
}

function truncateLabel(text, length = 9) {
  const value = String(text || "");
  return value.length > length ? `${value.slice(0, length - 1)}…` : value;
}

function showRelationship(link) {
  openDrawer({
    title: t("neo4j.relDrawerTitle", { id: link.id }),
    subtitle: `${link.source?.properties?.name || link.start} —[${link.type}]→ ${link.target?.properties?.name || link.end}`,
    body: `<pre class="preview-box" style="margin:0;white-space:pre-wrap">${esc(JSON.stringify(link.properties || {}, null, 2))}</pre>
      <div class="muted" style="font-size:12px;margin-top:10px">start #${link.start} · end #${link.end}</div>`,
    footer: `<button class="btn" data-close>${esc(t("common.close"))}</button>`,
  });
}

async function runQuery() {
  const textarea = document.getElementById("neo-query");
  state.query = textarea.value;
  try {
    const result = await api.post("/api/neo4j/query", { query: state.query });
    state.result = result;
    renderResult(result);
    if (state.view === "table") await loadNodes();
    else await loadGraph();
  } catch (error) { showError(error); }
}

function renderResult(result) {
  const holder = document.getElementById("neo-result");
  if (!holder) return;
  const fields = result.fields || [];
  const records = result.records || [];
  const stats = Object.entries(result.stats || {}).filter(([, value]) => value);
  holder.innerHTML = records.length
    ? `<div class="table-wrap"><table class="table"><thead><tr>${fields.map((field) => `<th>${esc(field)}</th>`).join("")}</tr></thead>
       <tbody>${records.map((row) => `<tr>${row.map((value) => `<td class="mono">${esc(cell(value))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
    : `<div class="muted" style="font-size:12px">${esc(t("neo4j.noRecords"))}${stats.length ? "; " + stats.map(([key, value]) => `${key}=${value}`).join(", ") : ""}</div>`;
}

function cell(value) {
  if (value === null) return "null";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

async function showNode(nodeId) {
  try {
    const data = await api.get(`/api/neo4j/node${qs({ id: nodeId })}`);
    const node = data.node;
    const rels = data.relationships || [];
    openDrawer({
      title: t("neo4j.nodeDrawerTitle", { id: node.id }),
      subtitle: (node.labels || []).join(" : ") || t("neo4j.noLabels"),
      body: `
        <div class="field"><label>${esc(t("neo4j.propsJsonLabel"))}</label>
          <textarea class="textarea" id="neo-props" style="min-height:180px">${esc(JSON.stringify(node.properties || {}, null, 2))}</textarea></div>
        <div><div class="muted" style="font-size:12px;margin-bottom:6px">${esc(t("neo4j.relsCount", { count: rels.length }))}</div>
          ${rels.length ? `<div class="preview-box"><pre>${esc(JSON.stringify(rels, null, 2))}</pre></div>` : `<span class="muted">${esc(t("neo4j.noRels"))}</span>`}</div>`,
      footer: `<button class="btn btn-danger" data-delete>${icon("trash-2", 15)} ${esc(t("common.delete"))}</button>
               <button class="btn btn-primary" data-save>${icon("save", 15)} ${esc(t("neo4j.saveProps"))}</button>`,
      onMount: (d) => {
        d.footer.querySelector("[data-delete]").addEventListener("click", async () => {
          d.close(); await deleteNode(node.id);
        });
        d.footer.querySelector("[data-save]").addEventListener("click", async () => {
          try {
            const properties = JSON.parse(d.body.querySelector("#neo-props").value);
            await api.put("/api/neo4j/node", { id: node.id, properties });
            toast(t("neo4j.nodeUpdated"), "success"); d.close();
            if (state.view === "graph") await loadGraph(); else await loadNodes();
          } catch (error) { showError(error); }
        });
      },
    });
  } catch (error) { showError(error); }
}

function createNode() {
  const modal = openModal({
    title: t("neo4j.newNode"), wide: true,
    body: `<div class="form-grid">
      <div class="field full"><label>${esc(t("neo4j.labelsInputLabel"))}</label><input class="input" id="neo-new-labels" placeholder="Particle, Experiment"></div>
      <div class="field full"><label>${esc(t("neo4j.propsJsonLabel"))}</label><textarea class="textarea" id="neo-new-props" style="min-height:220px">{\n  "name": "W boson", "mass_GeV": 80.4\n}</textarea></div></div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button><button class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("common.create"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          const labels = m.body.querySelector("#neo-new-labels").value.split(",").map((item) => item.trim()).filter(Boolean);
          const properties = JSON.parse(m.body.querySelector("#neo-new-props").value);
          await api.post("/api/neo4j/nodes", { labels, properties });
          modal.close(); toast(t("neo4j.nodeCreated"), "success"); await render(state.root, state.ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteNode(nodeId) {
  if (!await confirmDialog({
    title: t("neo4j.deleteNodeTitle"),
    message: t("neo4j.deleteNodeConfirm", { id: nodeId }),
    confirmText: t("common.delete"),
    danger: true,
  })) return;
  try {
    await api.del(`/api/neo4j/node${qs({ id: nodeId, detach: 1 })}`);
    toast(t("neo4j.nodeDeleted"), "success");
    if (state.view === "graph") await loadGraph(); else await loadNodes();
  } catch (error) { showError(error); }
}
