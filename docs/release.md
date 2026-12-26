# 打包与发布（桌面版 + 控制台）

目标：一条命令/双击一个脚本，产出：

```text
Windows: dist/CartridgeDB-v1.0.0.exe         # --onefile --windowed，双击 = 窗口 + 托盘
         dist/CartridgeDB-v1.0.0.sha256 / .zip
macOS:   dist/CartridgeDB-v1.0.0.app         # --onedir --windowed
         dist/CartridgeDB-v1.0.0-<arch>.dmg / .sha256   # arch = arm64 | x86_64
```

默认 `--mode windowed`（桌面版）：内置 Python 运行时、`ui/` 静态资源、
`docs/completeness.json` 以及 pywebview/pystray/Pillow；双击等价于
`serve --window`。`--mode console` 出旧的控制台形态（只起 serve + 开浏览器）
并排除桌面依赖。

## 1. 一键打包

Windows 下双击项目根目录的：

```bat
build-release.cmd
```

或者命令行：

```bat
pip install pyinstaller -r requirements-desktop.txt
python scripts\build_release.py
```

macOS（Apple Silicon 与 Intel 各出一包）：

```bash
pip install pyinstaller -r requirements-desktop.txt
python scripts/build_release.py
```

版本号只有一个来源：[`server/version.py`](../server/version.py)。

## 2. 版本与参数

```bat
python scripts\build_release.py                 :: 用当前版本
python scripts\build_release.py --bump patch    :: 1.0.0 -> 1.0.1，写回 version.py 后打包
python scripts\build_release.py --bump minor    :: 1.0.0 -> 1.1.0
python scripts\build_release.py --bump major    :: 1.0.0 -> 2.0.0
python scripts\build_release.py --version 1.2.0 :: 临时指定，不改 version.py
python scripts\build_release.py --mode console  :: 旧控制台形态（CI/无桌面）
python scripts\build_release.py --no-dmg        :: macOS 只出 .app，不打 dmg
python scripts\build_release.py --no-zip        :: 不生成 zip（Windows）
python scripts\build_release.py --no-smoke      :: 跳过启动冒烟
```

## 3. 打包做了什么

1. 读取/递增 `server/version.py`，校验 `x.y.z`；
2. 生成 Windows 版本资源（FileVersion / ProductVersion / OriginalFilename）；
3. 调 PyInstaller：

   ```text
   默认（windowed）：
     Windows: --onefile --windowed --icon ui/assets/icon.ico
     macOS:   --onedir  --windowed --icon ui/assets/icon.icns   → 产出 .app
   console 模式：
     --onefile --console，并 --exclude-module webview/pystray/PIL
   共同：
     --add-data ui;ui
     --add-data docs/completeness.json;docs
     --hidden-import server.redis ... server.nacos server.console server.desktop
   ```

   中间件是通过 `server/__init__.py` 的字符串注册表按需加载的，
   PyInstaller 静态分析看不到，所以显式列出了全部 `--hidden-import`；
   桌面模式再补各平台的窗口/托盘后端（Windows: `webview.platforms.edgechromium`
   等 + `pystray._win32`；macOS: `webview.platforms.cocoa` + `pystray._darwin`）。

4. 计算 SHA256；Windows 生成 zip（exe + `README-RELEASE.txt`），macOS 用
   `hdiutil` 把 `.app` 压成 UDZO 的 `.dmg`（文件名带 CPU 架构，PyInstaller
   不做 universal2）；
5. 冒烟（始终带 `--no-window`，CI 不开任何窗口）：用临时配置在随机端口启动，检查
   - `/api/health` 返回 `ok`；
   - 首页与 `/assets/app.js`、`app.css`、`icons.js` 可访问；
   - `/api/overview` 的 11 个中间件全部 `running`（同时验证 hidden-import）；
   - `/api/completeness` 能读到随包 `docs/completeness.json`；
   - 结束后结束进程树（Windows `taskkill /T`），清理临时目录。

   窗口/托盘的交互无法无头验证，发布前人工 checklist：

   - [ ] 双击产物：窗口出现，页面为控制台首页；
   - [ ] 托盘图标在；「全部停止」后设置页全部显示已停止；「退出」后进程结束、端口释放；
   - [ ] 点窗口 ×：窗口消失，任一运行中端口仍在监听（服务没停）；
   - [ ] 再双击一次：进入接管模式，不报端口冲突。

## 4. 首次运行目录

Windows（exe 所在目录，绿色习惯）：

```text
CartridgeDB-v1.0.0.exe
config.jsonc        # 首次启动自动生成
data/               # 每个中间件一个 .db
logs/serve.log
```

exe 放在只读目录（如 `Program Files`）时，配置/数据写不进去；建议放在普通文件夹
（桌面、D 盘目录）运行，或用 `--config` 指向可写目录。

macOS（.app 装进 `/Applications` 后所在目录只读）：

```text
~/Library/Application Support/CartridgeDB/
├─ config.jsonc
├─ data/
└─ logs/serve.log
```

## 5. 运行参数

```bat
CartridgeDB-v1.0.0.exe --version
CartridgeDB-v1.0.0.exe                       :: 双击等价于 serve --window（窗口 + 托盘）
CartridgeDB-v1.0.0.exe --ui 8081             :: 等价于 serve --ui 8081
CartridgeDB-v1.0.0.exe serve --no-window     :: 旧控制台行为（CI / 无桌面）
CartridgeDB-v1.0.0.exe serve --config D:\sa\config.jsonc
CartridgeDB-v1.0.0.exe serve --force         :: 端口被占时结束占用进程（危险）
```

默认控制台：`http://127.0.0.1:8080/`。窗口/托盘行为细节见
[desktop.md](desktop.md)。

## 6. 签名与公证（可选）

当前产物**未签名**（决策见
[plans/2026-12-26-desktop-client.md](plans/2026-12-26-desktop-client.md)）：

- Windows：SmartScreen 首次提示「仍要运行」；正式分发建议代码签名：

  ```bat
  signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 ^
    /a dist\CartridgeDB-v1.0.0.exe
  ```

- macOS：Gatekeeper 首次拦截，右键 →「打开」或
  `xattr -cr /Applications/CartridgeDB.app` 解除；零警告需要 Apple Developer
  签名 + 公证（`codesign` + `notarytool`）后重打 dmg。

签名后重新生成 sha256 与 zip/dmg，或把签名步骤接在 `build_release.py` 之后。

## 7. GitHub Actions 自动 release

仓库内置 [`.github/workflows/release.yml`](../.github/workflows/release.yml)：

- push `v1.0.0` 这类 tag：三个 job 并行打包并都把 `dist/*` 挂到同一个 GitHub
  Release——`windows-latest`（exe）、`macos-14`（arm64 dmg）、`macos-13`
  （x86_64 dmg）；每个 job 都装 `requirements-desktop.txt`；
- 手动 `workflow_dispatch`：可填版本号，留空则用 `server/version.py`。

```bash
git tag v1.0.0
git push origin v1.0.0
```

CI 里同样会跑 11 个中间件全部启动的冒烟测试（带 `--no-window`，不开窗口）；
失败就不会发布。

## 8. 常见问题

**`缺少 PyInstaller`**
执行 `pip install pyinstaller -r requirements-desktop.txt`。

**`桌面依赖未安装…回退控制台模式`**
`--window` 需要桌面依赖；`pip install -r requirements-desktop.txt` 后重试，
或就用控制台模式。

**杀毒软件误报**
PyInstaller onefile 的“自解压 + 启动子进程”特征容易被误报；可改用 `--onedir`
（需要同时分发目录），或对 exe 做代码签名。

**启动慢**
onefile 每次启动都要解压到 `%TEMP%`，通常 1–3 秒；对启动速度敏感可改 `--onedir`。

**端口被占用**
先关掉同端口的旧实例，或 `serve --force`；也可以改 `config.jsonc` 里的端口。
窗口模式下双击第二次不会报冲突——会进入接管模式直接连已运行的实例。

**窗口没弹出来**
日志在 `logs/serve.log`；老 Windows 缺 WebView2 运行时时装一次
[Evergreen 运行时](https://developer.microsoft.com/microsoft-edge/webview2/)，
或用 `serve --no-window` 走浏览器控制台。

**数据在哪里**
Windows：exe 同目录的 `data/`；macOS：
`~/Library/Application Support/CartridgeDB/data/`。换机器时把数据目录 +
`config.jsonc` 一起拷走即可。
