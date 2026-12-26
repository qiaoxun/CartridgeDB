"""发布脚本的单元测试：版本递增、版本资源、sha256、桌面模式参数。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.build_release import (
    DESKTOP_EXCLUDES, HIDDEN_IMPORTS, bump_version, parse_args, sha256,
    write_version_file,
)


class ReleaseVersionTests(unittest.TestCase):
    def test_bump(self):
        self.assertEqual(bump_version("1.2.3", "patch"), "1.2.4")
        self.assertEqual(bump_version("1.2.3", "minor"), "1.3.0")
        self.assertEqual(bump_version("1.2.3", "major"), "2.0.0")

    def test_bump_rejects_bad_version(self):
        with self.assertRaises(SystemExit):
            bump_version("1.2", "patch")

    def test_version_file_contains_numeric_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "version_info.txt"
            write_version_file(path, "2.3.4-rc1")
            text = path.read_text(encoding="utf-8")
            self.assertIn("filevers=(2, 3, 4, 0)", text)
            self.assertIn("StringStruct('FileVersion', '2.3.4-rc1')", text)
            self.assertIn("OriginalFilename', 'CartridgeDB-v2.3.4-rc1.exe'", text)

    def test_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.bin"
            path.write_bytes(b"CartridgeDB")
            self.assertEqual(
                sha256(path),
                "9309dfaac4e0d943b716fd276866d9589291b6333c464ba7ed0aaae924f01718",
            )


class ReleaseModeTests(unittest.TestCase):
    """桌面版默认；console 模式排除桌面依赖。"""

    def test_default_mode_is_windowed(self):
        self.assertEqual(parse_args([]).mode, "windowed")

    def test_console_mode_selected(self):
        self.assertEqual(parse_args(["--mode", "console"]).mode, "console")

    def test_desktop_module_is_bundled(self):
        self.assertIn("server.desktop", HIDDEN_IMPORTS)

    def test_console_mode_excludes_desktop_dependencies(self):
        for module in DESKTOP_EXCLUDES:
            self.assertNotIn(module, HIDDEN_IMPORTS)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
