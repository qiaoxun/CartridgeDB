# Plan: 桌面版 CartridgeDB（pywebview 单进程窗口 + 托盘）

Date: 2026-12-26

## Goal

把现有 Web 控制台升级成多平台桌面 App：双击 exe / .app 直接得到原生窗口 + 托盘，
内嵌的 serve 进程继续提供 13 个中间件与 :8080 浏览器控制台。不引入新语言，
服务端保持 Python 标准库 + SQLite 零依赖；桌面壳依赖（pywebview / pystray）只出现在
客户端侧，与 README「原则一」一致。

## Agreed Design Decisions

| 决策点 | 结论 |
|---|---|
| 定位 | CartridgeDB 桌面版：原生壳包现有 Web 控制台，不是独立 DB GUI，不含移动端 |
| 进程模型 | **单进程**：窗口就是 serve 进程本身，无 sidecar、无子进程管理 |
| 平台 | Windows + macOS（Linux 有需求再加） |
| 技术栈 | pywebview（系统 WebView2 / WKWebView）+ pystray 托盘，懒加载、缺失时 serve 照常 |
| 窗口内容 | 加载内嵌 serve 的 `http://127.0.0.1:8080`，不走 file:// bridge，`ui/` 零改动复用 |
| 分发 | 无签名先行：Windows 便携 exe、macOS 未公证 .dmg（文档写 Gatekeeper 解除方法） |
| 产物策略 | **升级现有 exe**（不并存）：双击 = 窗口 + 托盘；`--no-window` 保留旧行为给 CI/无 GUI |
| 生命周期 | 关窗 → 缩托盘，服务继续跑；托盘「退出」= 停全部服务再退出 |
| 单实例 | 启动时探测控制台端口：被占则提示「已在运行」并退出，避免双开 |
| 更新 | v1 无自动更新；托盘「检查更新」打开 GitHub Releases 页 |

## Architecture Overview

```text
python main.py serve --window        （frozen 双击 = 默认带 --window）
  │
  ├─ Supervisor + 13 中间件          （现有代码不动）
  ├─ ConsoleMiddleware :8080         （现有代码不动）
  └─ server/desktop.py
       ├─ pywebview 窗口 → http://127.0.0.1:<ui_port>
       ├─ pystray 托盘：打开控制台 / 全部启动 / 全部停止 / 检查更新 / 退出
       └─ 关窗拦截 → 隐藏窗口（服务不停）
```

关键约束：

- `server/desktop.py` 对 pywebview/pystray 全部懒加载：`python main.py serve`
  在未安装桌面依赖的机器上行为与今天完全一致（源码、CI、tests 都不受影响）。
- 窗口模式下不再自动弹系统浏览器（浏览器控制台仍然可用，用户可自行访问）。
- 托盘「退出」必须走 `supervisor.shutdown_all()`，保证 WAL 落盘与端口释放；
  不允许直接 `os._exit`。

## Changes

| 文件 | 改动 |
|---|---|
| `server/paths.py` | 冻结 + macOS 时可写根目录改用 `~/Library/Application Support/CartridgeDB/`（.app 装进 /Applications 后 exe 目录只读）；Windows 保持 exe 同目录 |
| `server/desktop.py` | 新增：窗口 + 托盘 + 单实例探测 + 关窗拦截（~300 行） |
| `server/cli.py` | `serve` 增加 `--window` / `--no-window`；frozen 无参数时默认窗口模式；窗口模式下跳过 `_open_browser` |
| `main.py` | usage 文案更新 |
| `requirements-desktop.txt` | 新增：pywebview、pystray、Pillow、平台后端（Windows: pywebview 的 WebView2/pythonnet 后端；macOS: pyobjc） |
| `scripts/build_release.py` | 增加 `--windowed`：PyInstaller `--console` → `--windowed`，hidden-import 加 `server.desktop`；macOS 分支产出 .app + .dmg |
| `.github/workflows/release.yml` | 现有 windows job 改用 windowed；新增 macos-arm64（macos-14）与 macos-x86_64（macos-13）job，产物 `-arm64.dmg` / `-x86_64.dmg` |
| `tests/server/test_desktop.py` | mock pywebview/pystray：flag 解析、单实例探测、托盘动作、关窗不退出 |
| `docs/desktop.md` | 新增：行为说明、`--no-window`、Gatekeeper、WebView2 运行时 |
| `README.md` / `docs/release.md` | 「两种使用方式」→ 三种；打包差异与双端冒烟 checklist |
| `ui/assets/` + `scripts/` | `.ico` / `.icns` 图标 |

## 边界与已知代价

- 无签名：mac 首次打开需右键→打开或 `xattr -cr`；Windows SmartScreen 首次提示。
- 老 Win10 可能缺 WebView2 运行时：启动检测 + 文档给 Evergreen 安装指引。
- exe 双击行为变化（浏览器 → 窗口）需要写进 release note。
- PyInstaller 不产出真 universal2，macOS 拆 arm64 / x86_64 两个包。
