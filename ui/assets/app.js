// CartridgeDB Web Console 外壳：侧栏、路由、主题、语言、刷新。
import { api } from "./api.js";
import { LOCALES, getLocale, initI18n, setLocale, t } from "./i18n.js";
import { icon } from "./icons.js";
import { esc, openModal, showError, toast } from "./ui.js";
import * as overviewPage from "../overview/index.js";
import * as performancePage from "../performance/index.js";
import * as redisPage from "../redis/index.js";
import * as mongoPage from "../mongo/index.js";
import * as esPage from "../es/index.js";
import * as neo4jPage from "../neo4j/index.js";
import * as pgwirePage from "../pgwire/index.js";
import * as mysqlPage from "../mysql/index.js";
import * as dorisPage from "../doris/index.js";
import * as vectorPage from "../vector/index.js";
import * as s3Page from "../s3/index.js";
import * as kafkaPage from "../kafka/index.js";
import * as mqttPage from "../mqtt/index.js";
import * as nacosPage from "../nacos/index.js";
import * as completenessPage from "../completeness/index.js";
import * as settingsPage from "../settings/index.js";

const NAV = [
  { section: "overview", labelKey: "shell.nav.overview", icon: "layout-dashboard", page: overviewPage, group: "workbench" },
  { section: "performance", labelKey: "shell.nav.performance", icon: "activity", page: performancePage, group: "workbench" },
  { section: "settings", labelKey: "shell.nav.settings", icon: "settings", page: settingsPage, group: "workbench" },
  { section: "mysql57", label: "MySQL 5.7", icon: "server", page: mysqlPage, category: "relational" },
  { section: "mysql80", label: "MySQL 8.0", icon: "server", page: mysqlPage, category: "relational" },
  { section: "doris", label: "Apache Doris", icon: "database", page: dorisPage, category: "relational" },
  { section: "pgwire", label: "PostgreSQL", icon: "server", page: pgwirePage, category: "relational" },
  { section: "redis", label: "Redis", icon: "database", page: redisPage, category: "nonrelational" },
  { section: "mongo", label: "MongoDB", icon: "leaf", page: mongoPage, category: "nonrelational" },
  { section: "neo4j", label: "Neo4j", icon: "git-branch", page: neo4jPage, category: "nonrelational" },
  { section: "vector", label: "Qdrant", icon: "boxes", page: vectorPage, category: "vector" },
  { section: "es", label: "Elasticsearch", icon: "search", page: esPage, category: "search" },
  { section: "kafka", label: "Kafka", icon: "radio", page: kafkaPage, category: "messaging" },
  { section: "mqtt", label: "MQTT", icon: "radio", page: mqttPage, category: "messaging" },
  { section: "s3", label: "MinIO", icon: "hard-drive", page: s3Page, category: "storage" },
  { section: "nacos", label: "Nacos", icon: "network", page: nacosPage, category: "governance" },
  { section: "completeness", labelKey: "shell.nav.completeness", icon: "shield-check", page: completenessPage, group: "workbench" },
];

//: 侧栏的中间件分类（顺序即展示顺序）
const CATEGORIES = [
  { id: "relational", titleKey: "shell.cat.relational" },
  { id: "nonrelational", titleKey: "shell.cat.nonrelational" },
  { id: "vector", titleKey: "shell.cat.vector" },
  { id: "search", titleKey: "shell.cat.search" },
  { id: "messaging", titleKey: "shell.cat.messaging" },
  { id: "storage", titleKey: "shell.cat.storage" },
  { id: "governance", titleKey: "shell.cat.governance" },
];

const state = {
  route: null,
  page: null,
  overview: null,
  refreshing: false,
};

function navLabel(item) {
  return item.labelKey ? t(item.labelKey) : item.label;
}

// ---------------------------------------------------------------- 路由

function parseRoute() {
  const raw = (location.hash || "#/overview").replace(/^#\/?/, "");
  const [pathPart, queryPart] = raw.split("?");
  const parts = pathPart.split("/").filter(Boolean);
  const params = new URLSearchParams(queryPart || "");
  const section = parts[0] || "overview";
  return { raw, section, parts: parts.slice(1), params };
}

function navigate(path) {
  const target = path.startsWith("#") ? path : `#/${path.replace(/^\/+/, "")}`;
  if (location.hash === target) {
    renderCurrent();
  } else {
    location.hash = target;
  }
}

function setTitle(title, subtitle = "") {
  const node = document.getElementById("topbar-title");
  if (!node) return;
  node.innerHTML = esc(title) + (subtitle ? ` <span class="muted">/ ${esc(subtitle)}</span>` : "");
  document.title = `${title} · CartridgeDB`;
}

// ---------------------------------------------------------------- 外壳

function shellHTML() {
  const currentLang = getLocale();
  const navItem = (item, active) => `
    <a class="nav-item ${active ? "active" : ""}" href="#/${item.section}" data-nav="${item.section}">
      <span class="nav-icon">${icon(item.icon, 17)}</span>
      <span class="nav-label">${esc(navLabel(item))}</span>
    </a>`;
  return `
  <aside class="sidebar" id="sidebar">
    <div class="sidebar-inner">
      <div class="brand">
        <div class="brand-mark">${icon("database", 24)}</div>
        <div class="brand-text">
          <div class="brand-name">CartridgeDB</div>
          <div class="brand-sub" id="brand-sub">${esc(t("shell.brandSub"))}</div>
        </div>
      </div>
      <nav class="nav">
        <div class="nav-section">
          <div class="nav-section-title" data-i18n-cat="workbench">${esc(t("shell.cat.workbench"))}</div>
          ${NAV.filter((item) => item.group === "workbench").map((item) => navItem(item, false)).join("")}
        </div>
        ${CATEGORIES.map((category) => `
        <div class="nav-section">
          <div class="nav-section-title" data-i18n-cat="${category.id}">${esc(t(category.titleKey))}</div>
          ${NAV.filter((item) => item.category === category.id).map((item) => navItem(item, false)).join("")}
        </div>`).join("")}
      </nav>
      <div class="sidebar-footer">
        <div class="sidebar-footer-row"><span class="dot up"></span><span id="footer-local">${esc(t("shell.footerLocal"))}</span></div>
        <div id="footer-stack">${esc(t("shell.footerStack"))}</div>
      </div>
    </div>
  </aside>
  <div class="main">
    <header class="topbar">
      <button class="icon-btn menu-toggle" id="menu-toggle" aria-label="${esc(t("shell.toggleSidebarAria"))}" title="${esc(t("shell.toggleSidebar"))}">${icon("menu", 18)}</button>
      <div class="topbar-left">
        <div class="topbar-title" id="topbar-title">${esc(t("shell.nav.overview"))}</div>
      </div>
      <div class="topbar-actions">
        <select class="select project-select" id="project-switch" title="${esc(t("shell.switchProject"))}"></select>
        <select class="select lang-select" id="lang-switch" aria-label="${esc(t("shell.switchLang"))}" title="${esc(t("shell.switchLang"))}">
          ${LOCALES.map((loc) => `<option value="${esc(loc.code)}" ${loc.code === currentLang ? "selected" : ""}>${esc(loc.label)}</option>`).join("")}
        </select>
        <button class="icon-btn" id="btn-refresh" title="${esc(t("shell.refresh"))}">${icon("refresh-cw", 17)}</button>
        <button class="icon-btn" id="btn-theme" title="${esc(t("shell.toggleTheme"))}">${icon("moon", 17)}</button>
        <button class="icon-btn" id="btn-help" title="${esc(t("shell.help"))}">${icon("circle-help", 17)}</button>
      </div>
    </header>
    <div class="content" id="view"></div>
  </div>
  <div id="toasts"></div>`;
}

function updateShellText() {
  const workbench = document.querySelector('[data-i18n-cat="workbench"]');
  if (workbench) workbench.textContent = t("shell.cat.workbench");
  for (const category of CATEGORIES) {
    const node = document.querySelector(`[data-i18n-cat="${category.id}"]`);
    if (node) node.textContent = t(category.titleKey);
  }
  for (const item of NAV) {
    if (!item.labelKey) continue;
    const label = document.querySelector(`[data-nav="${item.section}"] .nav-label`);
    if (label) label.textContent = navLabel(item);
  }
  const footerLocal = document.getElementById("footer-local");
  if (footerLocal) footerLocal.textContent = t("shell.footerLocal");
  const footerStack = document.getElementById("footer-stack");
  if (footerStack) footerStack.textContent = t("shell.footerStack");
  const menu = document.getElementById("menu-toggle");
  if (menu) menu.setAttribute("aria-label", t("shell.toggleSidebarAria"));
  const langSelect = document.getElementById("lang-switch");
  if (langSelect) {
    langSelect.value = getLocale();
    langSelect.title = t("shell.switchLang");
    langSelect.setAttribute("aria-label", t("shell.switchLang"));
  }
  const refresh = document.getElementById("btn-refresh");
  if (refresh) refresh.title = t("shell.refresh");
  const theme = document.getElementById("btn-theme");
  if (theme) theme.title = t("shell.toggleTheme");
  const help = document.getElementById("btn-help");
  if (help) help.title = t("shell.help");
  updateSidebarToggle();
  updateSidebarStatus(state.overview);
  renderProjectSwitch();
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("sa-theme", theme);
  const button = document.getElementById("btn-theme");
  if (button) button.innerHTML = icon(theme === "dark" ? "sun" : "moon", 17);
}

function initTheme() {
  const saved = localStorage.getItem("sa-theme");
  const preferred = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark" : "light";
  applyTheme(saved || preferred);
}

function updateNav(section) {
  document.querySelectorAll("[data-nav]").forEach((node) => {
    node.classList.toggle("active", node.dataset.nav === section);
  });
}

function updateSidebarStatus(overview) {
  const brandSub = document.getElementById("brand-sub");
  if (!brandSub) return;
  if (!overview || !overview.middleware) {
    brandSub.textContent = t("shell.brandSub");
    return;
  }
  const project = overview.project && overview.project.name;
  brandSub.textContent = project
    ? t("shell.brandSubProject", { project, count: overview.middleware.length })
    : t("shell.brandSubCount", { count: overview.middleware.length });
}

// ---------------------------------------------------------------- 侧栏折叠

function isMobile() {
  return window.matchMedia && window.matchMedia("(max-width: 900px)").matches;
}

function updateSidebarToggle() {
  const menu = document.getElementById("menu-toggle");
  if (menu) {
    const collapsed = document.body.classList.contains("sidebar-collapsed");
    menu.title = isMobile()
      ? t("shell.openNav")
      : (collapsed ? t("shell.expandSidebar") : t("shell.collapseSidebar"));
  }
}

function toggleSidebar() {
  const sidebar = document.getElementById("sidebar");
  if (!sidebar) return;
  if (isMobile()) {
    sidebar.classList.toggle("open");
    return;
  }
  const collapsed = document.body.classList.toggle("sidebar-collapsed");
  localStorage.setItem("sa-sidebar", collapsed ? "1" : "0");
  updateSidebarToggle();
}

function initSidebar() {
  if (localStorage.getItem("sa-sidebar") === "1") {
    document.body.classList.add("sidebar-collapsed");
  }
  updateSidebarToggle();
  window.addEventListener("resize", updateSidebarToggle);
}

function renderProjectSwitch() {
  const select = document.getElementById("project-switch");
  if (!select) return;
  const overview = state.overview || {};
  const projects = overview.projects || [];
  const active = overview.project ? overview.project.id : "";
  if (!projects.length) {
    select.classList.add("hidden");
    return;
  }
  select.classList.remove("hidden");
  select.innerHTML = projects.map((project) => `
    <option value="${esc(project.id)}" ${project.id === active ? "selected" : ""}>
      ${esc(project.name)}
    </option>`).join("");
  select.title = t("shell.projectTitle", { id: active });
}

async function switchProject(projectId) {
  if (!projectId) return;
  const select = document.getElementById("project-switch");
  if (select) select.disabled = true;
  try {
    await api.post(`/api/projects/${encodeURIComponent(projectId)}/activate`);
    state.overview = await loadOverview();
    renderProjectSwitch();
    await renderCurrent();
    const name = state.overview && state.overview.project
      ? state.overview.project.name : projectId;
    toast(t("shell.switchedProject", { name }), "success");
  } catch (error) {
    showError(error);
    renderProjectSwitch();
  } finally {
    if (select) select.disabled = false;
  }
}

// ---------------------------------------------------------------- 页面

function middlewareMeta(name) {
  const list = (state.overview && state.overview.middleware) || [];
  return list.find((item) => item.name === name) || null;
}

/** 服务未启动时的整页状态：不显示任何数据，只给“启动服务 / 去设置”。 */
function renderServiceDown(view, section, error = {}) {
  const meta = middlewareMeta(section) || {};
  const label = error.label || meta.label || section;
  const port = error.port ?? meta.port ?? "";
  const entry = NAV.find((item) => item.section === section);
  const title = entry ? navLabel(entry) : label;
  setTitle(title, t("shell.serviceDownSub"));
  view.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">${esc(title)}</h1>
        <p class="page-sub">${esc(t("shell.serviceDownDesc"))}</p></div>
      <div class="actions"><a class="btn" href="#/settings">${icon("settings", 16)} ${esc(t("shell.servicesAndPorts"))}</a></div>
    </div>
    <div class="card">
      <div class="empty">
        <div class="empty-icon">${icon("unplug", 26)}</div>
        <h3>${esc(t("shell.serviceDownHeading", { label }))}</h3>
        <p>${esc(t("shell.serviceDownBody", { port: String(port), label }))}</p>
        <div class="actions" style="justify-content:center">
          <button class="btn btn-primary" data-start-service>${icon("play", 16)} ${esc(t("shell.startService", { label }))}</button>
          <a class="btn" href="#/settings">${esc(t("shell.openSettings"))}</a>
        </div>
      </div>
    </div>`;
  const button = view.querySelector("[data-start-service]");
  if (button) {
    button.addEventListener("click", async () => {
      const original = button.innerHTML;
      button.disabled = true;
      button.innerHTML = `<span class="spinner"></span> ${esc(t("shell.starting"))}`;
      try {
        await api.post(`/api/services/${encodeURIComponent(section)}/start`);
        toast(t("shell.serviceStarted", { label }), "success");
        state.overview = await loadOverview();
        await renderCurrent();
      } catch (err) {
        showError(err);
        button.disabled = false;
        button.innerHTML = original;
      }
    });
  }
}

async function renderCurrent() {
  const route = parseRoute();
  state.route = route;
  const view = document.getElementById("view");
  if (!view) return;
  updateNav(route.section);
  const entry = NAV.find((item) => item.section === route.section) || NAV[0];
  setTitle(navLabel(entry));
  view.innerHTML = `<div class="loading-line"><span class="spinner"></span> ${esc(t("common.loading"))}</div>`;
  state.page = null;
  const ctx = {
    route,
    navigate,
    setTitle,
    overview: state.overview,
    reloadOverview: loadOverview,
  };
  try {
    const page = await entry.page.render(view, ctx);
    state.page = page || null;
    if (page && page.title) setTitle(page.title, page.subtitle || "");
  } catch (error) {
    if (error && error.code === "ServiceNotRunning") {
      renderServiceDown(view, route.section, error);
      return;
    }
    showError(error);
    view.innerHTML = `<div class="card"><div class="empty">
      <div class="empty-icon">${icon("circle-alert", 24)}</div>
      <h3>${esc(t("shell.loadFailed"))}</h3>
      <p>${esc(error.message || String(error))}</p>
      <button class="btn" id="error-retry">${icon("rotate-ccw", 16)} ${esc(t("common.retry"))}</button>
    </div></div>`;
    const retry = document.getElementById("error-retry");
    if (retry) retry.addEventListener("click", renderCurrent);
  }
}

async function loadOverview() {
  try {
    state.overview = await api.get("/api/overview");
    updateSidebarStatus(state.overview);
    renderProjectSwitch();
    return state.overview;
  } catch (error) {
    // 概览失败不阻塞其它页面；侧栏状态保持 —
    return null;
  }
}

function refreshCurrent() {
  if (state.refreshing) return;
  state.refreshing = true;
  const button = document.getElementById("btn-refresh");
  if (button) button.innerHTML = `<span class="spinner"></span>`;
  Promise.resolve(state.page && state.page.refresh ? state.page.refresh() : renderCurrent())
    .catch(showError)
    .finally(() => {
      state.refreshing = false;
      if (button) button.innerHTML = icon("refresh-cw", 17);
    });
}

// ---------------------------------------------------------------- 帮助

function showHelp() {
  const items = [
    "overview", "performance", "settings", "redis", "mongo", "es", "neo4j",
    "pgwire", "vector", "s3", "kafka", "mqtt", "nacos", "completeness",
  ];
  openModal({
    title: t("shell.helpModal.title"),
    body: `
      <div class="soft" style="font-size:13px;line-height:1.75">
        <p style="margin-top:0">${t("shell.helpModal.intro")}</p>
        <p><b>${esc(t("shell.helpModal.listHeading"))}</b></p>
        <ul style="margin:6px 0 0;padding-left:20px">
          ${items.map((key) => `<li>${esc(t(`shell.helpModal.items.${key}`))}</li>`).join("")}
        </ul>
        <p>${esc(t("shell.helpModal.demoNote"))}</p>
        <p style="margin-bottom:0"><b>${esc(t("shell.helpModal.securityLabel"))}</b>${t("shell.helpModal.securityNote")}</p>
      </div>`,
    footer: `<button class="btn btn-primary" data-close>${esc(t("shell.helpModal.gotIt"))}</button>`,
  });
}

// ---------------------------------------------------------------- 启动

function boot() {
  initI18n();
  const app = document.getElementById("app");
  app.innerHTML = shellHTML();
  initTheme();
  initSidebar();
  updateNav("overview");

  document.getElementById("btn-refresh").addEventListener("click", refreshCurrent);
  document.getElementById("btn-theme").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  });
  document.getElementById("btn-help").addEventListener("click", showHelp);
  document.getElementById("project-switch").addEventListener("change", (event) => {
    switchProject(event.target.value);
  });
  document.getElementById("lang-switch").addEventListener("change", (event) => {
    setLocale(event.target.value);
    updateShellText();
    renderCurrent();
  });
  document.getElementById("menu-toggle").addEventListener("click", toggleSidebar);
  document.querySelectorAll("[data-nav]").forEach((node) => {
    node.addEventListener("click", () => {
      document.getElementById("sidebar").classList.remove("open");
    });
  });
  window.addEventListener("hashchange", renderCurrent);

  loadOverview().then(() => {
    if (!location.hash) location.hash = "#/overview";
    renderCurrent();
  });
}

boot();
