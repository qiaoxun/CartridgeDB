// Qdrant 控制台：collection 列表、配置、点预览与相似检索。
import { api } from "../assets/api.js";
import { intlLocale, t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import { esc, showError, spinner, toast } from "../assets/ui.js";

const state = {
  root: null, ctx: null, collections: [], name: "", detail: null,
  search: null, searching: false,
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  const data = await api.get("/api/vector/overview");
  state.collections = data.collections || [];
  if (!state.name || !state.collections.some((item) => item.name === state.name)) {
    state.name = state.collections[0]?.name || "";
  }
  drawFrame(data);
  if (state.name) {
    await loadCollection();
  } else {
    const holder = document.getElementById("vector-detail");
    if (holder) {
      holder.innerHTML = `<div class="card"><div class="empty">
        <div class="empty-icon">${icon("database", 24)}</div>
        <h3>${esc(t("vector.emptyTitle"))}</h3>
        <p>${esc(t("vector.emptyText"))}</p></div></div>`;
    }
  }
  return {
    refresh: () => render(root, ctx),
    title: "Qdrant",
    subtitle: t("vector.subtitle"),
  };
}

function formatBytes(value) {
  const bytes = Number(value) || 0;
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let size = bytes / 1024;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${size >= 10 ? size.toFixed(1) : size.toFixed(2)} ${units[index]}`;
}

function truncate(value, length = 120) {
  const text = String(value ?? "");
  return text.length > length ? `${text.slice(0, length)}…` : text;
}

function payloadText(payload) {
  if (!payload || Object.keys(payload).length === 0) return "—";
  try {
    return truncate(JSON.stringify(payload));
  } catch {
    return "—";
  }
}

function numberText(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toLocaleString(intlLocale()) : "0";
}

function drawFrame(data) {
  const root = state.root;
  const totalPoints = (data.collections || []).reduce(
    (sum, item) => sum + (Number(item.points_count) || 0), 0);
  const dimensions = new Set((data.collections || []).map((item) => item.size));
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Qdrant</h1>
        <p class="page-sub">${esc(t("vector.sub"))}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">Collection</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${(data.collections || []).length}</div><div class="stat-hint">${esc(t("vector.statCollHint"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("vector.statPoints"))}</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${numberText(totalPoints)}</div><div class="stat-hint">${esc(t("vector.statPointsHint"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("vector.statDims"))}</span><span class="stat-icon">${icon("hash", 17)}</span></div>
        <div class="stat-value" style="font-size:20px">${dimensions.size ? [...dimensions].sort((a, b) => a - b).join(" / ") : "—"}</div><div class="stat-hint">${esc(t("vector.statDimsHint"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("common.dataFile"))}</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(data.dataSize)}</div><div class="stat-hint">${esc(data.dataFile || "vector.db")}</div></div>
    </div>
    <div class="split">
      <div class="card"><div class="card-head"><h2 class="card-title">Collections</h2>
        <span class="card-meta">${esc(t("common.countItems", { count: state.collections.length }))}</span></div>
        <div id="vector-collection-list" class="list"></div></div>
      <div id="vector-detail">${spinner(t("vector.loadingColl"))}</div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  drawCollectionList();
  bindDemo(root, "vector", { onChange: () => render(state.root, state.ctx) });
}

function drawCollectionList() {
  const holder = document.getElementById("vector-collection-list");
  if (!holder) return;
  holder.innerHTML = state.collections.map((item) => `
    <button class="list-item ${item.name === state.name ? "active" : ""}" data-collection="${esc(item.name)}">
      <span class="icon">${icon("database", 16)}</span>
      <span class="list-label">${esc(item.name)}</span>
      <span class="list-badge">${numberText(item.points_count)}</span></button>`).join("")
    || `<div class="list-empty">${esc(t("vector.noCollections"))}</div>`;
  holder.querySelectorAll("[data-collection]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.name = node.dataset.collection;
      state.search = null;
      drawCollectionList();
      await loadCollection();
    });
  });
}

async function loadCollection() {
  const holder = document.getElementById("vector-detail");
  if (!holder) return;
  holder.innerHTML = spinner(t("vector.loadingColl"));
  try {
    const detail = await api.get(
      `/api/vector/collection?name=${encodeURIComponent(state.name)}`);
    state.detail = detail;
    drawDetail();
  } catch (error) {
    holder.innerHTML = "";
    showError(error);
  }
}

function drawDetail() {
  const holder = document.getElementById("vector-detail");
  const detail = state.detail;
  if (!holder || !detail) return;
  const points = detail.points || [];
  const schemaKeys = Object.keys(detail.payload_schema || {});
  holder.innerHTML = `
    <div class="card">
      <div class="card-head"><div><h2 class="card-title">${esc(detail.name)}</h2>
        <p class="card-sub">${esc(t("vector.detailSub", { distance: detail.distance, count: numberText(detail.points_count) }))}</p></div>
        <div class="actions"><span class="badge success">${icon("check", 13)} ${esc(detail.status || "green")}</span></div></div>
      <div class="card-body">
        <dl class="kv">
          <dt>${esc(t("vector.dimLabel"))}</dt><dd class="mono">${detail.size}</dd>
          <dt>${esc(t("vector.distanceLabel"))}</dt><dd>${esc(detail.distance)}</dd>
          <dt>${esc(t("vector.pointsVectors"))}</dt><dd class="mono">${numberText(detail.points_count)} / ${numberText(detail.vectors_count)}</dd>
          <dt>${esc(t("vector.indexedLabel"))}</dt><dd class="mono">${esc(t("vector.indexedVal"))}</dd>
          <dt>${esc(t("vector.payloadFields"))}</dt><dd>${schemaKeys.length
            ? schemaKeys.map((key) => `<span class="badge outline" style="margin:0 4px 4px 0">${esc(key)} · ${esc(detail.payload_schema[key].data_type)}</span>`).join("")
            : `<span class="muted">${esc(t("common.none"))}</span>`}</dd>
        </dl>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">${esc(t("vector.previewTitle"))}</h2>
        <p class="card-sub">${esc(t("vector.previewSub"))}</p></div>
        <span class="muted" style="font-size:12px">${points.length} / ${numberText(detail.points_count)}</span></div>
      <div class="table-wrap"><table class="table">
        <thead><tr><th>id</th><th>payload</th><th>${esc(t("vector.colVector"))}</th><th>${esc(t("vector.colVersion"))}</th></tr></thead>
        <tbody>${points.map((point) => `
          <tr><td class="mono">${esc(point.id)}</td>
            <td class="mono">${esc(payloadText(point.payload))}</td>
            <td class="mono">${esc((point.vectorPreview || []).map((value) => Number(value).toFixed(3)).join(", "))}
              <span class="muted">${esc(t("vector.dimUnit", { n: point.vectorSize }))}</span></td>
            <td class="mono">${point.version}</td></tr>`).join("")}</tbody></table></div>
      ${points.length ? "" : `<div class="empty"><div class="empty-icon">${icon("database", 24)}</div>
        <h3>${esc(t("vector.noPointsTitle"))}</h3><p>${esc(t("vector.noPointsText", { name: detail.name }))}</p></div>`}
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">${esc(t("vector.searchTitle"))}</h2>
        <p class="card-sub">${esc(t("vector.searchSub", { name: detail.name }))}</p></div></div>
      <div class="card-body">
        <div class="form-grid">
          <div class="field full"><label>${esc(t("vector.queryLabel", { size: detail.size }))}</label>
            <input class="input mono" id="vector-query" placeholder="${esc(t("vector.queryPh"))}"></div>
          <div class="field"><label>limit</label>
            <input class="input" id="vector-limit" type="number" min="1" max="10000" value="10"></div>
          <div class="field" style="justify-content:flex-end">
            <button class="btn btn-primary" id="vector-search">${icon("search", 15)} ${esc(t("es.searchBtn"))}</button></div>
        </div>
        <div id="vector-results"></div>
      </div>
    </div>`;
  holder.querySelector("#vector-search").addEventListener("click", runSearch);
  holder.querySelector("#vector-query").addEventListener("keydown", (event) => {
    if (event.key === "Enter") runSearch();
  });
  if (state.search) drawSearchResults();
}

function readQueryVector() {
  const input = document.getElementById("vector-query");
  const raw = input ? input.value.trim() : "";
  if (!raw) return { error: t("vector.errEmpty") };
  const values = raw.split(/[\s,，]+/).filter(Boolean).map(Number);
  if (values.some((value) => !Number.isFinite(value))) {
    return { error: t("vector.errNaN") };
  }
  const size = Number(state.detail?.size) || 0;
  if (values.length !== size) {
    return { error: t("vector.errDim", { got: values.length, expected: size }) };
  }
  return { values };
}

async function runSearch() {
  if (state.searching) return;
  const parsed = readQueryVector();
  if (parsed.error) { toast(parsed.error, "error"); return; }
  const limitInput = document.getElementById("vector-limit");
  const limit = Math.max(1, Math.min(10000, Number(limitInput?.value) || 10));
  const holder = document.getElementById("vector-results");
  if (!holder) return;
  state.searching = true;
  holder.innerHTML = spinner(t("vector.scanning"));
  try {
    const data = await api.post("/api/vector/search", {
      collection: state.name, vector: parsed.values, limit,
    });
    state.search = data;
    drawSearchResults();
    toast(t("vector.hitsToast", { count: data.results.length }), "success");
  } catch (error) {
    holder.innerHTML = "";
    showError(error);
  } finally {
    state.searching = false;
  }
}

function drawSearchResults() {
  const holder = document.getElementById("vector-results");
  if (!holder) return;
  const data = state.search;
  if (!data) { holder.innerHTML = ""; return; }
  const results = data.results || [];
  holder.innerHTML = results.length
    ? `<div class="table-wrap" style="margin-top:14px"><table class="table">
        <thead><tr><th>id</th><th>score</th><th>payload</th></tr></thead>
        <tbody>${results.map((item) => `
          <tr><td class="mono">${esc(item.id)}</td>
            <td class="mono">${Number(item.score).toFixed(6)}</td>
            <td class="mono">${esc(payloadText(item.payload))}</td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty" style="margin-top:14px"><div class="empty-icon">${icon("search", 24)}</div>
        <h3>${esc(t("es.noHitsTitle"))}</h3><p>${esc(t("vector.noHitsText"))}</p></div>`;
}
