// DorisCompat 控制台：逻辑数据库、表清单/键模型筛选、DDL/外部目录、数据预览与只读 SQL 查询。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  confirmDialog,
  copyText,
  esc,
  formatBytes,
  formatDate,
  formatNumber,
  openModal,
  setBusy,
  showError,
  spinner,
  toast,
} from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  database: "",
  overview: null,
  tables: [],
  table: "",
  tableData: null,
  tableFilter: "",
  modelFilter: "",
  sql: "",
  sqlDb: "",
  sqlEdited: false,
  result: null,
  error: "",
};

const DORIS_TYPES = [
  "BIGINT", "INT", "INTEGER", "SMALLINT", "TINYINT", "LARGEINT",
  "VARCHAR(255)", "STRING", "CHAR(32)", "DOUBLE", "FLOAT",
  "DECIMAL(18, 2)", "BOOLEAN", "DATE", "DATETIME", "JSON",
];

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  let data;
  try {
    data = await api.get(`/api/doris/overview${qs({ database: state.database })}`);
  } catch (error) {
    if (state.database && error.status === 404) {
      state.database = "";
      data = await api.get("/api/doris/overview");
    } else {
      throw error;
    }
  }
  if (!data.database) {
    const summaries = data.databaseSummaries || [];
    const preferred = summaries.find((db) => !db.system) || summaries[0];
    if (preferred) {
      data = await api.get(`/api/doris/overview${qs({ database: preferred.name })}`);
    }
  }
  applyOverview(data);
  drawFrame();
  if (state.table) {
    await loadTable();
  } else {
    drawNoTable();
  }
  drawResult();
  return {
    refresh: () => render(root, ctx),
    title: "Apache Doris",
    subtitle: t("doris.subtitle", { count: (data.databases || []).length }),
  };
}

function applyOverview(data) {
  state.overview = data;
  state.database = data.database || "";
  state.tables = data.tables || [];
  if (!state.table || !state.tables.some((item) => item.name === state.table)) {
    state.table = state.tables[0]?.name || "";
  }
  if (state.sqlDb !== state.database || !state.sql) {
    state.sqlDb = state.database;
    state.sql = defaultSqlForTable(state.table);
    state.sqlEdited = false;
    state.result = null;
    state.error = "";
  }
}

function defaultSqlForTable(name) {
  if (!name) return "SHOW TABLES";
  const escaped = String(name).replaceAll("`", "``");
  return `SELECT * FROM \`${escaped}\` LIMIT 50`;
}

function filteredTables() {
  const keyword = state.tableFilter.trim().toLowerCase();
  return state.tables.filter((item) => {
    if (state.modelFilter && (item.keyModel || "").toUpperCase() !== state.modelFilter) {
      return false;
    }
    if (keyword && !item.name.toLowerCase().includes(keyword)) {
      return false;
    }
    return true;
  });
}

function mysqlCommand(overview) {
  const port = overview.port || 9030;
  const user = overview.authUser || "root";
  const db = overview.database || "";
  const dbPart = db ? ` -D ${db}` : "";
  return `mysql -h 127.0.0.1 -P ${port} -u ${user}${dbPart}`;
}

function modelBadge(model) {
  const m = String(model || "").toUpperCase();
  if (m === "UNIQUE") return '<span class="badge success" style="font-size:10px;padding:0 5px">UNIQUE</span>';
  if (m === "DUPLICATE") return '<span class="badge" style="font-size:10px;padding:0 5px">DUP</span>';
  if (m === "SYSTEM") return '<span class="badge" style="font-size:10px;padding:0 5px">SYS</span>';
  return "";
}

function drawFrame() {
  const root = state.root;
  const overview = state.overview || {};
  const summaries = overview.databaseSummaries || [];
  const catalogs = overview.externalCatalogs || [];
  const isSystem = state.database.toLowerCase() === "information_schema";
  const walSize = Number(overview.walSize) || 0;
  const dbFileHint = walSize > 0
    ? `${overview.file || "doris.db"} (+WAL ${formatBytes(walSize)})`
    : (overview.file || "doris.db");
  const kmCounts = overview.keyModelCounts || {};
  const kmSummary = Object.entries(kmCounts)
    .map(([k, v]) => `${k} ${v}`)
    .join(" · ");
  const totalRowsText = overview.totalRows == null ? "—" : formatNumber(overview.totalRows);
  const totalRowsHint = overview.countsSkipped
    ? (isSystem ? t("doris.systemView") : t("sql.countsSkipped"))
    : t("sql.currentDb");
  const userDbCount = summaries.filter((db) => !db.system).length;

  const dbOptions = summaries.map((db) => {
    const tag = db.system ? t("doris.systemSuffix") : "";
    return `<option value="${esc(db.name)}" ${db.name === state.database ? "selected" : ""}>
      ${esc(t("doris.dbOption", { name: db.name, tables: db.tableCount }))}${esc(tag)}
    </option>`;
  }).join("");

  const dbChips = summaries.length > 1
    ? `<div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
        ${summaries.map((db) => {
          const active = db.name === state.database;
          const muted = !active && (db.system || !db.tableCount);
          return `<button type="button" class="btn btn-sm ${active ? "btn-primary" : ""}"
            data-db-chip="${esc(db.name)}"
            style="${muted ? "opacity:.72" : ""}">
            <span class="mono">${esc(db.name)}</span>
            <span class="badge ${active ? "" : (!db.system && db.tableCount ? "success" : "")}"
              style="${active ? "background:rgba(255,255,255,.22);color:#fff;border-color:transparent" : ""}">
              ${db.tableCount}
            </span>
          </button>`;
        }).join("")}
      </div>`
    : "";

  const modelOptions = ["UNIQUE", "DUPLICATE"];
  const hasMultipleModels = Object.keys(kmCounts).length > 1;

  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Apache Doris</h1>
        <p class="page-sub">${esc(t("doris.sub", { port: overview.port ?? 9030 }))}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn btn-primary" data-focus-sql>${icon("terminal", 16)} ${esc(t("doris.sqlQuery"))}</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:var(--gap)">
      <div class="card-body" style="padding:14px 18px">
        <div style="display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap">
          <div class="field" style="min-width:240px;flex:0 1 320px">
            <label for="doris-database">${esc(t("doris.logicalDb"))}</label>
            <select class="select" id="doris-database" data-database>${dbOptions}</select>
          </div>
          <div class="grow" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;min-height:var(--control-h)">
            ${isSystem ? `<span class="badge">${esc(t("doris.systemReadonlyBadge"))}</span>` : ""}
            <span class="soft" style="font-size:12px">
              ${overview.authEnabled
                ? `${esc(t("mysql.authUser"))} <code class="mono">${esc(overview.authUser || "root")}</code>`
                : esc(t("sql.noPasswordAuth"))}
            </span>
            ${overview.databasesTruncated ? `<span class="badge warning">${esc(t("doris.dbsTruncated"))}</span>` : ""}
          </div>
          <button type="button" class="btn" data-new-db>${icon("plus", 15)} ${esc(t("sql.newDb"))}</button>
          <button type="button" class="btn" data-scroll-catalogs>
            ${icon("plug", 15)} ${esc(t("doris.extCatalogsShort"))} <span class="badge" style="margin-left:2px">${catalogs.length}</span>
          </button>
          <button type="button" class="btn" data-copy-mysql title="${esc(mysqlCommand(overview))}">
            ${icon("copy", 15)} ${esc(t("sql.copyMysql"))}
          </button>
        </div>
        ${dbChips}
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("doris.logicalDb"))}</span>
        <span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatNumber(summaries.length)}</div>
        <div class="stat-hint">${esc(t("doris.userDbCountHint", { count: userDbCount }))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("sql.statTables"))}</span>
        <span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint truncate" title="${esc(kmSummary || state.database)}">${esc(kmSummary || state.database || "—")}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("sql.statRows"))}</span>
        <span class="stat-icon">${icon("bar-chart-3", 17)}</span></div>
        <div class="stat-value">${totalRowsText}</div>
        <div class="stat-hint">${esc(totalRowsHint)}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("common.dataFile"))}</span>
        <span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.totalSize ?? overview.size ?? 0)}</div>
        <div class="stat-hint truncate" title="${esc(dbFileHint)}">${esc(dbFileHint)}</div></div>
    </div>
    <div class="split">
      <section class="card">
        <div class="card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <h2 class="card-title">${esc(t("sql.statTables"))}</h2>
            <span class="card-meta" id="doris-table-count">${esc(t("sql.tableCount", { count: state.tables.length }))}</span>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-new-table
            ${isSystem || !state.database ? `disabled title="${esc(t("doris.selectUserDbFirst"))}"` : ""}>
            ${icon("plus", 14)} ${esc(t("sql.newTable"))}
          </button>
        </div>
        <div class="toolbar" style="padding:10px 12px;gap:8px">
          <div class="search-box" style="max-width:none;min-width:120px">
            ${icon("search", 15)}
            <input class="input" id="doris-table-filter" type="search"
              placeholder="${esc(t("sql.filterTablePh"))}" value="${esc(state.tableFilter)}">
          </div>
          ${hasMultipleModels ? `
            <select class="select" id="doris-model-filter" aria-label="${esc(t("doris.filterModelAria"))}" style="min-width:96px">
              <option value="">${esc(t("doris.allModels"))}</option>
              ${modelOptions.map((m) => `<option value="${m}" ${m === state.modelFilter ? "selected" : ""}>${m}</option>`).join("")}
            </select>` : ""}
        </div>
        <div class="list" id="doris-table-list" style="max-height:620px;overflow:auto"></div>
      </section>
      <div>
        <section class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title" id="doris-table-title">${esc(state.table || t("sql.noTableSelected"))}</h2>
              <p class="card-sub" id="doris-table-sub">${esc(t("doris.colSub"))} · <code>${esc(state.database || "")}</code> · ${formatDate(overview.mtime)}</p>
            </div>
            <div class="actions" id="doris-table-badges"></div>
          </div>
          <div class="table-wrap"><table class="table">
            <thead><tr><th>${esc(t("sql.colName"))}</th><th>${esc(t("doris.colDorisType"))}</th><th>${esc(t("doris.colAttr"))}</th><th>${esc(t("sql.colDefault"))}</th></tr></thead>
            <tbody id="doris-columns"></tbody></table></div>
          <div id="doris-ddl-wrap"></div>
        </section>
        <section class="card">
          <div class="card-head">
            <div><h2 class="card-title">${esc(t("sql.previewTitle"))}</h2>
              <p class="card-sub">${esc(t("sql.previewSub"))}</p></div>
            <span class="card-meta" id="doris-data-meta"></span>
          </div>
          <div class="table-wrap" style="max-height:340px">
            <table class="table"><thead id="doris-data-head"></thead><tbody id="doris-data-body"></tbody></table>
          </div>
        </section>
        <section class="card">
          <div class="card-head">
            <div><h2 class="card-title">${esc(t("doris.sqlQuery"))}</h2>
              <p class="card-sub">${esc(t("doris.sqlSub"))}</p></div>
            <div class="actions">
              <span class="badge mono">${esc(state.database || "")}</span>
              <button type="button" class="btn" data-clear-sql>${esc(t("common.clear"))}</button>
              <button type="button" class="btn btn-primary" data-run>${icon("play", 15)} ${esc(t("common.run"))}</button>
            </div>
          </div>
          <div class="card-body" style="padding:14px 18px">
            <textarea class="textarea" data-sql id="doris-sql" style="min-height:128px;width:100%"
              spellcheck="false" placeholder="SELECT * FROM ...">${esc(state.sql)}</textarea>
          </div>
          <div id="doris-query-result"></div>
        </section>
      </div>
    </div>
    <section class="card" id="doris-catalogs-card" style="margin-top:var(--gap)">
      <div class="card-head">
        <div>
          <h2 class="card-title">${esc(t("doris.extCatalogsTitle"))}</h2>
          <p class="card-sub">${esc(t("doris.extCatalogsSub"))}</p>
        </div>
        <button type="button" class="btn btn-sm btn-primary" data-new-catalog>${icon("plus", 14)} ${esc(t("doris.newCatalog"))}</button>
      </div>
      <div id="doris-catalogs-body">${renderCatalogsTable(catalogs)}</div>
    </section>`;

  root.querySelector("[data-refresh]").addEventListener("click", () =>
    render(state.root, state.ctx));
  root.querySelector("[data-database]").addEventListener("change", (event) =>
    switchDatabase(event.target.value));
  root.querySelectorAll("[data-db-chip]").forEach((node) => {
    node.addEventListener("click", () => switchDatabase(node.dataset.dbChip));
  });
  root.querySelector("[data-new-db]").addEventListener("click", () =>
    openCreateDatabaseModal());
  root.querySelector("[data-new-table]").addEventListener("click", () =>
    openCreateTableModal());
  root.querySelector("[data-new-catalog]").addEventListener("click", () =>
    openCreateCatalogModal(overview));
  root.querySelector("[data-scroll-catalogs]").addEventListener("click", () => {
    const el = document.getElementById("doris-catalogs-card");
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  root.querySelector("[data-copy-mysql]").addEventListener("click", async () => {
    const cmd = mysqlCommand(overview);
    await copyText(cmd);
    toast(t("common.copiedValue", { value: cmd }), "success");
  });
  root.querySelector("[data-focus-sql]").addEventListener("click", () => {
    const box = document.getElementById("doris-sql");
    if (box) {
      box.scrollIntoView({ behavior: "smooth", block: "center" });
      box.focus();
    }
  });
  root.querySelector("[data-clear-sql]").addEventListener("click", () => {
    const box = document.getElementById("doris-sql");
    if (box) {
      box.value = "";
      state.sql = "";
      state.sqlEdited = true;
      box.focus();
    }
  });
  root.querySelector("[data-run]").addEventListener("click", () => runQuery());
  root.querySelector("[data-sql]").addEventListener("input", (event) => {
    state.sql = event.target.value;
    state.sqlEdited = true;
  });
  const filterBox = document.getElementById("doris-table-filter");
  if (filterBox) {
    filterBox.addEventListener("input", () => {
      state.tableFilter = filterBox.value;
      drawTableList();
    });
  }
  const modelBox = document.getElementById("doris-model-filter");
  if (modelBox) {
    modelBox.addEventListener("change", () => {
      state.modelFilter = modelBox.value;
      drawTableList();
    });
  }
  bindCatalogActions(root);
  bindDemo(root, "doris", { onChange: () => render(state.root, state.ctx) });
  drawTableList();
}

function renderCatalogsTable(catalogs) {
  if (!catalogs.length) {
    return `<div class="card-body muted">${esc(t("doris.noCatalogs"))}</div>`;
  }
  const rows = catalogs.map((cat) => `
    <tr>
      <td class="mono" style="font-weight:600">${esc(cat.name)}</td>
      <td><span class="badge">${esc(cat.catalogType || "jdbc")}</span></td>
      <td class="mono">${esc(cat.host)}:${esc(cat.port)} / ${esc(cat.database)}</td>
      <td class="mono">${esc(cat.user)}</td>
      <td class="mono muted">${esc(cat.driverClass || "—")}</td>
      <td class="right" style="white-space:nowrap">
        <button type="button" class="btn btn-sm" data-view-catalog="${esc(cat.name)}">DDL</button>
        <button type="button" class="btn btn-sm btn-danger" data-drop-catalog="${esc(cat.name)}">${esc(t("common.delete"))}</button>
      </td>
    </tr>`).join("");
  return `<div class="table-wrap"><table class="table">
    <thead><tr><th>${esc(t("doris.catName"))}</th><th>${esc(t("common.type"))}</th><th>${esc(t("doris.catTarget"))}</th><th>${esc(t("doris.catUser"))}</th><th>${esc(t("doris.catDriver"))}</th><th class="right">${esc(t("common.actions"))}</th></tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

function bindCatalogActions(root) {
  const catalogs = (state.overview && state.overview.externalCatalogs) || [];
  root.querySelectorAll("[data-view-catalog]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cat = catalogs.find((item) => item.name === btn.dataset.viewCatalog);
      if (!cat) return;
      openModal({
        title: t("doris.catDdlTitle", { name: cat.name }),
        slim: false,
        body: `<div class="preview-box"><pre>${esc(cat.createSql || "")}</pre></div>`,
        footer: `
          <button type="button" class="btn" data-copy-cat-ddl>${icon("copy", 15)} ${esc(t("common.copy"))}</button>
          <button type="button" class="btn btn-primary" data-close>${esc(t("common.close"))}</button>`,
        onMount: (m) => {
          m.footer.querySelector("[data-copy-cat-ddl]").addEventListener("click", async () => {
            await copyText(cat.createSql || "");
            toast(t("doris.catDdlCopied"), "success");
          });
        },
      });
    });
  });
  root.querySelectorAll("[data-drop-catalog]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const name = btn.dataset.dropCatalog;
      if (!await confirmDialog({
        title: t("doris.dropCatTitle"),
        message: t("doris.dropCatConfirm", { name }),
        confirmText: t("common.delete"),
        danger: true,
      })) return;
      try {
        await api.del(`/api/doris/catalogs/${encodeURIComponent(name)}`);
        toast(t("doris.catDeleted", { name }), "success");
        await render(state.root, state.ctx);
      } catch (error) {
        showError(error);
      }
    });
  });
}

async function switchDatabase(name) {
  if (!name || name === state.database) return;
  state.database = name;
  state.table = "";
  state.tableFilter = "";
  state.modelFilter = "";
  state.sql = "";
  state.sqlDb = "";
  state.sqlEdited = false;
  state.result = null;
  state.error = "";
  try {
    await render(state.root, state.ctx);
  } catch (error) {
    showError(error);
  }
}

function drawTableList() {
  const holder = document.getElementById("doris-table-list");
  const countEl = document.getElementById("doris-table-count");
  if (!holder) return;
  const items = filteredTables();
  if (countEl) {
    countEl.textContent = items.length === state.tables.length
      ? t("sql.tableCount", { count: state.tables.length })
      : t("sql.tableCountFiltered", { shown: items.length, total: state.tables.length });
  }
  holder.innerHTML = items.map((item) => {
    const rowBadge = item.rows == null ? "—" : formatNumber(item.rows);
    return `
      <button type="button" class="list-item ${item.name === state.table ? "active" : ""}"
        data-table="${esc(item.name)}" title="${esc(item.name)}">
        <span class="icon">${icon("database", 16)}</span>
        <span class="list-label">${esc(item.name)}</span>
        ${modelBadge(item.keyModel)}
        <span class="list-badge">${rowBadge}</span>
      </button>`;
  }).join("") || (state.tables.length
    ? `<div class="list-empty">${esc(t("sql.noMatchingTables"))}</div>`
    : `<div class="list-empty">${esc(t("sql.noTablesInDb"))}</div>`);

  holder.querySelectorAll("[data-table]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.table = node.dataset.table;
      if (!state.sqlEdited) {
        state.sql = defaultSqlForTable(state.table);
        state.sqlDb = state.database;
        const sqlBox = document.getElementById("doris-sql");
        if (sqlBox) sqlBox.value = state.sql;
      }
      holder.querySelectorAll("[data-table]").forEach((el) => {
        el.classList.toggle("active", el.dataset.table === state.table);
      });
      const titleEl = document.getElementById("doris-table-title");
      if (titleEl) titleEl.textContent = state.table;
      await loadTable();
    });
  });
}

async function loadTable() {
  const columnsHolder = document.getElementById("doris-columns");
  const headHolder = document.getElementById("doris-data-head");
  const bodyHolder = document.getElementById("doris-data-body");
  const ddlHolder = document.getElementById("doris-ddl-wrap");
  if (!columnsHolder || !headHolder || !bodyHolder) return;
  columnsHolder.innerHTML = `<tr><td colspan="4">${spinner(t("sql.loadingCols"))}</td></tr>`;
  headHolder.innerHTML = "";
  bodyHolder.innerHTML = `<tr><td>${spinner(t("sql.loadingData"))}</td></tr>`;
  if (ddlHolder) ddlHolder.innerHTML = "";
  try {
    const data = await api.get(
      `/api/doris/table${qs({ database: state.database, name: state.table })}`);
    state.tableData = data;
    drawColumns(data);
    drawData(data);
  } catch (error) {
    columnsHolder.innerHTML = "";
    bodyHolder.innerHTML = "";
    showError(error);
  }
}

function drawColumns(data) {
  const holder = document.getElementById("doris-columns");
  const badges = document.getElementById("doris-table-badges");
  const ddlHolder = document.getElementById("doris-ddl-wrap");
  if (!holder) return;
  const keyCols = new Set(data.keyColumns || []);
  holder.innerHTML = (data.columns || []).map((col) => {
    const tags = [];
    if (keyCols.has(col.name)) tags.push('<span class="badge success">KEY</span>');
    if (!col.nullable) tags.push('<span class="badge">NOT NULL</span>');
    if (col.auto_increment) tags.push('<span class="badge">AUTO_INC</span>');
    return `
      <tr>
        <td class="mono">${esc(col.name)}</td>
        <td class="mono muted">${esc(col.type || "—")}</td>
        <td>${tags.join(" ") || "—"}</td>
        <td class="mono muted">${col.default === null || col.default === undefined ? "—" : esc(col.default)}</td>
      </tr>`;
  }).join("") || `<tr><td colspan="4" class="muted">${esc(t("sql.noCols"))}</td></tr>`;

  if (badges) {
    const keyInfo = (data.keyColumns || []).length
      ? `<span class="badge mono">KEY(${esc(data.keyColumns.join(", "))})</span>`
      : "";
    const meta = `<span class="card-meta">${esc(t("sql.colCount", { count: (data.columns || []).length }))}</span>`;
    badges.innerHTML = `${modelBadge(data.keyModel)}${keyInfo}${meta}`;
  }

  if (ddlHolder) {
    if (data.createSql) {
      ddlHolder.innerHTML = `
        <details style="border-top:1px solid var(--border);padding:10px 18px">
          <summary style="cursor:pointer;font-size:12.5px;color:var(--text-soft);user-select:none">
            ${esc(t("doris.viewCreateDdl"))}
          </summary>
          <div class="preview-box" style="margin-top:8px;position:relative">
            <button type="button" class="btn btn-sm" data-copy-ddl
              style="position:absolute;top:8px;right:8px">${icon("copy", 14)} ${esc(t("common.copy"))}</button>
            <pre style="padding-right:70px">${esc(data.createSql)}</pre>
          </div>
        </details>`;
      ddlHolder.querySelector("[data-copy-ddl]").addEventListener("click", async () => {
        await copyText(data.createSql);
        toast(t("doris.ddlCopied"), "success");
      });
    } else {
      ddlHolder.innerHTML = "";
    }
  }
}

function drawData(data) {
  const head = document.getElementById("doris-data-head");
  const body = document.getElementById("doris-data-body");
  const meta = document.getElementById("doris-data-meta");
  if (!head || !body) return;
  const names = data.columnNames || (data.columns || []).map((item) => item.name);
  head.innerHTML = `<tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr>`;
  body.innerHTML = (data.rows || []).map((row) => `
    <tr>${row.map((value) => {
      const text = value === null || value === undefined ? "" : String(typeof value === "object" ? JSON.stringify(value) : value);
      return `<td class="mono" style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(text)}">${cell(value)}</td>`;
    }).join("")}</tr>`)
    .join("") || `<tr><td colspan="${Math.max(1, names.length)}">
      <div class="muted" style="padding:14px;text-align:center">${esc(t("sql.emptyTable"))}</div></td></tr>`;
  const totalText = data.totalRows == null ? t("common.unknown") : formatNumber(data.totalRows);
  if (meta) {
    meta.textContent = t(data.truncated ? "doris.showingRowsTruncated" : "sql.showingRows", {
      shown: formatNumber(data.rowCount),
      total: totalText,
    });
  }
}

function drawNoTable() {
  const columnsHolder = document.getElementById("doris-columns");
  const headHolder = document.getElementById("doris-data-head");
  const bodyHolder = document.getElementById("doris-data-body");
  const badges = document.getElementById("doris-table-badges");
  const ddlHolder = document.getElementById("doris-ddl-wrap");
  if (badges) badges.innerHTML = "";
  if (ddlHolder) ddlHolder.innerHTML = "";
  if (columnsHolder) {
    columnsHolder.innerHTML = `<tr><td colspan="4"><div class="empty">
      <div class="empty-icon">${icon("database", 24)}</div>
      <h3>${esc(t("sql.dbNoTables", { db: state.database || t("sql.currentDb") }))}</h3>
      <p>${esc(t("doris.noTablesTip", { port: state.overview?.port || 9030 }))}</p>
    </div></td></tr>`;
  }
  if (headHolder) headHolder.innerHTML = "";
  if (bodyHolder) {
    bodyHolder.innerHTML = `<tr><td class="muted" style="padding:14px 16px">${esc(t("sql.selectTableHint"))}</td></tr>`;
  }
}

async function runQuery() {
  const box = document.getElementById("doris-sql");
  if (!box) return;
  state.sql = box.value;
  state.sqlDb = state.database;
  state.result = null;
  state.error = "";
  drawResult(spinner(t("sql.running")));
  try {
    state.result = await api.post("/api/doris/query", {
      database: state.database,
      sql: state.sql,
    });
    drawResult();
    toast(t("sql.returnedRows", { count: state.result.rowCount }), "success");
  } catch (error) {
    state.error = error.message || String(error);
    drawResult();
    showError(error);
  }
}

function drawResult(placeholder = "") {
  const holder = document.getElementById("doris-query-result");
  if (!holder) return;
  if (placeholder) {
    holder.innerHTML = `<div class="result-note">${placeholder}</div>`;
    return;
  }
  if (state.error) {
    holder.innerHTML = `<div class="preview-box"><pre>${esc(state.error)}</pre></div>`;
    return;
  }
  if (!state.result) {
    holder.innerHTML = `<div class="result-note">${esc(t("sql.resultPlaceholder"))}</div>`;
    return;
  }
  const result = state.result;
  const names = result.columns || [];
  const rows = result.rows || [];
  const dbLabel = result.database || state.database;
  const hint = (dbLabel
    ? t("sql.resultMetaDb", { db: esc(dbLabel), rows: formatNumber(result.rowCount), ms: result.elapsedMs ?? 0 })
    : t("sql.resultMeta", { rows: formatNumber(result.rowCount), ms: result.elapsedMs ?? 0 }))
    + (result.truncated ? ` · <span class="badge warning">${esc(t("sql.truncated"))}</span>` : "");
  holder.innerHTML = `
    <div class="result-note">${hint}</div>
    <div class="table-wrap" style="max-height:360px"><table class="table">
      <thead><tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map((row) => `<tr>${row.map((value) => {
        const text = value === null || value === undefined ? "" : String(typeof value === "object" ? JSON.stringify(value) : value);
        return `<td class="mono" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(text)}">${cell(value)}</td>`;
      }).join("")}</tr>`).join("")}
      </tbody></table></div>`;
}

function openCreateDatabaseModal() {
  openModal({
    title: t("doris.newDbTitle"),
    slim: true,
    body: `
      <div class="field">
        <label for="doris-new-db-name">${esc(t("sql.dbNameLabel"))}</label>
        <input class="input mono" id="doris-new-db-name" placeholder="analytics_dw" autocomplete="off">
        <span class="hint">${esc(t("doris.dbNameHint"))}</span>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>${esc(t("common.cancel"))}</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("sql.createDb"))}</button>`,
    onMount: (modal) => {
      const inp = modal.body.querySelector("#doris-new-db-name");
      const submit = modal.footer.querySelector("[data-submit]");
      inp.focus();
      const go = async () => {
        const name = inp.value.trim();
        if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
          toast(t("doris.invalidDbName"), "error");
          inp.focus();
          return;
        }
        setBusy(submit, true, t("common.creating"));
        try {
          const data = await api.post("/api/doris/databases", { name });
          modal.close();
          toast(t("sql.dbCreated", { name: data.database }), "success");
          state.database = data.database;
          state.table = "";
          state.sql = "";
          state.sqlDb = "";
          state.sqlEdited = false;
          await render(state.root, state.ctx);
        } catch (error) {
          showError(error);
        } finally {
          setBusy(submit, false);
        }
      };
      submit.addEventListener("click", go);
      inp.addEventListener("keydown", (event) => {
        if (event.key === "Enter") go();
      });
    },
  });
}

function openCreateTableModal() {
  const columns = [
    { name: "id", type: "BIGINT", isKey: true, nullable: false, autoIncrement: false, default: "" },
    { name: "name", type: "VARCHAR(255)", isKey: false, nullable: true, autoIncrement: false, default: "" },
  ];

  openModal({
    title: t("doris.newTableTitle", { db: state.database }),
    wide: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="form-grid">
          <div class="field">
            <label for="doris-new-tbl-name">${esc(t("sql.tableNameLabel"))}</label>
            <input class="input mono" id="doris-new-tbl-name" placeholder="fact_orders" autocomplete="off">
          </div>
          <div class="field">
            <label for="doris-new-tbl-model">${esc(t("doris.keyModelLabel"))}</label>
            <select class="select mono" id="doris-new-tbl-model">
              <option value="DUPLICATE">${esc(t("doris.modelDup"))}</option>
              <option value="UNIQUE">${esc(t("doris.modelUnique"))}</option>
            </select>
          </div>
        </div>
        <div class="field">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
            <label>${esc(t("sql.colDefsLabel"))}</label>
            <button type="button" class="btn btn-sm" data-add-col>${icon("plus", 14)} ${esc(t("sql.addCol"))}</button>
          </div>
          <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px">
            <table class="table">
              <thead>
                <tr>
                  <th style="min-width:130px">${esc(t("sql.colName"))}</th>
                  <th style="min-width:140px">${esc(t("common.type"))}</th>
                  <th class="center" style="width:52px">${esc(t("doris.colKey"))}</th>
                  <th class="center" style="width:52px">${esc(t("doris.colNullable"))}</th>
                  <th class="center" style="width:52px">${esc(t("sql.colAutoInc"))}</th>
                  <th style="min-width:110px">${esc(t("sql.colDefault"))}</th>
                  <th style="width:40px"></th>
                </tr>
              </thead>
              <tbody data-col-rows></tbody>
            </table>
          </div>
        </div>
        <div class="field">
          <label>${esc(t("sql.ddlPreview"))}</label>
          <div class="preview-box" style="padding:10px 12px;border-radius:8px"><pre data-ddl-preview></pre></div>
        </div>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>${esc(t("common.cancel"))}</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("sql.createTable"))}</button>`,
    onMount: (modal) => {
      const nameInput = modal.body.querySelector("#doris-new-tbl-name");
      const modelSelect = modal.body.querySelector("#doris-new-tbl-model");
      const rowsBody = modal.body.querySelector("[data-col-rows]");
      const previewEl = modal.body.querySelector("[data-ddl-preview]");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();

      const q = (s) => "`" + String(s).replaceAll("`", "``") + "`";
      const updatePreview = () => {
        const name = nameInput.value.trim() || "table_name";
        const model = modelSelect.value;
        const valid = columns.filter((c) => c.name.trim());
        const keyCols = valid.filter((c) => c.isKey).map((c) => c.name.trim());
        const defs = valid.map((c) => {
          const parts = [q(c.name.trim()), c.type];
          if (!c.nullable || (c.isKey && model === "UNIQUE")) parts.push("NOT NULL");
          if (c.autoIncrement) parts.push("AUTO_INCREMENT");
          if (c.default.trim()) parts.push(`DEFAULT ${c.default.trim()}`);
          return `  ${parts.join(" ")}`;
        });
        const keyLine = keyCols.length ? `${model} KEY(${keyCols.map(q).join(", ")})` : `${model} KEY(/* ${t("doris.selectKeyComment")} */)`;
        const distCol = keyCols[0] ? q(keyCols[0]) : "`...`";
        previewEl.textContent =
          `CREATE TABLE ${q(name)} (\n${defs.join(",\n")}\n)\n${keyLine}\nDISTRIBUTED BY HASH(${distCol}) BUCKETS 1\nPROPERTIES ("replication_num" = "1");`;
      };

      const drawRows = () => {
        rowsBody.innerHTML = columns.map((col, idx) => `
          <tr data-col-idx="${idx}">
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="name"
              value="${esc(col.name)}" placeholder="col_${idx + 1}"></td>
            <td><select class="select mono" style="height:30px;min-height:30px" data-field="type">
              ${DORIS_TYPES.map((tp) => `<option value="${esc(tp)}" ${tp === col.type ? "selected" : ""}>${esc(tp)}</option>`).join("")}
            </select></td>
            <td class="center"><input type="checkbox" data-field="isKey" ${col.isKey ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="nullable" ${col.nullable ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="autoIncrement" ${col.autoIncrement ? "checked" : ""}></td>
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="default"
              value="${esc(col.default)}" placeholder="${esc(t("common.optional"))}"></td>
            <td class="center">
              <button type="button" class="icon-btn danger" data-remove-col="${idx}"
                ${columns.length <= 1 ? "disabled" : ""}>${icon("trash-2", 15)}</button>
            </td>
          </tr>`).join("");
        rowsBody.querySelectorAll("[data-col-idx]").forEach((tr) => {
          const idx = Number(tr.dataset.colIdx);
          tr.querySelectorAll("[data-field]").forEach((el) => {
            const field = el.dataset.field;
            const ev = el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input";
            el.addEventListener(ev, () => {
              columns[idx][field] = el.type === "checkbox" ? el.checked : el.value;
              updatePreview();
            });
          });
        });
        rowsBody.querySelectorAll("[data-remove-col]").forEach((btn) => {
          btn.addEventListener("click", () => {
            if (columns.length <= 1) return;
            columns.splice(Number(btn.dataset.removeCol), 1);
            drawRows();
            updatePreview();
          });
        });
      };

      modal.body.querySelector("[data-add-col]").addEventListener("click", () => {
        columns.push({ name: "", type: "STRING", isKey: false, nullable: true, autoIncrement: false, default: "" });
        drawRows();
        const inputs = rowsBody.querySelectorAll('input[data-field="name"]');
        if (inputs.length) inputs[inputs.length - 1].focus();
        updatePreview();
      });
      nameInput.addEventListener("input", updatePreview);
      modelSelect.addEventListener("change", updatePreview);
      submit.addEventListener("click", async () => {
        const name = nameInput.value.trim();
        if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
          toast(t("sql.invalidTableName"), "error");
          nameInput.focus();
          return;
        }
        const cleaned = columns.map((c) => ({
          name: c.name.trim(),
          type: c.type,
          isKey: c.isKey,
          nullable: c.nullable,
          autoIncrement: c.autoIncrement,
          default: c.default.trim(),
        }));
        if (cleaned.some((c) => !c.name)) {
          toast(t("sql.emptyColName"), "error");
          return;
        }
        if (!cleaned.some((c) => c.isKey)) {
          toast(t("doris.keyColRequired"), "error");
          return;
        }
        setBusy(submit, true, t("common.creating"));
        try {
          const data = await api.post("/api/doris/tables", {
            database: state.database,
            name,
            keyModel: modelSelect.value,
            columns: cleaned,
          });
          modal.close();
          toast(t("sql.tableCreatedInDb", { db: data.database, name: data.name }), "success");
          state.table = data.name;
          state.sql = defaultSqlForTable(data.name);
          state.sqlDb = data.database;
          state.sqlEdited = false;
          await render(state.root, state.ctx);
        } catch (error) {
          showError(error);
        } finally {
          setBusy(submit, false);
        }
      });

      drawRows();
      updatePreview();
    },
  });
}

function openCreateCatalogModal() {
  openModal({
    title: t("doris.newCatTitle"),
    slim: false,
    body: `
      <div style="display:flex;flex-direction:column;gap:12px">
        <div class="field">
          <label for="doris-cat-name">${esc(t("doris.catName"))}</label>
          <input class="input mono" id="doris-cat-name" placeholder="pg_analytics" autocomplete="off">
        </div>
        <div class="field">
          <label for="doris-cat-url">JDBC URL</label>
          <input class="input mono" id="doris-cat-url" value="jdbc:postgresql://127.0.0.1:5432/" autocomplete="off">
          <span class="hint">${esc(t("doris.catUrlHint"))}</span>
        </div>
        <div class="form-grid">
          <div class="field">
            <label for="doris-cat-user">${esc(t("sql.username"))}</label>
            <input class="input mono" id="doris-cat-user" value="postgres" autocomplete="off">
          </div>
          <div class="field">
            <label for="doris-cat-pass">${esc(t("sql.password"))}</label>
            <input class="input mono" id="doris-cat-pass" type="password" autocomplete="new-password">
          </div>
        </div>
        <div class="field">
          <label for="doris-cat-driver">${esc(t("doris.catDriver"))}</label>
          <input class="input mono" id="doris-cat-driver" value="org.postgresql.Driver" autocomplete="off">
        </div>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>${esc(t("common.cancel"))}</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("doris.createCat"))}</button>`,
    onMount: (modal) => {
      const nameInput = modal.body.querySelector("#doris-cat-name");
      const urlInput = modal.body.querySelector("#doris-cat-url");
      const userInput = modal.body.querySelector("#doris-cat-user");
      const passInput = modal.body.querySelector("#doris-cat-pass");
      const driverInput = modal.body.querySelector("#doris-cat-driver");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();
      submit.addEventListener("click", async () => {
        const name = nameInput.value.trim();
        const jdbcUrl = urlInput.value.trim();
        const user = userInput.value.trim();
        const password = passInput.value;
        const driverClass = driverInput.value.trim() || "org.postgresql.Driver";
        if (!name || !jdbcUrl || !user || !password) {
          toast(t("doris.catFieldsRequired"), "error");
          return;
        }
        setBusy(submit, true, t("common.creating"));
        try {
          await api.post("/api/doris/catalogs", {
            name, jdbcUrl, user, password, driverClass,
          });
          modal.close();
          toast(t("doris.catCreated", { name }), "success");
          await render(state.root, state.ctx);
        } catch (error) {
          showError(error);
        } finally {
          setBusy(submit, false);
        }
      });
    },
  });
}

function cell(value) {
  if (value === null || value === undefined) {
    return '<span class="muted">NULL</span>';
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  return esc(typeof value === "object" ? JSON.stringify(value) : String(value));
}
