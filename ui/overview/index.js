// 概览：当前项目的中间件在线状态、端口与数据规模。
import { api } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { esc, formatBytes, formatNumber, statusBadge } from "../assets/ui.js";

const ICONS = {
  redis: "database",
  mongo: "leaf",
  es: "search",
  neo4j: "git-branch",
  pgwire: "server",
  mysql57: "server",
  mysql80: "server",
  vector: "boxes",
  s3: "hard-drive",
  kafka: "radio",
  mqtt: "radio",
  nacos: "network",
};

export async function render(root, ctx) {
  const data = await api.get("/api/overview");
  ctx.overview = data;
  const mw = data.middleware || [];
  const online = mw.filter((item) => item.running).length;
  const totalSize = mw.reduce((sum, item) => sum + (item.dataSize || 0), 0);
  const s3 = data.s3;
  const nacos = data.nacos;
  const project = data.project || {};
  const projects = data.projects || [];

  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">${esc(t("overview.title"))}</h1>
        <p class="page-sub">${esc(project.name || "—")} · <span class="mono">${esc(data.dataDir || "")}</span>
          · ${esc(t("overview.subMeta", { projects: projects.length, middlewares: mw.length }))}</p>
      </div>
      <div class="actions">
        <a class="btn" href="#/performance">${icon("activity", 16)} ${esc(t("shell.nav.performance"))}</a>
        <a class="btn" href="#/settings">${icon("settings", 16)} ${esc(t("overview.manageServices"))}</a>
        <a class="btn" href="#/completeness">${icon("shield-check", 16)} ${esc(t("shell.nav.completeness"))}</a>
        <button class="btn btn-primary" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
      </div>
    </div>

    <div class="stat-grid">
      <div class="stat">
        <div class="stat-top"><span class="stat-label">${esc(t("overview.statOnline"))}</span>
          <span class="stat-icon">${icon("activity", 17)}</span></div>
        <div class="stat-value">${online}<span class="muted" style="font-size:14px;font-weight:500"> / ${mw.length}</span></div>
        <div class="stat-hint">${esc(t("overview.statOnlineHint"))}</div>
      </div>
      <div class="stat">
        <div class="stat-top"><span class="stat-label">${esc(t("overview.statS3"))}</span>
          <span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value">${s3
          ? `${formatNumber(s3.buckets || 0)} <span class="muted" style="font-size:13px;font-weight:500">${esc(t("overview.unitBuckets"))}</span>`
          : "—"}</div>
        <div class="stat-hint">${s3
          ? esc(t("overview.statS3Hint", { objects: formatNumber(s3.objects || 0), bytes: formatBytes(s3.bytes || 0) }))
          : esc(t("overview.serviceStoppedNoData"))}</div>
      </div>
      <div class="stat">
        <div class="stat-top"><span class="stat-label">${esc(t("overview.statNacos"))}</span>
          <span class="stat-icon">${icon("network", 17)}</span></div>
        <div class="stat-value">${nacos
          ? `${formatNumber(nacos.services || 0)} <span class="muted" style="font-size:13px;font-weight:500">${esc(t("overview.unitServices"))}</span>`
          : "—"}</div>
        <div class="stat-hint">${nacos
          ? esc(t("overview.statNacosHint", { instances: formatNumber(nacos.instances || 0), configs: formatNumber(nacos.configs || 0) }))
          : esc(t("overview.serviceStoppedNoData"))}</div>
      </div>
      <div class="stat">
        <div class="stat-top"><span class="stat-label">${esc(t("overview.statDataFiles"))}</span>
          <span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatBytes(totalSize)}</div>
        <div class="stat-hint">${esc(t("overview.statDataFilesHint", { count: mw.filter((item) => item.hasData).length }))}</div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">${esc(t("overview.cardTitle"))}</h2>
          <p class="card-sub">${esc(t("overview.cardSub"))}</p>
        </div>
        <div class="actions">
          <a class="btn btn-sm" href="#/performance">${icon("activity", 15)} ${esc(t("overview.viewMetrics"))}</a>
          <button class="btn btn-sm" data-refresh>${icon("refresh-cw", 15)} ${esc(t("common.refresh"))}</button>
        </div>
      </div>
      <div class="card-body">
        <div class="mw-grid">
          ${mw.map((item) => middlewareCard(item)).join("")}
        </div>
      </div>
    </div>`;

  root.querySelectorAll("[data-refresh]").forEach((button) => {
    button.addEventListener("click", () => render(root, ctx));
  });
  return { refresh: () => render(root, ctx), title: t("overview.title") };
}

function middlewareCard(item) {
  const iconName = ICONS[item.name] || "boxes";
  const stats = item.stats || null;
  let meta;
  if (item.name === "s3" && stats) {
    meta = t("overview.cardS3Meta", {
      buckets: formatNumber(stats.buckets || 0),
      objects: formatNumber(stats.objects || 0),
      bytes: formatBytes(stats.bytes || 0),
    });
  } else if (item.name === "nacos" && stats) {
    meta = t("overview.cardNacosMeta", {
      services: formatNumber(stats.services || 0),
      instances: formatNumber(stats.instances || 0),
      configs: formatNumber(stats.configs || 0),
    });
  } else {
    meta = `${item.dataFile} · ${formatBytes(item.dataSize || 0)}`;
  }
  const consoleAction = item.console
    ? `<a class="btn btn-sm" href="#/${item.name}">${icon("arrow-up-right", 14)} ${esc(t("common.open"))}</a>`
    : `<span class="badge outline">${esc(t("overview.consolePlanned"))}</span>`;
  return `<div class="mw-card ${item.console ? "" : "disabled"}">
    <div class="mw-icon">${icon(iconName, 20)}</div>
    <div class="mw-main">
      <div class="mw-name">${esc(item.label)} ${statusBadge(item.running)}</div>
      <div class="mw-meta"><span class="mono">:${item.port || "—"}</span><span>${esc(meta)}</span></div>
    </div>
    <div class="mw-side">${consoleAction}</div>
  </div>`;
}
