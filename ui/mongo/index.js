// MongoDB 控制台：库/集合、文档查询与 JSON 增删改。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  confirmDialog, emptyState, esc, formatNumber, openDrawer, openModal, showError,
  spinner, toast,
} from "../assets/ui.js";

const PAGE_SIZES = [10, 20, 50, 100];

const state = {
  root: null, ctx: null, databases: [], db: "", collections: [], collection: "",
  documents: [], total: 0, filter: "{}", page: 0, pageSize: 20,
};

export async function render(root, ctx) {
  state.root = root; state.ctx = ctx;
  const data = await api.get("/api/mongo/overview");
  state.databases = data.databases || [];
  if (!state.db || !state.databases.some((item) => item.name === state.db)) {
    state.db = state.databases.find((item) => !item.empty && item.name !== "admin")?.name || "admin";
  }
  await loadCollections();
  drawFrame();
  await loadDocuments();
  return { refresh: () => render(root, ctx), title: "MongoDB" };
}

async function loadCollections() {
  const data = await api.get(`/api/mongo/collections${qs({ db: state.db })}`);
  state.collections = data.collections || [];
  if (!state.collections.some((item) => item.name === state.collection)) {
    state.collection = state.collections[0]?.name || "";
  }
}

function drawFrame() {
  const root = state.root;
  const dbOptions = state.databases.map((item) =>
    `<option value="${esc(item.name)}" ${item.name === state.db ? "selected" : ""}>${esc(item.name)}${item.empty ? t("mongo.emptySuffix") : ""}</option>`).join("");
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">MongoDB</h1>
        <p class="page-sub">${esc(t("mongo.sub"))}</p></div>
      <div class="actions">
        <select class="select" id="mongo-db" style="min-width:150px">${dbOptions}</select>
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn" data-new-collection>${icon("folder-plus", 16)} ${esc(t("mongo.newCollection"))}</button>
        <button class="btn btn-primary" data-new-doc>${icon("plus", 16)} ${esc(t("mongo.newDoc"))}</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mongo.statDbs"))}</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${state.databases.length}</div><div class="stat-hint">${esc(state.db)}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mongo.statCollections"))}</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value" id="mongo-collections">${state.collections.length}</div><div class="stat-hint">${esc(t("mongo.currentDb"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mongo.statDocs"))}</span><span class="stat-icon">${icon("file-text", 17)}</span></div>
        <div class="stat-value" id="mongo-docs">—</div><div class="stat-hint">${esc(t("mongo.currentCollection"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("common.dataFile"))}</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">mongodb.db</div><div class="stat-hint">${esc(t("common.walSingleFile"))}</div></div>
    </div>
    <div class="split stretch">
      <div class="card">
        <div class="card-head"><h2 class="card-title">${esc(t("mongo.statCollections"))}</h2>
          <span class="card-meta">${esc(t("common.countItems", { count: state.collections.length }))}</span></div>
        <div id="mongo-collection-list" class="list"></div>
      </div>
      <div class="card">
        <div class="card-head">
          <div><h2 class="card-title">${esc(state.collection || t("mongo.noCollectionSelected"))}</h2>
            <p class="card-sub">${esc(t("mongo.filterSub"))}</p></div>
          <div class="actions">
            <button class="btn btn-danger" data-drop-collection ${state.collection ? "" : "disabled"}>${icon("trash-2", 15)} ${esc(t("mongo.dropCollection"))}</button>
          </div>
        </div>
        <div class="toolbar">
          <div class="search-box" style="max-width:none;flex:1">${icon("search", 15)}
            <input class="input mono" id="mongo-filter" value="${esc(state.filter)}" placeholder='{"kind":"lepton"}'></div>
          <button class="btn" data-apply>${icon("play", 15)} ${esc(t("common.query"))}</button>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>_id</th><th>${esc(t("mongo.colPreview"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
            <tbody id="mongo-rows"></tbody>
          </table>
        </div>
        <div id="mongo-empty"></div>
        <div class="pager" id="mongo-pager"></div>
      </div>
    </div>`;

  root.querySelector("#mongo-db").addEventListener("change", async (event) => {
    state.db = event.target.value; state.collection = ""; state.page = 0;
    await loadCollections(); drawFrame(); await loadDocuments();
  });
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  root.querySelector("[data-new-collection]").addEventListener("click", createCollection);
  root.querySelector("[data-new-doc]").addEventListener("click", () => editDocument(null));
  root.querySelector("[data-drop-collection]").addEventListener("click", dropCollection);
  root.querySelector("[data-apply]").addEventListener("click", () => {
    state.filter = root.querySelector("#mongo-filter").value.trim() || "{}";
    state.page = 0;
    loadDocuments();
  });
  drawCollectionList();
  bindDemo(root, "mongo", { onChange: () => render(state.root, state.ctx) });
}

function drawCollectionList() {
  const holder = document.getElementById("mongo-collection-list");
  if (!holder) return;
  holder.innerHTML = state.collections.map((item) => `
    <button class="list-item ${item.name === state.collection ? "active" : ""}" data-collection="${esc(item.name)}">
      <span class="icon">${icon("file-text", 16)}</span>
      <span class="list-label">${esc(item.name)}</span>
      <span class="list-badge">${item.count}</span>
    </button>`).join("") || `<div class="list-empty">${esc(t("mongo.noCollections"))}</div>`;
  holder.querySelectorAll("[data-collection]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.collection = node.dataset.collection;
      state.page = 0;
      drawCollectionList();
      await loadDocuments();
    });
  });
}

async function loadDocuments() {
  const rows = document.getElementById("mongo-rows");
  const empty = document.getElementById("mongo-empty");
  const pager = document.getElementById("mongo-pager");
  if (!rows) return;
  if (!state.collection) {
    rows.innerHTML = "";
    if (pager) pager.innerHTML = "";
    if (empty) empty.innerHTML = emptyState({ iconName: "layers", title: t("mongo.selectCollTitle"), text: t("mongo.selectCollText") });
    return;
  }
  rows.innerHTML = `<tr><td colspan="3">${spinner(t("mongo.loadingDocs"))}</td></tr>`;
  if (pager) pager.innerHTML = "";
  try {
    const data = await api.get(`/api/mongo/documents${qs({
      db: state.db, collection: state.collection, filter: state.filter,
      skip: state.page * state.pageSize, limit: state.pageSize,
    })}`);
    state.documents = data.documents || [];
    state.total = Number(data.total) || 0;
    const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
    if (state.page >= pages) {
      state.page = pages - 1;
      return loadDocuments();
    }
    const docs = document.getElementById("mongo-docs");
    if (docs) docs.textContent = String(state.total);
    rows.innerHTML = state.documents.map((doc, index) => `
      <tr class="row-click" data-doc="${index}">
        <td class="mono" style="max-width:180px;overflow:hidden;text-overflow:ellipsis">${esc(JSON.stringify(doc._id))}</td>
        <td class="mono muted" style="max-width:560px;overflow:hidden;text-overflow:ellipsis">${esc(JSON.stringify(doc))}</td>
        <td class="actions-cell">
          <button class="icon-btn" data-edit="${index}" title="${esc(t("common.edit"))}">${icon("pen-line", 16)}</button>
          <button class="icon-btn danger" data-delete="${index}" title="${esc(t("common.delete"))}">${icon("trash-2", 16)}</button>
        </td>
      </tr>`).join("");
    rows.querySelectorAll("[data-doc]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target.closest("button")) return;
        showDocument(state.documents[Number(row.dataset.doc)]);
      });
    });
    rows.querySelectorAll("[data-edit]").forEach((node) => {
      node.addEventListener("click", (event) => { event.stopPropagation(); editDocument(state.documents[Number(node.dataset.edit)]); });
    });
    rows.querySelectorAll("[data-delete]").forEach((node) => {
      node.addEventListener("click", (event) => { event.stopPropagation(); deleteDocument(state.documents[Number(node.dataset.delete)]); });
    });
    if (empty) empty.innerHTML = state.documents.length ? "" : emptyState({
      iconName: "file-text", title: t("mongo.emptyDocsTitle"),
      text: state.filter === "{}" ? t("mongo.emptyDocsAll") : t("mongo.emptyDocsFiltered"),
    });
    drawPager(pages);
  } catch (error) {
    rows.innerHTML = "";
    showError(error);
  }
}

function drawPager(pages) {
  const pager = document.getElementById("mongo-pager");
  if (!pager) return;
  const total = state.total;
  const page = state.page;
  pager.innerHTML = `
    <div class="pager-info muted">${esc(t("common.pagerInfo", { total: formatNumber(total), page: page + 1, pages }))}</div>
    <div class="pager-actions">
      <select class="select select-sm" id="mongo-page-size" title="${esc(t("common.pageSizeTitle"))}">
        ${PAGE_SIZES.map((size) => `<option value="${size}" ${state.pageSize === size ? "selected" : ""}>${esc(t("common.perPage", { size }))}</option>`).join("")}
      </select>
      <button class="btn btn-sm" data-page="first" ${page <= 0 ? "disabled" : ""} title="${esc(t("common.firstPage"))}">${icon("chevron-left", 14)}${icon("chevron-left", 14)}</button>
      <button class="btn btn-sm" data-page="prev" ${page <= 0 ? "disabled" : ""}>${icon("chevron-left", 14)} ${esc(t("common.prevPage"))}</button>
      <button class="btn btn-sm" data-page="next" ${page >= pages - 1 ? "disabled" : ""}>${esc(t("common.nextPage"))} ${icon("chevron-right", 14)}</button>
      <button class="btn btn-sm" data-page="last" ${page >= pages - 1 ? "disabled" : ""} title="${esc(t("common.lastPage"))}">${icon("chevron-right", 14)}${icon("chevron-right", 14)}</button>
    </div>`;
  pager.querySelectorAll("[data-page]").forEach((node) => {
    node.addEventListener("click", () => {
      const action = node.dataset.page;
      if (action === "first") state.page = 0;
      else if (action === "prev") state.page = Math.max(0, state.page - 1);
      else if (action === "next") state.page = Math.min(pages - 1, state.page + 1);
      else if (action === "last") state.page = pages - 1;
      loadDocuments();
    });
  });
  const sizeSelect = pager.querySelector("#mongo-page-size");
  if (sizeSelect) {
    sizeSelect.addEventListener("change", () => {
      state.pageSize = Number(sizeSelect.value) || 20;
      state.page = 0;
      loadDocuments();
    });
  }
}

function showDocument(doc) {
  openDrawer({
    title: "_id " + JSON.stringify(doc._id),
    subtitle: `${state.db}.${state.collection}`,
    body: `<pre class="preview-box" style="margin:0;white-space:pre-wrap">${esc(JSON.stringify(doc, null, 2))}</pre>`,
    footer: `<button class="btn btn-primary" data-close>${esc(t("common.close"))}</button>`,
  });
}

function editDocument(doc) {
  const isEdit = Boolean(doc);
  const text = doc ? JSON.stringify(doc, null, 2) : '{\n  "name": "electron", "kind": "lepton"\n}';
  const modal = openModal({
    title: isEdit ? t("mongo.editDoc") : t("mongo.newDoc"),
    wide: true,
    body: `<div class="field"><label>${esc(isEdit ? t("mongo.docJsonEditLabel") : t("mongo.docJsonLabel"))}</label>
      <textarea class="textarea" id="mongo-doc" style="min-height:360px">${esc(text)}</textarea>
      <div class="hint">${esc(t("mongo.typedJsonHint"))}</div></div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button><button class="btn btn-primary" data-submit>${icon("save", 15)} ${esc(t("common.save"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          const value = JSON.parse(m.body.querySelector("#mongo-doc").value);
          if (isEdit) {
            await api.put("/api/mongo/documents", { db: state.db, collection: state.collection, id: doc._id, document: value });
          } else {
            await api.post("/api/mongo/documents", { db: state.db, collection: state.collection, document: value });
          }
          modal.close(); toast(t("common.saved"), "success"); await loadDocuments();
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteDocument(doc) {
  if (!await confirmDialog({
    title: t("mongo.deleteDocTitle"),
    message: t("mongo.deleteDocConfirm", { id: JSON.stringify(doc._id) }),
    confirmText: t("common.delete"),
    danger: true,
  })) return;
  try {
    await api.del("/api/mongo/documents", { db: state.db, collection: state.collection, id: doc._id });
    toast(t("common.deleted"), "success"); await loadDocuments();
  } catch (error) { showError(error); }
}

function createCollection() {
  const modal = openModal({
    title: t("mongo.newCollection"),
    body: `<div class="field"><label>${esc(t("mongo.collNameLabel"))}</label><input class="input" id="mongo-new-coll" placeholder="particles"></div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button><button class="btn btn-primary" data-submit>${esc(t("common.create"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          const name = m.body.querySelector("#mongo-new-coll").value.trim();
          await api.post("/api/mongo/collections", { db: state.db, name });
          modal.close(); state.collection = name; state.page = 0;
          await loadCollections(); drawFrame(); await loadDocuments();
          toast(t("mongo.collCreated"), "success");
        } catch (error) { showError(error); }
      });
    },
  });
}

async function dropCollection() {
  if (!state.collection) return;
  if (!await confirmDialog({
    title: t("mongo.dropCollection"),
    message: t("mongo.dropCollConfirm", { db: state.db, collection: state.collection }),
    confirmText: t("common.delete"),
    danger: true,
  })) return;
  try {
    await api.del(`/api/mongo/collections${qs({ db: state.db, collection: state.collection })}`);
    state.collection = ""; state.page = 0;
    await loadCollections(); drawFrame(); await loadDocuments();
    toast(t("mongo.collDeleted"), "success");
  } catch (error) { showError(error); }
}
