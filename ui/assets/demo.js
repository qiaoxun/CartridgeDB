// 各中间件通用的「试跑数据」按钮：载入示例数据 / 清空示例数据。
// 示例数据由后端 server/console/demo.py 统一写入，命名固定，清理不会碰用户数据。
import { api } from "./api.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { confirmDialog, esc, setBusy, showError, toast } from "./ui.js";

export function demoButtons() {
  return `
    <button class="btn" data-demo-seed title="${esc(t("demo.seedTitle"))}">
      ${icon("sparkles", 15)} ${esc(t("demo.seed"))}
    </button>
    <button class="btn" data-demo-clear title="${esc(t("demo.clearTitle"))}">
      ${icon("trash-2", 15)} ${esc(t("demo.clear"))}
    </button>`;
}

export function bindDemo(root, name, { onChange } = {}) {
  const seed = root.querySelector("[data-demo-seed]");
  const clear = root.querySelector("[data-demo-clear]");
  if (seed) {
    seed.addEventListener("click", async () => {
      setBusy(seed, true, t("demo.seeding"));
      try {
        const data = await api.post(`/api/${name}/demo`);
        toast(t("demo.seeded", { summary: data.summary }), "success", 5200);
        if (onChange) await onChange();
      } catch (error) {
        showError(error);
      } finally {
        setBusy(seed, false);
      }
    });
  }
  if (clear) {
    clear.addEventListener("click", async () => {
      if (!await confirmDialog({
        title: t("demo.confirmTitle"),
        message: t("demo.confirmMessage"),
        confirmText: t("demo.clear"),
        danger: true,
      })) return;
      setBusy(clear, true, t("demo.clearing"));
      try {
        const data = await api.del(`/api/${name}/demo`);
        toast(t("demo.cleared", { summary: data.summary }), "success", 5200);
        if (onChange) await onChange();
      } catch (error) {
        showError(error);
      } finally {
        setBusy(clear, false);
      }
    });
  }
}
