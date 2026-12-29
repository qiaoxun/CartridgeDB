// Nacos 注册配置控制台：服务 / 实例 / 配置 / 历史 / 命名空间。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  confirmDialog, emptyState, esc, formatDate, formatIso, formatRelative,
  openModal, showError, spinner, toast,
} from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  tab: "services",
  namespaceId: "",
  groupName: "",
  serviceFilter: "",
  selectedService: null,
  configGroup: "",
  configFilter: "",
  overview: null,
  namespaces: [],
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  const tab = ctx.route.params.get("tab");
  if (tab && ["services", "configs", "namespaces"].includes(tab)) state.tab = tab;
  await loadOverview();
  drawFrame(root, ctx);
  await drawTab(ctx);
  return {
    refresh: async () => {
      await loadOverview();
      drawFrame(root, ctx);
      await drawTab(ctx);
    },
    title: t("nacos.title"),
  };
}

async function loadOverview() {
  const data = await api.get(`/api/nacos/overview${qs({ namespaceId: state.namespaceId })}`);
  state.overview = data;
  state.namespaces = data.namespaces || [];
  if (state.namespaceId && !state.namespaces.some((item) => item.namespace === state.namespaceId)) {
    state.namespaceId = "";
  }
}

const TABS = [
  { key: "services", labelKey: "nacos.tabServices", icon: "server" },
  { key: "configs", labelKey: "nacos.tabConfigs", icon: "sliders-horizontal" },
  { key: "namespaces", labelKey: "nacos.tabNamespaces", icon: "layers" },
];

function drawFrame(root, ctx) {
  const namespaceOptions = state.namespaces.map((item) => {
    const value = item.namespace || "";
    const label = value ? item.namespaceShowName || value : t("nacos.publicDefault");
    return `<option value="${esc(value)}" ${state.namespaceId === value ? "selected" : ""}>${esc(label)}</option>`;
  }).join("");
  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">${esc(t("nacos.title"))}</h1>
        <p class="page-sub">${esc(t("nacos.sub"))}</p>
      </div>
      <div class="actions">
        <select class="select" id="ns-select" style="min-width:170px" title="${esc(t("nacos.nsLabel"))}">${namespaceOptions}</select>
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
      </div>
    </div>

    <div class="stat-grid" id="nacos-stats">
      ${statsHTML()}
    </div>

    <div class="tabs" id="nacos-tabs">
      ${TABS.map((tab) => `<button class="tab ${state.tab === tab.key ? "active" : ""}" data-tab="${tab.key}">
        ${icon(tab.icon, 15)} ${esc(t(tab.labelKey))}</button>`).join("")}
    </div>
    <div id="nacos-content">${spinner(t("common.loading"))}</div>`;

  root.querySelector("[data-refresh]").addEventListener("click", () => {
    if (state.ctx) render(state.root, state.ctx).catch(showError);
  });
  root.querySelector("#ns-select").addEventListener("change", async (event) => {
    state.namespaceId = event.target.value;
    state.selectedService = null;
    await render(state.root, state.ctx);
  });
  root.querySelectorAll("[data-tab]").forEach((node) => {
    node.addEventListener("click", () => switchTab(node.dataset.tab));
  });
  bindDemo(root, "nacos", { onChange: () => render(state.root, state.ctx) });
}

function statCard(label, value, hint, iconName) {
  return `<div class="stat">
    <div class="stat-top"><span class="stat-label">${esc(label)}</span>
      <span class="stat-icon">${icon(iconName, 17)}</span></div>
    <div class="stat-value">${Number(value) || 0}</div>
    <div class="stat-hint">${esc(hint || "")}</div>
  </div>`;
}

function statsHTML() {
  const stats = state.overview?.stats || {};
  return statCard(t("nacos.statServices"), stats.services, t("nacos.hintServices"), "server")
    + statCard(t("nacos.statInstances"), stats.instances, t("nacos.hintInstances", {
      healthy: stats.healthyInstances || 0,
      unhealthy: stats.unhealthyInstances || 0,
    }), "network")
    + statCard(t("nacos.statConfigs"), stats.configs, t("nacos.hintConfigs"), "sliders-horizontal")
    + statCard(t("nacos.statNamespaces"), stats.namespaces, t("nacos.hintNamespaces"), "layers");
}

async function refreshStats() {
  try {
    await loadOverview();
    const grid = document.getElementById("nacos-stats");
    if (grid) grid.innerHTML = statsHTML();
  } catch { /* ignore */ }
}

async function switchTab(tab) {
  state.tab = tab;
  state.selectedService = null;
  location.hash = `#/nacos?tab=${tab}`;
}

async function drawTab(ctx) {
  const holder = document.getElementById("nacos-content");
  if (!holder) return;
  if (state.tab === "services") {
    if (state.selectedService) await drawServiceDetail(ctx);
    else await drawServices(ctx);
  } else if (state.tab === "configs") {
    await drawConfigs(ctx);
  } else {
    await drawNamespaces(ctx);
  }
}

async function drawServices(ctx) {
  const holder = document.getElementById("nacos-content");
  holder.innerHTML = spinner(t("nacos.loadingServices"));
  const data = await api.get(`/api/nacos/services${qs({
    namespaceId: state.namespaceId,
    groupName: state.groupName,
    serviceName: state.serviceFilter,
    pageNo: 1,
    pageSize: 200,
  })}`);
  const services = data.services || [];
  holder.innerHTML = `
    <div class="card">
      <div class="card-head">
        <div class="form-row" style="flex:1">
          <div class="search-box">
            ${icon("search", 15)}
            <input class="input" id="svc-filter" placeholder="${esc(t("nacos.svcFilterPh"))}" value="${esc(state.serviceFilter)}">
          </div>
          <input class="input" id="svc-group" placeholder="${esc(t("nacos.svcGroupPh"))}" value="${esc(state.groupName)}" style="max-width:200px">
        </div>
        <div class="actions">
          <span class="muted" style="font-size:12px">${esc(t("nacos.servicesCount", { count: data.count }))}</span>
          <button class="btn btn-primary btn-sm" data-create-service>${icon("plus", 15)} ${esc(t("nacos.newService"))}</button>
        </div>
      </div>
      <div class="table-wrap">
        <table class="table">
          <thead><tr><th>${esc(t("nacos.colServiceName"))}</th><th>${esc(t("nacos.colGroup"))}</th><th>${esc(t("nacos.statInstances"))}</th><th>${esc(t("nacos.colHealthy"))}</th>
            <th class="hide-sm">${esc(t("nacos.colThreshold"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
          <tbody>
            ${services.map((service) => `
              <tr class="row-click" data-service="${esc(service.name)}" data-group="${esc(service.groupName)}">
                <td class="name-cell">${icon("server", 16)}<span>${esc(service.name)}</span></td>
                <td><span class="badge outline">${esc(service.groupName)}</span></td>
                <td>${service.instanceCount}</td>
                <td>${service.healthyCount > 0
                  ? `<span class="badge success"><span class="dot up"></span>${service.healthyCount}</span>`
                  : `<span class="badge danger"><span class="dot down"></span>0</span>`}</td>
                <td class="hide-sm">${(Number(service.protectThreshold) * 100).toFixed(0)}%</td>
                <td class="actions-cell">
                  <button class="btn btn-sm" data-detail="${esc(service.name)}">${esc(t("common.detail"))} ${icon("chevron-right", 13)}</button>
                  <button class="icon-btn danger" data-del-service="${esc(service.name)}" title="${esc(t("common.delete"))}">${icon("trash-2", 16)}</button>
                </td>
              </tr>`).join("")}
          </tbody>
        </table>
      </div>
      <div id="svc-empty"></div>
    </div>`;

  const empty = holder.querySelector("#svc-empty");
  if (!services.length) {
    empty.innerHTML = emptyState({
      iconName: "server",
      title: t("nacos.noServicesTitle"),
      text: t("nacos.noServicesText"),
      action: `<button class="btn btn-primary" data-empty-create>${icon("plus", 16)} ${esc(t("nacos.newService"))}</button>`,
    });
    empty.querySelector("[data-empty-create]").addEventListener("click", () => createService(ctx));
  }
  holder.querySelector("[data-create-service]").addEventListener("click", () => createService(ctx));
  holder.querySelector("#svc-filter").addEventListener("input", (event) => {
    state.serviceFilter = event.target.value.trim();
    filterServiceRows();
  });
  holder.querySelector("#svc-group").addEventListener("change", (event) => {
    state.groupName = event.target.value.trim();
    drawServices(ctx);
  });
  holder.querySelectorAll("[data-service]").forEach((row) => {
    row.addEventListener("click", (event) => {
      if (event.target.closest("button")) return;
      openService(row.dataset.service, row.dataset.group, ctx);
    });
  });
  holder.querySelectorAll("[data-detail]").forEach((node) => {
    node.addEventListener("click", () => {
      const row = node.closest("[data-service]");
      openService(row.dataset.service, row.dataset.group, ctx);
    });
  });
  holder.querySelectorAll("[data-del-service]").forEach((node) => {
    node.addEventListener("click", (event) => {
      event.stopPropagation();
      const row = node.closest("[data-service]");
      deleteService(row.dataset.service, row.dataset.group, ctx);
    });
  });
  refreshStats();
  filterServiceRows();
}

function filterServiceRows() {
  const filter = state.serviceFilter.toLowerCase();
  document.querySelectorAll("[data-service]").forEach((row) => {
    row.style.display = !filter || row.dataset.service.toLowerCase().includes(filter)
      ? "" : "none";
  });
}

function openService(name, group, ctx) {
  state.selectedService = { serviceName: name, groupName: group };
  state.tab = "services";
  drawServiceDetail(ctx).catch(showError);
}

async function drawServiceDetail(ctx) {
  const holder = document.getElementById("nacos-content");
  if (!holder) return;
  const service = state.selectedService;
  holder.innerHTML = spinner(t("nacos.loadingServiceDetail"));
  const data = await api.get(`/api/nacos/service${qs({
    namespaceId: state.namespaceId,
    groupName: service.groupName,
    serviceName: service.serviceName,
  })}`);
  const detail = data.service || {};
  const instances = data.instances || [];
  const healthy = instances.filter((item) => item.healthy).length;
  holder.innerHTML = `
    <a class="btn btn-sm btn-ghost" href="javascript:void(0)" data-back style="margin-bottom:10px">${icon("arrow-left", 15)} ${esc(t("nacos.backToServices"))}</a>
    <div class="card" style="margin-bottom:16px">
      <div class="card-body">
        <div class="bucket-head">
          <div class="bucket-icon">${icon("server", 22)}</div>
          <div style="flex:1;min-width:0">
            <div class="bucket-name">${esc(detail.name)}</div>
            <div class="bucket-meta">
              <span>${t("nacos.metaGroup", { group: esc(detail.groupName) })}</span>
              <span>${t("nacos.metaNs", { ns: esc(detail.namespaceId) })}</span>
              <span>${t("nacos.metaType", { type: esc(detail.ephemeral ? t("nacos.ephemeral") : t("nacos.persistent")) })}</span>
              <span>${t("nacos.metaThreshold", { pct: (Number(detail.protectThreshold) * 100).toFixed(0) })}</span>
              <span>${t("nacos.metaInstances", { total: instances.length, healthy })}</span>
            </div>
          </div>
          <div class="actions">
            <button class="btn" data-edit-service>${icon("pen-line", 16)} ${esc(t("common.edit"))}</button>
            <button class="btn btn-primary" data-add-instance>${icon("plus", 16)} ${esc(t("nacos.registerInstance"))}</button>
          </div>
        </div>
        ${Object.keys(detail.metadata || {}).length ? `<div class="muted" style="margin-top:12px;font-size:12px">
          ${esc(t("nacos.metadataPrefix"))} ${Object.entries(detail.metadata).map(([key, value]) => `<code class="mono">${esc(key)}=${esc(value)}</code>`).join(" ")}</div>` : ""}
      </div>
    </div>
    <div class="card">
      <div class="card-head">
        <div><h2 class="card-title">${esc(t("nacos.statInstances"))}</h2><p class="card-sub">${esc(t("nacos.instancesSub"))}</p></div>
        <div class="actions"><span class="muted" style="font-size:12px">${esc(t("nacos.instancesCount", { count: instances.length }))}</span></div>
      </div>
      <div class="table-wrap">
        <table class="table">
          <thead><tr><th>IP : PORT</th><th>${esc(t("nacos.colCluster"))}</th><th>${esc(t("nacos.colWeight"))}</th><th>${esc(t("nacos.colHealthy"))}</th>
            <th class="hide-sm">${esc(t("nacos.colEnabled"))}</th><th class="hide-sm">${esc(t("nacos.ephemeral"))}</th>
            <th class="hide-sm">${esc(t("nacos.colLastBeat"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
          <tbody>
            ${instances.map((item) => `
              <tr>
                <td class="name-cell mono">${esc(item.ip)}:${item.port}</td>
                <td><span class="badge outline">${esc(item.clusterName)}</span></td>
                <td>${item.weight}</td>
                <td>${item.healthy
                  ? `<span class="badge success"><span class="dot up"></span>${esc(t("nacos.healthy"))}</span>`
                  : `<span class="badge danger"><span class="dot down"></span>${esc(t("nacos.unhealthy"))}</span>`}</td>
                <td class="hide-sm">${item.enabled ? esc(t("common.yes")) : `<span class="muted">${esc(t("common.no"))}</span>`}</td>
                <td class="hide-sm">${item.ephemeral ? esc(t("common.yes")) : esc(t("common.no"))}</td>
                <td class="hide-sm muted" title="${formatDate(item.lastBeat)}">${formatRelative(item.lastBeat)}</td>
                <td class="actions-cell">
                  <button class="icon-btn" data-beat="${esc(item.ip)}|${item.port}|${esc(item.clusterName)}" title="${esc(t("nacos.sendBeatTitle"))}">${icon("activity", 16)}</button>
                  <button class="icon-btn" data-edit-instance="${esc(item.ip)}|${item.port}|${esc(item.clusterName)}" title="${esc(t("common.edit"))}">${icon("pen-line", 16)}</button>
                  <button class="icon-btn danger" data-del-instance="${esc(item.ip)}|${item.port}|${esc(item.clusterName)}" title="${esc(t("nacos.deregister"))}">${icon("trash-2", 16)}</button>
                </td>
              </tr>`).join("")}
          </tbody>
        </table>
      </div>
      <div id="inst-empty"></div>
    </div>`;

  if (!instances.length) {
    holder.querySelector("#inst-empty").innerHTML = emptyState({
      iconName: "network",
      title: t("nacos.noInstancesTitle"),
      text: t("nacos.noInstancesText"),
      action: `<button class="btn btn-primary" data-empty-instance>${icon("plus", 16)} ${esc(t("nacos.registerInstance"))}</button>`,
    });
    holder.querySelector("[data-empty-instance]").addEventListener("click", () => registerInstance(ctx));
  }
  holder.querySelector("[data-back]").addEventListener("click", () => {
    state.selectedService = null;
    drawServices(ctx);
  });
  holder.querySelector("[data-add-instance]").addEventListener("click", () => registerInstance(ctx));
  holder.querySelector("[data-edit-service]").addEventListener("click", () => editService(detail, ctx));
  holder.querySelectorAll("[data-beat]").forEach((node) => {
    node.addEventListener("click", () => sendBeat(node.dataset.beat, ctx));
  });
  holder.querySelectorAll("[data-edit-instance]").forEach((node) => {
    node.addEventListener("click", () => {
      const [ip, port, cluster] = node.dataset.editInstance.split("|");
      const item = instances.find((entry) => entry.ip === ip
        && String(entry.port) === String(port)
        && entry.clusterName === cluster);
      if (item) editInstance(item, ctx);
    });
  });
  holder.querySelectorAll("[data-del-instance]").forEach((node) => {
    node.addEventListener("click", () => {
      const [ip, port, cluster] = node.dataset.delInstance.split("|");
      deleteInstance(ip, port, cluster, ctx);
    });
  });
  refreshStats();
}

function metadataString(value) {
  try { return JSON.stringify(value || {}, null, 2); } catch { return "{}"; }
}

function parseMetadata(text) {
  const value = String(text || "").trim();
  if (!value) return {};
  const parsed = JSON.parse(value);
  if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
    throw new Error(t("nacos.metadataErr"));
  }
  return parsed;
}

function createService(ctx) {
  const modal = openModal({
    title: t("nacos.newService"),
    body: `<div class="form-grid">
      <div class="field"><label>${esc(t("nacos.colServiceName"))}</label>
        <input class="input" id="svc-name" placeholder="detector-readout" autocomplete="off"></div>
      <div class="field"><label>${esc(t("nacos.colGroup"))}</label>
        <input class="input" id="svc-group-name" value="DEFAULT_GROUP"></div>
      <div class="field full"><label>${esc(t("nacos.thresholdLabel"))}</label>
        <input class="input" id="svc-threshold" value="0" type="number" min="0" max="1" step="0.1">
        <div class="hint">${esc(t("nacos.thresholdHint"))}</div></div>
      <div class="field full"><label>${esc(t("nacos.metadataJsonLabel"))}</label>
        <textarea class="textarea" id="svc-metadata" style="min-height:90px">{}</textarea></div>
      <div class="field full"><label class="check"><input type="checkbox" id="svc-ephemeral" checked> ${esc(t("nacos.ephemeralSvcCheck"))}</label>
        <div class="hint">${esc(t("nacos.ephemeralSvcHint"))}</div></div>
    </div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("common.create"))}</button>`,
    onMount: (m) => {
      const submit = async () => {
        const button = m.footer.querySelector("[data-submit]");
        button.disabled = true;
        try {
          const metadata = parseMetadata(m.body.querySelector("#svc-metadata").value);
          await api.post("/api/nacos/services", {
            namespaceId: state.namespaceId,
            serviceName: m.body.querySelector("#svc-name").value.trim(),
            groupName: m.body.querySelector("#svc-group-name").value.trim() || "DEFAULT_GROUP",
            protectThreshold: Number(m.body.querySelector("#svc-threshold").value) || 0,
            ephemeral: m.body.querySelector("#svc-ephemeral").checked,
            metadata,
          });
          modal.close();
          toast(t("nacos.serviceCreated"), "success");
          await drawServices(ctx);
        } catch (error) { showError(error); }
        finally { button.disabled = false; }
      };
      m.footer.querySelector("[data-submit]").addEventListener("click", submit);
    },
  });
}

function editService(detail, ctx) {
  const modal = openModal({
    title: t("nacos.editService"),
    body: `<div class="form-grid">
      <div class="field"><label>${esc(t("nacos.colServiceName"))}</label><input class="input" value="${esc(detail.name)}" disabled></div>
      <div class="field"><label>${esc(t("nacos.colGroup"))}</label><input class="input" value="${esc(detail.groupName)}" disabled></div>
      <div class="field full"><label>${esc(t("nacos.thresholdLabel"))}</label>
        <input class="input" id="edit-threshold" type="number" min="0" max="1" step="0.1" value="${Number(detail.protectThreshold) || 0}"></div>
      <div class="field full"><label>${esc(t("nacos.metadataJsonLabel"))}</label>
        <textarea class="textarea" id="edit-metadata" style="min-height:120px">${esc(metadataString(detail.metadata))}</textarea></div>
    </div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("save", 15)} ${esc(t("common.save"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.put("/api/nacos/service", {
            namespaceId: state.namespaceId,
            serviceName: detail.name,
            groupName: detail.groupName,
            protectThreshold: Number(m.body.querySelector("#edit-threshold").value) || 0,
            metadata: parseMetadata(m.body.querySelector("#edit-metadata").value),
          });
          modal.close();
          toast(t("nacos.serviceUpdated"), "success");
          await drawServiceDetail(ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteService(name, group, ctx) {
  if (!await confirmDialog({
    title: t("nacos.deleteService"),
    message: t("nacos.deleteServiceConfirm", { name }),
    confirmText: t("nacos.deleteService"), danger: true,
  })) return;
  try {
    await api.del(`/api/nacos/service${qs({
      namespaceId: state.namespaceId, groupName: group, serviceName: name,
    })}`);
    toast(t("nacos.serviceDeleted"), "success");
    state.selectedService = null;
    await drawServices(ctx);
  } catch (error) { showError(error); }
}

function instanceForm(item) {
  return `<div class="form-grid">
    <div class="field"><label>IP</label>
      <input class="input" id="inst-ip" value="${esc(item?.ip || "127.0.0.1")}" ${item ? "disabled" : ""}></div>
    <div class="field"><label>${esc(t("settings.portLabel"))}</label>
      <input class="input" id="inst-port" type="number" value="${item?.port || 8080}" ${item ? "disabled" : ""}></div>
    <div class="field"><label>${esc(t("nacos.colCluster"))}</label>
      <input class="input" id="inst-cluster" value="${esc(item?.clusterName || "DEFAULT")}" ${item ? "disabled" : ""}></div>
    <div class="field"><label>${esc(t("nacos.colWeight"))}</label>
      <input class="input" id="inst-weight" type="number" step="0.1" value="${item?.weight ?? 1}"></div>
    <div class="field full"><label>${esc(t("common.status"))}</label>
      <div class="form-row">
        <label class="check"><input type="checkbox" id="inst-enabled" ${item?.enabled === false ? "" : "checked"}> ${esc(t("nacos.colEnabled"))}</label>
        <label class="check"><input type="checkbox" id="inst-healthy" ${item?.healthy === false ? "" : "checked"}> ${esc(t("nacos.healthy"))}</label>
        <label class="check"><input type="checkbox" id="inst-ephemeral" ${item?.ephemeral === false ? "" : "checked"}> ${esc(t("nacos.ephemeralInstance"))}</label>
      </div>
      <div class="hint">${esc(t("nacos.ephemeralInstanceHint"))}</div></div>
    <div class="field full"><label>${esc(t("nacos.metadataJsonLabel"))}</label>
      <textarea class="textarea" id="inst-metadata" style="min-height:100px">${esc(metadataString(item?.metadata))}</textarea></div>
  </div>`;
}

function registerInstance(ctx) {
  const service = state.selectedService;
  const modal = openModal({
    title: t("nacos.registerInstance"),
    body: instanceForm(null),
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("nacos.registerBtn"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.post("/api/nacos/instances", {
            namespaceId: state.namespaceId,
            serviceName: service.serviceName,
            groupName: service.groupName,
            ip: m.body.querySelector("#inst-ip").value.trim(),
            port: Number(m.body.querySelector("#inst-port").value) || 0,
            clusterName: m.body.querySelector("#inst-cluster").value.trim() || "DEFAULT",
            weight: Number(m.body.querySelector("#inst-weight").value) || 1,
            enabled: m.body.querySelector("#inst-enabled").checked,
            healthy: m.body.querySelector("#inst-healthy").checked,
            ephemeral: m.body.querySelector("#inst-ephemeral").checked,
            metadata: parseMetadata(m.body.querySelector("#inst-metadata").value),
          });
          modal.close();
          toast(t("nacos.instanceRegistered"), "success");
          await drawServiceDetail(ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

function editInstance(item, ctx) {
  const service = state.selectedService;
  const modal = openModal({
    title: t("nacos.editInstance"),
    body: instanceForm(item),
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("save", 15)} ${esc(t("common.save"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.put("/api/nacos/instances", {
            namespaceId: state.namespaceId,
            serviceName: service.serviceName,
            groupName: service.groupName,
            ip: item.ip,
            port: item.port,
            clusterName: item.clusterName,
            weight: Number(m.body.querySelector("#inst-weight").value) || 1,
            enabled: m.body.querySelector("#inst-enabled").checked,
            healthy: m.body.querySelector("#inst-healthy").checked,
            ephemeral: m.body.querySelector("#inst-ephemeral").checked,
            metadata: parseMetadata(m.body.querySelector("#inst-metadata").value),
          });
          modal.close();
          toast(t("nacos.instanceUpdated"), "success");
          await drawServiceDetail(ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

async function sendBeat(value, ctx) {
  const [ip, port, cluster] = value.split("|");
  const service = state.selectedService;
  try {
    await api.post("/api/nacos/instances/beat", {
      namespaceId: state.namespaceId,
      serviceName: service.serviceName,
      groupName: service.groupName,
      ip, port: Number(port), clusterName: cluster,
    });
    toast(t("nacos.beatSent"), "success");
    await drawServiceDetail(ctx);
  } catch (error) { showError(error); }
}

async function deleteInstance(ip, port, cluster, ctx) {
  const service = state.selectedService;
  if (!await confirmDialog({
    title: t("nacos.deregisterInstance"),
    message: t("nacos.deregisterConfirm", { ip, port }),
    confirmText: t("nacos.deregister"), danger: true,
  })) return;
  try {
    await api.del("/api/nacos/instances", {
      namespaceId: state.namespaceId,
      serviceName: service.serviceName,
      groupName: service.groupName,
      ip, port: Number(port), clusterName: cluster,
    });
    toast(t("nacos.instanceDeregistered"), "success");
    await drawServiceDetail(ctx);
  } catch (error) { showError(error); }
}

async function drawConfigs(ctx) {
  const holder = document.getElementById("nacos-content");
  holder.innerHTML = spinner(t("nacos.loadingConfigs"));
  const data = await api.get(`/api/nacos/configs${qs({
    namespaceId: state.namespaceId,
    group: state.configGroup,
    dataId: state.configFilter,
    search: "blur",
    pageSize: 300,
  })}`);
  const configs = data.configs || [];
  holder.innerHTML = `
    <div class="card">
      <div class="card-head">
        <div class="form-row" style="flex:1">
          <div class="search-box">
            ${icon("search", 15)}
            <input class="input" id="cfg-filter" placeholder="${esc(t("nacos.cfgFilterPh"))}" value="${esc(state.configFilter)}">
          </div>
          <input class="input" id="cfg-group" placeholder="${esc(t("nacos.cfgGroupPh"))}" value="${esc(state.configGroup)}" style="max-width:220px">
        </div>
        <div class="actions">
          <span class="muted" style="font-size:12px">${esc(t("nacos.configsCount", { count: data.count }))}</span>
          <button class="btn btn-primary btn-sm" data-create-config>${icon("plus", 15)} ${esc(t("nacos.newConfig"))}</button>
        </div>
      </div>
      <div class="table-wrap">
        <table class="table">
          <thead><tr><th>Data ID</th><th>Group</th><th>${esc(t("nacos.colFormat"))}</th>
            <th class="hide-sm">${esc(t("nacos.colApp"))}</th><th class="hide-sm">${esc(t("s3.colModified"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
          <tbody>
            ${configs.map((item) => `
              <tr class="row-click" data-config="${esc(item.dataId)}" data-cfg-group="${esc(item.group)}">
                <td class="name-cell">${icon("file-text", 16)}<span>${esc(item.dataId)}</span></td>
                <td><span class="badge outline">${esc(item.group)}</span></td>
                <td>${item.type ? `<span class="badge info">${esc(item.type)}</span>` : '<span class="muted">text</span>'}</td>
                <td class="hide-sm muted">${esc(item.appName || "—")}</td>
                <td class="hide-sm muted">${formatDate(item.modified)}</td>
                <td class="actions-cell">
                  <button class="icon-btn" data-cfg-edit="${esc(item.dataId)}|${esc(item.group)}" title="${esc(t("common.edit"))}">${icon("pen-line", 16)}</button>
                  <button class="icon-btn" data-cfg-history="${esc(item.dataId)}|${esc(item.group)}" title="${esc(t("nacos.historyTitle"))}">${icon("history", 16)}</button>
                  <button class="icon-btn danger" data-cfg-del="${esc(item.dataId)}|${esc(item.group)}" title="${esc(t("common.delete"))}">${icon("trash-2", 16)}</button>
                </td>
              </tr>`).join("")}
          </tbody>
        </table>
      </div>
      <div id="cfg-empty"></div>
    </div>`;

  if (!configs.length) {
    holder.querySelector("#cfg-empty").innerHTML = emptyState({
      iconName: "sliders-horizontal",
      title: t("nacos.noConfigsTitle"),
      text: t("nacos.noConfigsText"),
      action: `<button class="btn btn-primary" data-empty-config>${icon("plus", 16)} ${esc(t("nacos.newConfig"))}</button>`,
    });
    holder.querySelector("[data-empty-config]").addEventListener("click", () => editConfig(null, null, ctx));
  }
  holder.querySelector("[data-create-config]").addEventListener("click", () => editConfig(null, null, ctx));
  holder.querySelector("#cfg-filter").addEventListener("input", (event) => {
    state.configFilter = event.target.value.trim();
    const filter = state.configFilter.toLowerCase();
    holder.querySelectorAll("[data-config]").forEach((row) => {
      row.style.display = !filter || row.dataset.config.toLowerCase().includes(filter)
        ? "" : "none";
    });
  });
  holder.querySelector("#cfg-group").addEventListener("change", (event) => {
    state.configGroup = event.target.value.trim();
    drawConfigs(ctx);
  });
  holder.querySelectorAll("[data-cfg-edit]").forEach((node) => {
    node.addEventListener("click", (event) => {
      event.stopPropagation();
      const [dataId, group] = node.dataset.cfgEdit.split("|");
      editConfig(dataId, group, ctx);
    });
  });
  holder.querySelectorAll("[data-cfg-history]").forEach((node) => {
    node.addEventListener("click", (event) => {
      event.stopPropagation();
      const [dataId, group] = node.dataset.cfgHistory.split("|");
      showHistory(dataId, group);
    });
  });
  holder.querySelectorAll("[data-cfg-del]").forEach((node) => {
    node.addEventListener("click", (event) => {
      event.stopPropagation();
      const [dataId, group] = node.dataset.cfgDel.split("|");
      deleteConfig(dataId, group, ctx);
    });
  });
  holder.querySelectorAll("[data-config]").forEach((row) => {
    row.addEventListener("click", (event) => {
      if (event.target.closest("button")) return;
      editConfig(row.dataset.config, row.dataset.cfgGroup, ctx);
    });
  });
  refreshStats();
  if (state.configFilter) {
    const filter = state.configFilter.toLowerCase();
    holder.querySelectorAll("[data-config]").forEach((row) => {
      row.style.display = row.dataset.config.toLowerCase().includes(filter) ? "" : "none";
    });
  }
}

async function editConfig(dataId, group, ctx) {
  let item = { dataId: "", group: group || "DEFAULT_GROUP", type: "yaml", appName: "", tags: "", content: "" };
  if (dataId) {
    try {
      item = await api.get(`/api/nacos/config${qs({
        namespaceId: state.namespaceId, group, dataId,
      })}`);
    } catch (error) { showError(error); return; }
  }
  const isEdit = Boolean(dataId);
  const modal = openModal({
    title: isEdit ? t("nacos.editConfig") : t("nacos.newConfig"),
    wide: true,
    body: `<div class="form-grid">
      <div class="field"><label>Data ID</label>
        <input class="input" id="cfg-data-id" value="${esc(item.dataId)}" ${isEdit ? "disabled" : ""} placeholder="application.yaml"></div>
      <div class="field"><label>Group</label>
        <input class="input" id="cfg-group-name" value="${esc(item.group)}" ${isEdit ? "disabled" : ""}></div>
      <div class="field"><label>${esc(t("nacos.colFormat"))}</label>
        <select class="select" id="cfg-type">
          ${["yaml", "properties", "json", "xml", "text", "html"].map((tp) => `<option value="${tp}" ${item.type === tp ? "selected" : ""}>${tp}</option>`).join("")}
        </select></div>
      <div class="field"><label>${esc(t("nacos.colApp"))}</label>
        <input class="input" id="cfg-app" value="${esc(item.appName || "")}" placeholder="demo"></div>
      <div class="field full"><label>${esc(t("nacos.tagsLabel"))}</label>
        <input class="input" id="cfg-tags" value="${esc(item.tags || "")}" placeholder="${esc(t("nacos.tagsPh"))}"></div>
      <div class="field full"><label>${esc(t("nacos.contentLabel"))}</label>
        <textarea class="textarea" id="cfg-content" style="min-height:300px" spellcheck="false">${esc(item.content || "")}</textarea></div>
    </div>`,
    footer: `<span class="left muted" style="font-size:12px">${esc(isEdit ? t("nacos.currentMd5", { md5: item.md5 || "" }) : t("nacos.publishImmediateHint"))}</span>
             <button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("save", 15)} ${esc(t("mqtt.publishBtn"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.post("/api/nacos/configs", {
            namespaceId: state.namespaceId,
            dataId: m.body.querySelector("#cfg-data-id").value.trim(),
            group: m.body.querySelector("#cfg-group-name").value.trim() || "DEFAULT_GROUP",
            type: m.body.querySelector("#cfg-type").value,
            appName: m.body.querySelector("#cfg-app").value.trim(),
            tags: m.body.querySelector("#cfg-tags").value.trim(),
            content: m.body.querySelector("#cfg-content").value,
          });
          modal.close();
          toast(t("nacos.configPublished"), "success");
          await drawConfigs(ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteConfig(dataId, group, ctx) {
  if (!await confirmDialog({
    title: t("nacos.deleteConfig"),
    message: t("nacos.deleteConfigConfirm", { group, dataId }),
    confirmText: t("common.delete"), danger: true,
  })) return;
  try {
    await api.del(`/api/nacos/configs${qs({
      namespaceId: state.namespaceId, group, dataId,
    })}`);
    toast(t("nacos.configDeleted"), "success");
    await drawConfigs(ctx);
  } catch (error) { showError(error); }
}

async function showHistory(dataId, group) {
  try {
    const data = await api.get(`/api/nacos/config/history${qs({
      namespaceId: state.namespaceId, group, dataId, pageSize: 50,
    })}`);
    const items = data.history || [];
    openModal({
      title: t("nacos.historyModalTitle", { dataId }),
      wide: true,
      body: `<div class="muted" style="font-size:12px;margin-bottom:8px">${esc(t("nacos.historyMeta", { group, count: data.count || items.length }))}</div>
        <div class="table-wrap" style="max-height:260px">
          <table class="table"><thead><tr><th>${esc(t("nacos.colOp"))}</th><th>${esc(t("common.time"))}</th><th>${esc(t("nacos.colSource"))}</th><th></th></tr></thead>
          <tbody>${items.map((item) => `
            <tr class="row-click" data-history="${esc(item.id)}">
              <td>${opBadge(item.opType)}</td>
              <td class="muted">${esc(formatIso(item.lastModifiedTime || item.createdTime))}</td>
              <td class="muted">${esc(item.srcUser || item.srcIp || "—")}</td>
              <td class="actions-cell"><button class="link-btn">${esc(t("nacos.viewBtn"))}</button></td>
            </tr>`).join("")}</tbody></table>
        </div>
        <div class="field full"><label>${esc(t("nacos.versionContent"))}</label>
          <div class="preview-box" id="history-preview" style="min-height:140px"><span class="muted">${esc(t("nacos.selectHistoryHint"))}</span></div></div>`,
      footer: `<button class="btn" data-close>${esc(t("common.close"))}</button>`,
      onMount: (m) => {
        const preview = m.body.querySelector("#history-preview");
        m.body.querySelectorAll("[data-history]").forEach((row) => {
          row.addEventListener("click", async () => {
            preview.innerHTML = spinner(t("common.loading"));
            try {
              const detail = await api.get(`/api/nacos/config/history/detail?id=${encodeURIComponent(row.dataset.history)}`);
              preview.innerHTML = `<pre>${esc(detail.content || "")}</pre>`;
            } catch (error) { showError(error); }
          });
        });
        if (items.length) m.body.querySelector("[data-history]")?.click();
      },
    });
  } catch (error) { showError(error); }
}

function opBadge(opType) {
  const value = String(opType || "").trim();
  if (value === "I") return `<span class="badge success">${esc(t("nacos.opInsert"))}</span>`;
  if (value === "U") return `<span class="badge info">${esc(t("nacos.opUpdate"))}</span>`;
  if (value === "D") return `<span class="badge danger">${esc(t("nacos.opDelete"))}</span>`;
  return `<span class="badge outline">${esc(value || "—")}</span>`;
}

async function drawNamespaces(ctx) {
  const holder = document.getElementById("nacos-content");
  holder.innerHTML = spinner(t("nacos.loadingNamespaces"));
  const data = await api.get("/api/nacos/namespaces");
  const namespaces = data.namespaces || [];
  holder.innerHTML = `
    <div class="card">
      <div class="card-head">
        <div><h2 class="card-title">${esc(t("nacos.statNamespaces"))}</h2>
          <p class="card-sub">${esc(t("nacos.nsSub"))}</p></div>
        <button class="btn btn-primary btn-sm" data-create-ns>${icon("plus", 15)} ${esc(t("nacos.newNamespace"))}</button>
      </div>
      <div class="table-wrap">
        <table class="table">
          <thead><tr><th>ID</th><th>${esc(t("common.name"))}</th><th class="hide-sm">${esc(t("nacos.colDesc"))}</th><th>${esc(t("nacos.colConfigCount"))}</th><th>${esc(t("common.type"))}</th><th class="actions-cell">${esc(t("common.actions"))}</th></tr></thead>
          <tbody>${namespaces.map((item) => `
            <tr>
              <td class="mono">${esc(item.namespace || "public")}</td>
              <td class="name-cell">${esc(item.namespaceShowName)}</td>
              <td class="hide-sm muted">${esc(item.namespaceDesc || "—")}</td>
              <td>${item.configCount}</td>
              <td>${item.type === 0 ? '<span class="badge success">public</span>' : `<span class="badge outline">${esc(t("nacos.customBadge"))}</span>`}</td>
              <td class="actions-cell">${item.namespace
                ? `<button class="icon-btn danger" data-del-ns="${esc(item.namespace)}" title="${esc(t("common.delete"))}">${icon("trash-2", 16)}</button>`
                : `<span class="muted" style="font-size:12px">${esc(t("nacos.cannotDelete"))}</span>`}</td>
            </tr>`).join("")}</tbody>
        </table>
      </div>
    </div>`;
  holder.querySelector("[data-create-ns]").addEventListener("click", () => createNamespace(ctx));
  holder.querySelectorAll("[data-del-ns]").forEach((node) => {
    node.addEventListener("click", () => deleteNamespace(node.dataset.delNs, ctx));
  });
  refreshStats();
}

function createNamespace(ctx) {
  const modal = openModal({
    title: t("nacos.newNamespace"),
    body: `<div class="form-grid">
      <div class="field"><label>${esc(t("nacos.nsIdLabel"))}</label>
        <input class="input" id="ns-id" placeholder="${esc(t("nacos.nsIdPh"))}"></div>
      <div class="field"><label>${esc(t("common.name"))}</label>
        <input class="input" id="ns-name" placeholder="${esc(t("nacos.nsNamePh"))}"></div>
      <div class="field full"><label>${esc(t("nacos.colDesc"))}</label>
        <input class="input" id="ns-desc" placeholder="${esc(t("common.optional"))}"></div>
    </div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button>
             <button class="btn btn-primary" data-submit>${icon("plus", 15)} ${esc(t("common.create"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.post("/api/nacos/namespaces", {
            namespaceId: m.body.querySelector("#ns-id").value.trim(),
            namespaceName: m.body.querySelector("#ns-name").value.trim(),
            namespaceDesc: m.body.querySelector("#ns-desc").value.trim(),
          });
          modal.close();
          toast(t("nacos.nsCreated"), "success");
          await loadOverview();
          drawFrame(state.root, state.ctx);
          await drawNamespaces(ctx);
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteNamespace(id, ctx) {
  if (!await confirmDialog({
    title: t("nacos.deleteNamespace"),
    message: t("nacos.deleteNsConfirm", { id }),
    confirmText: t("common.delete"), danger: true,
  })) return;
  try {
    await api.del(`/api/nacos/namespaces/${encodeURIComponent(id)}`);
    toast(t("nacos.nsDeleted"), "success");
    if (state.namespaceId === id) state.namespaceId = "";
    await loadOverview();
    drawFrame(state.root, state.ctx);
    await drawNamespaces(ctx);
  } catch (error) { showError(error); }
}
