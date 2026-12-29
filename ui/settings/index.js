// 设置：项目管理、服务与端口、连接、数据与日志、关于。
// 交互参照 Chrome 设置：左侧二级导航 + 右侧分组行；改动即时写回 config.jsonc。
import { api } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import {
  confirmDialog, esc, formatBytes, formatNumber, openModal, setBusy,
  showError, statusBadge, toast,
} from "../assets/ui.js";

const PAGES = [
  { id: "projects", labelKey: "settings.navProjects", icon: "folder-tree" },
  { id: "services", labelKey: "settings.navServices", icon: "server" },
  { id: "connection", labelKey: "settings.navConnection", icon: "globe" },
  { id: "storage", labelKey: "settings.navStorage", icon: "hard-drive" },
  { id: "about", labelKey: "settings.navAbout", icon: "info" },
];

const SERVICE_ICONS = {
  redis: "database",
  mongo: "leaf",
  es: "search",
  neo4j: "git-branch",
  pgwire: "server",
  doris: "database",
  vector: "boxes",
  s3: "hard-drive",
  kafka: "radio",
  mqtt: "radio",
  nacos: "network",
};

function formatUptime(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  if (total < 60) return t("settings.uptimeSec", { n: total });
  if (total < 3600) return t("settings.uptimeMin", { n: Math.floor(total / 60) });
  if (total < 86400) return t("settings.uptimeHour", { n: Math.floor(total / 3600) });
  return t("settings.uptimeDay", { n: Math.floor(total / 86400) });
}

function pageIdFrom(route) {
  const wanted = route && route.parts && route.parts[0];
  return PAGES.some((page) => page.id === wanted) ? wanted : "services";
}

export async function render(root, ctx) {
  const state = {
    data: await api.get("/api/services"),
    active: pageIdFrom(ctx.route),
    chain: Promise.resolve(),
  };

  function mutate(task, done) {
    state.chain = state.chain
      .then(async () => {
        const data = await task();
        state.data = data;
        paint();
        if (done) done(data);
      })
      .catch((error) => {
        showError(error);
        paint();
      });
    return state.chain;
  }

  function service(name) {
    return state.data.services.find((item) => item.name === name) || {};
  }

  function shell() {
    const data = state.data;
    const project = data.project || {};
    return `
      <div class="page-head">
        <div>
          <h1 class="page-title">${esc(t("settings.title"))}</h1>
          <p class="page-sub">${t("settings.sub", {
            project: esc(project.name || ""),
            config: esc(shortPath((state.data.server || {}).configPath)),
          })}</p>
        </div>
        <div class="actions">
          <span class="badge ${data.running ? "success" : "outline"}">
            <span class="dot ${data.running ? "up" : "down"}"></span>
            ${esc(t("settings.runningBadge", { running: data.running, total: data.total }))}
          </span>
          <button class="btn btn-sm" id="settings-refresh">${icon("refresh-cw", 15)} ${esc(t("common.refresh"))}</button>
        </div>
      </div>
      <div class="settings-layout">
        <aside class="settings-nav" aria-label="${esc(t("settings.navAria"))}">
          ${PAGES.map((page) => `
            <button class="settings-nav-item ${page.id === state.active ? "active" : ""}"
                    data-pane="${page.id}">
              ${icon(page.icon, 16)}<span>${esc(t(page.labelKey))}</span>
            </button>`).join("")}
        </aside>
        <div class="settings-panes">
          ${paneProjects()}
          ${paneServices()}
          ${paneConnection()}
          ${paneStorage()}
          ${paneAbout()}
        </div>
      </div>`;
  }

  function shortPath(path) {
    if (!path) return "config.jsonc";
    const parts = String(path).split(/[\\/]/);
    return parts[parts.length - 1] || path;
  }

  function paneProjects() {
    const data = state.data;
    const projects = data.projects || [];
    return `
      <section class="settings-pane ${state.active === "projects" ? "" : "hidden"}"
               data-pane-body="projects">
        <div class="settings-toolbar">
          <div class="settings-toolbar-text">
            <span class="dot up"></span>${esc(t("settings.projectsToolbar", { count: projects.length }))}
          </div>
          <div class="actions">
            <button class="btn btn-sm btn-primary" data-new-project>
              ${icon("plus", 14)} ${esc(t("settings.newProject"))}
            </button>
          </div>
        </div>
        <div class="settings-card">
          ${projects.map(projectRow).join("")}
        </div>
        <div class="settings-note" style="margin-top:14px">
          ${icon("info", 15)}
          <div>${t("settings.projectsNote")}</div>
        </div>
      </section>`;
  }

  function projectRow(project) {
    const active = project.id === (state.data.project || {}).id;
    const canDelete = (state.data.projects || []).length > 1;
    return `
      <div class="settings-row project-row ${active ? "managed" : ""}" data-project="${project.id}">
        <div class="settings-row-icon">${icon("folder-tree", 19)}</div>
        <div class="settings-row-main">
          <div class="settings-row-title">
            <span>${esc(project.name)}</span>
            ${active ? `<span class="badge success">${esc(t("settings.currentProject"))}</span>` : ""}
            <span class="badge outline mono">${esc(project.id)}</span>
          </div>
          <div class="settings-row-meta">
            <span class="mono">${esc(project.data)}</span>
            <span>${esc(t("settings.projectRunning", { running: project.running, total: project.total }))}</span>
          </div>
        </div>
        <div class="settings-row-controls">
          ${active ? "" : `<button class="btn btn-sm" data-activate>${icon("circle-dot", 14)} ${esc(t("settings.switchProject"))}</button>`}
          <button class="btn btn-sm" data-rename>${icon("pen-line", 14)} ${esc(t("settings.rename"))}</button>
          <button class="btn btn-sm btn-danger" data-remove ${canDelete ? "" : "disabled"}
                  title="${esc(canDelete ? t("settings.deleteProjectTitle") : t("settings.deleteProjectDisabled"))}">
            ${icon("trash-2", 14)} ${esc(t("common.delete"))}
          </button>
        </div>
      </div>`;
  }

  function openProjectEditor({ title, project, withData, onSave }) {
    const modal = openModal({
      title,
      body: `
        <div class="field">
          <label for="project-name">${esc(t("settings.projectName"))}</label>
          <input class="input" id="project-name" maxlength="60"
                 value="${esc(project ? project.name : "")}" placeholder="${esc(t("settings.projectNamePh"))}">
        </div>
        ${withData ? `
        <div class="field">
          <label for="project-data">${esc(t("settings.projectDataDir"))}</label>
          <input class="input mono" id="project-data" spellcheck="false"
                 value="${esc(project ? project.data : "")}"
                 placeholder="${esc(t("settings.projectDataDirPh"))}">
          <span class="hint">${esc(t("settings.projectDataDirHint"))}</span>
        </div>` : ""}`,
      footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
               <button class="btn btn-primary" data-save>${icon("save", 15)} ${esc(t("common.save"))}</button>`,
      onMount(instance) {
        const save = instance.footer.querySelector("[data-save]");
        const input = instance.body.querySelector("#project-name");
        input.focus();
        const submit = () => {
          const name = input.value.trim();
          if (!name) {
            toast(t("settings.projectNameRequired"), "warning");
            return;
          }
          const dataInput = instance.body.querySelector("#project-data");
          onSave({ name, data: dataInput ? dataInput.value.trim() : undefined });
          instance.close();
        };
        save.addEventListener("click", submit);
        input.addEventListener("keydown", (event) => {
          if (event.key === "Enter") submit();
        });
      },
    });
    return modal;
  }

  function paneServices() {
    const data = state.data;
    const project = data.project || {};
    return `
      <section class="settings-pane ${state.active === "services" ? "" : "hidden"}"
               data-pane-body="services">
        <h2 class="settings-heading">${esc(t("settings.servicesHeading"))}</h2>
        <p class="settings-sub">${t("settings.servicesSub", { project: esc(project.name || "") })}</p>
        <div class="settings-toolbar">
          <div class="settings-toolbar-text">
            <span class="dot ${data.running ? "up" : "down"}"></span>
            ${esc(t("settings.servicesToolbar", { running: data.running, stopped: data.total - data.running }))}
          </div>
          <div class="actions">
            <button class="btn btn-sm" data-bulk="start">${icon("play", 14)} ${esc(t("settings.startAll"))}</button>
            <button class="btn btn-sm btn-danger" data-bulk="stop">${icon("unplug", 14)} ${esc(t("settings.stopAll"))}</button>
          </div>
        </div>
        <div class="settings-card">
          ${data.services.map(serviceRow).join("")}
        </div>
        <div class="settings-note" style="margin-top:14px">
          ${icon("info", 15)}
          <div>${esc(t("settings.servicesNote"))}</div>
        </div>
      </section>`;
  }

  function serviceRow(item) {
    const iconName = SERVICE_ICONS[item.name] || "boxes";
    const since = item.since ? Date.now() / 1000 - item.since : 0;
    const meta = [
      `<span class="mono">:${item.port}</span>`,
      esc(item.autoStart ? t("settings.autoStart") : t("settings.manualStart")),
      `${esc(item.dataFile)} · ${formatBytes(item.dataSize || 0)}`,
    ];
    if (item.running && since) meta.push(esc(t("settings.uptimeLabel", { uptime: formatUptime(since) })));
    return `
      <div class="settings-row" data-row="${item.name}">
        <div class="settings-row-icon">${icon(iconName, 19)}</div>
        <div class="settings-row-main">
          <div class="settings-row-title">
            <span>${esc(item.label)}</span>
            ${statusBadge(item.running)}
            <span class="badge outline">${esc(item.kind)}</span>
          </div>
          <div class="settings-row-desc">${esc(item.summary)}</div>
          <div class="settings-row-meta">${meta.map((part) => `<span>${part}</span>`).join("")}</div>
          ${item.error ? `<div class="settings-row-error">${icon("circle-alert", 13)}
            <span>${esc(item.error)}</span></div>` : ""}
        </div>
        <div class="settings-row-controls">
          <label class="switch" title="${esc(t("settings.toggleTitle"))}">
            <input type="checkbox" data-toggle ${item.running ? "checked" : ""}>
            <span class="track"></span>
            <span class="switch-label">${esc(item.running ? t("settings.stateRunning") : t("settings.stateStopped"))}</span>
          </label>
          <label class="port-field" title="${esc(t("settings.portTitle"))}">
            <span>${esc(t("settings.portLabel"))}</span>
            <input class="input" type="number" inputmode="numeric" min="1" max="65535"
                   value="${item.port}" data-port>
          </label>
          <button class="btn btn-sm" data-restart title="${esc(t("settings.restartTitle"))}">
            ${icon("rotate-ccw", 14)} ${esc(t("settings.restart"))}
          </button>
          ${item.console ? `<a class="btn btn-sm btn-ghost" href="#/${item.name}"
            title="${esc(t("settings.openConsoleTitle", { label: item.label }))}">${icon("arrow-up-right", 14)} ${esc(t("settings.openConsole"))}</a>` : ""}
        </div>
      </div>`;
  }

  function paneConnection() {
    const server = state.data.server || {};
    const bind = server.configBind || server.bind || "127.0.0.1";
    const known = bind === "127.0.0.1" || bind === "0.0.0.0";
    return `
      <section class="settings-pane ${state.active === "connection" ? "" : "hidden"}"
               data-pane-body="connection">
        <h2 class="settings-heading">${esc(t("settings.connHeading"))}</h2>
        <p class="settings-sub">${esc(t("settings.connSub"))}</p>
        <div class="settings-card">
          <div class="settings-form">
            ${server.legacy ? `
            <div class="settings-note">
              ${icon("circle-alert", 15)}
              <div>${esc(t("settings.legacyNote"))}</div>
            </div>` : ""}
            <div class="field">
              <label for="set-bind">${esc(t("settings.bindAddress"))}</label>
              <select class="select" id="set-bind">
                <option value="127.0.0.1" ${bind === "127.0.0.1" ? "selected" : ""}>
                  ${esc(t("settings.bindLocal"))}
                </option>
                <option value="0.0.0.0" ${bind === "0.0.0.0" ? "selected" : ""}>
                  ${esc(t("settings.bindLan"))}
                </option>
                ${known ? "" : `<option value="${esc(bind)}" selected>${esc(t("settings.bindCustom", { bind }))}</option>`}
              </select>
            </div>
            <div class="field">
              <label for="set-ui-port">${esc(t("settings.uiPort"))}</label>
              <input class="input mono" id="set-ui-port" type="number" inputmode="numeric"
                     min="1" max="65535" value="${Number(server.uiPort) || 8080}">
              <span class="hint">${t("settings.uiPortHint", { port: esc(server.uiPortActual || "—") })}</span>
            </div>
            <div class="field">
              <label class="check" style="font-weight:600;color:var(--text-soft)">
                <input type="checkbox" id="set-verbose" ${server.verbose ? "checked" : ""}>
                ${esc(t("settings.verboseLabel"))}
              </label>
              <span class="hint">${esc(t("settings.verboseHint"))}</span>
            </div>
            <div class="settings-note">
              ${icon("circle-alert", 15)}
              <div>${t("settings.connSecurityNote")}</div>
            </div>
            <div class="settings-form-actions">
              <button class="btn btn-primary" data-save-connection ${server.legacy ? "disabled" : ""}>
                ${icon("save", 15)} ${esc(t("settings.saveConnection"))}
              </button>
            </div>
          </div>
        </div>
      </section>`;
  }

  function paneStorage() {
    const server = state.data.server || {};
    const project = state.data.project || {};
    return `
      <section class="settings-pane ${state.active === "storage" ? "" : "hidden"}"
               data-pane-body="storage">
        <h2 class="settings-heading">${esc(t("settings.storageHeading"))}</h2>
        <p class="settings-sub">${t("settings.storageSub")}</p>
        <div class="settings-card">
          <div class="settings-form">
            <div class="field">
              <label for="set-project-data">${esc(t("settings.storageProjectData", { project: project.name || "" }))}</label>
              <input class="input mono" id="set-project-data" value="${esc(project.data || "")}"
                     spellcheck="false">
              <span class="hint">${esc(t("settings.storageProjectDataHint"))}</span>
            </div>
            <div class="field">
              <label for="set-log">${esc(t("settings.storageLog"))}</label>
              <input class="input mono" id="set-log" value="${esc(server.log || "")}"
                     placeholder="${esc(t("settings.storageLogPh"))}" spellcheck="false">
              <span class="hint">${t("settings.storageLogHint")}</span>
            </div>
            <div class="field">
              <label>${esc(t("settings.storageConfig"))}</label>
              <div class="settings-readonly mono">${esc(server.configPath || "config.jsonc")}</div>
              <span class="hint">${esc(server.configExists ? t("settings.storageConfigExists") : t("settings.storageConfigNew"))}</span>
            </div>
            <div class="settings-form-actions">
              <button class="btn btn-primary" data-save-storage ${server.legacy ? "disabled" : ""}>
                ${icon("save", 15)} ${esc(t("settings.saveStorage"))}
              </button>
            </div>
          </div>
        </div>
      </section>`;
  }

  function paneAbout() {
    const data = state.data;
    const server = data.server || {};
    const project = data.project || {};
    return `
      <section class="settings-pane ${state.active === "about" ? "" : "hidden"}"
               data-pane-body="about">
        <h2 class="settings-heading">${esc(t("settings.aboutHeading"))}</h2>
        <p class="settings-sub">${esc(t("settings.aboutSub"))}</p>
        <div class="settings-card">
          <div class="settings-about">
            <dl class="settings-kv">
              <dt>${esc(t("settings.aboutConsole"))}</dt><dd>CartridgeDB Console · 1.0</dd>
              <dt>${esc(t("settings.aboutProjects"))}</dt><dd>${esc(t("settings.aboutProjectsVal", { count: formatNumber((data.projects || []).length), current: project.name || "" }))}</dd>
              <dt>${esc(t("settings.aboutConfig"))}</dt><dd class="mono">${esc(server.configPath || "")}</dd>
              <dt>${esc(t("settings.aboutDataDir"))}</dt><dd class="mono">${esc(project.data || "")}</dd>
              <dt>${esc(t("settings.aboutBind"))}</dt><dd class="mono">${esc(t("settings.aboutBindVal", { config: server.configBind || server.bind || "", actual: server.bind || "" }))}</dd>
              <dt>${esc(t("settings.aboutUiPort"))}</dt><dd class="mono">${esc(t("settings.aboutUiPortVal", { actual: server.uiPortActual || "—", config: server.uiPort }))}</dd>
              <dt>${esc(t("settings.aboutLog"))}</dt><dd class="mono">${esc(server.log || t("settings.aboutLogStderr"))}</dd>
            </dl>
            <div class="settings-note" style="margin-top:16px">
              ${icon("shield-check", 15)}
              <div>${t("settings.aboutSecurityNote")}</div>
            </div>
            <div class="settings-form-actions">
              <a class="btn" href="#/overview">${icon("layout-dashboard", 15)} ${esc(t("shell.nav.overview"))}</a>
              <a class="btn" href="#/completeness">${icon("shield-check", 15)} ${esc(t("shell.nav.completeness"))}</a>
            </div>
          </div>
        </div>
      </section>`;
  }

  function paint() {
    root.innerHTML = shell();
    bind();
    updateNav();
  }

  function updateNav() {
    root.querySelectorAll("[data-pane]").forEach((button) => {
      button.classList.toggle("active", button.dataset.pane === state.active);
    });
    root.querySelectorAll("[data-pane-body]").forEach((pane) => {
      pane.classList.toggle("hidden", pane.dataset.paneBody !== state.active);
    });
  }

  function bind() {
    root.querySelectorAll("[data-pane]").forEach((button) => {
      button.addEventListener("click", () => {
        state.active = button.dataset.pane;
        updateNav();
      });
    });
    root.querySelectorAll("[data-bulk]").forEach((button) => {
      button.addEventListener("click", () => {
        bulk(button.dataset.bulk === "start", button);
      });
    });
    root.querySelector("[data-new-project]")?.addEventListener("click", () => {
      openProjectEditor({
        title: t("settings.newProject"),
        withData: true,
        onSave: ({ name, data }) => mutate(
          async () => {
            const snapshot = await api.post("/api/projects", { name, data });
            await ctx.reloadOverview();
            return snapshot;
          },
          () => toast(t("settings.projectCreated", { name }), "success"),
        ),
      });
    });
    root.querySelectorAll("[data-project]").forEach((row) => {
      const projectId = row.dataset.project;
      const project = (state.data.projects || []).find((item) => item.id === projectId);
      if (!project) return;
      row.querySelector("[data-activate]")?.addEventListener("click", () => {
        mutate(
          async () => {
            const snapshot = await api.post(
              `/api/projects/${encodeURIComponent(projectId)}/activate`);
            await ctx.reloadOverview();
            return snapshot;
          },
          () => toast(t("shell.switchedProject", { name: project.name }), "success"),
        );
      });
      row.querySelector("[data-rename]")?.addEventListener("click", () => {
        openProjectEditor({
          title: t("settings.renameProjectTitle", { name: project.name }),
          project,
          withData: false,
          onSave: ({ name }) => mutate(
            async () => {
              const snapshot = await api.patch(
                `/api/projects/${encodeURIComponent(projectId)}`, { name });
              await ctx.reloadOverview();
              return snapshot;
            },
            () => toast(t("settings.projectRenamed"), "success"),
          ),
        });
      });
      row.querySelector("[data-remove]")?.addEventListener("click", async () => {
        const ok = await confirmDialog({
          title: t("settings.deleteProject"),
          message: t("settings.deleteProjectConfirm", { name: project.name, data: project.data }),
          confirmText: t("settings.deleteProject"),
          danger: true,
        });
        if (!ok) return;
        mutate(
          async () => {
            const snapshot = await api.del(
              `/api/projects/${encodeURIComponent(projectId)}`);
            await ctx.reloadOverview();
            return snapshot;
          },
          () => toast(t("settings.projectDeleted", { name: project.name }), "info"),
        );
      });
    });
    root.querySelectorAll("[data-row]").forEach((row) => {
      const name = row.dataset.row;
      const item = service(name);
      const toggle = row.querySelector("[data-toggle]");
      const portInput = row.querySelector("[data-port]");
      const restart = row.querySelector("[data-restart]");
      if (toggle) {
        toggle.addEventListener("change", () => {
          if (toggle.checked) {
            mutate(
              () => api.post(`/api/services/${name}/start`, { port: portInput.value }),
              () => toast(t("settings.serviceStarted", { label: item.label }), "success"),
            );
          } else {
            mutate(
              () => api.post(`/api/services/${name}/stop`),
              () => toast(t("settings.serviceStopped", { label: item.label }), "info"),
            );
          }
        });
      }
      if (portInput) {
        const commit = () => {
          const port = Number(portInput.value);
          if (!Number.isInteger(port) || port < 1 || port > 65535) {
            toast(t("settings.invalidPort"), "warning");
            paint();
            return;
          }
          if (port === item.port) return;
          mutate(
            () => api.patch(`/api/services/${name}`, { port }),
            () => toast(t("settings.portChanged", { label: item.label, port }), "success"),
          );
        };
        portInput.addEventListener("change", commit);
        portInput.addEventListener("keydown", (event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            portInput.blur();
          }
        });
      }
      if (restart) {
        restart.addEventListener("click", () => {
          mutate(
            () => api.post(`/api/services/${name}/restart`, { port: portInput.value }),
            () => toast(t("settings.serviceRestarted", { label: item.label }), "success"),
          );
        });
      }
    });
    root.querySelector("#settings-refresh")?.addEventListener("click", (event) => {
      reload(event.currentTarget);
    });
    const saveConnection = root.querySelector("[data-save-connection]");
    if (saveConnection) {
      saveConnection.addEventListener("click", () => {
        const bind = root.querySelector("#set-bind").value;
        const uiPort = Number(root.querySelector("#set-ui-port").value);
        const verbose = root.querySelector("#set-verbose").checked;
        if (!Number.isInteger(uiPort) || uiPort < 1 || uiPort > 65535) {
          toast(t("settings.invalidUiPort"), "warning");
          return;
        }
        mutate(
          () => api.put("/api/settings", { bind, uiPort, verbose }),
          () => toast(t("settings.connSaved"), "success"),
        );
      });
    }
    const saveStorage = root.querySelector("[data-save-storage]");
    if (saveStorage) {
      saveStorage.addEventListener("click", async () => {
        const dataDir = root.querySelector("#set-project-data").value.trim();
        const logFile = root.querySelector("#set-log").value.trim();
        if (!dataDir) {
          toast(t("settings.dataDirRequired"), "warning");
          return;
        }
        const projectId = (state.data.project || {}).id;
        const changedData = dataDir !== (state.data.project || {}).data;
        const changedLog = logFile !== (state.data.server || {}).log;
        if (!changedData && !changedLog) {
          toast(t("settings.noChanges"), "info");
          return;
        }
        mutate(
          async () => {
            let snapshot = state.data;
            if (changedData) {
              snapshot = await api.patch(
                `/api/projects/${encodeURIComponent(projectId)}`, { data: dataDir });
            }
            if (changedLog) {
              snapshot = await api.put("/api/settings", { log: logFile });
            }
            await ctx.reloadOverview();
            return snapshot;
          },
          () => toast(t("settings.storageSaved"), "success"),
        );
      });
    }
  }

  async function bulk(start, button) {
    setBusy(button, true, start ? t("shell.starting") : t("settings.stopping"));
    try {
      const data = await api.post(
        `/api/services/${start ? "start-all" : "stop-all"}`);
      state.data = data;
      paint();
      const errors = data.errors || {};
      const failed = Object.keys(errors);
      if (failed.length) {
        toast(t("settings.bulkPartial", { failed: failed.join(", ") }), "warning", 6000);
      } else {
        toast(start ? t("settings.bulkStarted") : t("settings.bulkStopped"), "success");
      }
    } catch (error) {
      showError(error);
      setBusy(button, false);
      paint();
    }
  }

  async function reload(button) {
    if (button) setBusy(button, true, t("common.refreshing"));
    try {
      state.data = await api.get("/api/services");
      await ctx.reloadOverview();
      paint();
    } catch (error) {
      showError(error);
      if (button) setBusy(button, false);
    }
  }

  paint();
  return {
    title: t("settings.title"),
    refresh: () => reload(null),
  };
}
