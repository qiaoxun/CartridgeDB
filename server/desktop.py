"""桌面模式：pywebview 窗口 + pystray 托盘，包住本进程的 Web 控制台。

``python main.py serve --window``（或双击 exe）进入：窗口加载本进程的控制台页面，
点关闭只是隐藏窗口，服务和端口照常；托盘「退出」才真正停止全部服务并退出进程。

桌面依赖属于客户端侧（不违反「服务端零依赖」原则）::

    pip install -r requirements-desktop.txt

依赖没装时 :func:`available` 返回 False，``serve`` 自动回退到纯控制台模式，
行为与没有本模块时完全一致。所有对 webview / pystray 的引用都放在函数内，
保证未安装依赖时 ``import server.desktop`` 本身不报错。

三种运行形态（由 :mod:`server.cli` 决定）：

- **主控模式** :func:`run_window`：本进程刚起了控制台，窗口 + 托盘管理本进程服务；
- **接管模式** :func:`run_attach`：探测到已有一份 CartridgeDB 在跑，不再重复起服务，
  只开一个窗口连过去，退出也只关窗口；
- **错误窗口** :func:`run_error`：frozen 模式没有控制台可看，端口被别的程序占了
  就弹一个说明窗口。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request
import webbrowser

from .daemon import probe
from .log import log
from .paths import bundle_root, is_frozen
from .supervisor import Supervisor

#: 「检查更新」跳转的发布页（版本对比留给 GitHub，这里只负责打开）
RELEASES_URL = "https://github.com/qiaoxun/CartridgeDB/releases"

#: 窗口标题与默认尺寸
WINDOW_TITLE = "CartridgeDB"
WINDOW_WIDTH, WINDOW_HEIGHT = 1280, 800

#: 接管探测的超时（秒）：本机回环，足够了
_DETECT_TIMEOUT = 0.8


def available() -> bool:
    """桌面依赖（pywebview / pystray / Pillow）是否可用；缺任何一个都回退控制台模式。"""
    try:
        import PIL.Image  # noqa: F401
        import pystray  # noqa: F401
        import webview  # noqa: F401
    except ImportError:
        return False
    return True


def running_console(bind: str, port: int) -> bool:
    """``bind:port`` 上是否已经有一份 CartridgeDB 控制台在跑。

    判据：``/api/services`` 返回本项目的 ``{"ok": true, "data": {"server": ...}}``
    结构。端口被别的程序占用时这里返回 False，由调用方按端口冲突处理。
    """
    url = f"http://{'127.0.0.1' if bind in ('', '0.0.0.0') else bind}:{port}/api/services"
    try:
        with urllib.request.urlopen(url, timeout=_DETECT_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return False
    data = payload.get("data") if isinstance(payload, dict) else None
    return bool(payload.get("ok")) and isinstance(data, dict) and "server" in data


def port_free(bind: str, port: int) -> bool:
    """端口当前是否可以直接绑定。"""
    try:
        probe(bind, port)
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- 图标


def _tray_image():
    """托盘图标：优先用随包的 ``ui/assets/icon.png``，缺失时用 Pillow 现画一个兜底。"""
    from PIL import Image

    icon_path = bundle_root() / "ui" / "assets" / "icon.png"
    try:
        return Image.open(icon_path).copy()
    except OSError:
        return Image.new("RGB", (64, 64), (30, 34, 44))


# ---------------------------------------------------------------- 菜单动作


class _TrayActions:
    """托盘菜单的回调集合：主控模式管理 supervisor，接管模式只管窗口。"""

    def __init__(self, window_getter, supervisor: Supervisor | None) -> None:
        self._window = window_getter
        self._supervisor = supervisor

    def show(self, *args) -> None:
        window = self._window()
        if window is not None:
            window.show()

    def start_all(self, *args) -> None:
        if self._supervisor is not None:
            try:
                self._supervisor.start_all()
            except Exception as exc:  # noqa: BLE001 - 托盘动作不能拖垮进程
                log("ERROR", f"[desktop] 全部启动失败：{exc}")

    def stop_all(self, *args) -> None:
        if self._supervisor is not None:
            try:
                self._supervisor.stop_all()
            except Exception as exc:  # noqa: BLE001
                log("ERROR", f"[desktop] 全部停止失败：{exc}")

    def check_updates(self, *args) -> None:
        try:
            webbrowser.open(RELEASES_URL)
        except Exception:  # noqa: BLE001
            log("WARN", f"[desktop] 浏览器没有打开，发布页：{RELEASES_URL}")

    def quit(self, *args) -> None:
        window = self._window()
        if window is not None:
            try:
                window.destroy()
            except Exception as exc:  # noqa: BLE001 - 销毁失败也继续走退出流程
                log("WARN", f"[desktop] 关闭窗口失败：{exc}")


def _build_menu(actions: _TrayActions, managed: bool):
    import pystray

    items = [pystray.MenuItem("打开控制台", actions.show, default=True)]
    if managed:
        items += [
            pystray.MenuItem("全部启动", actions.start_all),
            pystray.MenuItem("全部停止", actions.stop_all),
        ]
    items += [pystray.MenuItem("检查更新", actions.check_updates),
              pystray.MenuItem("退出", actions.quit)]
    return pystray.Menu(*items)


def _start_tray(icon) -> bool:
    """起托盘，返回是否真的起来了（以状态栏项实际显示为准，不只看有没有异常）。

    macOS：事件循环由 pywebview 的 ``NSApplication`` 负责，darwin 后端的
    ``run_detached`` 只做 ``_mark_ready``；注意默认 setup 回调会在后台线程里置
    ``visible=True``，Cocoa 的 UI 调用在非主线程会被**静默吞掉**，图标永远不显示，
    之后主线程再赋值又因值未变被短路——所以这里传空 setup，改由主线程显式显示，
    并检查状态栏项的隐藏状态。
    其他平台：``run_detached`` 不支持时退回守护线程里 ``run()``（Windows 可用）。

    失败只报警告——托盘不应该拖垮已经起好的控制台；调用方据返回值决定关窗语义
    （见 :func:`run_window`）。
    """
    try:
        if sys.platform == "darwin":
            icon.run_detached(lambda _icon: None)  # 空 setup：visible 由主线程设
            icon.visible = True
            item = getattr(icon, "_status_item", None)
            if item is not None and bool(item.button().isHidden()):
                raise RuntimeError("状态栏项仍处于隐藏状态")
            return True
        icon.run_detached()
        icon.visible = True
        return True
    except NotImplementedError:
        pass
    except Exception as exc:  # noqa: BLE001 - 托盘失败降级，不拖垮控制台
        log("WARN", f"[desktop] 托盘启动失败（run_detached）：{exc}")
        return False
    thread = threading.Thread(target=icon.run, name="cartridgedb-tray", daemon=True)
    thread.start()
    return True


# ---------------------------------------------------------------- 入口


def _on_closing(window):
    """点窗口 ×：取消默认关闭（返回 False），改成隐藏——服务继续跑。"""
    def handler():
        try:
            window.hide()
        except Exception as exc:  # noqa: BLE001 - 隐藏失败也要拦住默认关闭
            log("WARN", f"[desktop] 隐藏窗口失败：{exc}")
        return False
    return handler


def run_window(supervisor: Supervisor, bind: str, port: int) -> None:
    """主控模式：阻塞到用户从托盘退出为止。服务停启走 supervisor，进程退出
    交给 :func:`server.cli.serve` 的 finally 统一 shutdown，这里不做关闭动作。
    """
    import webview

    window = webview.create_window(
        WINDOW_TITLE, f"http://{'127.0.0.1' if bind in ('', '0.0.0.0') else bind}:{port}/",
        width=WINDOW_WIDTH, height=WINDOW_HEIGHT, min_size=(960, 640))
    actions = _TrayActions(lambda: window, supervisor)
    tray_ok = False
    try:
        import pystray
        icon = pystray.Icon("CartridgeDB", _tray_image(), WINDOW_TITLE,
                            _build_menu(actions, managed=True))
        tray_ok = _start_tray(icon)
    except Exception as exc:  # noqa: BLE001
        log("WARN", f"[desktop] 托盘不可用（{exc}）")
    if tray_ok:
        # 关窗 → 隐藏；退出只有托盘一条路
        window.events.closing += _on_closing(window)
        log("INFO", "[desktop] 桌面模式：关闭窗口只是隐藏，托盘「退出」才停止服务")
    else:
        # 托盘没起来就没有「退出」入口，关窗必须能真退出，别把用户锁死
        log("WARN", "[desktop] 托盘不可用：退化为关窗即退出进程")
        window.events.closed += actions.quit
    webview.start()
    log("INFO", "[desktop] 窗口已退出")


def run_attach(bind: str, port: int) -> None:
    """接管模式：只开窗口连到已在跑的控制台，退出只关窗口。"""
    import webview

    url = f"http://{'127.0.0.1' if bind in ('', '0.0.0.0') else bind}:{port}/"
    window = webview.create_window(WINDOW_TITLE, url,
                                   width=WINDOW_WIDTH, height=WINDOW_HEIGHT,
                                   min_size=(960, 640))
    actions = _TrayActions(lambda: window, None)
    try:
        import pystray
        icon = pystray.Icon("CartridgeDB", _tray_image(), WINDOW_TITLE,
                            _build_menu(actions, managed=False))
        _start_tray(icon)
    except Exception as exc:  # noqa: BLE001
        log("WARN", f"[desktop] 托盘不可用（{exc}）")
    log("INFO", f"[desktop] 接管模式：连接已运行的 {url}，退出只关闭本窗口")
    webview.start()


def run_error(title: str, lines: list[str]) -> None:
    """错误窗口：frozen 模式没有 stderr 可看，把启动失败原因弹出来。"""
    from html import escape as _escape

    import webview

    body = "<br>".join(_escape(line) for line in lines)
    page = (
        "<!doctype html><meta charset='utf-8'>"
        "<style>body{font-family:-apple-system,'Segoe UI',sans-serif;"
        "background:#1e222c;color:#e6e6e6;padding:32px;line-height:1.7}"
        "h1{font-size:18px;margin:0 0 12px;color:#ff8a80}"
        "code{background:#2a2f3a;padding:2px 6px;border-radius:4px}</style>"
        f"<h1>{_escape(title)}</h1><p>{body}</p>"
    )
    webview.create_window(f"CartridgeDB — {title}", html=page, width=640, height=360)
    webview.start()


def resolve_window_mode(window_flag: bool, no_window_flag: bool) -> bool:
    """解析窗口模式：显式 ``--window`` / ``--no-window`` 优先；否则 frozen
    （双击 exe）默认进窗口模式，``SQLITEANY_NO_WINDOW=1`` 可强制关闭。
    源码运行（``python main.py serve``）不加参数时保持纯控制台行为。
    """
    if window_flag:
        return True
    if no_window_flag:
        return False
    if not is_frozen():
        return False
    return not os.environ.get("SQLITEANY_NO_WINDOW")
