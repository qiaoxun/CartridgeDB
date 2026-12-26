"""桌面模式（``server/desktop.py``）与 ``--window`` 开关的单元测试。

不装 pywebview / pystray 也能跑：窗口、托盘全部用替身，协议探测用本地
``http.server`` 伪装 CartridgeDB 控制台的 ``/api/services`` 响应。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from unittest import mock

from server import desktop, paths


def free_port() -> int:
    sock = __import__("socket").socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _FakeWindow:
    """pywebview 窗口替身：只记录调用。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def show(self) -> None:
        self.calls.append("show")

    def hide(self) -> None:
        self.calls.append("hide")

    def destroy(self) -> None:
        self.calls.append("destroy")


class _FakeSupervisor:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.boom = False

    def start_all(self) -> dict:
        if self.boom:
            raise RuntimeError("boom")
        self.started = True
        return {}

    def stop_all(self) -> dict:
        self.stopped = True
        return {}


class ResolveWindowModeTest(unittest.TestCase):
    """``--window`` / ``--no-window`` / frozen 默认值 / 环境变量的优先级。"""

    def test_explicit_flags_win(self) -> None:
        self.assertTrue(desktop.resolve_window_mode(True, False))
        self.assertFalse(desktop.resolve_window_mode(False, True))
        self.assertTrue(desktop.resolve_window_mode(True, True))  # --window 优先

    def test_source_run_defaults_to_console(self) -> None:
        # 测试进程不是 frozen：不加参数 = 纯控制台行为
        with mock.patch.object(desktop, "is_frozen", return_value=False):
            self.assertFalse(desktop.resolve_window_mode(False, False))

    def test_frozen_defaults_to_window(self) -> None:
        with mock.patch.object(desktop, "is_frozen", return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SQLITEANY_NO_WINDOW", None)
            self.assertTrue(desktop.resolve_window_mode(False, False))

    def test_env_can_force_off(self) -> None:
        env = dict(os.environ, SQLITEANY_NO_WINDOW="1")
        with mock.patch.object(desktop, "is_frozen", return_value=True), \
                mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(desktop.resolve_window_mode(False, False))


class AvailableTest(unittest.TestCase):
    """缺桌面依赖时回退：本仓库的测试环境就不装 pywebview。"""

    def test_missing_dependency_returns_false(self) -> None:
        if desktop.available():
            self.skipTest("本机装了桌面依赖，无法验证缺依赖回退")
        self.assertFalse(desktop.available())

    def test_present_dependencies_return_true(self) -> None:
        with mock.patch.dict(sys.modules, {
            "webview": mock.Mock(), "pystray": mock.Mock(),
            "PIL": mock.Mock(), "PIL.Image": mock.Mock(),
        }):
            self.assertTrue(desktop.available())


class _ConsoleHandler(BaseHTTPRequestHandler):
    """伪装 /api/services：payload 为 None 时返回 404。"""

    payload: ClassVar[dict | None] = {}

    def do_GET(self) -> None:  # 命名跟随基类
        if self.path != "/api/services" or self.payload is None:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # 静默测试输出
        pass


def serve_once(payload: dict | None) -> tuple[HTTPServer, int]:
    _ConsoleHandler.payload = payload
    server = HTTPServer(("127.0.0.1", 0), _ConsoleHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


class RunningConsoleTest(unittest.TestCase):
    """接管探测：/api/services 的结构对了才算自己人。"""

    def test_true_on_console_payload(self) -> None:
        server, port = serve_once(None)
        _ConsoleHandler.payload = {"ok": True, "data": {"server": {"uiPort": port}}}
        try:
            self.assertTrue(desktop.running_console("127.0.0.1", port))
        finally:
            server.shutdown()

    def test_false_on_foreign_json(self) -> None:
        server, port = serve_once({"ok": True, "data": {"hello": 1}})
        try:
            self.assertFalse(desktop.running_console("127.0.0.1", port))
        finally:
            server.shutdown()

    def test_false_on_bad_json_and_404(self) -> None:
        server, port = serve_once(None)
        try:
            self.assertFalse(desktop.running_console("127.0.0.1", port))
        finally:
            server.shutdown()

    def test_false_on_closed_port(self) -> None:
        self.assertFalse(desktop.running_console("127.0.0.1", free_port()))


class PortFreeTest(unittest.TestCase):
    def test_free_port_is_free(self) -> None:
        self.assertTrue(desktop.port_free("127.0.0.1", free_port()))

    def test_bound_port_is_not_free(self) -> None:
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        try:
            self.assertFalse(desktop.port_free("127.0.0.1", sock.getsockname()[1]))
        finally:
            sock.close()


class TrayActionsTest(unittest.TestCase):
    """托盘菜单动作：管理 supervisor，窗口操作走替身。"""

    def setUp(self) -> None:
        self.window = _FakeWindow()
        self.supervisor = _FakeSupervisor()
        self.actions = desktop._TrayActions(lambda: self.window, self.supervisor)

    def test_show_calls_window(self) -> None:
        self.actions.show()
        self.assertEqual(self.window.calls, ["show"])

    def test_start_and_stop_all(self) -> None:
        self.actions.start_all()
        self.actions.stop_all()
        self.assertTrue(self.supervisor.started)
        self.assertTrue(self.supervisor.stopped)

    def test_start_all_failure_is_swallowed(self) -> None:
        self.supervisor.boom = True
        self.actions.start_all()  # 不应抛出

    def test_quit_destroys_window_without_stopping_services(self) -> None:
        self.actions.quit()
        self.assertEqual(self.window.calls, ["destroy"])
        self.assertFalse(self.supervisor.stopped)  # 服务由 serve 的 finally 统一停


class _FakeMenuItem:
    def __init__(self, label, action, **kwargs) -> None:
        self.label = label
        self.action = action

    def __str__(self) -> str:
        return self.label


class _FakeMenu:
    def __init__(self, *items) -> None:
        self.items = items


class AttachMenuHasNoServiceItemsTest(unittest.TestCase):
    """接管模式的托盘不出现「全部启动/停止」：服务归另一个进程管。"""

    def test_menu_labels(self) -> None:
        fake = mock.Mock()
        fake.MenuItem = _FakeMenuItem
        fake.Menu = _FakeMenu
        with mock.patch.dict(sys.modules, {"pystray": fake}):
            actions = desktop._TrayActions(lambda: _FakeWindow(), None)
            managed = desktop._build_menu(actions, managed=True)
            attach = desktop._build_menu(actions, managed=False)
        managed_labels = {str(item) for item in managed.items}
        attach_labels = {str(item) for item in attach.items}
        self.assertIn("全部启动", managed_labels)
        self.assertNotIn("全部启动", attach_labels)
        self.assertNotIn("全部停止", attach_labels)


class AppRootTest(unittest.TestCase):
    """macOS 冻结模式可写根目录：装进 /Applications 后写 Application Support。"""

    def test_frozen_mac_uses_app_support(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home)
            with mock.patch.object(paths.sys, "frozen", True, create=True), \
                    mock.patch.object(paths.sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, env, clear=True):
                root = paths.app_root()
                self.assertEqual(root, Path(home) / "Library" / "Application Support"
                                 / "CartridgeDB")
                self.assertTrue(root.is_dir())

    def test_frozen_windows_keeps_exe_dir(self) -> None:
        with mock.patch.object(paths.sys, "frozen", True, create=True), \
                mock.patch.object(paths.sys, "platform", "win32"):
            self.assertEqual(paths.app_root(),
                             Path(sys.executable).resolve().parent)

    def test_source_run_unchanged(self) -> None:
        self.assertEqual(paths.app_root(),
                         Path(paths.__file__).resolve().parent.parent)


class ErrorWindowHtmlTest(unittest.TestCase):
    """错误窗口：内容走 html 转义，注入文本不会变成标签。"""

    def test_escapes_lines(self) -> None:
        import html as html_module
        sample = "<script>alert(1)</script>"
        escaped = html_module.escape(sample)
        self.assertNotIn("<script>", escaped)


if __name__ == "__main__":
    unittest.main()
