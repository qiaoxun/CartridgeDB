// 性能监控：轮询 /api/metrics，展示进程与各中间件的连接/请求/数据指标。
// 请求速率由两次采样之差计算；数据来自控制台同进程，不额外打开中间件数据库。
import { api } from "../assets/api.js";
import { intlLocale, t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { emptyState, esc, formatBytes, formatNumber, statusBadge } from "../assets/ui.js";

const HISTORY = 60;
const state = {
  timer: null,
  interval: 2000,
  paused: false,
  previous: null,
  samples: [],           // [{ts, totalRate, connections}]
  perService: new Map(), // name -> [rate...]
  lastData: null,
};

const COLORS = ["#2563eb", "#0f9d6e", "#d97706", "#7c3aed", "#db2777", "#0891b2", "#65a30d", "#dc2626", "#4f46e5", "#0d9488"];

export async function render(root, ctx) {
  stopTimer();
  state.previous = null;
  state.samples = [];
  state.perService.clear();
  root.innerHTML = `
    <div id="perf-root">
      <div class="page-head">
        <div>
          <h1 class="page-title">${esc(t("perf.title"))}</h1>
          <p class="page-sub">${esc(t("perf.sub", { seconds: state.interval / 1000 }))}</p>
        </div>
        <div class="actions">
          <select class="select" id="perf-interval" style="width:120px" title="${esc(t("perf.intervalTitle"))}">
            <option value="1000" ${state.interval === 1000 ? "selected" : ""}>${esc(t("perf.intervalSec", { n: 1 }))}</option>
            <option value="2000" ${state.interval === 2000 ? "selected" : ""}>${esc(t("perf.intervalSec", { n: 2 }))}</option>
            <option value="5000" ${state.interval === 5000 ? "selected" : ""}>${esc(t("perf.intervalSec", { n: 5 }))}</option>
          </select>
          <button class="btn" id="perf-pause">${icon("pause", 15)} ${esc(t("perf.pause"))}</button>
          <button class="btn btn-primary" id="perf-refresh">${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        </div>
      </div>
      <div class="stat-grid" id="perf-stats">
        ${statSkeleton()}
      </div>
      <div class="card" style="margin-bottom:18px">
        <div class="card-head">
          <div><h2 class="card-title">${esc(t("perf.chartTitle"))}</h2>
            <p class="card-sub">${esc(t("perf.chartSub", { history: HISTORY }))}</p></div>
          <span class="badge outline" id="perf-window">—</span>
        </div>
        <div class="card-body" style="padding:14px 18px">
          <svg class="perf-chart" id="perf-chart" viewBox="0 0 960 220" preserveAspectRatio="none" role="img" aria-label="${esc(t("perf.chartAria"))}"></svg>
        </div>
      </div>
      <div class="card">
        <div class="card-head">
          <div><h2 class="card-title">${esc(t("perf.tableTitle"))}</h2>
            <p class="card-sub">${esc(t("perf.tableSub"))}</p></div>
          <span class="muted" style="font-size:12px" id="perf-updated">—</span>
        </div>
        <div id="perf-table">${emptyState({ iconName: "activity", title: t("perf.sampling"), text: t("perf.samplingText") })}</div>
      </div>
      <p class="muted" style="font-size:12px;margin-top:14px">${esc(t("perf.footnote"))}</p>
    </div>`;

  root.querySelector("#perf-refresh").addEventListener("click", () => sample());
  root.querySelector("#perf-pause").addEventListener("click", () => togglePause(root));
  root.querySelector("#perf-interval").addEventListener("change", (event) => {
    state.interval = Number(event.target.value) || 2000;
    restartTimer();
    const sub = root.querySelector(".page-sub");
    if (sub) sub.textContent = t("perf.sub", { seconds: state.interval / 1000 });
  });
  state.paused = false;
  updatePauseButton(root);
  await sample();
  startTimer();
  return {
    refresh: () => render(root, ctx),
    title: t("perf.title"),
    subtitle: t("perf.subtitle"),
  };
}

function startTimer() {
  stopTimer();
  if (state.paused) return;
  state.timer = setInterval(() => {
    if (!document.getElementById("perf-root")) { stopTimer(); return; }
    sample();
  }, state.interval);
}

function stopTimer() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
}

function restartTimer() {
  stopTimer();
  startTimer();
}

function togglePause(root) {
  state.paused = !state.paused;
  updatePauseButton(root);
  if (state.paused) stopTimer();
  else startTimer();
}

function updatePauseButton(root) {
  const button = root.querySelector("#perf-pause");
  if (!button) return;
  button.innerHTML = state.paused
    ? `${icon("play", 15)} ${esc(t("perf.resume"))}`
    : `${icon("pause", 15)} ${esc(t("perf.pause"))}`;
}

async function sample() {
  try {
    const data = await api.get("/api/metrics");
    consume(data);
  } catch (error) {
    const holder = document.getElementById("perf-table");
    if (holder) {
      holder.innerHTML = emptyState({
        iconName: "circle-alert", title: t("perf.readFailed"), text: error.message || String(error),
      });
    }
  }
}

function consume(data) {
  const now = Number(data.timestamp) * 1000 || Date.now();
  const previous = state.previous;
  let totalRate = 0;
  const rates = new Map();
  for (const service of data.services || []) {
    let rate = 0;
    if (previous) {
      const old = previous.services.find((item) => item.name === service.name);
      const dt = Math.max(0.001, (now - previous.now) / 1000);
      if (old) rate = Math.max(0, Number(service.requests) - Number(old.requests)) / dt;
    }
    rates.set(service.name, rate);
    totalRate += rate;
    const list = state.perService.get(service.name) || [];
    list.push(rate);
    if (list.length > HISTORY) list.shift();
    state.perService.set(service.name, list);
  }
  let uiRate = 0;
  if (previous && previous.ui && data.ui) {
    const dt = Math.max(0.001, (now - previous.now) / 1000);
    uiRate = Math.max(0, Number(data.ui.requests) - Number(previous.ui.requests)) / dt;
    totalRate += uiRate;
  }
  const uiList = state.perService.get("__ui__") || [];
  uiList.push(uiRate);
  if (uiList.length > HISTORY) uiList.shift();
  state.perService.set("__ui__", uiList);
  state.samples.push({
    ts: now,
    totalRate,
    connections: Number(data.totals?.connections) || 0,
  });
  if (state.samples.length > HISTORY) state.samples.shift();

  let cpuPercent = 0;
  if (previous && data.process) {
    const dt = Math.max(0.001, (now - previous.now) / 1000);
    cpuPercent = Math.max(0, Number(data.process.cpuSeconds) - Number(previous.process.cpuSeconds || 0)) / dt * 100;
  }

  state.previous = {
    now,
    services: data.services || [],
    ui: data.ui || {},
    process: data.process || {},
  };
  state.lastData = data;
  drawStats(data, totalRate, cpuPercent);
  drawChart();
  drawTable(data, rates, uiRate);
  const updated = document.getElementById("perf-updated");
  if (updated) updated.textContent = t("perf.lastSample", { time: new Date(now).toLocaleTimeString(intlLocale()) });
  const windowBadge = document.getElementById("perf-window");
  if (windowBadge) windowBadge.textContent = t("perf.sampleWindow", { count: state.samples.length, total: HISTORY });
}

function statSkeleton() {
  return `
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statOnline"))}</span><span class="stat-icon">${icon("activity", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statConn"))}</span><span class="stat-icon">${icon("plug", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statReq"))}</span><span class="stat-icon">${icon("zap", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statRate"))}</span><span class="stat-icon">${icon("gauge", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statMem"))}</span><span class="stat-icon">${icon("cpu", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statFiles"))}</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div><div class="stat-value">—</div><div class="stat-hint">—</div></div>`;
}

function drawStats(data, totalRate, cpuPercent) {
  const holder = document.getElementById("perf-stats");
  if (!holder) return;
  const totals = data.totals || {};
  const process = data.process || {};
  const services = data.services || [];
  holder.innerHTML = `
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statOnline"))}</span><span class="stat-icon">${icon("activity", 17)}</span></div>
      <div class="stat-value">${totals.online || 0}<span class="muted" style="font-size:14px;font-weight:500"> / ${totals.total || 0}</span></div>
      <div class="stat-hint">${esc(t("perf.statOnlineHint"))}</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statConn"))}</span><span class="stat-icon">${icon("plug", 17)}</span></div>
      <div class="stat-value">${formatNumber(totals.connections)}</div>
      <div class="stat-hint">${esc(t("perf.statConnHint", { count: formatNumber(totals.accepted) }))}</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statReq"))}</span><span class="stat-icon">${icon("zap", 17)}</span></div>
      <div class="stat-value">${formatNumber(totals.requests)}</div>
      <div class="stat-hint">${esc(t("perf.statReqHint"))}</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statRate"))}</span><span class="stat-icon">${icon("gauge", 17)}</span></div>
      <div class="stat-value">${totalRate < 10 ? totalRate.toFixed(1) : formatNumber(Math.round(totalRate))}<span class="muted" style="font-size:13px;font-weight:500">/s</span></div>
      <div class="stat-hint">${esc(t("perf.statRateHint"))}</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statMem"))}</span><span class="stat-icon">${icon("cpu", 17)}</span></div>
      <div class="stat-value" style="font-size:20px">${formatBytes(process.rss || 0)}</div>
      <div class="stat-hint">${esc(t("perf.statMemHint", { cpu: cpuPercent.toFixed(1), threads: process.threads || 0 }))}</div></div>
    <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("perf.statFiles"))}</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
      <div class="stat-value" style="font-size:20px">${formatBytes(totals.dataSize || 0)}</div>
      <div class="stat-hint">${esc(t("perf.statFilesHint", { count: services.length }))}</div></div>`;
}

function drawChart() {
  const svg = document.getElementById("perf-chart");
  if (!svg) return;
  const width = 960;
  const height = 220;
  const pad = { left: 44, right: 16, top: 16, bottom: 26 };
  const samples = state.samples;
  if (samples.length < 2) {
    svg.innerHTML = `<text x="${width / 2}" y="${height / 2}" text-anchor="middle" class="graph-loading">${esc(t("perf.waitingSecond"))}</text>`;
    return;
  }
  const max = Math.max(1, ...samples.map((item) => item.totalRate)) * 1.08;
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const x = (index) => pad.left + (index / (samples.length - 1)) * plotW;
  const y = (value) => pad.top + plotH - (value / max) * plotH;
  const points = samples.map((item, index) => `${x(index).toFixed(1)},${y(item.totalRate).toFixed(1)}`).join(" ");
  const area = `${pad.left},${pad.top + plotH} ${points} ${pad.left + plotW},${pad.top + plotH}`;
  const tickLabel = (value) => (max >= 10 ? formatNumber(Math.round(value)) : value.toFixed(1));
  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
    const gy = pad.top + plotH - ratio * plotH;
    return `<line x1="${pad.left}" y1="${gy}" x2="${pad.left + plotW}" y2="${gy}" class="chart-grid"/>
      <text x="${pad.left - 8}" y="${gy + 4}" text-anchor="end" class="chart-axis">${tickLabel(max * ratio)}</text>`;
  }).join("");
  svg.innerHTML = `
    <defs><linearGradient id="perf-fill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#2563eb" stop-opacity=".28"></stop>
      <stop offset="100%" stop-color="#2563eb" stop-opacity="0"></stop>
    </linearGradient></defs>
    ${gridLines}
    <polygon points="${area}" fill="url(#perf-fill)"></polygon>
    <polyline points="${points}" fill="none" stroke="#2563eb" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"></polyline>
    <text x="${pad.left}" y="${height - 6}" class="chart-axis">${formatTime(samples[0].ts)}</text>
    <text x="${pad.left + plotW}" y="${height - 6}" text-anchor="end" class="chart-axis">${formatTime(samples[samples.length - 1].ts)}</text>`;
}

function drawTable(data, rates, uiRate) {
  const holder = document.getElementById("perf-table");
  if (!holder) return;
  const services = data.services || [];
  if (!services.length) {
    holder.innerHTML = emptyState({
      iconName: "activity",
      title: t("perf.noServices"),
      text: t("perf.noServicesText"),
    });
    return;
  }
  const rows = services.map((service, index) => {
    const rate = rates.get(service.name) || 0;
    const color = COLORS[index % COLORS.length];
    const size = Number(service.dataSize || 0) + Number(service.walSize || 0);
    return `<tr>
      <td><div class="perf-name"><span class="perf-dot" style="background:${color}"></span>${esc(service.label)}
        <span class="muted" style="font-size:11px">${esc(service.kind || "")}</span></div></td>
      <td>${statusBadge(service.running)}</td>
      <td class="mono">${service.port || "—"}</td>
      <td>${formatDuration(service.uptime)}</td>
      <td class="right mono">${formatNumber(service.connections)}</td>
      <td class="right mono">${formatNumber(service.accepted)}</td>
      <td class="right mono">${formatNumber(service.requests)}</td>
      <td class="right mono">${rate ? rate.toFixed(1) : "0.0"}<span class="muted">/s</span></td>
      <td class="right mono">${formatBytes(size)}</td>
      <td>${sparkline(service.name, color)}</td>
      <td>${service.error ? `<span class="badge danger" title="${esc(service.error)}">${esc(t("perf.errorBadge"))}</span>` : `<span class="muted">—</span>`}</td>
    </tr>`;
  }).join("");
  const ui = data.ui || {};
  const uiRow = ui.running ? `<tr class="perf-ui-row">
      <td><div class="perf-name"><span class="perf-dot" style="background:var(--accent)"></span>${esc(t("perf.uiRowName"))}
        <span class="muted" style="font-size:11px">${esc(t("perf.uiRowKind"))}</span></div></td>
      <td>${statusBadge(true)}</td>
      <td class="mono">${ui.port || "—"}</td>
      <td>${formatDuration(ui.uptime)}</td>
      <td class="right mono">${formatNumber(ui.connections)}</td>
      <td class="right mono">${formatNumber(ui.accepted)}</td>
      <td class="right mono">${formatNumber(ui.requests)}</td>
      <td class="right mono">${uiRate ? uiRate.toFixed(1) : "0.0"}<span class="muted">/s</span></td>
      <td class="right mono">—</td>
      <td>${sparkline("__ui__", "var(--accent)")}</td>
      <td><span class="muted">—</span></td>
    </tr>` : "";
  holder.innerHTML = `<div class="table-wrap"><table class="table perf-table">
    <thead><tr>
      <th>${esc(t("perf.colService"))}</th><th>${esc(t("perf.colStatus"))}</th><th>${esc(t("perf.colPort"))}</th><th>${esc(t("perf.colUptime"))}</th>
      <th class="right">${esc(t("perf.colConn"))}</th><th class="right">${esc(t("perf.colAccepted"))}</th><th class="right">${esc(t("perf.colRequests"))}</th>
      <th class="right">${esc(t("perf.colRps"))}</th><th class="right">${esc(t("perf.colDataSize"))}</th><th>${esc(t("perf.colTrend"))}</th><th>${esc(t("perf.colError"))}</th>
    </tr></thead><tbody>${rows}${uiRow}</tbody></table></div>`;
}

function sparkline(name, color) {
  const values = state.perService.get(name) || [];
  if (values.length < 2) return `<span class="muted" style="font-size:11px">—</span>`;
  const max = Math.max(1, ...values);
  const width = 110;
  const height = 26;
  const points = values.map((value, index) =>
    `${((index / (values.length - 1)) * width).toFixed(1)},${(height - (value / max) * (height - 2) - 1).toFixed(1)}`).join(" ");
  return `<svg class="sparkline" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" aria-hidden="true">
    <polyline points="${points}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"></polyline>
  </svg>`;
}

function formatDuration(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  if (value < 60) return t("perf.durSec", { s: value.toFixed(0) });
  if (value < 3600) return t("perf.durMin", { m: Math.floor(value / 60), s: Math.floor(value % 60) });
  if (value < 86400) return t("perf.durHour", { h: Math.floor(value / 3600), m: Math.floor((value % 3600) / 60) });
  return t("perf.durDay", { d: Math.floor(value / 86400), h: Math.floor((value % 86400) / 3600) });
}

function formatTime(ts) {
  const date = new Date(ts);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
