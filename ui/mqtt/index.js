// MQTT 控制台：在线会话、订阅、保留消息，以及从控制台发布测试消息。
import { api } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  emptyState, esc, formatBytes, formatDate, formatNumber, showError, spinner, toast,
} from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  overview: {},
  retained: [],
  sessions: [],
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  root.innerHTML = spinner(t("mqtt.loading"));
  try {
    const [overview, retained, sessions] = await Promise.all([
      api.get("/api/mqtt/overview"),
      api.get("/api/mqtt/retained?limit=500"),
      api.get("/api/mqtt/sessions"),
    ]);
    state.overview = overview || {};
    state.retained = retained.retained || [];
    state.retainedTotal = retained.total || 0;
    state.sessions = sessions.sessions || [];
    drawFrame();
  } catch (error) {
    root.innerHTML = "";
    showError(error);
  }
  return {
    refresh: () => render(root, ctx),
    title: "MQTT",
    subtitle: t("mqtt.subtitle"),
  };
}

function drawFrame() {
  const root = state.root;
  const overview = state.overview;
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">MQTT</h1>
        <p class="page-sub">${esc(t("mqtt.sub"))}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn btn-primary" data-goto-publish>${icon("send", 16)} ${esc(t("mqtt.publishTest"))}</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mqtt.statSessions"))}</span><span class="stat-icon">${icon("users", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.onlineSessions || 0)}</div>
        <div class="stat-hint">${esc(overview.running ? t("mqtt.brokerRunning") : t("mqtt.brokerStopped"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mqtt.statSubs"))}</span><span class="stat-icon">${icon("hash", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.subscriptions || 0)}</div>
        <div class="stat-hint">${esc(t("mqtt.topicFilterCount"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("mqtt.statRetained"))}</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.retained || 0)}</div>
        <div class="stat-hint">${esc(t("mqtt.retainedTopicCount"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("common.dataFile"))}</span><span class="stat-icon">${icon("server", 17)}</span></div>
        <div class="stat-value" style="font-size:22px">${formatBytes(overview.dataSize || 0)}</div>
        <div class="stat-hint">${esc(t("mqtt.portBindHint", { port: overview.port || "—", bind: overview.bind || "" }))}</div></div>
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">${esc(t("mqtt.statRetained"))}</h2>
        <p class="card-sub">${esc(t("mqtt.retainedSub"))}</p></div>
        <span class="muted" style="font-size:12px">${esc(t("common.countItems", { count: formatNumber(state.retainedTotal || 0) }))}</span></div>
      <div id="mqtt-retained-body">${drawRetained()}</div>
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">${esc(t("mqtt.sessionsTitle"))}</h2>
        <p class="card-sub">${esc(t("mqtt.sessionsSub"))}</p></div>
        <span class="muted" style="font-size:12px">${esc(t("mqtt.sessionsCount", { count: state.sessions.length }))}</span></div>
      <div id="mqtt-sessions-body">${drawSessions()}</div>
    </div>
    <div class="card" id="mqtt-publish-card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">${esc(t("mqtt.publishTest"))}</h2>
        <p class="card-sub">${esc(t("mqtt.publishSub"))}</p></div></div>
      <div class="card-body">
        <div class="form-grid">
          <div class="field"><label>Topic</label>
            <input class="input" id="mqtt-pub-topic" placeholder="demo/detectors/atlas/temperature" autocomplete="off">
            <span class="hint">${esc(t("mqtt.topicHint"))}</span></div>
          <div class="field"><label>QoS</label>
            <select class="select" id="mqtt-pub-qos">
              <option value="0">${esc(t("mqtt.qos0"))}</option>
              <option value="1">${esc(t("mqtt.qos1"))}</option>
            </select>
            <span class="hint">${esc(t("mqtt.qos2Hint"))}</span></div>
          <div class="field full"><label>Payload</label>
            <textarea class="textarea" id="mqtt-pub-payload" placeholder="${esc(t("mqtt.payloadPh"))}" style="min-height:110px"></textarea></div>
          <div class="field"><label>${esc(t("mqtt.statRetained"))}</label>
            <label class="hint" style="display:flex;align-items:center;gap:8px;font-size:13px">
              <input type="checkbox" id="mqtt-pub-retain"> ${esc(t("mqtt.retainCheck"))}
            </label></div>
          <div class="field" style="justify-content:flex-end">
            <button class="btn btn-primary btn-block" data-publish>${icon("send", 15)} ${esc(t("mqtt.publishBtn"))}</button></div>
        </div>
      </div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  root.querySelector("[data-goto-publish]").addEventListener("click", () => {
    const card = document.getElementById("mqtt-publish-card");
    if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  root.querySelector("[data-publish]").addEventListener("click", publishMessage);
  const topicInput = root.querySelector("#mqtt-pub-topic");
  if (topicInput) topicInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") publishMessage();
  });
  bindDemo(root, "mqtt", { onChange: () => render(state.root, state.ctx) });
}

function drawRetained() {
  if (!state.retained.length) {
    return emptyState({
      iconName: "database", title: t("mqtt.noRetainedTitle"),
      text: t("mqtt.noRetainedText"),
    });
  }
  return `
    <div class="table-wrap"><table class="table">
      <thead><tr><th>Topic</th><th>Payload</th><th>QoS</th><th>${esc(t("common.time"))}</th></tr></thead>
      <tbody>${state.retained.map((item) => `
        <tr>
          <td class="mono">${esc(item.topic)}</td>
          <td class="mono">${payloadCell(item.payload)}</td>
          <td><span class="badge ${item.qos >= 1 ? "accent" : "outline"}">QoS ${item.qos}</span></td>
          <td class="muted">${formatDate(item.ts)}</td>
        </tr>`).join("")}</tbody></table></div>`;
}

function payloadCell(payload) {
  if (!payload) return '<span class="muted">—</span>';
  const text = String(payload.text || "");
  const preview = text.length > 120 ? `${text.slice(0, 120)}…` : text;
  if (payload.binary) {
    return `<span class="badge warning">${esc(t("mqtt.binaryBadge"))}</span> <span class="muted">${formatBytes(payload.bytes || 0)}</span>`;
  }
  return esc(preview) || `<span class="muted">${esc(t("mqtt.emptyPayload"))}</span>`;
}

function drawSessions() {
  if (!state.sessions.length) {
    return emptyState({
      iconName: "users", title: t("mqtt.noSessionsTitle"),
      text: t("mqtt.noSessionsText"),
    });
  }
  return `
    <div class="table-wrap"><table class="table">
      <thead><tr><th>Client ID</th><th>${esc(t("common.status"))}</th><th>Clean</th><th>${esc(t("mqtt.statSubs"))}</th><th>${esc(t("mqtt.colLastActivity"))}</th></tr></thead>
      <tbody>${state.sessions.map((item) => `
        <tr>
          <td class="mono">${esc(item.clientId)}</td>
          <td><span class="badge ${item.online ? "success" : "outline"}">
            <span class="dot ${item.online ? "up" : "down"}"></span>${esc(item.online ? t("ui.online") : t("ui.offline"))}</span></td>
          <td>${item.clean ? '<span class="badge info">clean=1</span>' : '<span class="badge outline">clean=0</span>'}</td>
          <td>${subscriptionCell(item.subscriptions)}</td>
          <td class="muted">${formatDate(item.ts)}</td>
        </tr>`).join("")}</tbody></table></div>`;
}

function subscriptionCell(subscriptions) {
  if (!subscriptions || !subscriptions.length) return '<span class="muted">—</span>';
  return subscriptions.map((item) => (
    `<span class="badge outline" style="margin:2px 4px 2px 0">${esc(item.filter)} · QoS ${item.qos}</span>`
  )).join("");
}

async function publishMessage() {
  const topic = document.getElementById("mqtt-pub-topic").value.trim();
  const payload = document.getElementById("mqtt-pub-payload").value;
  const qos = Number(document.getElementById("mqtt-pub-qos").value) || 0;
  const retain = document.getElementById("mqtt-pub-retain").checked;
  if (!topic) {
    toast(t("mqtt.topicRequired"), "warning");
    return;
  }
  if (topic.includes("+") || topic.includes("#")) {
    toast(t("mqtt.topicWildcardErr"), "error");
    return;
  }
  try {
    const result = await api.post("/api/mqtt/publish", { topic, payload, qos, retain });
    const suffix = result.broker
      ? t("mqtt.deliveredSuffix", { count: result.delivered })
      : t("mqtt.brokerDownSuffix");
    toast(t("mqtt.publishedToast", { suffix }), "success");
    await render(state.root, state.ctx);
  } catch (error) {
    showError(error);
  }
}
