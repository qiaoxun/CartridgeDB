// 能力覆盖：读取 docs/completeness.json，用 tab 按中间件分组展示，避免单页过长。
import { api } from "../assets/api.js";
import { t } from "../assets/i18n.js";
import { icon } from "../assets/icons.js";
import { esc } from "../assets/ui.js";

const STATUS = {
  full: { labelKey: "comp.statusFull", cls: "success" },
  partial: { labelKey: "comp.statusPartial", cls: "warning" },
  none: { labelKey: "comp.statusNone", cls: "danger" },
  planned: { labelKey: "comp.statusPlanned", cls: "outline" },
};

const state = { active: "" };

export async function render(root, ctx) {
  const data = await api.get("/api/completeness");
  const items = data.middlewares || [];
  if (!items.length) {
    root.innerHTML = `<div class="empty">
      <div class="empty-icon">${icon("shield-check", 24)}</div>
      <h3>${esc(t("comp.emptyTitle"))}</h3>
      <p>${esc(t("comp.emptyText"))}</p>
    </div>`;
    return { refresh: () => render(root, ctx), title: t("comp.title") };
  }
  const wanted = ctx.route.params.get("tab");
  const known = new Set(items.map((item) => item.name));
  state.active = (wanted && known.has(wanted)) ? wanted
    : (known.has(state.active) ? state.active : items[0].name);

  const full = items.filter((item) => item.status === "full").length;
  const partial = items.filter((item) => item.status === "partial").length;
  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">${esc(t("comp.title"))}</h1>
        <p class="page-sub">${esc(t("comp.sub"))}</p>
      </div>
      <div class="actions">
        <span class="badge success">${esc(t("comp.badgeFull", { count: full }))}</span>
        ${partial ? `<span class="badge warning">${esc(t("comp.badgePartial", { count: partial }))}</span>` : ""}
        <span class="badge outline">${esc(t("comp.updatedAt", { date: data.updated || "—" }))}</span>
      </div>
    </div>
    <div class="card" style="margin-bottom:14px">
      <div class="card-body" style="padding:12px 18px">
        <div class="soft" style="font-size:12.5px;line-height:1.7">${t("comp.legend")}</div>
      </div>
    </div>
    <div class="tabs comp-tabs" id="comp-tabs">
      ${items.map((item) => tabButton(item)).join("")}
    </div>
    <div id="comp-panel"></div>`;

  const tabs = root.querySelector("#comp-tabs");
  tabs.querySelectorAll("[data-tab]").forEach((node) => {
    node.addEventListener("click", () => {
      state.active = node.dataset.tab;
      history.replaceState(null, "", `#/completeness?tab=${encodeURIComponent(state.active)}`);
      drawActive(root, items);
    });
  });
  drawActive(root, items);
  return { refresh: () => render(root, ctx), title: t("comp.title") };
}

function tabButton(item) {
  const status = STATUS[item.status] || STATUS.partial;
  const count = (item.capabilities || []).length;
  return `<button class="tab ${item.name === state.active ? "active" : ""}" data-tab="${esc(item.name)}">
    <span class="dot" style="background:var(--${status.cls === "success" ? "success" : status.cls === "warning" ? "warning" : status.cls === "danger" ? "danger" : "text-muted"});margin-right:6px"></span>
    ${esc(item.label || item.name)}
    <span class="muted" style="font-size:11px;margin-left:4px">${count}</span>
  </button>`;
}

function drawActive(root, items) {
  const index = Math.max(0, items.findIndex((item) => item.name === state.active));
  const item = items[index];
  root.querySelectorAll("[data-tab]").forEach((node) => {
    node.classList.toggle("active", node.dataset.tab === item.name);
  });
  const panel = root.querySelector("#comp-panel");
  if (!panel) return;
  panel.innerHTML = `
    ${card(item)}
    <div class="comp-nav">
      <button class="btn btn-sm" data-step="-1" ${index <= 0 ? "disabled" : ""}>${icon("chevron-left", 14)} ${esc(t("common.prev"))}</button>
      <span class="muted" style="font-size:12px">${index + 1} / ${items.length}</span>
      <button class="btn btn-sm" data-step="1" ${index >= items.length - 1 ? "disabled" : ""}>${esc(t("common.next"))} ${icon("chevron-right", 14)}</button>
    </div>`;
  panel.querySelectorAll("[data-step]").forEach((node) => {
    node.addEventListener("click", () => {
      const next = index + Number(node.dataset.step);
      if (next < 0 || next >= items.length) return;
      state.active = items[next].name;
      history.replaceState(null, "", `#/completeness?tab=${encodeURIComponent(state.active)}`);
      drawActive(root, items);
    });
  });
}

function card(item) {
  const status = STATUS[item.status] || STATUS.partial;
  const capabilities = item.capabilities || [];
  return `<section class="card">
    <div class="card-head">
      <div>
        <h2 class="card-title">${esc(item.label || item.name)}
          <span class="badge ${status.cls}" style="margin-left:6px">${esc(t(status.labelKey))}</span></h2>
        <p class="card-sub">${esc(item.summary || "")}</p>
      </div>
      <div class="actions" style="font-size:12px">
        ${item.tests ? `<span class="badge outline">${icon("check", 12)} ${esc(t("comp.testsCount", { count: item.tests }))}</span>` : ""}
        ${item.parity ? `<span class="badge outline">${icon("git-branch", 12)} ${esc(t("comp.parityCount", { count: item.parity }))}</span>` : ""}
      </div>
    </div>
    <div class="table-wrap">
      <table class="table">
        <thead><tr><th style="width:34%">${esc(t("comp.colCapability"))}</th><th style="width:14%">${esc(t("comp.colStatus"))}</th><th>${esc(t("comp.colNote"))}</th></tr></thead>
        <tbody>${capabilities.map((capability) => {
          const capState = STATUS[capability.status] || STATUS.partial;
          return `<tr>
            <td class="name-cell">${esc(capability.name)}</td>
            <td><span class="badge ${capState.cls}">${esc(t(capState.labelKey))}</span></td>
            <td class="soft">${esc(capability.note || "")}</td>
          </tr>`;
        }).join("")}</tbody>
      </table>
    </div>
    ${(item.gaps || []).length ? `<div class="card-body" style="border-top:1px solid var(--border)">
      <div class="muted" style="font-size:12px;margin-bottom:8px">${esc(t("comp.gapsTitle"))}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        ${item.gaps.map((gap) => `<span class="badge outline">${esc(gap)}</span>`).join("")}
      </div>
    </div>` : ""}
  </section>`;
}
