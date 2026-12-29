// Kafka 控制台：topic、分区 offset、消息读取与生产。
import { api, qs } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { bindDemo, demoButtons } from "../assets/demo.js";
import {
  confirmDialog, emptyState, esc, formatDate, openModal, showError, spinner, toast,
} from "../assets/ui.js";

const state = {
  root: null, ctx: null, topics: [], topic: "", partitions: [], partition: 0,
  offset: 0, messages: [], stats: {}, groups: [],
};

export async function render(root, ctx) {
  state.root = root; state.ctx = ctx;
  const data = await api.get("/api/kafka/overview");
  state.topics = data.topics || [];
  state.stats = data.stats || {};
  state.groups = data.groups || [];
  if (!state.topic || !state.topics.some((item) => item.name === state.topic)) {
    state.topic = state.topics[0]?.name || "";
  }
  drawFrame();
  if (state.topic) await loadTopic();
  return { refresh: () => render(root, ctx), title: "Kafka" };
}

function drawFrame() {
  const root = state.root;
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Kafka</h1>
        <p class="page-sub">${esc(t("kafka.sub"))}</p></div>
      <div class="actions">
        ${demoButtons()}
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} ${esc(t("common.refresh"))}</button>
        <button class="btn btn-primary" data-create-topic>${icon("plus", 16)} ${esc(t("kafka.newTopic"))}</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">Topic</span><span class="stat-icon">${icon("radio", 17)}</span></div>
        <div class="stat-value">${state.stats.topics || 0}</div><div class="stat-hint">${esc(t("kafka.singleBroker"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("kafka.statPartitions"))}</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${state.stats.partitions || 0}</div><div class="stat-hint">${esc(t("kafka.allTopics"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("kafka.statMessages"))}</span><span class="stat-icon">${icon("file-text", 17)}</span></div>
        <div class="stat-value">${state.stats.records || 0}</div><div class="stat-hint">${esc(t("kafka.logEntries"))}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">${esc(t("kafka.statGroups"))}</span><span class="stat-icon">${icon("users", 17)}</span></div>
        <div class="stat-value">${state.stats.groups || 0}</div><div class="stat-hint">${esc(t("kafka.committedOffsets"))}</div></div>
    </div>
    <div class="split stretch">
      <div class="card">
        <div class="card-head"><h2 class="card-title">Topics</h2>
          <span class="card-meta">${esc(t("common.countItems", { count: state.topics.length }))}</span></div>
        <div id="kafka-topic-list" class="list"></div>
      </div>
      <div class="card">
        <div class="card-head"><div><h2 class="card-title">${esc(state.topic || t("kafka.noTopicSelected"))}</h2>
          <p class="card-sub">${esc(t("kafka.topicSub"))}</p></div>
          <div class="actions">
            <button class="btn" data-produce ${state.topic ? "" : "disabled"}>${icon("plus", 15)} ${esc(t("kafka.produce"))}</button>
            <button class="btn btn-danger" data-drop ${state.topic ? "" : "disabled"}>${icon("trash-2", 15)} ${esc(t("kafka.deleteTopic"))}</button>
          </div></div>
        <div id="kafka-topic-body">${spinner(t("kafka.loadingTopic"))}</div>
      </div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  root.querySelector("[data-create-topic]").addEventListener("click", createTopic);
  root.querySelector("[data-produce]").addEventListener("click", produceMessage);
  root.querySelector("[data-drop]").addEventListener("click", deleteTopic);
  drawTopicList();
  bindDemo(root, "kafka", { onChange: () => render(state.root, state.ctx) });
}

function drawTopicList() {
  const holder = document.getElementById("kafka-topic-list");
  if (!holder) return;
  holder.innerHTML = state.topics.map((topic) => `
    <button class="list-item ${topic.name === state.topic ? "active" : ""}" data-topic="${esc(topic.name)}">
      <span class="icon">${icon("radio", 16)}</span><span class="list-label">${esc(topic.name)}</span>
      <span class="list-badge">${topic.partitions}P</span></button>`).join("")
    || `<div class="list-empty">${esc(t("kafka.noTopics"))}</div>`;
  holder.querySelectorAll("[data-topic]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.topic = node.dataset.topic; state.partition = 0; state.offset = 0;
      drawTopicList(); await loadTopic();
    });
  });
}

async function loadTopic() {
  const holder = document.getElementById("kafka-topic-body");
  if (!holder) return;
  holder.innerHTML = spinner(t("kafka.loadingTopic"));
  try {
    const data = await api.get(`/api/kafka/topic${qs({ name: state.topic })}`);
    state.partitions = data.partitions || [];
    if (!state.partitions.some((item) => item.partition === state.partition)) {
      state.partition = state.partitions[0]?.partition || 0;
      state.offset = state.partitions[0]?.logStart || 0;
    }
    holder.innerHTML = `
      <div class="table-wrap"><table class="table">
        <thead><tr><th>${esc(t("kafka.colPartition"))}</th><th>${esc(t("kafka.colStartOffset"))}</th><th>${esc(t("kafka.colEndOffset"))}</th><th>${esc(t("kafka.colMsgCount"))}</th><th class="actions-cell"></th></tr></thead>
        <tbody>${state.partitions.map((item) => `
          <tr class="${item.partition === state.partition ? "selected" : ""}">
            <td class="mono">${item.partition}</td><td class="mono">${item.logStart}</td><td class="mono">${item.logEnd}</td><td class="mono">${item.records}</td>
            <td class="actions-cell"><button class="link-btn" data-use-partition="${item.partition}">${esc(t("kafka.viewMessages"))}</button></td>
          </tr>`).join("")}</tbody></table></div>
      <div class="toolbar">
        <span class="toolbar-label">${esc(t("kafka.colPartition"))}</span>
        <select class="select" id="kafka-partition" style="width:88px">${state.partitions.map((item) =>
          `<option value="${item.partition}" ${item.partition === state.partition ? "selected" : ""}>${item.partition}</option>`).join("")}</select>
        <span class="toolbar-label">${esc(t("kafka.colStartOffset"))}</span>
        <input class="input mono" id="kafka-offset" type="number" min="0" value="${state.offset}" style="width:120px" title="${esc(t("kafka.colStartOffset"))}">
        <button class="btn" data-load-messages>${icon("refresh-cw", 15)} ${esc(t("kafka.read"))}</button>
        <span class="spacer"></span>
        <span class="muted" style="font-size:12px" id="kafka-msg-hint"></span>
      </div>
      <div class="table-wrap"><table class="table">
        <thead><tr><th>offset</th><th>${esc(t("common.time"))}</th><th>key</th><th>value</th></tr></thead>
        <tbody id="kafka-messages"></tbody></table></div>
      <div id="kafka-empty"></div>`;
    holder.querySelectorAll("[data-use-partition]").forEach((node) => {
      node.addEventListener("click", () => {
        state.partition = Number(node.dataset.usePartition);
        const part = state.partitions.find((item) => item.partition === state.partition);
        state.offset = part?.logStart || 0;
        loadTopic();
      });
    });
    holder.querySelector("[data-load-messages]").addEventListener("click", () => {
      state.partition = Number(holder.querySelector("#kafka-partition").value);
      state.offset = Number(holder.querySelector("#kafka-offset").value) || 0;
      loadMessages();
    });
    holder.querySelector("#kafka-partition").addEventListener("change", (event) => {
      state.partition = Number(event.target.value);
      const part = state.partitions.find((item) => item.partition === state.partition);
      state.offset = part?.logStart || 0;
      holder.querySelector("#kafka-offset").value = String(state.offset);
      loadMessages();
    });
    await loadMessages();
  } catch (error) { holder.innerHTML = ""; showError(error); }
}

async function loadMessages() {
  const rows = document.getElementById("kafka-messages");
  if (!rows) return;
  rows.innerHTML = `<tr><td colspan="4">${spinner(t("kafka.loadingMessages"))}</td></tr>`;
  try {
    const data = await api.get(`/api/kafka/messages${qs({
      topic: state.topic, partition: state.partition, offset: state.offset, limit: 200,
    })}`);
    state.messages = data.records || [];
    const hint = document.getElementById("kafka-msg-hint");
    if (hint) hint.textContent = t("kafka.msgHint", { start: data.logStart, end: data.logEnd, count: state.messages.length });
    rows.innerHTML = state.messages.map((record) => `
      <tr><td class="mono">${record.offset}</td><td class="mono muted nowrap">${formatDate(record.timestamp / 1000)}</td>
        <td class="mono nowrap">${record.key.binary ? '<span class="badge warning">base64</span>' : esc(record.key.text)}</td>
        <td class="mono">${record.value.binary ? '<span class="badge warning">base64</span>' : esc(record.value.text)}</td></tr>`).join("");
    const empty = document.getElementById("kafka-empty");
    if (empty) empty.innerHTML = state.messages.length ? "" : emptyState({
      iconName: "radio", title: t("kafka.emptyMsgsTitle"),
      text: t("kafka.emptyMsgsText"),
    });
  } catch (error) { rows.innerHTML = ""; showError(error); }
}

function createTopic() {
  const modal = openModal({
    title: t("kafka.newTopic"),
    body: `<div class="form-grid"><div class="field"><label>${esc(t("common.name"))}</label><input class="input" id="kafka-new-name" placeholder="collision-events"></div>
      <div class="field"><label>${esc(t("kafka.partitionCount"))}</label><input class="input" id="kafka-new-parts" type="number" value="1" min="1"></div></div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button><button class="btn btn-primary" data-submit>${esc(t("common.create"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          const name = m.body.querySelector("#kafka-new-name").value.trim();
          const partitions = Number(m.body.querySelector("#kafka-new-parts").value) || 1;
          await api.post("/api/kafka/topics", { name, partitions });
          modal.close(); state.topic = name; await render(state.root, state.ctx);
          toast(t("kafka.topicCreated"), "success");
        } catch (error) { showError(error); }
      });
    },
  });
}

function produceMessage() {
  const modal = openModal({
    title: t("kafka.produceTitle", { topic: state.topic }), wide: true,
    body: `<div class="form-grid">
      <div class="field"><label>${esc(t("kafka.colPartition"))}</label><select class="select" id="kafka-produce-part">${state.partitions.map((item) =>
        `<option value="${item.partition}" ${item.partition === state.partition ? "selected" : ""}>${item.partition}</option>`).join("")}</select></div>
      <div class="field"><label>${esc(t("kafka.keyOptional"))}</label><input class="input" id="kafka-produce-key"></div>
      <div class="field full"><label>Value</label><textarea class="textarea" id="kafka-produce-value" style="min-height:180px"></textarea></div></div>`,
    footer: `<button class="btn" data-close>${esc(t("common.cancel"))}</button><button class="btn btn-primary" data-submit>${icon("send", 15)} ${esc(t("common.send"))}</button>`,
    onMount: (m) => {
      m.footer.querySelector("[data-submit]").addEventListener("click", async () => {
        try {
          await api.post("/api/kafka/messages", {
            topic: state.topic,
            partition: Number(m.body.querySelector("#kafka-produce-part").value),
            key: m.body.querySelector("#kafka-produce-key").value,
            value: m.body.querySelector("#kafka-produce-value").value,
          });
          modal.close(); toast(t("kafka.msgSent"), "success"); await loadTopic();
        } catch (error) { showError(error); }
      });
    },
  });
}

async function deleteTopic() {
  if (!state.topic) return;
  if (!await confirmDialog({
    title: t("kafka.deleteTopic"),
    message: t("kafka.deleteTopicConfirm", { topic: state.topic }),
    confirmText: t("common.delete"),
    danger: true,
  })) return;
  try {
    await api.del(`/api/kafka/topics${qs({ name: state.topic })}`);
    state.topic = ""; await render(state.root, state.ctx); toast(t("kafka.topicDeleted"), "success");
  } catch (error) { showError(error); }
}
