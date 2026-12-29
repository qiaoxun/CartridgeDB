// PostgreSQL 控制台：多库切换、表清单/模式筛选、列结构、数据预览与只读 SQL 试跑。
import { api, qs } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import { demoButtons } from "../assets/demo.js";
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
  schemaFilter: "",
  tableFilter: "",
  sql: "",
  sqlDb: "",
  result: null,
  error: "",
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  let data;
  try {
    data = await api.get(`/api/pgwire/overview${qs({ database: state.database })}`);
  } catch (error) {
    if (state.database && error.status === 404) {
      state.database = "";
      data = await api.get("/api/pgwire/overview");
    } else {
      throw error;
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
    title: "PostgreSQL",
    subtitle: data.multiDb
      ? `wire 协议 · 多库模式（${(data.databases || []).length} 个库）`
      : "wire 协议 · psql / psycopg / JDBC 直连",
  };
}

function applyOverview(data) {
  state.overview = data;
  state.database = data.database || "";
  state.tables = data.tables || [];
  const schemas = data.schemas || ["public"];
  if (state.schemaFilter && !schemas.includes(state.schemaFilter)) {
    state.schemaFilter = "";
  }
  if (!state.table || !state.tables.some((item) => item.name === state.table)) {
    state.table = state.tables[0]?.name || "";
  }
  if (state.sqlDb !== state.database || !state.sql) {
    state.sqlDb = state.database;
    state.sql = defaultSqlForTable(state.table);
    state.result = null;
    state.error = "";
  }
}

function defaultSqlForTable(name) {
  if (!name) return "SELECT 1 AS ok";
  const escaped = String(name).replaceAll('"', '""');
  return `SELECT * FROM "${escaped}" LIMIT 50`;
}

function filteredTables() {
  const keyword = state.tableFilter.trim().toLowerCase();
  return state.tables.filter((item) => {
    if (state.schemaFilter && (item.schema || "public") !== state.schemaFilter) {
      return false;
    }
    if (keyword && !item.name.toLowerCase().includes(keyword)) {
      return false;
    }
    return true;
  });
}

function psqlCommand(overview) {
  const port = overview.port || 5432;
  const db = overview.database || "postgres";
  const user = (overview.allowedUsers || [])[0] || "postgres";
  return `psql -h 127.0.0.1 -p ${port} -U ${user} -d ${db}`;
}

// ---------------------------------------------------------------- 外框

function drawFrame() {
  const root = state.root;
  const overview = state.overview || {};
  const databases = overview.databases || [];
  const multiDb = Boolean(overview.multiDb);
  const schemas = overview.schemas || ["public"];
  const allowedUsers = overview.allowedUsers || [];
  const walSize = Number(overview.walSize) || 0;
  const dbFileHint = walSize > 0
    ? `${overview.file || "pgwire.db"} (+WAL ${formatBytes(walSize)})`
    : (overview.file || "pgwire.db");
  const totalRowsText = overview.totalRows == null
    ? "—"
    : formatNumber(overview.totalRows);
  const totalRowsHint = overview.countsSkipped
    ? "大库/超时已跳过全表计数"
    : "当前库";
  const modeSub = multiDb
    ? `PostgreSQL 3.0 wire · 多库 SQLite 映射（pgwire/&lt;db&gt;.db）· 端口 ${esc(overview.port ?? 5432)}`
    : `PostgreSQL 3.0 wire · 单文件 SQLite · 单库映射 · 端口 ${esc(overview.port ?? 5432)}`;

  const dbOptions = databases.map((db) => {
    const tags = [];
    if (db.isDefault) tags.push("默认");
    if (!db.configured) tags.push("未配置");
    const suffix = tags.length ? ` · ${tags.join("/")}` : "";
    return `<option value="${esc(db.name)}" ${db.name === state.database ? "selected" : ""}>
      ${esc(db.name)}（${db.tableCount} 张表 · ${formatBytes(db.totalSize ?? db.size)}）${suffix}
    </option>`;
  }).join("");

  const dbChips = databases.length > 1
    ? `<div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
        ${databases.map((db) => {
          const active = db.name === state.database;
          const empty = !db.tableCount;
          return `<button type="button" class="btn btn-sm ${active ? "btn-primary" : ""}"
            data-db-chip="${esc(db.name)}"
            title="${esc(db.file)} · ${formatBytes(db.totalSize ?? db.size)}${db.configured ? "" : " · 未在 config.jsonc 中配置"}"
            style="${!active && empty ? "opacity:.72" : ""}">
            <span class="mono">${esc(db.name)}</span>
            <span class="badge ${active ? "" : (empty ? "" : "success")}"
              style="${active ? "background:rgba(255,255,255,.22);color:#fff;border-color:transparent" : ""}">
              ${db.tableCount}
            </span>
          </button>`;
        }).join("")}
      </div>`
    : "";

  const schemaSelect = schemas.length > 1
    ? `<select class="select" id="pg-schema-filter" aria-label="筛选模式" style="min-width:110px">
        <option value="">全部模式 (${schemas.length})</option>
        ${schemas.map((s) => `<option value="${esc(s)}" ${s === state.schemaFilter ? "selected" : ""}>${esc(s)}</option>`).join("")}
      </select>`
    : "";

  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">PostgreSQL</h1>
        <p class="page-sub">${modeSub}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
        <button class="btn btn-primary" data-focus-sql>${icon("terminal", 16)} SQL 试跑</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:var(--gap)">
      <div class="card-body" style="padding:14px 18px">
        <div style="display:flex;gap:14px;align-items:flex-end;flex-wrap:wrap">
          <div class="field" style="min-width:260px;flex:0 1 340px">
            <label for="pg-database">当前数据库</label>
            <select class="select" id="pg-database" data-database>${dbOptions}</select>
          </div>
          <div class="grow" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;min-height:var(--control-h)">
            ${overview.database === overview.defaultDatabase ? '<span class="badge">默认库</span>' : ""}
            ${overview.configured === false ? '<span class="badge warning">未配置</span>' : ""}
            ${allowedUsers.length
              ? `<span class="soft" style="font-size:12px">授权用户：${allowedUsers.map((u) => `<code class="mono">${esc(u)}</code>`).join(" ")}</span>`
              : `<span class="soft" style="font-size:12px">未配置密码认证</span>`}
          </div>
          <button type="button" class="btn" data-manage-users>
            ${icon("users", 15)} 用户管理
          </button>
          <button type="button" class="btn" data-new-db ${multiDb ? "" : 'disabled title="单库兼容模式不支持新建数据库"'}>
            ${icon("plus", 15)} 新建数据库
          </button>
          <button type="button" class="btn" data-copy-psql title="${esc(psqlCommand(overview))}">
            ${icon("copy", 15)} 复制 psql
          </button>
        </div>
        ${dbChips}
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">数据库</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatNumber(databases.length)}</div>
        <div class="stat-hint">${multiDb ? "多库模式（pgwire/）" : "单库兼容模式"}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">表</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint">${esc(overview.database || "")}${schemas.length > 1 ? ` · ${schemas.length} 个模式` : ""}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">总行数</span><span class="stat-icon">${icon("file-text", 17)}</span></div>
        <div class="stat-value">${totalRowsText}</div>
        <div class="stat-hint">${totalRowsHint}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.totalSize ?? overview.size)}</div>
        <div class="stat-hint truncate" title="${esc(dbFileHint)}">${esc(dbFileHint)}</div></div>
    </div>
    <div class="split">
      <div class="card">
        <div class="card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <h2 class="card-title">表</h2>
            <span class="card-meta" id="pg-table-count">${state.tables.length} 张</span>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-new-table
            ${overview.multiDb && overview.configured === false ? 'disabled title="未在配置中声明的数据库，不支持建表"' : ""}>
            ${icon("plus", 14)} 新建表
          </button>
        </div>
        <div class="toolbar" style="padding:10px 12px;gap:8px">
          <div class="search-box" style="max-width:none;min-width:120px">
            ${icon("search", 15)}
            <input class="input" id="pg-table-filter" type="search"
              placeholder="筛选表名…" value="${esc(state.tableFilter)}">
          </div>
          ${schemaSelect}
        </div>
        <div id="pg-table-list" class="list" style="max-height:620px;overflow:auto"></div>
      </div>
      <div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title" id="pg-table-title">${esc(state.table || "未选择表")}</h2>
              <p class="card-sub">列结构（PRAGMA table_info） · <code>${esc(overview.database || "")}</code> · 服务端 ${esc(overview.serverVersion || "16.2")} · ${formatDate(overview.mtime)}</p></div>
            <span class="card-meta" id="pg-table-meta"></span>
          </div>
          <div class="table-wrap"><table class="table">
            <thead><tr><th>列名</th><th>声明类型</th><th>非空</th><th>主键</th><th>默认值</th></tr></thead>
            <tbody id="pg-columns"></tbody></table></div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">数据预览</h2>
              <p class="card-sub">前 100 行；BLOB 以 \\x 十六进制展示</p></div>
            <span class="card-meta" id="pg-data-meta"></span>
          </div>
          <div class="table-wrap" style="max-height:340px">
            <table class="table"><thead id="pg-data-head"></thead><tbody id="pg-data-body"></tbody></table>
          </div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">SQL 试跑</h2>
              <p class="card-sub">只读：SELECT / PRAGMA / EXPLAIN，最多 500 行，5 秒超时</p></div>
            <div class="actions">
              <span class="badge mono">${esc(overview.database || "")}</span>
              <button class="btn" data-clear-sql>清空</button>
              <button class="btn btn-primary" data-run-sql>${icon("play", 15)} 执行</button>
            </div>
          </div>
          <div class="card-body" style="padding:14px 18px">
            <textarea class="textarea" id="pg-sql" style="min-height:120px;width:100%"
              spellcheck="false" placeholder="SELECT * FROM ...">${esc(state.sql)}</textarea>
          </div>
          <div id="pg-result"></div>
        </div>
      </div>
    </div>`;

  root.querySelector("[data-refresh]").addEventListener("click", () =>
    render(state.root, state.ctx));
  root.querySelector("[data-database]").addEventListener("change", (event) =>
    switchDatabase(event.target.value));
  root.querySelectorAll("[data-db-chip]").forEach((node) => {
    node.addEventListener("click", () => switchDatabase(node.dataset.dbChip));
  });
  root.querySelector("[data-manage-users]").addEventListener("click", () =>
    openUsersModal());
  root.querySelector("[data-new-db]").addEventListener("click", () =>
    openCreateDatabaseModal(overview));
  root.querySelector("[data-new-table]").addEventListener("click", () =>
    openCreateTableModal(overview));
  root.querySelector("[data-copy-psql]").addEventListener("click", async () => {
    const cmd = psqlCommand(overview);
    await copyText(cmd);
    toast(`已复制：${cmd}`, "success");
  });
  root.querySelector("[data-focus-sql]").addEventListener("click", () => {
    const box = document.getElementById("pg-sql");
    if (box) {
      box.scrollIntoView({ behavior: "smooth", block: "center" });
      box.focus();
    }
  });
  root.querySelector("[data-clear-sql]").addEventListener("click", () => {
    const box = document.getElementById("pg-sql");
    if (box) {
      box.value = "";
      state.sql = "";
      box.focus();
    }
  });
  root.querySelector("[data-run-sql]").addEventListener("click", runQuery);
  const sqlBox = document.getElementById("pg-sql");
  if (sqlBox) {
    sqlBox.addEventListener("input", () => { state.sql = sqlBox.value; });
  }
  const filterBox = document.getElementById("pg-table-filter");
  if (filterBox) {
    filterBox.addEventListener("input", () => {
      state.tableFilter = filterBox.value;
      drawTableList();
    });
  }
  const schemaBox = document.getElementById("pg-schema-filter");
  if (schemaBox) {
    schemaBox.addEventListener("change", () => {
      state.schemaFilter = schemaBox.value;
      drawTableList();
    });
  }
  bindPgDemo(root, overview);
  drawTableList();
}

function bindPgDemo(root, overview) {
  const seed = root.querySelector("[data-demo-seed]");
  const clear = root.querySelector("[data-demo-clear]");
  const dbQuery = overview.multiDb ? qs({ database: state.database }) : "";
  const disabled = overview.multiDb && overview.configured === false;
  if (seed) {
    seed.disabled = disabled;
    if (disabled) seed.title = "未在配置中声明的数据库，不支持写入示例数据";
    seed.addEventListener("click", async () => {
      setBusy(seed, true, "写入中…");
      try {
        const data = await api.post(`/api/pgwire/demo${dbQuery}`);
        toast(`已向 ${state.database} 载入示例数据：${data.summary}`, "success", 5200);
        await render(state.root, state.ctx);
      } catch (error) {
        showError(error);
      } finally {
        setBusy(seed, false);
      }
    });
  }
  if (clear) {
    clear.disabled = disabled;
    if (disabled) clear.title = "未在配置中声明的数据库，不支持清理示例数据";
    clear.addEventListener("click", async () => {
      if (!await confirmDialog({
        title: "清空示例数据",
        message: `只删除数据库「${state.database}」中由「载入示例」写入的固定命名表，不会动你自己创建的数据。继续？`,
        confirmText: "清空示例",
        danger: true,
      })) return;
      setBusy(clear, true, "清理中…");
      try {
        const data = await api.del(`/api/pgwire/demo${dbQuery}`);
        toast(`已清理 ${state.database} 示例数据：${data.summary}`, "success", 5200);
        await render(state.root, state.ctx);
      } catch (error) {
        showError(error);
      } finally {
        setBusy(clear, false);
      }
    });
  }
}

async function switchDatabase(name) {
  if (!name || name === state.database) return;
  state.database = name;
  state.table = "";
  state.schemaFilter = "";
  state.tableFilter = "";
  state.sql = "";
  state.sqlDb = "";
  state.result = null;
  state.error = "";
  try {
    await render(state.root, state.ctx);
  } catch (error) {
    showError(error);
  }
}

function drawTableList() {
  const holder = document.getElementById("pg-table-list");
  const countEl = document.getElementById("pg-table-count");
  if (!holder) return;
  const items = filteredTables();
  if (countEl) {
    countEl.textContent = items.length === state.tables.length
      ? `${state.tables.length} 张`
      : `${items.length} / ${state.tables.length} 张`;
  }
  holder.innerHTML = items.map((item) => {
    const schemaTag = item.schema && item.schema !== "public"
      ? `<span class="badge" style="font-size:10px;padding:0 5px">${esc(item.schema)}</span>`
      : "";
    const rowBadge = item.rows == null ? "—" : formatNumber(item.rows);
    return `
      <button class="list-item ${item.name === state.table ? "active" : ""}" data-table="${esc(item.name)}" title="${esc(item.name)}">
        <span class="icon">${icon("database", 16)}</span>
        <span class="list-label">${esc(item.shortName || item.name)}</span>
        ${schemaTag}
        <span class="list-badge">${rowBadge}</span></button>`;
  }).join("") || (state.tables.length
    ? `<div class="list-empty">没有匹配当前筛选条件的表。</div>`
    : `<div class="list-empty">当前数据库还没有用户表。</div>`);

  holder.querySelectorAll("[data-table]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.table = node.dataset.table;
      state.sql = defaultSqlForTable(state.table);
      state.sqlDb = state.database;
      const box = document.getElementById("pg-sql");
      if (box) box.value = state.sql;
      drawTableList();
      drawFrameTableTitle();
      await loadTable();
    });
  });
}

function drawFrameTableTitle() {
  const title = document.getElementById("pg-table-title");
  if (title) title.textContent = state.table || "未选择表";
}

// ---------------------------------------------------------------- 用户管理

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

function openUsersModal() {
  let payload = null;
  let editing = null; // null | { mode: "create" | "edit", user: ... }
  const revealed = new Map(); // username -> plaintext password (cleared on close)

  const modal = openModal({
    title: "PostgreSQL 用户管理",
    wide: true,
    body: `<div data-users-root>${spinner("加载用户列表…")}</div>`,
    footer: `<button type="button" class="btn" data-close>关闭</button>`,
    onMount: async (m) => {
      const container = m.body.querySelector("[data-users-root]");

      // 弹窗关闭时清理内存中的明文密码缓存
      const origClose = m.close;
      m.close = () => {
        revealed.clear();
        origClose();
      };

      const reloadUsers = async () => {
        payload = await api.get("/api/pgwire/users");
        draw();
      };

      const fetchPassword = async (username) => {
        if (revealed.has(username)) return revealed.get(username);
        const data = await api.get(
          `/api/pgwire/users/${encodeURIComponent(username)}/password`);
        revealed.set(username, data.password);
        return data.password;
      };

      const drawForm = () => {
        if (!editing) return "";
        const isEdit = editing.mode === "edit";
        const target = editing.user || { name: "", allDatabases: false, databases: [] };
        const dbs = (payload && payload.databases) || [];
        return `
          <div class="card" style="margin-bottom:14px;background:var(--panel-2)">
            <div class="card-head" style="padding:10px 14px">
              <h3 class="card-title" style="font-size:14px">
                ${isEdit ? `编辑用户：${esc(target.name)}` : "新建用户"}
              </h3>
              <button type="button" class="btn btn-sm" data-cancel-form>取消</button>
            </div>
            <div class="card-body" style="padding:14px;display:flex;flex-direction:column;gap:12px">
              <div class="form-grid">
                <div class="field">
                  <label for="pg-user-name">用户名</label>
                  <input class="input mono" id="pg-user-name" value="${esc(target.name)}"
                    placeholder="app_reader" autocomplete="off" ${isEdit ? "readonly" : ""}>
                </div>
                <div class="field">
                  <label for="pg-user-pass">${isEdit ? "新密码（留空则保留原密码）" : "密码"}</label>
                  <div style="display:flex;gap:6px">
                    <input class="input mono" id="pg-user-pass" type="text" autocomplete="new-password"
                      placeholder="${isEdit ? "留空则保留原密码" : "输入或点击生成"}">
                    <button type="button" class="btn" data-gen-pass title="生成 24 位随机密码">生成</button>
                    <button type="button" class="btn" data-copy-form-pass title="复制当前输入框密码">${icon("copy", 15)}</button>
                  </div>
                </div>
              </div>
              <div class="field">
                <label class="check">
                  <input type="checkbox" id="pg-user-all-dbs" ${target.allDatabases ? "checked" : ""}>
                  <span>全部数据库（含未来新建的库）</span>
                </label>
              </div>
              <div class="field" id="pg-user-dbs-wrap" ${target.allDatabases ? 'style="display:none"' : ""}>
                <label>可访问的数据库</label>
                <div style="display:flex;flex-wrap:wrap;gap:10px">
                  ${dbs.map((db) => `
                    <label class="check">
                      <input type="checkbox" data-user-db value="${esc(db)}"
                        ${(target.databases || []).includes(db) ? "checked" : ""}>
                      <span class="mono">${esc(db)}</span>
                    </label>`).join("") || '<span class="muted">暂无数据库</span>'}
                </div>
              </div>
              <div style="display:flex;justify-content:flex-end;gap:8px">
                <button type="button" class="btn" data-cancel-form>取消</button>
                <button type="button" class="btn btn-primary" data-save-user>
                  ${isEdit ? "保存修改" : "创建用户"}
                </button>
              </div>
            </div>
          </div>`;
      };

      const draw = () => {
        const users = (payload && payload.users) || [];
        const authMode = (payload && payload.authMode) || "trust";
        const banner = authMode === "auth"
          ? `<div class="result-note" style="border:1px solid var(--border);border-radius:8px;margin-bottom:12px">
              当前为旧版单用户 <code>auth</code> 模式。新建用户时会自动迁移为多用户 <code>users</code> 模式，并保留现有账号的全部数据库权限。
            </div>`
          : authMode === "trust"
            ? `<div class="result-note" style="border:1px solid var(--border);border-radius:8px;margin-bottom:12px">
                当前为 Trust（无认证）模式。新建首个用户后将自动启用口令认证（仅对新连接生效）。
              </div>`
            : "";

        const rows = users.map((user) => {
          const isShown = revealed.has(user.name);
          const dbText = user.allDatabases
            ? `<span class="badge success">全部数据库（含未来新建）</span>`
            : (user.databases || []).map((db) =>
              `<span class="badge mono" style="margin:2px 4px 2px 0">${esc(db)}</span>`).join("")
              || '<span class="muted">—</span>';
          const canDelete = authMode === "users" && users.length > 1;
          return `
            <tr data-user-row="${esc(user.name)}">
              <td class="mono" style="font-weight:600;white-space:nowrap">${esc(user.name)}</td>
              <td>${dbText}</td>
              <td style="white-space:nowrap">
                <div style="display:flex;align-items:center;gap:6px">
                  <code class="mono" style="min-width:100px">${isShown ? esc(revealed.get(user.name)) : "••••••••"}</code>
                  <button type="button" class="icon-btn" data-toggle-pass="${esc(user.name)}"
                    title="${isShown ? "隐藏密码" : "显示密码"}">
                    ${icon("eye", 15)}
                  </button>
                  <button type="button" class="icon-btn" data-copy-pass="${esc(user.name)}"
                    title="复制密码">
                    ${icon("copy", 15)}
                  </button>
                </div>
              </td>
              <td style="white-space:nowrap;text-align:right">
                <button type="button" class="btn btn-sm" data-edit-user="${esc(user.name)}">编辑</button>
                <button type="button" class="btn btn-sm btn-danger" data-del-user="${esc(user.name)}"
                  ${canDelete ? "" : 'disabled title="至少保留一个用户，避免切换为 Trust 无认证模式"'}>删除</button>
              </td>
            </tr>`;
        }).join("") || `<tr><td colspan="4" class="muted center" style="padding:18px">暂无配置用户</td></tr>`;

        container.innerHTML = `
          ${banner}
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px">
            <span class="soft" style="font-size:12.5px">共 ${users.length} 个用户 · 修改对新连接立即生效（已建立连接保持不变）</span>
            ${editing ? "" : `<button type="button" class="btn btn-sm btn-primary" data-open-create>${icon("plus", 14)} 新建用户</button>`}
          </div>
          ${drawForm()}
          <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px">
            <table class="table">
              <thead><tr><th>用户名</th><th>数据库权限</th><th>密码</th><th class="right">操作</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>`;

        const openCreateBtn = container.querySelector("[data-open-create]");
        if (openCreateBtn) {
          openCreateBtn.addEventListener("click", () => {
            const defaultDb = state.database && ((payload.databases || []).includes(state.database))
              ? [state.database]
              : ((payload.databases || []).slice(0, 1));
            editing = { mode: "create", user: { name: "", allDatabases: false, databases: defaultDb } };
            draw();
            const inp = container.querySelector("#pg-user-name");
            if (inp) inp.focus();
          });
        }

        container.querySelectorAll("[data-cancel-form]").forEach((btn) => {
          btn.addEventListener("click", () => {
            editing = null;
            draw();
          });
        });

        const allDbsToggle = container.querySelector("#pg-user-all-dbs");
        const dbsWrap = container.querySelector("#pg-user-dbs-wrap");
        if (allDbsToggle && dbsWrap) {
          allDbsToggle.addEventListener("change", () => {
            dbsWrap.style.display = allDbsToggle.checked ? "none" : "";
          });
        }

        const genBtn = container.querySelector("[data-gen-pass]");
        if (genBtn) {
          genBtn.addEventListener("click", () => {
            const passInput = container.querySelector("#pg-user-pass");
            if (passInput) {
              passInput.value = generatePassword(24);
              passInput.focus();
            }
          });
        }

        const copyFormPassBtn = container.querySelector("[data-copy-form-pass]");
        if (copyFormPassBtn) {
          copyFormPassBtn.addEventListener("click", async () => {
            const passInput = container.querySelector("#pg-user-pass");
            if (!passInput || !passInput.value) {
              toast("请先输入或生成密码", "warning");
              return;
            }
            await copyText(passInput.value);
            toast("已复制密码", "success");
          });
        }

        const saveBtn = container.querySelector("[data-save-user]");
        if (saveBtn) {
          saveBtn.addEventListener("click", async () => {
            const isEdit = editing.mode === "edit";
            const nameInput = container.querySelector("#pg-user-name");
            const passInput = container.querySelector("#pg-user-pass");
            const name = nameInput.value.trim();
            const password = passInput.value;
            const allDatabases = Boolean(allDbsToggle && allDbsToggle.checked);
            const databases = Array.from(container.querySelectorAll("[data-user-db]:checked"))
              .map((el) => el.value);
            if (!isEdit && !/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
              toast("用户名必须以字母或下划线开头（1-63 位）", "error");
              nameInput.focus();
              return;
            }
            if (!isEdit && !password) {
              toast("请输入或生成密码", "error");
              passInput.focus();
              return;
            }
            if (!allDatabases && !databases.length) {
              toast("请至少选择一个数据库，或勾选「全部数据库」", "error");
              return;
            }
            setBusy(saveBtn, true, "保存中…");
            try {
              if (isEdit) {
                const body = { allDatabases, databases };
                if (password) body.password = password;
                await api.put(`/api/pgwire/users/${encodeURIComponent(name)}`, body);
                if (password) revealed.delete(name);
                toast(`已更新用户 ${name}`, "success");
              } else {
                const res = await api.post("/api/pgwire/users", {
                  name,
                  password,
                  allDatabases,
                  databases,
                });
                toast(res.notice || `已创建用户 ${name}`, "success", res.notice ? 5200 : 3200);
              }
              editing = null;
              await reloadUsers();
              await render(state.root, state.ctx);
            } catch (error) {
              showError(error);
            } finally {
              setBusy(saveBtn, false);
            }
          });
        }

        container.querySelectorAll("[data-toggle-pass]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const username = btn.dataset.togglePass;
            if (revealed.has(username)) {
              revealed.delete(username);
              draw();
              return;
            }
            try {
              await fetchPassword(username);
              draw();
            } catch (error) {
              showError(error);
            }
          });
        });

        container.querySelectorAll("[data-copy-pass]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const username = btn.dataset.copyPass;
            try {
              const pwd = revealed.has(username)
                ? revealed.get(username)
                : (await api.get(`/api/pgwire/users/${encodeURIComponent(username)}/password`)).password;
              await copyText(pwd);
              toast(`已复制 ${username} 的密码`, "success");
            } catch (error) {
              showError(error);
            }
          });
        });

        container.querySelectorAll("[data-edit-user]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const username = btn.dataset.editUser;
            const user = users.find((item) => item.name === username);
            if (!user) return;
            editing = {
              mode: "edit",
              user: {
                name: user.name,
                allDatabases: Boolean(user.allDatabases),
                databases: [...(user.databases || [])],
              },
            };
            draw();
          });
        });

        container.querySelectorAll("[data-del-user]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const username = btn.dataset.delUser;
            if (!await confirmDialog({
              title: "删除用户",
              message: `确定删除用户「${username}」吗？新连接将立即拒绝该用户；已建立的连接不受影响。`,
              confirmText: "删除",
              danger: true,
            })) return;
            try {
              await api.del(`/api/pgwire/users/${encodeURIComponent(username)}`);
              revealed.delete(username);
              toast(`已删除用户 ${username}`, "success");
              await reloadUsers();
              await render(state.root, state.ctx);
            } catch (error) {
              showError(error);
            }
          });
        });
      };

      try {
        await reloadUsers();
      } catch (error) {
        container.innerHTML = `<div class="muted">${esc(error.message || String(error))}</div>`;
        showError(error);
      }
    },
  });
  return modal;
}

// ---------------------------------------------------------------- 新建数据库 / 新建表

const COLUMN_TYPES = [
  "INTEGER", "BIGINT", "SMALLINT", "TEXT", "VARCHAR(255)",
  "REAL", "DOUBLE PRECISION", "NUMERIC", "BOOLEAN",
  "DATE", "TIMESTAMP", "TIMESTAMPTZ", "JSONB", "UUID", "BLOB",
];

function openCreateDatabaseModal(overview) {
  const allUsers = overview.allUsers || [];
  const defaultChecked = allUsers.includes("postgres")
    ? ["postgres"]
    : (allUsers.length ? [allUsers[0]] : []);
  const usersSection = allUsers.length
    ? `<div class="field">
        <label>授权用户</label>
        <div style="display:flex;flex-wrap:wrap;gap:12px">
          ${allUsers.map((user) => `
            <label class="check">
              <input type="checkbox" data-db-user value="${esc(user)}"
                ${defaultChecked.includes(user) ? "checked" : ""}>
              <span class="mono">${esc(user)}</span>
            </label>`).join("")}
        </div>
        <span class="hint">勾选的用户可立即通过 PostgreSQL 协议连接新库。</span>
      </div>`
    : `<div class="soft" style="font-size:12.5px">当前未配置多用户认证，新库将直接对客户端可见。</div>`;

  openModal({
    title: "新建数据库",
    slim: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="field">
          <label for="pg-new-db-name">数据库名称</label>
          <input class="input mono" id="pg-new-db-name" placeholder="analytics_dev" autocomplete="off">
          <span class="hint" id="pg-new-db-hint">将创建 <code>pgwire/&lt;name&gt;.db</code> 并写入 <code>config.jsonc</code>（仅支持字母、数字、下划线和连字符，1-63 位）</span>
        </div>
        ${usersSection}
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} 创建数据库</button>`,
    onMount: (modal) => {
      const nameInput = modal.body.querySelector("#pg-new-db-name");
      const hint = modal.body.querySelector("#pg-new-db-hint");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();
      nameInput.addEventListener("input", () => {
        const val = nameInput.value.trim();
        hint.innerHTML = val
          ? `将创建 <code>pgwire/${esc(val)}.db</code> 并写入 <code>config.jsonc</code>`
          : `将创建 <code>pgwire/&lt;name&gt;.db</code> 并写入 <code>config.jsonc</code>（仅支持字母、数字、下划线和连字符，1-63 位）`;
      });
      const doCreate = async () => {
        const name = nameInput.value.trim();
        if (!/^[A-Za-z0-9_-]{1,63}$/.test(name)) {
          toast("数据库名仅支持字母、数字、下划线和连字符（1-63 位）", "error");
          nameInput.focus();
          return;
        }
        const users = Array.from(modal.body.querySelectorAll("[data-db-user]:checked"))
          .map((el) => el.value);
        setBusy(submit, true, "创建中…");
        try {
          const payload = allUsers.length ? { name, users } : { name };
          const data = await api.post("/api/pgwire/databases", payload);
          modal.close();
          toast(`已创建数据库 ${data.database}`, "success");
          state.database = data.database;
          state.table = "";
          state.schemaFilter = "";
          state.tableFilter = "";
          state.sql = "";
          state.sqlDb = "";
          state.result = null;
          state.error = "";
          await render(state.root, state.ctx);
        } catch (error) {
          showError(error);
        } finally {
          setBusy(submit, false);
        }
      };
      submit.addEventListener("click", doCreate);
      nameInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") doCreate();
      });
    },
  });
}

function openCreateTableModal(overview) {
  const schemas = overview.schemas || ["public"];
  const columns = [
    { name: "id", type: "INTEGER", primaryKey: true, notNull: true, default: "" },
    { name: "name", type: "TEXT", primaryKey: false, notNull: true, default: "" },
  ];

  openModal({
    title: `新建表（${overview.database || ""}）`,
    wide: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="form-grid">
          <div class="field">
            <label for="pg-new-table-schema">模式（Schema）</label>
            <input class="input mono" id="pg-new-table-schema" list="pg-schema-options"
              value="${esc(state.schemaFilter || "public")}" placeholder="public" autocomplete="off">
            <datalist id="pg-schema-options">
              ${schemas.map((s) => `<option value="${esc(s)}"></option>`).join("")}
            </datalist>
          </div>
          <div class="field">
            <label for="pg-new-table-name">表名</label>
            <input class="input mono" id="pg-new-table-name" placeholder="customers" autocomplete="off">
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
                  <th style="min-width:140px">列名</th>
                  <th style="min-width:140px">类型</th>
                  <th class="center" style="width:56px">主键</th>
                  <th class="center" style="width:56px">非空</th>
                  <th style="min-width:120px">默认值</th>
                  <th style="width:44px"></th>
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
      const schemaInput = modal.body.querySelector("#pg-new-table-schema");
      const nameInput = modal.body.querySelector("#pg-new-table-name");
      const rowsBody = modal.body.querySelector("[data-col-rows]");
      const previewEl = modal.body.querySelector("[data-ddl-preview]");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();

      const quoteIdent = (s) => `"${String(s).replaceAll('"', '""')}"`;
      const updatePreview = () => {
        const schema = schemaInput.value.trim() || "public";
        const name = nameInput.value.trim() || "table_name";
        const physical = schema === "public" ? name : `${schema}.${name}`;
        const validCols = columns.filter((col) => col.name.trim());
        const pkCols = validCols.filter((col) => col.primaryKey).map((col) => col.name.trim());
        const defs = validCols.map((col) => {
          const parts = [quoteIdent(col.name.trim()), col.type];
          if (col.primaryKey && pkCols.length === 1) parts.push("PRIMARY KEY");
          if (col.notNull) parts.push("NOT NULL");
          if (col.default.trim()) parts.push(`DEFAULT ${col.default.trim()}`);
          return `  ${parts.join(" ")}`;
        });
        if (pkCols.length > 1) {
          defs.push(`  PRIMARY KEY (${pkCols.map(quoteIdent).join(", ")})`);
        }
        previewEl.textContent = `CREATE TABLE ${quoteIdent(physical)} (\n${defs.join(",\n")}\n);`;
      };

      const drawRows = () => {
        rowsBody.innerHTML = columns.map((col, idx) => `
          <tr data-col-idx="${idx}">
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="name"
              value="${esc(col.name)}" placeholder="col_${idx + 1}"></td>
            <td><select class="select mono" style="height:30px;min-height:30px" data-field="type">
              ${COLUMN_TYPES.map((t) => `<option value="${esc(t)}" ${t === col.type ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select></td>
            <td class="center"><input type="checkbox" data-field="primaryKey" ${col.primaryKey ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="notNull" ${col.notNull ? "checked" : ""}></td>
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="default"
              value="${esc(col.default)}" placeholder="可选"></td>
            <td class="center">
              <button type="button" class="icon-btn danger" data-remove-col="${idx}"
                aria-label="删除列" ${columns.length <= 1 ? "disabled" : ""}>${icon("trash-2", 15)}</button>
            </td>
          </tr>`).join("");
        rowsBody.querySelectorAll("[data-col-idx]").forEach((tr) => {
          const idx = Number(tr.dataset.colIdx);
          tr.querySelectorAll("[data-field]").forEach((el) => {
            const field = el.dataset.field;
            const eventName = el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input";
            el.addEventListener(eventName, () => {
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
        columns.push({ name: "", type: "TEXT", primaryKey: false, notNull: false, default: "" });
        drawRows();
        const inputs = rowsBody.querySelectorAll('input[data-field="name"]');
        if (inputs.length) inputs[inputs.length - 1].focus();
        updatePreview();
      });
      schemaInput.addEventListener("input", updatePreview);
      nameInput.addEventListener("input", updatePreview);

      submit.addEventListener("click", async () => {
        const schema = schemaInput.value.trim() || "public";
        const name = nameInput.value.trim();
        if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
          toast("表名必须以字母或下划线开头（1-63 位）", "error");
          nameInput.focus();
          return;
        }
        const cleaned = columns.map((col) => ({
          name: col.name.trim(),
          type: col.type,
          primaryKey: col.primaryKey,
          notNull: col.notNull,
          default: col.default.trim(),
        }));
        if (cleaned.some((col) => !col.name)) {
          toast("存在空的列名，请填写或删除该列", "error");
          return;
        }
        setBusy(submit, true, "创建中…");
        try {
          const data = await api.post("/api/pgwire/tables", {
            database: overview.database,
            schema,
            name,
            columns: cleaned,
          });
          modal.close();
          toast(`已在 ${data.database} 创建表 ${data.name}`, "success");
          state.table = data.name;
          state.sql = defaultSqlForTable(data.name);
          state.sqlDb = data.database;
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

// ---------------------------------------------------------------- 表数据

async function loadTable() {
  const columnsHolder = document.getElementById("pg-columns");
  const headHolder = document.getElementById("pg-data-head");
  const bodyHolder = document.getElementById("pg-data-body");
  if (!columnsHolder || !headHolder || !bodyHolder) return;
  columnsHolder.innerHTML = `<tr><td colspan="5">${spinner("读取列结构…")}</td></tr>`;
  headHolder.innerHTML = "";
  bodyHolder.innerHTML = `<tr><td>${spinner("读取数据…")}</td></tr>`;
  try {
    const data = await api.get(
      `/api/pgwire/table${qs({ database: state.database, name: state.table })}`);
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
  const holder = document.getElementById("pg-columns");
  const meta = document.getElementById("pg-table-meta");
  if (!holder) return;
  holder.innerHTML = (data.columns || []).map((column) => `
    <tr><td class="mono">${esc(column.name)}</td>
      <td class="mono muted">${esc(column.type || "—")}</td>
      <td>${column.notNull ? '<span class="badge">NOT NULL</span>' : "—"}</td>
      <td>${column.primaryKey ? '<span class="badge success">PK</span>' : "—"}</td>
      <td class="mono muted">${column.default === null ? "—" : esc(column.default)}</td></tr>`)
    .join("") || `<tr><td colspan="5" class="muted">没有列</td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  if (meta) meta.textContent = `${(data.columns || []).length} 列 · ${totalText} 行`;
}

function drawData(data) {
  const head = document.getElementById("pg-data-head");
  const body = document.getElementById("pg-data-body");
  const meta = document.getElementById("pg-data-meta");
  if (!head || !body) return;
  const names = data.columnNames || (data.columns || []).map((item) => item.name);
  head.innerHTML = `<tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr>`;
  body.innerHTML = (data.rows || []).map((row) => `
    <tr>${row.map((value) => `<td class="mono" style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${cell(value)}</td>`).join("")}</tr>`)
    .join("") || `<tr><td colspan="${Math.max(1, names.length)}">
      <div class="muted" style="padding:14px;text-align:center">这张表还没有数据</div></td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  if (meta) meta.textContent = `显示 ${formatNumber(data.rowCount)} / ${totalText} 行`;
}

function drawNoTable() {
  const columnsHolder = document.getElementById("pg-columns");
  const headHolder = document.getElementById("pg-data-head");
  const bodyHolder = document.getElementById("pg-data-body");
  const nonEmpty = ((state.overview && state.overview.databases) || [])
    .filter((db) => db.tableCount > 0 && db.name !== state.database);
  const tip = nonEmpty.length
    ? `你可以点击上方数据库标签切换到有表的库（例如 ${nonEmpty.slice(0, 3).map((db) => db.name).join("、")}），或用 psql 建表。`
    : `用 psql 连上 ${state.overview?.port || 5432} 建表，或在下方的 SQL 试跑里执行只读查询。`;
  if (columnsHolder) {
    columnsHolder.innerHTML = `<tr><td colspan="5"><div class="empty">
      <div class="empty-icon">${icon("database", 24)}</div>
      <h3>${esc(state.database || "当前库")} 还没有表</h3><p>${esc(tip)}</p></div></td></tr>`;
  }
  if (headHolder) headHolder.innerHTML = "";
  if (bodyHolder) {
    bodyHolder.innerHTML = `<tr><td class="muted" style="padding:14px 16px">选择左侧的表后，这里显示前 100 行。</td></tr>`;
  }
}

// ---------------------------------------------------------------- SQL 试跑

async function runQuery() {
  const box = document.getElementById("pg-sql");
  if (!box) return;
  state.sql = box.value;
  state.sqlDb = state.database;
  state.result = null;
  state.error = "";
  drawResult(spinner("执行中…"));
  try {
    const data = await api.post("/api/pgwire/query", {
      database: state.database,
      sql: state.sql,
    });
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
  const holder = document.getElementById("pg-result");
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
  const hint = `库 <code class="mono">${esc(result.database || state.database)}</code> · 返回 ${formatNumber(result.rowCount)} 行 · ${result.elapsedMs ?? 0} ms`
    + (result.truncated ? ' · <span class="badge warning">已截断到 500 行</span>' : "");
  holder.innerHTML = `
    <div class="result-note">${hint}</div>
    <div class="table-wrap" style="max-height:360px"><table class="table">
      <thead><tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map((row) => `<tr>${row.map((value) =>
        `<td class="mono" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${cell(value)}</td>`).join("")}</tr>`).join("")}
      </tbody></table></div>`;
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
