"""生成桌面版图标：ui/assets/icon.png（托盘）、icon.ico（Windows）、icon.icns（macOS）。

纯 Pillow 绘制「卡带」图形（呼应 CartridgeDB 名字），不依赖设计稿，可重复生成::

    python scripts/gen_icons.py

macOS 的 .icns 用系统 iconutil 转换；其他平台会跳过并提示。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "ui" / "assets"

#: 卡带配色：深色壳 + 青色标签 + 金色触点
SHELL = (36, 41, 51, 255)        # 深灰蓝
SHELL_EDGE = (63, 71, 88, 255)   # 壳的高光边
LABEL = (45, 212, 191, 255)      # 青色标签
LABEL_DEEP = (17, 148, 132, 255)  # 标签上的深色条
PINS = (212, 169, 78, 255)       # 金色触点


def draw_cartridge(size: int) -> Image.Image:
    """按 ``size`` 画一枚卡带（512 基准等比缩放）。"""
    scale = size / 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def box(x0, y0, x1, y1) -> tuple[float, float, float, float]:
        return (x0 * scale, y0 * scale, x1 * scale, y1 * scale)

    # 壳体：上窄下宽的圆角矩形（卡带轮廓）
    d.rounded_rectangle(box(96, 72, 416, 452), radius=64 * scale, fill=SHELL,
                        outline=SHELL_EDGE, width=max(1, round(10 * scale)))
    # 顶部贴纸槽
    d.rounded_rectangle(box(120, 96, 392, 128), radius=16 * scale, fill=LABEL_DEEP)
    # 标签
    d.rounded_rectangle(box(120, 144, 392, 312), radius=24 * scale, fill=LABEL)
    # 标签上的两条「数据条」
    for index, y in enumerate((192, 248)):
        width = 200 - index * 56
        d.rounded_rectangle(box(152, y, 152 + width, y + 32),
                            radius=12 * scale, fill=LABEL_DEEP)
    # 底部金色触点
    for index in range(5):
        x0 = 140 + index * 48
        d.rounded_rectangle(box(x0, 352, x0 + 28, 424),
                            radius=8 * scale, fill=PINS)
    return img


def write_ico(sizes: list[int]) -> Path:
    target = ASSETS / "icon.ico"
    base = draw_cartridge(256)
    base.save(target, format="ICO", sizes=[(s, s) for s in sizes])
    return target


def write_pngs(sizes: list[int]) -> list[Path]:
    paths = []
    for size in sizes:
        target = ASSETS / f"icon-{size}.png" if size != 64 else ASSETS / "icon.png"
        draw_cartridge(size).save(target)
        paths.append(target)
    return paths


def write_icns() -> Path | None:
    if sys.platform != "darwin":
        print("[icons] 跳过 .icns（只在 macOS 上用 iconutil 生成）")
        return None
    with tempfile.TemporaryDirectory(prefix="cdb-iconset-") as tmp:
        iconset = Path(tmp) / "icon.iconset"
        iconset.mkdir()
        for size in (16, 32, 64, 128, 256, 512):
            draw_cartridge(size).save(iconset / f"icon_{size}x{size}.png")
            double = size * 2
            if double <= 1024:
                draw_cartridge(double).save(iconset / f"icon_{size}x{size}@2x.png")
        target = ASSETS / "icon.icns"
        subprocess.run(["iconutil", "-c", "icns", str(iconset),
                        "-o", str(target)], check=True)
        return target


def main() -> int:
    ASSETS.mkdir(parents=True, exist_ok=True)
    ico = write_ico([16, 24, 32, 48, 64, 128, 256])
    pngs = write_pngs([16, 32, 64, 128, 256, 512])
    icns = write_icns()
    print(f"[icons] ico  {ico}")
    for path in pngs:
        print(f"[icons] png  {path}")
    if icns is not None:
        print(f"[icons] icns {icns}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
