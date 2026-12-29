// MySQL 5.7 / 8.0 控制台：表/视图筛选、列结构与 DDL、数据预览、只读 SQL 试跑、建表与认证管理。
import { api, qs } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import {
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
import { bindDemo, demoButtons } from "../assets/demo.js";

const state = {
  root: null,
  ctx: null,
  service: "mysql80",
  title: "MySQL 8.0",
  overview: null,
  tables: [],
  table: "",
  tableData: null,
  tableFilter: "",
  sql: "",
  sqlEdited: false,
  result: null,
  error: "",
};

const MYSQL_TYPES = [
  "BIGINT", "INT", "INTEGER", "SMALLINT", "TINYINT",
  "VARCHAR(255)", "CHAR(32)", "TEXT", "LONGTEXT",
  "DOUBLE", "FLOAT", "DECIMAL(18, 2)", "BOOLEAN",
  "DATE", "DATETIME", "TIMESTAMP", "JSON", "BLOB",
];

export async function render(root, ctx) {
  const nextService = (ctx && (ctx.section || (ctx.route && ctx.route.section))) || "mysql80";
  // 切换 MySQL 5.7 ↔ 8.0 时清空上一个服务的选中表与查询状态
  if (nextService !== state.service) {
    state.service = nextService;
    state.table = "";
    state.tableData = null;
    state.tableFilter = "";
    state.sql = "";
    state.sqlEdited = false;
    state.result = null;
    state.error = "";
  }
  state.root = root;
  state.ctx = ctx;
  state.title = state.service === "mysql57" ? "MySQL 5.7" : "MySQL 8.0";

  const data = await api.get(`/api/${state.service}/overview`);
  state.overview = data;
  state.tables = data.tables || [];
  if (!state.table || !state.tables.some((item) => item.name === state.table)) {
    state.table = state.tables[0]?.name || "";
  }
  if (!state.sql) {
    state.sql = defaultSqlForTable(state.table);
    state.sqlEdited = false;
  }
  drawFrame();
  if (state.table) {
    await loadTable();
  } else {
    drawNoTable();
  }
  drawResult();
  return {
    refresh: () => render(root, ctx),
    title: state.title,
    subtitle: `MySQL ${data.version || ""} · mysql / PyMySQL / JDBC 直连`,
  };
}

function defaultSqlForTable(name) {
  if (!name) return "SELECT 1 AS ok";
  const escaped = String(name).replaceAll("`", "``");
  return `SELECT * FROM \`${escaped}\` LIMIT 50`;
}

function filteredTables() {
  const keyword = state.tableFilter.trim().toLowerCase();
  if (!keyword) return state.tables;
  return state.tables.filter((item) => item.name.toLowerCase().includes(keyword));
}

function mysqlCommand(overview) {
  const port = overview.port || (state.service === "mysql57" ? 3307 : 3306);
  const user = overview.authUser || "root";
  const db = overview.database || "sqliteany";
  return `mysql -h 127.0.0.1 -P ${port} -u ${user} -D ${db}`;
}

function generatePassword(length = 24) {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const bytes = new Uint8Array(length);
  if (window.crypto && window.crypto.getRandomValues) {
    window.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  let out = "";
  for (let i = 0; i < length; i += 1) out += alphabet[bytes[i] % alphabet.length];
  return out;
}

// ---------------------------------------------------------------- 外框

function drawFrame() {
  const root = state.root;
  const overview = state.overview || {};
  const walSize = Number(overview.walSize) || 0;
  const fileHint = walSize > 0
    ? `${overview.file || `${state.service}.db`} (+WAL ${formatBytes(walSize)})`
    : (overview.file || `${state.service}.db`);
  const totalRowsText = overview.totalRows == null ? "—" : formatNumber(overview.totalRows);
  const totalRowsHint = overview.countsSkipped ? "大库/超时已跳过全表计数" : "全库";
  const defaultPort = state.service === "mysql57" ? 3307 : 3306;
  const port = overview.port || defaultPort;
  const defaultVersion = state.service === "mysql57" ? "5.7.44" : "8.0.36";

  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">${esc(state.title)}</h1>
        <p class="page-sub">MySQL ${esc(overview.version || defaultVersion)} wire · 单文件 SQLite · 单库映射 · 端口 ${esc(port)}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
        <button class="btn btn-primary" data-focus-sql>${icon("terminal", 16)} SQL 试跑</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:var(--gap)">
      <div class="card-body" style="padding:14px 18px;display:flex;gap:12px;align-items:center;flex-wrap:wrap">
        <div class="grow" style="display:flex;flex-wrap:wrap;gap:10px;align-items:center">
          <span class="soft" style="font-size:12.5px">逻辑库：<code class="mono">${esc(overview.database || "sqliteany")}</code></span>
          <span class="soft" style="font-size:12.5px">端口：<code class="mono">${esc(port)}</code></span>
          <span class="badge mono">${esc(overview.authPlugin || "")}</span>
          ${overview.authEnabled
            ? `<span class="soft" style="font-size:12.5px">认证用户：<code class="mono">${esc(overview.authUser)}</code></span>`
            : `<span class="badge">免密 Trust 模式</span>`}
        </div>
        <button type="button" class="btn" data-manage-auth>${icon("lock", 15)} 认证管理</button>
        <button type="button" class="btn" data-copy-mysql title="${esc(mysqlCommand(overview))}">
          ${icon("copy", 15)} 复制 mysql
        </button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">表 / 视图</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint">${esc(overview.database || "sqliteany")}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">总行数</span><span class="stat-icon">${icon("file-text", 17)}</span></div>
        <div class="stat-value">${totalRowsText}</div>
        <div class="stat-hint">${totalRowsHint}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.totalSize ?? overview.size)}</div>
        <div class="stat-hint truncate" title="${esc(fileHint)}">${esc(fileHint)}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">服务端版本</span><span class="stat-icon">${icon("shield-check", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${esc(overview.version || defaultVersion)}</div>
        <div class="stat-hint">${formatDate(overview.mtime)}</div></div>
    </div>
    <div class="split">
      <div class="card">
        <div class="card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <h2 class="card-title">表</h2>
            <span class="card-meta" id="mysql-table-count">${state.tables.length} 张</span>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-new-table>${icon("plus", 14)} 新建表</button>
        </div>
        <div class="toolbar" style="padding:10px 12px;gap:8px">
          <div class="search-box" style="max-width:none;min-width:120px">
            ${icon("search", 15)}
            <input class="input" id="mysql-table-filter" type="search"
              placeholder="筛选表名…" value="${esc(state.tableFilter)}">
          </div>
        </div>
        <div id="mysql-table-list" class="list" style="max-height:620px;overflow:auto"></div>
      </div>
      <div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title" id="mysql-table-title">${esc(state.table || "未选择表")}</h2>
              <p class="card-sub">列结构（PRAGMA table_info） · <code>${esc(overview.database || "sqliteany")}</code></p></div>
            <span class="card-meta" id="mysql-table-meta"></span>
          </div>
          <div class="table-wrap"><table class="table">
            <thead><tr><th>列名</th><th>声明类型</th><th>非空</th><th>主键</th><th>默认值</th></tr></thead>
            <tbody id="mysql-columns"></tbody></table></div>
          <div id="mysql-ddl-wrap"></div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">数据预览</h2>
              <p class="card-sub">前 100 行；BLOB 以 \\x 十六进制展示</p></div>
            <span class="card-meta" id="mysql-data-meta"></span>
          </div>
          <div class="table-wrap" style="max-height:340px">
            <table class="table"><thead id="mysql-data-head"></thead><tbody id="mysql-data-body"></tbody></table>
          </div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">SQL 试跑</h2>
              <p class="card-sub">只读：SELECT / SHOW / DESCRIBE / EXPLAIN，最多 500 行，5 秒超时</p></div>
            <div class="actions">
              <span class="badge mono">${esc(state.service)}</span>
              <button type="button" class="btn" data-clear-sql>清空</button>
              <button type="button" class="btn btn-primary" data-run-sql>${icon("play", 15)} 执行</button>
            </div>
          </div>
          <div class="card-body" style="padding:14px 18px">
            <textarea class="textarea" id="mysql-sql" style="min-height:120px;width:100%"
              spellcheck="false" placeholder="SELECT * FROM ...">${esc(state.sql)}</textarea>
          </div>
          <div id="mysql-result"></div>
        </div>
      </div>
    </div>`;

  root.querySelector("[data-refresh]").addEventListener("click", () =>
    render(state.root, state.ctx));
  root.querySelector("[data-manage-auth]").addEventListener("click", () =>
    openAuthModal());
  root.querySelector("[data-new-table]").addEventListener("click", () =>
    openCreateTableModal());
  root.querySelector("[data-copy-mysql]").addEventListener("click", async () => {
    const cmd = mysqlCommand(overview);
    await copyText(cmd);
    toast(`已复制：${cmd}`, "success");
  });
  root.querySelector("[data-focus-sql]").addEventListener("click", () => {
    const box = document.getElementById("mysql-sql");
    if (box) {
      box.scrollIntoView({ behavior: "smooth", block: "center" });
      box.focus();
    }
  });
  root.querySelector("[data-clear-sql]").addEventListener("click", () => {
    const box = document.getElementById("mysql-sql");
    if (box) {
      box.value = "";
      state.sql = "";
      state.sqlEdited = true;
      box.focus();
    }
  });
  root.querySelector("[data-run-sql]").addEventListener("click", runQuery);
  const sqlBox = document.getElementById("mysql-sql");
  if (sqlBox) {
    sqlBox.addEventListener("input", () => {
      state.sql = sqlBox.value;
      state.sqlEdited = true;
    });
  }
  const filterBox = document.getElementById("mysql-table-filter");
  if (filterBox) {
    filterBox.addEventListener("input", () => {
      state.tableFilter = filterBox.value;
      drawTableList();
    });
  }
  drawTableList();
  bindDemo(root, state.service, { onChange: () => render(state.root, state.ctx) });
}

function drawTableList() {
  const holder = document.getElementById("mysql-table-list");
  const countEl = document.getElementById("mysql-table-count");
  if (!holder) return;
  const items = filteredTables();
  if (countEl) {
    countEl.textContent = items.length === state.tables.length
      ? `${state.tables.length} 张`
      : `${items.length} / ${state.tables.length} 张`;
  }
  holder.innerHTML = items.map((item) => {
    const viewTag = item.objectType === "VIEW"
      ? '<span class="badge" style="font-size:10px;padding:0 5px">VIEW</span>'
      : "";
    const rowBadge = item.rows == null ? "—" : formatNumber(item.rows);
    return `
      <button type="button" class="list-item ${item.name === state.table ? "active" : ""}"
        data-table="${esc(item.name)}" title="${esc(item.name)}">
        <span class="icon">${icon("database", 16)}</span>
        <span class="list-label">${esc(item.name)}</span>
        ${viewTag}
        <span class="list-badge">${rowBadge}</span>
      </button>`;
  }).join("") || (state.tables.length
    ? `<div class="list-empty">没有匹配当前筛选条件的表。</div>`
    : `<div class="list-empty">还没有表；点击上方「新建表」或使用 mysql 客户端创建。</div>`);

  holder.querySelectorAll("[data-table]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.table = node.dataset.table;
      if (!state.sqlEdited) {
        state.sql = defaultSqlForTable(state.table);
        const box = document.getElementById("mysql-sql");
        if (box) box.value = state.sql;
      }
      holder.querySelectorAll("[data-table]").forEach((el) => {
        el.classList.toggle("active", el.dataset.table === state.table);
      });
      const titleEl = document.getElementById("mysql-table-title");
      if (titleEl) titleEl.textContent = state.table;
      await loadTable();
    });
  });
}

// ---------------------------------------------------------------- 表数据

async function loadTable() {
  const columnsHolder = document.getElementById("mysql-columns");
  const headHolder = document.getElementById("mysql-data-head");
  const bodyHolder = document.getElementById("mysql-data-body");
  const ddlHolder = document.getElementById("mysql-ddl-wrap");
  if (!columnsHolder || !headHolder || !bodyHolder) return;
  columnsHolder.innerHTML = `<tr><td colspan="5">${spinner("读取列结构…")}</td></tr>`;
  headHolder.innerHTML = "";
  bodyHolder.innerHTML = `<tr><td>${spinner("读取数据…")}</td></tr>`;
  if (ddlHolder) ddlHolder.innerHTML = "";
  try {
    const data = await api.get(`/api/${state.service}/table${qs({ name: state.table })}`);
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
  const holder = document.getElementById("mysql-columns");
  const meta = document.getElementById("mysql-table-meta");
  const ddlHolder = document.getElementById("mysql-ddl-wrap");
  if (!holder) return;
  holder.innerHTML = (data.columns || []).map((column) => `
    <tr><td class="mono">${esc(column.name)}</td>
      <td class="mono muted">${esc(column.type || "—")}</td>
      <td>${column.notNull ? '<span class="badge">NOT NULL</span>' : "—"}</td>
      <td>${column.primaryKey ? '<span class="badge success">PK</span>' : "—"}</td>
      <td class="mono muted">${column.default === null || column.default === undefined ? "—" : esc(column.default)}</td></tr>`)
    .join("") || `<tr><td colspan="5" class="muted">没有列</td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  const typeTag = data.objectType === "VIEW" ? "VIEW · " : "";
  if (meta) meta.textContent = `${typeTag}${(data.columns || []).length} 列 · ${totalText} 行`;

  if (ddlHolder) {
    if (data.createSql) {
      ddlHolder.innerHTML = `
        <details style="border-top:1px solid var(--border);padding:10px 18px">
          <summary style="cursor:pointer;font-size:12.5px;color:var(--text-soft);user-select:none">
            查看建表 DDL
          </summary>
          <div class="preview-box" style="margin-top:8px;position:relative">
            <button type="button" class="btn btn-sm" data-copy-ddl
              style="position:absolute;top:8px;right:8px">${icon("copy", 14)} 复制</button>
            <pre style="padding-right:70px">${esc(data.createSql)}</pre>
          </div>
        </details>`;
      ddlHolder.querySelector("[data-copy-ddl]").addEventListener("click", async () => {
        await copyText(data.createSql);
        toast("已复制建表 DDL", "success");
      });
    } else {
      ddlHolder.innerHTML = "";
    }
  }
}

function drawData(data) {
  const head = document.getElementById("mysql-data-head");
  const body = document.getElementById("mysql-data-body");
  const meta = document.getElementById("mysql-data-meta");
  if (!head || !body) return;
  const names = data.columnNames || (data.columns || []).map((item) => item.name);
  head.innerHTML = `<tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr>`;
  body.innerHTML = (data.rows || []).map((row) => `
    <tr>${row.map((value) => {
      const text = value === null || value === undefined ? "" : String(value);
      return `<td class="mono" style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(text)}">${cell(value)}</td>`;
    }).join("")}</tr>`)
    .join("") || `<tr><td colspan="${Math.max(1, names.length)}">
      <div class="muted" style="padding:14px;text-align:center">这张表还没有数据</div></td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  if (meta) meta.textContent = `显示 ${formatNumber(data.rowCount)} / ${totalText} 行`;
}

function drawNoTable() {
  const columnsHolder = document.getElementById("mysql-columns");
  const headHolder = document.getElementById("mysql-data-head");
  const bodyHolder = document.getElementById("mysql-data-body");
  const ddlHolder = document.getElementById("mysql-ddl-wrap");
  if (ddlHolder) ddlHolder.innerHTML = "";
  const port = state.overview?.port || (state.service === "mysql57" ? 3307 : 3306);
  if (columnsHolder) {
    columnsHolder.innerHTML = `<tr><td colspan="5"><div class="empty">
      <div class="empty-icon">${icon("database", 24)}</div>
      <h3>还没有表</h3>
      <p>点击左侧「新建表」创建一张表，或用 mysql 客户端连上端口 ${esc(port)}。</p>
    </div></td></tr>`;
  }
  if (headHolder) headHolder.innerHTML = "";
  if (bodyHolder) {
    bodyHolder.innerHTML = `<tr><td class="muted" style="padding:14px 16px">选择左侧的表后，这里显示前 100 行。</td></tr>`;
  }
}

// ---------------------------------------------------------------- SQL 试跑

async function runQuery() {
  const box = document.getElementById("mysql-sql");
  if (!box) return;
  state.sql = box.value;
  state.result = null;
  state.error = "";
  drawResult(spinner("执行中…"));
  try {
    const data = await api.post(`/api/${state.service}/query`, { sql: state.sql });
    state.result = data;
    drawResult();
    toast(`返回 ${data.rowCount} 行`, "success");
  } catch (error) {
    state.error = error.message || String(error);
    drawResult();
    showError(error);
  }
}

function drawResult(placeholder = "") {
  const holder = document.getElementById("mysql-result");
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
  const hint = `返回 ${formatNumber(result.rowCount)} 行 · ${result.elapsedMs ?? 0} ms`
    + (result.truncated ? ' · <span class="badge warning">已截断到 500 行</span>' : "");
  holder.innerHTML = `
    <div class="result-note">${hint}</div>
    <div class="table-wrap" style="max-height:360px"><table class="table">
      <thead><tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map((row) => `<tr>${row.map((value) => {
        const text = value === null || value === undefined ? "" : String(value);
        return `<td class="mono" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(text)}">${cell(value)}</td>`;
      }).join("")}</tr>`).join("")}
      </tbody></table></div>`;
}

// ---------------------------------------------------------------- 新建表

function openCreateTableModal() {
  const columns = [
    { name: "id", type: "BIGINT", primaryKey: true, notNull: true, autoIncrement: true, default: "" },
    { name: "name", type: "VARCHAR(255)", primaryKey: false, notNull: true, autoIncrement: false, default: "" },
  ];

  openModal({
    title: `新建表（${state.title}）`,
    wide: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="field">
          <label for="mysql-new-tbl-name">表名</label>
          <input class="input mono" id="mysql-new-tbl-name" placeholder="users" autocomplete="off">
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
                  <th class="center" style="width:52px">主键</th>
                  <th class="center" style="width:52px">非空</th>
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
      const nameInput = modal.body.querySelector("#mysql-new-tbl-name");
      const rowsBody = modal.body.querySelector("[data-col-rows]");
      const previewEl = modal.body.querySelector("[data-ddl-preview]");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();

      const q = (s) => "`" + String(s).replaceAll("`", "``") + "`";
      const updatePreview = () => {
        const name = nameInput.value.trim() || "table_name";
        const valid = columns.filter((c) => c.name.trim());
        const pkCols = valid.filter((c) => c.primaryKey).map((c) => c.name.trim());
        const defs = valid.map((c) => {
          const parts = [q(c.name.trim()), c.type];
          if (c.notNull) parts.push("NOT NULL");
          if (c.autoIncrement) parts.push("AUTO_INCREMENT");
          if (c.default.trim()) parts.push(`DEFAULT ${c.default.trim()}`);
          return `  ${parts.join(" ")}`;
        });
        if (pkCols.length) defs.push(`  PRIMARY KEY (${pkCols.map(q).join(", ")})`);
        previewEl.textContent = `CREATE TABLE ${q(name)} (\n${defs.join(",\n")}\n);`;
      };

      const drawRows = () => {
        rowsBody.innerHTML = columns.map((col, idx) => `
          <tr data-col-idx="${idx}">
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="name"
              value="${esc(col.name)}" placeholder="col_${idx + 1}"></td>
            <td><select class="select mono" style="height:30px;min-height:30px" data-field="type">
              ${MYSQL_TYPES.map((t) => `<option value="${esc(t)}" ${t === col.type ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select></td>
            <td class="center"><input type="checkbox" data-field="primaryKey" ${col.primaryKey ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="notNull" ${col.notNull ? "checked" : ""}></td>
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
        columns.push({ name: "", type: "VARCHAR(255)", primaryKey: false, notNull: false, autoIncrement: false, default: "" });
        drawRows();
        const inputs = rowsBody.querySelectorAll('input[data-field="name"]');
        if (inputs.length) inputs[inputs.length - 1].focus();
        updatePreview();
      });
      nameInput.addEventListener("input", updatePreview);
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
          primaryKey: c.primaryKey,
          notNull: c.notNull,
          autoIncrement: c.autoIncrement,
          default: c.default.trim(),
        }));
        if (cleaned.some((c) => !c.name)) {
          toast("存在空的列名，请填写或删除该列", "error");
          return;
        }
        setBusy(submit, true, "创建中…");
        try {
          const data = await api.post(`/api/${state.service}/tables`, {
            name,
            columns: cleaned,
          });
          modal.close();
          toast(`已创建表 ${data.name}`, "success");
          state.table = data.name;
          state.sql = defaultSqlForTable(data.name);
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

// ---------------------------------------------------------------- 认证管理

function openAuthModal() {
  openModal({
    title: `${state.title} 认证管理`,
    slim: true,
    body: `<div data-auth-root>${spinner("读取认证配置…")}</div>`,
    footer: `
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn btn-primary" data-save-auth disabled>保存</button>`,
    onMount: async (modal) => {
      const container = modal.body.querySelector("[data-auth-root]");
      const saveBtn = modal.footer.querySelector("[data-save-auth]");
      let info;
      try {
        info = await api.get(`/api/${state.service}/auth`);
      } catch (error) {
        container.innerHTML = `<div class="muted">${esc(error.message || String(error))}</div>`;
        showError(error);
        return;
      }

      container.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:14px">
          <div class="soft" style="font-size:12.5px">
            认证插件：<code class="mono">${esc(info.authPlugin)}</code> · 修改对新连接立即生效
          </div>
          <label class="check">
            <input type="checkbox" id="mysql-auth-enabled" ${info.authEnabled ? "checked" : ""}>
            <span>启用密码认证（关闭则为免密 Trust 模式）</span>
          </label>
          <div id="mysql-auth-fields" style="display:${info.authEnabled ? "flex" : "none"};flex-direction:column;gap:12px">
            <div class="field">
              <label for="mysql-auth-user">用户名</label>
              <input class="input mono" id="mysql-auth-user" value="${esc(info.user || "root")}" autocomplete="off">
            </div>
            <div class="field">
              <label for="mysql-auth-pass">${info.authEnabled ? "密码（留空则保留原密码）" : "密码"}</label>
              <div style="display:flex;gap:6px">
                <input class="input mono" id="mysql-auth-pass" type="password" autocomplete="new-password"
                  placeholder="${info.authEnabled ? "留空则保留原密码" : "输入或点击生成"}">
                <button type="button" class="btn" data-gen-pass>生成</button>
                ${info.authEnabled ? `<button type="button" class="icon-btn" data-reveal-pass title="查看原密码">${icon("eye", 15)}</button>` : ""}
                <button type="button" class="icon-btn" data-copy-pass title="复制密码">${icon("copy", 15)}</button>
              </div>
            </div>
          </div>
        </div>`;

      saveBtn.disabled = false;
      const enabledBox = container.querySelector("#mysql-auth-enabled");
      const fieldsWrap = container.querySelector("#mysql-auth-fields");
      const userInput = container.querySelector("#mysql-auth-user");
      const passInput = container.querySelector("#mysql-auth-pass");

      enabledBox.addEventListener("change", () => {
        fieldsWrap.style.display = enabledBox.checked ? "flex" : "none";
      });
      container.querySelector("[data-gen-pass]").addEventListener("click", () => {
        passInput.type = "text";
        passInput.value = generatePassword(24);
        passInput.focus();
      });
      const revealBtn = container.querySelector("[data-reveal-pass]");
      if (revealBtn) {
        revealBtn.addEventListener("click", async () => {
          try {
            const data = await api.get(`/api/${state.service}/auth/password`);
            passInput.type = "text";
            passInput.value = data.password;
          } catch (error) {
            showError(error);
          }
        });
      }
      container.querySelector("[data-copy-pass]").addEventListener("click", async () => {
        try {
          let pwd = passInput.value;
          if (!pwd && info.authEnabled) {
            const data = await api.get(`/api/${state.service}/auth/password`);
            pwd = data.password;
          }
          if (!pwd) {
            toast("请先输入或生成密码", "warning");
            return;
          }
          await copyText(pwd);
          toast("已复制密码", "success");
        } catch (error) {
          showError(error);
        }
      });

      saveBtn.addEventListener("click", async () => {
        const enabled = enabledBox.checked;
        const body = { enabled };
        if (enabled) {
          const user = userInput.value.trim();
          if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(user)) {
            toast("用户名必须以字母或下划线开头（1-63 位）", "error");
            userInput.focus();
            return;
          }
          body.user = user;
          if (passInput.value) body.password = passInput.value;
          else if (!info.authEnabled) {
            toast("启用认证时请填写或生成密码", "error");
            passInput.focus();
            return;
          }
        }
        setBusy(saveBtn, true, "保存中…");
        try {
          await api.put(`/api/${state.service}/auth`, body);
          modal.close();
          toast(enabled ? `已更新 ${state.title} 认证账号` : `已关闭 ${state.title} 密码认证`, "success");
          await render(state.root, state.ctx);
        } catch (error) {
          showError(error);
        } finally {
          setBusy(saveBtn, false);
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
  return esc(String(value));
}
