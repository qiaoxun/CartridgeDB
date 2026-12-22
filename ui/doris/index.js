// DorisCompat 控制台：逻辑数据库、表预览与只读分析查询。
import { api, qs } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import { esc, formatBytes, formatNumber, showError, toast } from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  database: "",
  overview: null,
  table: "",
  tableData: null,
  query: "SELECT category, COUNT(*) AS events, SUM(amount) AS amount\nFROM demo_events\nGROUP BY category\nORDER BY category",
  result: null,
  error: "",
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  await refresh();
  draw();
  return {
    refresh: () => render(root, ctx),
    title: "Apache Doris",
    subtitle: "DorisCompat v1 · MySQL 协议 · SQLite 文件",
  };
}

async function refresh() {
  const data = await api.get(`/api/doris/overview${qs({ database: state.database })}`);
  state.overview = data;
  state.database = data.database || "";
  const tables = data.tables || [];
  if (!tables.some((item) => item.name === state.table)) {
    state.table = tables[0]?.name || "";
  }
  state.tableData = state.table
    ? await api.get(`/api/doris/table${qs({ database: state.database, name: state.table })}`)
    : null;
}

function draw() {
  const root = state.root;
  const overview = state.overview || {};
  const tables = overview.tables || [];
  const databaseOptions = (overview.databases || []).map((database) => `
    <option value="${esc(database)}" ${database === state.database ? "selected" : ""}>
      ${esc(database)}
    </option>`).join("");
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Apache Doris</h1>
        <p class="page-sub">DorisCompat v1 · MySQL 文本协议 · 单项目 SQLite 持久化</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:14px">
      <div class="card-body" style="display:flex;gap:18px;align-items:center;flex-wrap:wrap">
        <label class="field" style="min-width:220px;margin:0">
          <span class="field-label">逻辑数据库</span>
          <select class="select" data-database>
            <option value="">未选择</option>${databaseOptions}
          </select>
        </label>
        <div class="soft">连接端口 <code>${esc(overview.port ?? 9030)}</code> · 数据文件
          <code>${esc(overview.file || "doris.db")}</code></div>
        <div class="soft">兼容范围：Duplicate Key、常见分析 SQL</div>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">逻辑数据库</span>
        <span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber((overview.databases || []).length)}</div>
        <div class="stat-hint">含 information_schema</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">表</span>
        <span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint">${esc(state.database || "未选择数据库")}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">行数</span>
        <span class="stat-icon">${icon("bar-chart-3", 17)}</span></div>
        <div class="stat-value">${overview.totalRows == null ? "—" : formatNumber(overview.totalRows)}</div>
        <div class="stat-hint">当前数据库</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span>
        <span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.size || 0)}</div>
        <div class="stat-hint">${esc(overview.file || "doris.db")}</div></div>
    </div>
    <div class="split">
      <section class="card">
        <div class="card-head"><h2 class="card-title">表</h2>
          <span class="card-meta">${tables.length} 张</span></div>
        <div class="list" data-table-list>${tableList(tables)}</div>
      </section>
      <div>
        <section class="card">
          <div class="card-head"><div><h2 class="card-title">${esc(state.table || "表结构")}</h2>
            <p class="card-sub">列结构与前 ${state.tableData?.limit || 100} 行预览</p></div></div>
          ${tableDetails(state.tableData)}
        </section>
        <section class="card">
          <div class="card-head"><div><h2 class="card-title">SQL 查询</h2>
            <p class="card-sub">只读试跑，最多返回 ${500} 行。连接客户端支持范围更广。</p></div>
            <div class="actions"><button class="btn btn-primary" data-run>
              ${icon("play", 15)} 执行</button></div></div>
          <div class="card-body" style="padding:14px 18px">
            <textarea class="textarea" data-sql style="min-height:128px;width:100%"
              spellcheck="false">${esc(state.query)}</textarea>
          </div>
          <div data-query-result>${queryResult()}</div>
        </section>
      </div>
    </div>`;

  root.querySelector("[data-refresh]").addEventListener("click", () => reload());
  root.querySelector("[data-database]").addEventListener("change", (event) => {
    state.database = event.target.value;
    state.table = "";
    reload();
  });
  root.querySelectorAll("[data-table]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.table = node.dataset.table;
      try {
        state.tableData = await api.get(
          `/api/doris/table${qs({ database: state.database, name: state.table })}`);
        draw();
      } catch (error) { showError(error); }
    });
  });
  root.querySelector("[data-run]").addEventListener("click", () => runQuery());
  root.querySelector("[data-sql]").addEventListener("input", (event) => {
    state.query = event.target.value;
  });
  bindDemo(root, "doris", { onChange: () => reload() });
}

function tableList(tables) {
  if (!state.database) return `<div class="empty"><p>先创建或选择一个逻辑数据库。</p></div>`;
  if (!tables.length) return `<div class="empty"><p>当前数据库还没有表。</p></div>`;
  return tables.map((table) => `
    <button class="list-item ${table.name === state.table ? "active" : ""}"
            data-table="${esc(table.name)}">
      <span class="list-main"><b>${esc(table.name)}</b>
        <small>${table.rows == null ? "—" : `${formatNumber(table.rows)} 行`} · ${table.columns} 列</small></span>
      <span class="list-trailing">${icon("chevron-right", 15)}</span>
    </button>`).join("");
}

function tableDetails(table) {
  if (!table) return `<div class="empty"><p>选择一张表查看结构和数据。</p></div>`;
  const columns = table.columns || [];
  const names = table.columnNames || [];
  return `
    <div class="table-wrap"><table class="table">
      <thead><tr><th>列名</th><th>Doris 类型</th><th>可空</th><th>默认值</th></tr></thead>
      <tbody>${columns.map((column) => `<tr>
        <td>${esc(column.name)}</td><td>${esc(column.type)}</td>
        <td>${column.nullable ? "是" : "否"}</td><td>${esc(column.default ?? "—")}</td>
      </tr>`).join("")}</tbody></table></div>
    <div class="table-wrap" style="max-height:300px">
      <table class="table"><thead><tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
        <tbody>${(table.rows || []).map((row) => `<tr>${row.map((value) =>
          `<td>${esc(formatCell(value))}</td>`).join("")}</tr>`).join("")}</tbody>
      </table></div>
    <div class="card-body muted">显示 ${table.rowCount} / ${table.totalRows == null ? "未知" : formatNumber(table.totalRows)} 行
      ${table.truncated ? "（预览已截断）" : ""}</div>`;
}

function queryResult() {
  if (state.error) return `<div class="card-body"><div class="alert danger">${esc(state.error)}</div></div>`;
  if (!state.result) return "";
  const result = state.result;
  return `<div class="table-wrap"><table class="table">
    <thead><tr>${result.columns.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
    <tbody>${result.rows.map((row) => `<tr>${row.map((value) =>
      `<td>${esc(formatCell(value))}</td>`).join("")}</tr>`).join("")}</tbody>
  </table></div><div class="card-body muted">${result.rowCount} 行
    ${result.truncated ? "（结果已截断）" : ""}</div>`;
}

function formatCell(value) {
  if (value === null || value === undefined) return "NULL";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

async function reload() {
  try {
    await refresh();
    draw();
  } catch (error) { showError(error); }
}

async function runQuery() {
  state.error = "";
  state.result = null;
  const sql = state.root.querySelector("[data-sql]").value;
  state.query = sql;
  try {
    state.result = await api.post("/api/doris/query", { database: state.database, sql });
  } catch (error) {
    state.error = error.message;
  }
  state.root.querySelector("[data-query-result]").innerHTML = queryResult();
}
