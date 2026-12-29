// DorisCompat 控制台：逻辑数据库、表清单/键模型筛选、DDL/外部目录、数据预览与只读 SQL 查询。
import { api, qs } from "../assets/api.js";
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
  // 首次加载未选库时自动选中第一个用户库，避免首页空白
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
    subtitle: `DorisCompat v1 · MySQL 协议 · ${(data.databases || []).length} 个数据库`,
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

// ---------------------------------------------------------------- 外框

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
    ? (isSystem ? "系统视图" : "大库/超时已跳过全表计数")
    : "当前库";
  const userDbCount = summaries.filter((db) => !db.system).length;

  const dbOptions = summaries.map((db) => {
    const tag = db.system ? " · 系统" : "";
    return `<option value="${esc(db.name)}" ${db.name === state.database ? "selected" : ""}>
      ${esc(db.name)}（${db.tableCount} 张表）${tag}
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
        <p class="page-sub">DorisCompat v1 · MySQL 协议 · Duplicate / Unique Key · 端口 ${esc(overview.port ?? 9030)}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
        <button class="btn btn-primary" data-focus-sql>${icon("terminal", 16)} SQL 查询</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:var(--gap)">
      <div class="card-body" style="padding:14px 18px">
        <div style="display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap">
          <div class="field" style="min-width:240px;flex:0 1 320px">
            <label for="doris-database">逻辑数据库</label>
            <select class="select" id="doris-database" data-database>${dbOptions}</select>
          </div>
          <div class="grow" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;min-height:var(--control-h)">
            ${isSystem ? '<span class="badge">系统只读库</span>' : ""}
            <span class="soft" style="font-size:12px">
              ${overview.authEnabled
                ? `认证用户：<code class="mono">${esc(overview.authUser || "root")}</code>`
                : "未配置密码认证"}
            </span>
            ${overview.databasesTruncated ? '<span class="badge warning">库清单已截断</span>' : ""}
          </div>
          <button type="button" class="btn" data-new-db>${icon("plus", 15)} 新建数据库</button>
          <button type="button" class="btn" data-scroll-catalogs>
            ${icon("plug", 15)} 外部目录 <span class="badge" style="margin-left:2px">${catalogs.length}</span>
          </button>
          <button type="button" class="btn" data-copy-mysql title="${esc(mysqlCommand(overview))}">
            ${icon("copy", 15)} 复制 mysql
          </button>
        </div>
        ${dbChips}
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">逻辑数据库</span>
        <span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatNumber(summaries.length)}</div>
        <div class="stat-hint">${userDbCount} 个用户库 · 含 information_schema</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">表</span>
        <span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint truncate" title="${esc(kmSummary || state.database)}">${esc(kmSummary || state.database || "—")}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">总行数</span>
        <span class="stat-icon">${icon("bar-chart-3", 17)}</span></div>
        <div class="stat-value">${totalRowsText}</div>
        <div class="stat-hint">${totalRowsHint}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span>
        <span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.totalSize ?? overview.size ?? 0)}</div>
        <div class="stat-hint truncate" title="${esc(dbFileHint)}">${esc(dbFileHint)}</div></div>
    </div>
    <div class="split">
      <section class="card">
        <div class="card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <h2 class="card-title">表</h2>
            <span class="card-meta" id="doris-table-count">${state.tables.length} 张</span>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-new-table
            ${isSystem || !state.database ? 'disabled title="请先选择一个用户数据库"' : ""}>
            ${icon("plus", 14)} 新建表
          </button>
        </div>
        <div class="toolbar" style="padding:10px 12px;gap:8px">
          <div class="search-box" style="max-width:none;min-width:120px">
            ${icon("search", 15)}
            <input class="input" id="doris-table-filter" type="search"
              placeholder="筛选表名…" value="${esc(state.tableFilter)}">
          </div>
          ${hasMultipleModels ? `
            <select class="select" id="doris-model-filter" aria-label="筛选键模型" style="min-width:96px">
              <option value="">全部模型</option>
              ${modelOptions.map((m) => `<option value="${m}" ${m === state.modelFilter ? "selected" : ""}>${m}</option>`).join("")}
            </select>` : ""}
        </div>
        <div class="list" id="doris-table-list" style="max-height:620px;overflow:auto"></div>
      </section>
      <div>
        <section class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title" id="doris-table-title">${esc(state.table || "未选择表")}</h2>
              <p class="card-sub" id="doris-table-sub">Doris 列结构 · <code>${esc(state.database || "")}</code> · ${formatDate(overview.mtime)}</p>
            </div>
            <div class="actions" id="doris-table-badges"></div>
          </div>
          <div class="table-wrap"><table class="table">
            <thead><tr><th>列名</th><th>Doris 类型</th><th>属性</th><th>默认值</th></tr></thead>
            <tbody id="doris-columns"></tbody></table></div>
          <div id="doris-ddl-wrap"></div>
        </section>
        <section class="card">
          <div class="card-head">
            <div><h2 class="card-title">数据预览</h2>
              <p class="card-sub">前 100 行；BLOB 以 \\x 十六进制展示</p></div>
            <span class="card-meta" id="doris-data-meta"></span>
          </div>
          <div class="table-wrap" style="max-height:340px">
            <table class="table"><thead id="doris-data-head"></thead><tbody id="doris-data-body"></tbody></table>
          </div>
        </section>
        <section class="card">
          <div class="card-head">
            <div><h2 class="card-title">SQL 查询</h2>
              <p class="card-sub">只读：SELECT / SHOW / DESC，最多 500 行，5 秒超时</p></div>
            <div class="actions">
              <span class="badge mono">${esc(state.database || "")}</span>
              <button type="button" class="btn" data-clear-sql>清空</button>
              <button type="button" class="btn btn-primary" data-run>${icon("play", 15)} 执行</button>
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
          <h2 class="card-title">外部目录（External Catalogs）</h2>
          <p class="card-sub">JDBC 联邦查询目录；密码已脱敏存储在本地凭证文件中</p>
        </div>
        <button type="button" class="btn btn-sm btn-primary" data-new-catalog>${icon("plus", 14)} 新建目录</button>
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
    toast(`已复制：${cmd}`, "success");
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
    return `<div class="card-body muted">暂无外部目录；点击右上角「新建目录」添加 PostgreSQL JDBC 联邦目录。</div>`;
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
        <button type="button" class="btn btn-sm btn-danger" data-drop-catalog="${esc(cat.name)}">删除</button>
      </td>
    </tr>`).join("");
  return `<div class="table-wrap"><table class="table">
    <thead><tr><th>目录名</th><th>类型</th><th>目标地址</th><th>用户</th><th>驱动类</th><th class="right">操作</th></tr></thead>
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
        title: `外部目录 DDL：${cat.name}`,
        slim: false,
        body: `<div class="preview-box"><pre>${esc(cat.createSql || "")}</pre></div>`,
        footer: `
          <button type="button" class="btn" data-copy-cat-ddl>${icon("copy", 15)} 复制</button>
          <button type="button" class="btn btn-primary" data-close>关闭</button>`,
        onMount: (m) => {
          m.footer.querySelector("[data-copy-cat-ddl]").addEventListener("click", async () => {
            await copyText(cat.createSql || "");
            toast("已复制 DDL", "success");
          });
        },
      });
    });
  });
  root.querySelectorAll("[data-drop-catalog]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const name = btn.dataset.dropCatalog;
      if (!await confirmDialog({
        title: "删除外部目录",
        message: `确定删除外部目录「${name}」吗？这不会影响远端数据库本身。`,
        confirmText: "删除",
        danger: true,
      })) return;
      try {
        await api.del(`/api/doris/catalogs/${encodeURIComponent(name)}`);
        toast(`已删除外部目录 ${name}`, "success");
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
      ? `${state.tables.length} 张`
      : `${items.length} / ${state.tables.length} 张`;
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
    ? `<div class="list-empty">没有匹配当前筛选条件的表。</div>`
    : `<div class="list-empty">当前数据库还没有表。</div>`);

  holder.querySelectorAll("[data-table]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.table = node.dataset.table;
      if (!state.sqlEdited) {
        state.sql = defaultSqlForTable(state.table);
        state.sqlDb = state.database;
        const sqlBox = document.getElementById("doris-sql");
        if (sqlBox) sqlBox.value = state.sql;
      }
      // 仅更新高亮状态与右侧详情面板，避免整页重绘丢失滚动位置
      holder.querySelectorAll("[data-table]").forEach((el) => {
        el.classList.toggle("active", el.dataset.table === state.table);
      });
      const titleEl = document.getElementById("doris-table-title");
      if (titleEl) titleEl.textContent = state.table;
      await loadTable();
    });
  });
}

// ---------------------------------------------------------------- 表详情与预览

async function loadTable() {
  const columnsHolder = document.getElementById("doris-columns");
  const headHolder = document.getElementById("doris-data-head");
  const bodyHolder = document.getElementById("doris-data-body");
  const ddlHolder = document.getElementById("doris-ddl-wrap");
  if (!columnsHolder || !headHolder || !bodyHolder) return;
  columnsHolder.innerHTML = `<tr><td colspan="4">${spinner("读取列结构…")}</td></tr>`;
  headHolder.innerHTML = "";
  bodyHolder.innerHTML = `<tr><td>${spinner("读取数据…")}</td></tr>`;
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
  }).join("") || `<tr><td colspan="4" class="muted">没有列</td></tr>`;

  if (badges) {
    const keyInfo = (data.keyColumns || []).length
      ? `<span class="badge mono">KEY(${esc(data.keyColumns.join(", "))})</span>`
      : "";
    const meta = `<span class="card-meta">${(data.columns || []).length} 列</span>`;
    badges.innerHTML = `${modelBadge(data.keyModel)}${keyInfo}${meta}`;
  }

  if (ddlHolder) {
    if (data.createSql) {
      ddlHolder.innerHTML = `
        <details style="border-top:1px solid var(--border);padding:10px 18px">
          <summary style="cursor:pointer;font-size:12.5px;color:var(--text-soft);user-select:none">
            查看 CREATE TABLE DDL
          </summary>
          <div class="preview-box" style="margin-top:8px;position:relative">
            <button type="button" class="btn btn-sm" data-copy-ddl
              style="position:absolute;top:8px;right:8px">${icon("copy", 14)} 复制</button>
            <pre style="padding-right:70px">${esc(data.createSql)}</pre>
          </div>
        </details>`;
      ddlHolder.querySelector("[data-copy-ddl]").addEventListener("click", async () => {
        await copyText(data.createSql);
        toast("已复制 CREATE TABLE DDL", "success");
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
      <div class="muted" style="padding:14px;text-align:center">这张表还没有数据</div></td></tr>`;
  const totalText = data.totalRows == null ? "未知" : formatNumber(data.totalRows);
  if (meta) {
    meta.textContent = `显示 ${formatNumber(data.rowCount)} / ${totalText} 行${data.truncated ? "（已截断）" : ""}`;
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
      <h3>${esc(state.database || "当前库")} 还没有表</h3>
      <p>点击左侧「新建表」创建 Doris 表，或通过 MySQL 协议连接端口 ${esc(state.overview?.port || 9030)}。</p>
    </div></td></tr>`;
  }
  if (headHolder) headHolder.innerHTML = "";
  if (bodyHolder) {
    bodyHolder.innerHTML = `<tr><td class="muted" style="padding:14px 16px">选择左侧的表后，这里显示前 100 行。</td></tr>`;
  }
}

// ---------------------------------------------------------------- SQL 查询

async function runQuery() {
  const box = document.getElementById("doris-sql");
  if (!box) return;
  state.sql = box.value;
  state.sqlDb = state.database;
  state.result = null;
  state.error = "";
  drawResult(spinner("执行中…"));
  try {
    state.result = await api.post("/api/doris/query", {
      database: state.database,
      sql: state.sql,
    });
    drawResult();
    toast(`返回 ${state.result.rowCount} 行`, "success");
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
    holder.innerHTML = `<div class="result-note">执行只读 SQL 后，结果会显示在这里。</div>`;
    return;
  }
  const result = state.result;
  const names = result.columns || [];
  const rows = result.rows || [];
  const dbLabel = result.database || state.database;
  const hint = `${dbLabel ? `库 <code class="mono">${esc(dbLabel)}</code> · ` : ""}返回 ${formatNumber(result.rowCount)} 行 · ${result.elapsedMs ?? 0} ms`
    + (result.truncated ? ' · <span class="badge warning">结果已截断</span>' : "");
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

// ---------------------------------------------------------------- 管理弹窗

function openCreateDatabaseModal() {
  openModal({
    title: "新建 Doris 数据库",
    slim: true,
    body: `
      <div class="field">
        <label for="doris-new-db-name">数据库名称</label>
        <input class="input mono" id="doris-new-db-name" placeholder="analytics_dw" autocomplete="off">
        <span class="hint">以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）</span>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} 创建数据库</button>`,
    onMount: (modal) => {
      const inp = modal.body.querySelector("#doris-new-db-name");
      const submit = modal.footer.querySelector("[data-submit]");
      inp.focus();
      const go = async () => {
        const name = inp.value.trim();
        if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
          toast("数据库名必须以字母或下划线开头（1-63 位）", "error");
          inp.focus();
          return;
        }
        setBusy(submit, true, "创建中…");
        try {
          const data = await api.post("/api/doris/databases", { name });
          modal.close();
          toast(`已创建数据库 ${data.database}`, "success");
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
    title: `新建 Doris 表（${state.database}）`,
    wide: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="form-grid">
          <div class="field">
            <label for="doris-new-tbl-name">表名</label>
            <input class="input mono" id="doris-new-tbl-name" placeholder="fact_orders" autocomplete="off">
          </div>
          <div class="field">
            <label for="doris-new-tbl-model">键模型</label>
            <select class="select mono" id="doris-new-tbl-model">
              <option value="DUPLICATE">DUPLICATE KEY（明细模型）</option>
              <option value="UNIQUE">UNIQUE KEY（主键唯一模型）</option>
            </select>
          </div>
        </div>
        <div class="field">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
            <label>列定义</label>
            <button type="button" class="btn btn-sm" data-add-col>${icon("plus", 14)} 添加列</button>
          </div>
          <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px">
            <table class="table">
              <thead>
                <tr>
                  <th style="min-width:130px">列名</th>
                  <th style="min-width:140px">类型</th>
                  <th class="center" style="width:52px">键列</th>
                  <th class="center" style="width:52px">可空</th>
                  <th class="center" style="width:52px">自增</th>
                  <th style="min-width:110px">默认值</th>
                  <th style="width:40px"></th>
                </tr>
              </thead>
              <tbody data-col-rows></tbody>
            </table>
          </div>
        </div>
        <div class="field">
          <label>DDL 预览</label>
          <div class="preview-box" style="padding:10px 12px;border-radius:8px"><pre data-ddl-preview></pre></div>
        </div>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} 创建表</button>`,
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
        const keyLine = keyCols.length ? `${model} KEY(${keyCols.map(q).join(", ")})` : `${model} KEY(/* 请至少勾选一个键列 */)`;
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
              ${DORIS_TYPES.map((t) => `<option value="${esc(t)}" ${t === col.type ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select></td>
            <td class="center"><input type="checkbox" data-field="isKey" ${col.isKey ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="nullable" ${col.nullable ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="autoIncrement" ${col.autoIncrement ? "checked" : ""}></td>
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="default"
              value="${esc(col.default)}" placeholder="可选"></td>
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
          toast("表名必须以字母或下划线开头（1-63 位）", "error");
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
          toast("存在空的列名，请填写或删除该列", "error");
          return;
        }
        if (!cleaned.some((c) => c.isKey)) {
          toast("请至少勾选一个键列", "error");
          return;
        }
        setBusy(submit, true, "创建中…");
        try {
          const data = await api.post("/api/doris/tables", {
            database: state.database,
            name,
            keyModel: modelSelect.value,
            columns: cleaned,
          });
          modal.close();
          toast(`已在 ${data.database} 创建表 ${data.name}`, "success");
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
    title: "新建外部目录（JDBC PostgreSQL）",
    slim: false,
    body: `
      <div style="display:flex;flex-direction:column;gap:12px">
        <div class="field">
          <label for="doris-cat-name">目录名</label>
          <input class="input mono" id="doris-cat-name" placeholder="pg_analytics" autocomplete="off">
        </div>
        <div class="field">
          <label for="doris-cat-url">JDBC URL</label>
          <input class="input mono" id="doris-cat-url" value="jdbc:postgresql://127.0.0.1:5432/" autocomplete="off">
          <span class="hint">仅允许配置白名单中的 PostgreSQL 主机（默认本机回环地址）。</span>
        </div>
        <div class="form-grid">
          <div class="field">
            <label for="doris-cat-user">用户名</label>
            <input class="input mono" id="doris-cat-user" value="postgres" autocomplete="off">
          </div>
          <div class="field">
            <label for="doris-cat-pass">密码</label>
            <input class="input mono" id="doris-cat-pass" type="password" autocomplete="new-password">
          </div>
        </div>
        <div class="field">
          <label for="doris-cat-driver">驱动类</label>
          <input class="input mono" id="doris-cat-driver" value="org.postgresql.Driver" autocomplete="off">
        </div>
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} 创建目录</button>`,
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
          toast("请填写目录名、JDBC URL、用户名和密码", "error");
          return;
        }
        setBusy(submit, true, "创建中…");
        try {
          await api.post("/api/doris/catalogs", {
            name, jdbcUrl, user, password, driverClass,
          });
          modal.close();
          toast(`已创建外部目录 ${name}`, "success");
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

// ---------------------------------------------------------------- 小工具

function cell(value) {
  if (value === null || value === undefined) {
    return '<span class="muted">NULL</span>';
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  return esc(typeof value === "object" ? JSON.stringify(value) : String(value));
}
