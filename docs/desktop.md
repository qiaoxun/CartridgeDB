# 桌面版（窗口 + 托盘）

桌面版是发布产物的默认形态：双击 `CartridgeDB-vX.Y.Z.exe`（Windows）或把
`CartridgeDB-vX.Y.Z.app` 拖进「应用程序」（macOS），得到一个原生窗口 + 托盘图标，
里面跑的就是原来的 serve 进程——13 个中间件、Web 控制台、`config.jsonc` 全部不变。

## 1. 它是什么

- **同一个进程**：窗口不是独立的"客户端"，它和 serve 是一个进程（`server/desktop.py`
  用 pywebview 开窗口、pystray 画托盘），没有 sidecar、没有子进程管理；
- **复用 Web 控制台**：窗口加载的是本进程 `http://127.0.0.1:<ui.port>/`，`ui/` 零改动；
  浏览器访问同一地址照常可用；
- **桌面依赖只属于客户端侧**：pywebview / pystray / Pillow 不进服务端核心，
  `python main.py serve` 在没装这些包的机器上行为与今天完全一致。

## 2. 快速开始

```text
Windows: 双击 CartridgeDB-vX.Y.Z.exe          → 窗口 + 托盘
macOS:   双击 CartridgeDB-vX.Y.Z-<arch>.dmg，把 .app 拖进「应用程序」再打开
源码:    python main.py serve --window         → 窗口 + 托盘（需 pip install -r requirements-desktop.txt）
```

没装桌面依赖时 `--window` 会打一条警告并回退控制台模式（浏览器打开 ：8080）。

## 3. 窗口与托盘

| 行为 | 效果 |
| --- | --- |
| 点窗口 × | 只是隐藏窗口，**服务和端口照常运行**（IDE 里的连接不断） |
| 托盘 → 打开控制台 | 重新显示窗口 |
| 托盘 → 全部启动 / 全部停止 | 等价设置页里的同名按钮 |
| 托盘 → 检查更新 | 打开 GitHub Releases 页 |
| 托盘 → 退出 | 停止全部服务（WAL 落盘、释放端口）后退出进程 |

托盘起不来的环境（极少数桌面）会退化为"关窗即退出"，日志里有一条 WARN。

> **macOS 26 (Tahoe) 已知问题**：在这台开发机上实测，无论是 pystray（`run()` /
> `run_detached()`）、pyobjc 原生 `NSStatusItem`、还是在
> `applicationDidFinishLaunching` 里创建、frozen .app 经 LaunchServices 启动，
> 状态项在 Cocoa 层全部正常（`isHidden == false`、按钮带图、宽度 38pt），但
> **窗口服务器一律不渲染**；同期其他应用的托盘图标正常。怀疑是 Tahoe 对新增
> 状态项的收纳/隐藏策略（可在 系统设置 → 控制中心 里确认），待上游跟进。
> 影响与降级：托盘不可见时仍有 Dock 图标右键退出 / `Cmd+Q`；若托盘检查失败
> 则自动改为"关窗即退出"。Windows 不受影响。

## 4. 命令行开关

```bash
python main.py serve --window      # 强制窗口模式（源码调试）
python main.py serve --no-window   # 禁用窗口，保持控制台行为（CI / 无桌面）
python main.py serve               # 源码运行：控制台模式；双击 exe：窗口模式
SQLITEANY_NO_WINDOW=1              # 环境变量，临时禁用 frozen 的窗口默认值
```

优先级：`--window` > `--no-window` > frozen 默认 > 源码默认（控制台）。

## 5. 单实例与接管模式

双击第二次时，新进程会先探测 `ui.port` 上的 `/api/services`：

- 响应是 CartridgeDB 控制台 → **接管模式**：不再重复起任何服务（端口会撞），
  只开一个窗口连到已运行的实例；托盘里没有「全部启动/停止」，退出也只关窗口；
- 端口被别的程序占用 → 弹一个说明窗口（占用进程、处理办法），不会静默退出。

## 6. macOS：首次打开（Gatekeeper）

当前产物**未做签名与公证**（决策见
[plans/2026-12-26-desktop-client.md](plans/2026-12-26-desktop-client.md)），首次打开
会被 Gatekeeper 拦一次。任选其一：

```bash
# 方式一：右键 → 「打开」→ 再点「打开」（只需一次）
# 方式二：命令行解除隔离
xattr -cr /Applications/CartridgeDB.app
```

之后正常打开。正式分发若需要零警告，走 Apple Developer 签名 + 公证后重打 dmg。

## 7. Windows：WebView2 运行时

pywebview 在 Windows 上用系统 WebView2（Edge 内核）渲染窗口：

- Windows 11 与近几年的 Windows 10 **自带**，无需安装；
- 老版本缺失时报"WebView2 运行时找不到"：装一次 Evergreen 运行时即可
  <https://developer.microsoft.com/microsoft-edge/webview2/>。

## 8. 数据目录

| 平台 | 可写根目录（`server/paths.py` 的 `app_root()`） |
| --- | --- |
| Windows（exe） | exe 所在目录（绿色习惯：`config.jsonc` / `data/` / `logs/` 生成在旁边，整个目录拷走即备份） |
| macOS（.app） | `~/Library/Application Support/CartridgeDB/`（.app 装进 `/Applications` 后所在目录只读） |
| 源码运行 | 项目根目录 |

macOS 的备份 = 拷走 `~/Library/Application Support/CartridgeDB/`。

## 9. 打包

见 [release.md](release.md)。要点：`build_release.py` 默认 `--mode windowed`
（打进 pywebview/pystray 并带 `server.desktop`），`--mode console` 出旧的
控制台形态并排除桌面依赖；macOS 产物是 `--onedir` 的 `.app` + `hdiutil` 压缩的
`.dmg`，按 arm64 / x86_64 分包。冒烟测试始终带 `--no-window`，CI 不开窗口。

## 10. 实现与已知边界

- 实现就一个模块：`server/desktop.py`（窗口 + 托盘 + 接管探测 + 错误窗口），
  对 webview/pystray 全部懒加载；入口在 `server/cli.py` 的 `serve`；
- 图标由 `scripts/gen_icons.py` 生成（`ui/assets/icon.png/.ico/.icns`），可重复生成；
- v1 没有 自动更新 / 原生菜单 / 多窗口；「检查更新」只是打开 Releases 页；
- 控制台本身无鉴权（与浏览器控制台同一边界），不要暴露公网；
- 窗口模式下不再自动弹系统浏览器（`SQLITEANY_NO_BROWSER` 语义不变）。
