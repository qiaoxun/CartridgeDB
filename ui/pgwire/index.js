// PostgreSQL 控制台：多库切换、表清单/模式筛选、列结构、数据预览与只读 SQL 试跑。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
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
      ? t("pgwire.subtitleMulti", { count: (data.databases || []).length })
      : t("pgwire.subtitleSingle"),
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
    ? t("sql.countsSkipped")
    : t("sql.currentDb");
  const modeSub = multiDb
    ? t("pgwire.subMulti", { port: overview.port ?? 5432 })
    : t("pgwire.subSingle", { port: overview.port ?? 5432 });

  const dbOptions = databases.map((db) => {
    const tags = [];
    if (db.isDefault) tags.push(t("pgwire.tagDefault"));
    if (!db.configured) tags.push(t("pgwire.tagUnconfigured"));
    const suffix = tags.length ? ` · ${tags.join("/")}` : "";
    return `<option value="${esc(db.name)}" ${db.name === state.database ? "selected" : ""}>
      ${esc(t("pgwire.dbOption", { name: db.name, tables: db.tableCount, size: formatBytes(db.totalSize ?? db.size) }))}${esc(suffix)}
    </option>`;
  }).join("");

  const dbChips = databases.length > 1
    ? `<div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
        ${databases.map((db) => {
          const active = db.name === state.database;
          const empty = !db.tableCount;
          return `<button type="button" class="btn btn-sm ${active ? "btn-primary" : ""}"
            data-db-chip="${esc(db.name)}"
            title="${esc(db.file)} · ${formatBytes(db.totalSize ?? db.size)}${db.configured ? "" : esc(t("pgwire.unconfiguredHint"))}"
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
    ? `<select class="select" id="pg-schema-filter" aria-label="${esc(t("pgwire.filterSchemaAria"))}" style="min-width:110px">
        <option value="">${esc(t("pgwire.allSchemas", { count: schemas.length }))}</option>
        ${schemas.map((s) => `<option value="${esc(s)}" ${s === state.schemaFilter ? "selected" : ""}>${esc(s)}</option>`).join("")}
      </select>`
    : "";

  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">PostgreSQL</h1>
        <p class="page-sub">${modeSub}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn btn-primary" data-focus-sql>${icon("terminal", 16)} ${esc(t("sql.sandbox"))}</button>
      </div>
    </div>
    <div class="card" style="margin-bottom:var(--gap)">
      <div class="card-body" style="padding:14px 18px">
        <div style="display:flex;gap:14px;align-items:flex-end;flex-wrap:wrap">
          <div class="field" style="min-width:260px;flex:0 1 340px">
            <label for="pg-database">${esc(t("sql.currentDb"))}</label>
            <select class="select" id="pg-database" data-database>${dbOptions}</select>
          </div>
          <div class="grow" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;min-height:var(--control-h)">
            ${overview.database === overview.defaultDatabase ? `<span class="badge">${esc(t("pgwire.defaultDb"))}</span>` : ""}
            ${overview.configured === false ? `<span class="badge warning">${esc(t("pgwire.tagUnconfigured"))}</span>` : ""}
            ${allowedUsers.length
              ? `<span class="soft" style="font-size:12px">${esc(t("pgwire.authUsers"))} ${allowedUsers.map((u) => `<code class="mono">${esc(u)}</code>`).join(" ")}</span>`
              : `<span class="soft" style="font-size:12px">${esc(t("sql.noPasswordAuth"))}</span>`}
          </div>
          <button type="button" class="btn" data-manage-users>
            ${icon("users", 15)} ${esc(t("pgwire.manageUsers"))}
          </button>
          <button type="button" class="btn" data-new-db ${multiDb ? "" : `disabled title="${esc(t("pgwire.newDbDisabled"))}"`}>
            ${icon("plus", 15)} ${esc(t("sql.newDb"))}
          </button>
          <button type="button" class="btn" data-copy-psql title="${esc(psqlCommand(overview))}">
            ${icon("copy", 15)} ${esc(t("pgwire.copyPsql"))}
          </button>
        </div>
        ${dbChips}
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("sql.statDbs"))}</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatNumber(databases.length)}</div>
        <div class="stat-hint">${esc(multiDb ? t("pgwire.modeMulti") : t("pgwire.modeSingle"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("sql.statTables"))}</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.tableCount || 0)}</div>
        <div class="stat-hint">${esc(overview.database || "")}${schemas.length > 1 ? ` · ${esc(t("pgwire.schemaCount", { count: schemas.length }))}` : ""}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("sql.statRows"))}</span><span class="stat-icon">${icon("file-text", 17)}</span></div>
        <div class="stat-value">${totalRowsText}</div>
        <div class="stat-hint">${esc(totalRowsHint)}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("common.dataFile"))}</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(overview.totalSize ?? overview.size)}</div>
        <div class="stat-hint truncate" title="${esc(dbFileHint)}">${esc(dbFileHint)}</div></div>
    </div>
    <div class="split">
      <div class="card">
        <div class="card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <h2 class="card-title">${esc(t("sql.statTables"))}</h2>
            <span class="card-meta" id="pg-table-count">${esc(t("sql.tableCount", { count: state.tables.length }))}</span>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-new-table
            ${overview.multiDb && overview.configured === false ? `disabled title="${esc(t("pgwire.unconfiguredTableDisabled"))}"` : ""}>
            ${icon("plus", 14)} ${esc(t("sql.newTable"))}
          </button>
        </div>
        <div class="toolbar" style="padding:10px 12px;gap:8px">
          <div class="search-box" style="max-width:none;min-width:120px">
            ${icon("search", 15)}
            <input class="input" id="pg-table-filter" type="search"
              placeholder="${esc(t("sql.filterTablePh"))}" value="${esc(state.tableFilter)}">
          </div>
          ${schemaSelect}
        </div>
        <div id="pg-table-list" class="list" style="max-height:620px;overflow:auto"></div>
      </div>
      <div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title" id="pg-table-title">${esc(state.table || t("sql.noTableSelected"))}</h2>
              <p class="card-sub">${esc(t("pgwire.colSub"))} · <code>${esc(overview.database || "")}</code> · ${esc(t("pgwire.serverVer", { version: overview.serverVersion || "16.2" }))} · ${formatDate(overview.mtime)}</p></div>
            <span class="card-meta" id="pg-table-meta"></span>
          </div>
          <div class="table-wrap"><table class="table">
            <thead><tr><th>${esc(t("sql.colName"))}</th><th>${esc(t("sql.colType"))}</th><th>${esc(t("sql.colNotNull"))}</th><th>${esc(t("sql.colPk"))}</th><th>${esc(t("sql.colDefault"))}</th></tr></thead>
            <tbody id="pg-columns"></tbody></table></div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">${esc(t("sql.previewTitle"))}</h2>
              <p class="card-sub">${esc(t("sql.previewSub"))}</p></div>
            <span class="card-meta" id="pg-data-meta"></span>
          </div>
          <div class="table-wrap" style="max-height:340px">
            <table class="table"><thead id="pg-data-head"></thead><tbody id="pg-data-body"></tbody></table>
          </div>
        </div>
        <div class="card">
          <div class="card-head">
            <div><h2 class="card-title">${esc(t("sql.sandbox"))}</h2>
              <p class="card-sub">${esc(t("pgwire.sqlSub"))}</p></div>
            <div class="actions">
              <span class="badge mono">${esc(overview.database || "")}</span>
              <button class="btn" data-clear-sql>${esc(t("common.clear"))}</button>
              <button class="btn btn-primary" data-run-sql>${icon("play", 15)} ${esc(t("common.run"))}</button>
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
    toast(t("common.copiedValue", { value: cmd }), "success");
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
    if (disabled) seed.title = t("pgwire.demoSeedDisabled");
    seed.addEventListener("click", async () => {
      setBusy(seed, true, t("demo.seeding"));
      try {
        const data = await api.post(`/api/pgwire/demo${dbQuery}`);
        toast(t("pgwire.demoSeeded", { db: state.database, summary: data.summary }), "success", 5200);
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
    if (disabled) clear.title = t("pgwire.demoClearDisabled");
    clear.addEventListener("click", async () => {
      if (!await confirmDialog({
        title: t("demo.confirmTitle"),
        message: t("pgwire.demoClearConfirm", { db: state.database }),
        confirmText: t("demo.clear"),
        danger: true,
      })) return;
      setBusy(clear, true, t("demo.clearing"));
      try {
        const data = await api.del(`/api/pgwire/demo${dbQuery}`);
        toast(t("pgwire.demoCleared", { db: state.database, summary: data.summary }), "success", 5200);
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
      ? t("sql.tableCount", { count: state.tables.length })
      : t("sql.tableCountFiltered", { shown: items.length, total: state.tables.length });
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
    ? `<div class="list-empty">${esc(t("sql.noMatchingTables"))}</div>`
    : `<div class="list-empty">${esc(t("sql.noTablesInDb"))}</div>`);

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
  if (title) title.textContent = state.table || t("sql.noTableSelected");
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

function openUsersModal() {
  let payload = null;
  let editing = null;
  const revealed = new Map();

  const modal = openModal({
    title: t("pgwire.usersModalTitle"),
    wide: true,
    body: `<div data-users-root>${spinner(t("pgwire.loadingUsers"))}</div>`,
    footer: `<button type="button" class="btn" data-close>${esc(t("common.close"))}</button>`,
    onMount: async (m) => {
      const container = m.body.querySelector("[data-users-root]");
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
                ${esc(isEdit ? t("pgwire.editUserTitle", { name: target.name }) : t("pgwire.newUser"))}
              </h3>
              <button type="button" class="btn btn-sm" data-cancel-form>${esc(t("common.cancel"))}</button>
            </div>
            <div class="card-body" style="padding:14px;display:flex;flex-direction:column;gap:12px">
              <div class="form-grid">
                <div class="field">
                  <label for="pg-user-name">${esc(t("sql.username"))}</label>
                  <input class="input mono" id="pg-user-name" value="${esc(target.name)}"
                    placeholder="app_reader" autocomplete="off" ${isEdit ? "readonly" : ""}>
                </div>
                <div class="field">
                  <label for="pg-user-pass">${esc(isEdit ? t("sql.newPassKeep") : t("sql.password"))}</label>
                  <div style="display:flex;gap:6px">
                    <input class="input mono" id="pg-user-pass" type="text" autocomplete="new-password"
                      placeholder="${esc(isEdit ? t("sql.keepPassPh") : t("sql.enterOrGenPass"))}">
                    <button type="button" class="btn" data-gen-pass title="${esc(t("sql.genPassTitle"))}">${esc(t("sql.generate"))}</button>
                    <button type="button" class="btn" data-copy-form-pass title="${esc(t("sql.copyPass"))}">${icon("copy", 15)}</button>
                  </div>
                </div>
              </div>
              <div class="field">
                <label class="check">
                  <input type="checkbox" id="pg-user-all-dbs" ${target.allDatabases ? "checked" : ""}>
                  <span>${esc(t("pgwire.allDbsCheck"))}</span>
                </label>
              </div>
              <div class="field" id="pg-user-dbs-wrap" ${target.allDatabases ? 'style="display:none"' : ""}>
                <label>${esc(t("pgwire.allowedDbsLabel"))}</label>
                <div style="display:flex;flex-wrap:wrap;gap:10px">
                  ${dbs.map((db) => `
                    <label class="check">
                      <input type="checkbox" data-user-db value="${esc(db)}"
                        ${(target.databases || []).includes(db) ? "checked" : ""}>
                      <span class="mono">${esc(db)}</span>
                    </label>`).join("") || `<span class="muted">${esc(t("pgwire.noDbs"))}</span>`}
                </div>
              </div>
              <div style="display:flex;justify-content:flex-end;gap:8px">
                <button type="button" class="btn" data-cancel-form>${esc(t("common.cancel"))}</button>
                <button type="button" class="btn btn-primary" data-save-user>
                  ${esc(isEdit ? t("pgwire.saveChanges") : t("pgwire.createUser"))}
                </button>
              </div>
            </div>
          </div>`;
      };

      const draw = () => {
        const users = (payload && payload.users) || [];
        const authMode = (payload && payload.authMode) || "trust";
        const banner = authMode === "auth"
          ? `<div class="result-note" style="border:1px solid var(--border);border-radius:8px;margin-bottom:12px">${t("pgwire.legacyAuthBanner")}</div>`
          : authMode === "trust"
            ? `<div class="result-note" style="border:1px solid var(--border);border-radius:8px;margin-bottom:12px">${esc(t("pgwire.trustBanner"))}</div>`
            : "";

        const rows = users.map((user) => {
          const isShown = revealed.has(user.name);
          const dbText = user.allDatabases
            ? `<span class="badge success">${esc(t("pgwire.allDbsBadge"))}</span>`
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
                    title="${esc(isShown ? t("pgwire.hidePass") : t("pgwire.showPass"))}">
                    ${icon("eye", 15)}
                  </button>
                  <button type="button" class="icon-btn" data-copy-pass="${esc(user.name)}"
                    title="${esc(t("sql.copyPass"))}">
                    ${icon("copy", 15)}
                  </button>
                </div>
              </td>
              <td style="white-space:nowrap;text-align:right">
                <button type="button" class="btn btn-sm" data-edit-user="${esc(user.name)}">${esc(t("common.edit"))}</button>
                <button type="button" class="btn btn-sm btn-danger" data-del-user="${esc(user.name)}"
                  ${canDelete ? "" : `disabled title="${esc(t("pgwire.deleteUserDisabled"))}"`}>${esc(t("common.delete"))}</button>
              </td>
            </tr>`;
        }).join("") || `<tr><td colspan="4" class="muted center" style="padding:18px">${esc(t("pgwire.noUsers"))}</td></tr>`;

        container.innerHTML = `
          ${banner}
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px">
            <span class="soft" style="font-size:12.5px">${esc(t("pgwire.usersCountHint", { count: users.length }))}</span>
            ${editing ? "" : `<button type="button" class="btn btn-sm btn-primary" data-open-create>${icon("plus", 14)} ${esc(t("pgwire.newUser"))}</button>`}
          </div>
          ${drawForm()}
          <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px">
            <table class="table">
              <thead><tr><th>${esc(t("sql.username"))}</th><th>${esc(t("pgwire.colDbPerms"))}</th><th>${esc(t("sql.password"))}</th><th class="right">${esc(t("common.actions"))}</th></tr></thead>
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
          btn.addEventListener("click", () => { editing = null; draw(); });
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
            if (passInput) { passInput.value = generatePassword(24); passInput.focus(); }
          });
        }

        const copyFormPassBtn = container.querySelector("[data-copy-form-pass]");
        if (copyFormPassBtn) {
          copyFormPassBtn.addEventListener("click", async () => {
            const passInput = container.querySelector("#pg-user-pass");
            if (!passInput || !passInput.value) {
              toast(t("sql.enterOrGenPassFirst"), "warning");
              return;
            }
            await copyText(passInput.value);
            toast(t("sql.passCopied"), "success");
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
              toast(t("sql.invalidUserName"), "error");
              nameInput.focus();
              return;
            }
            if (!isEdit && !password) {
              toast(t("sql.enterOrGenPassFirst"), "error");
              passInput.focus();
              return;
            }
            if (!allDatabases && !databases.length) {
              toast(t("pgwire.selectDbOrAll"), "error");
              return;
            }
            setBusy(saveBtn, true, t("common.saving"));
            try {
              if (isEdit) {
                const body = { allDatabases, databases };
                if (password) body.password = password;
                await api.put(`/api/pgwire/users/${encodeURIComponent(name)}`, body);
                if (password) revealed.delete(name);
                toast(t("pgwire.userUpdated", { name }), "success");
              } else {
                const res = await api.post("/api/pgwire/users", {
                  name, password, allDatabases, databases,
                });
                toast(res.notice || t("pgwire.userCreated", { name }), "success", res.notice ? 5200 : 3200);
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
            try { await fetchPassword(username); draw(); } catch (error) { showError(error); }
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
              toast(t("pgwire.userPassCopied", { name: username }), "success");
            } catch (error) { showError(error); }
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
              title: t("pgwire.deleteUserTitle"),
              message: t("pgwire.deleteUserConfirm", { name: username }),
              confirmText: t("common.delete"),
              danger: true,
            })) return;
            try {
              await api.del(`/api/pgwire/users/${encodeURIComponent(username)}`);
              revealed.delete(username);
              toast(t("pgwire.userDeleted", { name: username }), "success");
              await reloadUsers();
              await render(state.root, state.ctx);
            } catch (error) { showError(error); }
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
        <label>${esc(t("pgwire.authUsersLabel"))}</label>
        <div style="display:flex;flex-wrap:wrap;gap:12px">
          ${allUsers.map((user) => `
            <label class="check">
              <input type="checkbox" data-db-user value="${esc(user)}"
                ${defaultChecked.includes(user) ? "checked" : ""}>
              <span class="mono">${esc(user)}</span>
            </label>`).join("")}
        </div>
        <span class="hint">${esc(t("pgwire.authUsersHint"))}</span>
      </div>`
    : `<div class="soft" style="font-size:12.5px">${esc(t("pgwire.noMultiAuthHint"))}</div>`;

  openModal({
    title: t("sql.newDb"),
    slim: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="field">
          <label for="pg-new-db-name">${esc(t("sql.dbNameLabel"))}</label>
          <input class="input mono" id="pg-new-db-name" placeholder="analytics_dev" autocomplete="off">
          <span class="hint" id="pg-new-db-hint">${t("pgwire.newDbHintEmpty")}</span>
        </div>
        ${usersSection}
      </div>`,
    footer: `
      <button type="button" class="btn" data-close>${esc(t("common.cancel"))}</button>
      <button type="button" class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("sql.createDb"))}</button>`,
    onMount: (modal) => {
      const nameInput = modal.body.querySelector("#pg-new-db-name");
      const hint = modal.body.querySelector("#pg-new-db-hint");
      const submit = modal.footer.querySelector("[data-submit]");
      nameInput.focus();
      nameInput.addEventListener("input", () => {
        const val = nameInput.value.trim();
        hint.innerHTML = val
          ? t("pgwire.newDbHintVal", { name: esc(val) })
          : t("pgwire.newDbHintEmpty");
      });
      const doCreate = async () => {
        const name = nameInput.value.trim();
        if (!/^[A-Za-z0-9_-]{1,63}$/.test(name)) {
          toast(t("pgwire.invalidDbName"), "error");
          nameInput.focus();
          return;
        }
        const users = Array.from(modal.body.querySelectorAll("[data-db-user]:checked"))
          .map((el) => el.value);
        setBusy(submit, true, t("common.creating"));
        try {
          const payload = allUsers.length ? { name, users } : { name };
          const data = await api.post("/api/pgwire/databases", payload);
          modal.close();
          toast(t("sql.dbCreated", { name: data.database }), "success");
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
    title: t("sql.newTableTitle", { db: overview.database || "" }),
    wide: true,
    body: `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="form-grid">
          <div class="field">
            <label for="pg-new-table-schema">${esc(t("pgwire.schemaLabel"))}</label>
            <input class="input mono" id="pg-new-table-schema" list="pg-schema-options"
              value="${esc(state.schemaFilter || "public")}" placeholder="public" autocomplete="off">
            <datalist id="pg-schema-options">
              ${schemas.map((s) => `<option value="${esc(s)}"></option>`).join("")}
            </datalist>
          </div>
          <div class="field">
            <label for="pg-new-table-name">${esc(t("sql.tableNameLabel"))}</label>
            <input class="input mono" id="pg-new-table-name" placeholder="customers" autocomplete="off">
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
                  <th style="min-width:140px">${esc(t("sql.colName"))}</th>
                  <th style="min-width:140px">${esc(t("common.type"))}</th>
                  <th class="center" style="width:56px">${esc(t("sql.colPk"))}</th>
                  <th class="center" style="width:56px">${esc(t("sql.colNotNull"))}</th>
                  <th style="min-width:120px">${esc(t("sql.colDefault"))}</th>
                  <th style="width:44px"></th>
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
              ${COLUMN_TYPES.map((tp) => `<option value="${esc(tp)}" ${tp === col.type ? "selected" : ""}>${esc(tp)}</option>`).join("")}
            </select></td>
            <td class="center"><input type="checkbox" data-field="primaryKey" ${col.primaryKey ? "checked" : ""}></td>
            <td class="center"><input type="checkbox" data-field="notNull" ${col.notNull ? "checked" : ""}></td>
            <td><input class="input mono" style="height:30px;min-height:30px" data-field="default"
              value="${esc(col.default)}" placeholder="${esc(t("common.optional"))}"></td>
            <td class="center">
              <button type="button" class="icon-btn danger" data-remove-col="${idx}"
                aria-label="${esc(t("sql.removeColAria"))}" ${columns.length <= 1 ? "disabled" : ""}>${icon("trash-2", 15)}</button>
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
          toast(t("sql.invalidTableName"), "error");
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
          toast(t("sql.emptyColName"), "error");
          return;
        }
        setBusy(submit, true, t("common.creating"));
        try {
          const data = await api.post("/api/pgwire/tables", {
            database: overview.database,
            schema,
            name,
            columns: cleaned,
          });
          modal.close();
          toast(t("sql.tableCreatedInDb", { db: data.database, name: data.name }), "success");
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

async function loadTable() {
  const columnsHolder = document.getElementById("pg-columns");
  const headHolder = document.getElementById("pg-data-head");
  const bodyHolder = document.getElementById("pg-data-body");
  if (!columnsHolder || !headHolder || !bodyHolder) return;
  columnsHolder.innerHTML = `<tr><td colspan="5">${spinner(t("sql.loadingCols"))}</td></tr>`;
  headHolder.innerHTML = "";
  bodyHolder.innerHTML = `<tr><td>${spinner(t("sql.loadingData"))}</td></tr>`;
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
    .join("") || `<tr><td colspan="5" class="muted">${esc(t("sql.noCols"))}</td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  if (meta) meta.textContent = t("sql.colsRowsMeta", { cols: (data.columns || []).length, rows: totalText });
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
      <div class="muted" style="padding:14px;text-align:center">${esc(t("sql.emptyTable"))}</div></td></tr>`;
  const totalText = data.totalRows == null ? "—" : formatNumber(data.totalRows);
  if (meta) meta.textContent = t("sql.showingRows", { shown: formatNumber(data.rowCount), total: totalText });
}

function drawNoTable() {
  const columnsHolder = document.getElementById("pg-columns");
  const headHolder = document.getElementById("pg-data-head");
  const bodyHolder = document.getElementById("pg-data-body");
  const nonEmpty = ((state.overview && state.overview.databases) || [])
    .filter((db) => db.tableCount > 0 && db.name !== state.database);
  const tip = nonEmpty.length
    ? t("pgwire.noTableTipSwitch", { dbs: nonEmpty.slice(0, 3).map((db) => db.name).join(", ") })
    : t("pgwire.noTableTipEmpty", { port: state.overview?.port || 5432 });
  if (columnsHolder) {
    columnsHolder.innerHTML = `<tr><td colspan="5"><div class="empty">
      <div class="empty-icon">${icon("database", 24)}</div>
      <h3>${esc(t("sql.dbNoTables", { db: state.database || t("sql.currentDb") }))}</h3><p>${esc(tip)}</p></div></td></tr>`;
  }
  if (headHolder) headHolder.innerHTML = "";
  if (bodyHolder) {
    bodyHolder.innerHTML = `<tr><td class="muted" style="padding:14px 16px">${esc(t("sql.selectTableHint"))}</td></tr>`;
  }
}

async function runQuery() {
  const box = document.getElementById("pg-sql");
  if (!box) return;
  state.sql = box.value;
  state.sqlDb = state.database;
  state.result = null;
  state.error = "";
  drawResult(spinner(t("sql.running")));
  try {
    const data = await api.post("/api/pgwire/query", {
      database: state.database,
      sql: state.sql,
    });
    state.result = data;
    drawResult();
    toast(t("sql.returnedRows", { count: data.rowCount }), "success");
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
    holder.innerHTML = `<div class="result-note">${esc(t("sql.resultPlaceholder"))}</div>`;
    return;
  }
  const result = state.result;
  const names = result.columns || [];
  const rows = result.rows || [];
  const hint = t("sql.resultMetaDb", {
    db: esc(result.database || state.database),
    rows: formatNumber(result.rowCount),
    ms: result.elapsedMs ?? 0,
  }) + (result.truncated ? ` · <span class="badge warning">${esc(t("sql.truncated500"))}</span>` : "");
  holder.innerHTML = `
    <div class="result-note">${hint}</div>
    <div class="table-wrap" style="max-height:360px"><table class="table">
      <thead><tr>${names.map((name) => `<th>${esc(name)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map((row) => `<tr>${row.map((value) =>
        `<td class="mono" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${cell(value)}</td>`).join("")}</tr>`).join("")}
      </tbody></table></div>`;
}

function cell(value) {
  if (value === null || value === undefined) {
    return '<span class="muted">NULL</span>';
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  return esc(String(value));
}
