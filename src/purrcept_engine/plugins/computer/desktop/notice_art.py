"""用 Pillow 绘制 Windows 接管提示与角色光标，不读取或修改桌面画面。

提示和停止按钮使用独立图层，只有按钮参与命中测试。先按逻辑尺寸排版，
再按目标屏幕的 DPI 采样，避免 Windows 二次拉伸文字和透明边缘。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont

_ZOOM = 3


@dataclass(frozen=True)
class Palette:
    """对应 frontend/src/editorial.css 的纸面、文字、描边、强调色与危险操作色。"""

    paper: str
    ink: str
    muted: str
    line: str
    accent: str
    danger: str
    shadow: str


# 细线取 --line-strong 在纸面上的合成色，避免透明描边直接透出底层应用。
DAY = Palette("#ffffff", "#16171a", "#7c7870", "#dadadb", "#fa5d2e", "#e11d48", "#14120e28")
NIGHT = Palette("#17191e", "#f3f0e8", "#8b877f", "#3a3c3f", "#ff7a50", "#fb7185", "#00000070")


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont:
    """优先使用系统中文字体，精简版系统仍可显示英文快捷键。"""
    folder = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for name in ("msyhbd.ttc", "segoeuib.ttf") if bold else ("msyh.ttc", "segoeui.ttf"):
        if (folder / name).is_file():
            return ImageFont.truetype(str(folder / name), size * _ZOOM)
    raise OSError("未找到可用的桌面提示字体。")


def _label(text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    """窗口名来自外部进程，清除换行并限制宽度，不能挤掉停止按钮。"""
    text = " ".join(text[:128].split())
    if font.getlength("…") > width * _ZOOM:
        return ""
    if font.getlength(text) <= width * _ZOOM:
        return text
    while text and font.getlength(text + "…") > width * _ZOOM:
        text = text[:-1]
    return text + "…"


def _resize(image: Image.Image, scale: float) -> Image.Image:
    return image.resize(
        (round(image.width * scale / _ZOOM), round(image.height * scale / _ZOOM)),
        Image.Resampling.LANCZOS,
    )


def _brand_mark(draw: ImageDraw.ImageDraw, palette: Palette) -> None:
    """按 WebUI 的 BrandMark 轮廓绘制猫头，32 像素坐标下采样曲线即可保留耳尖。"""
    z = _ZOOM
    outline = (
        (5, 15),
        (5, 5),
        (13, 10),
        (16, 9.8),
        (19, 10),
        (27, 5),
        (27, 15),
        (28.1, 17.4),
        (28.4, 20),
        (27.7, 22.6),
        (26, 25),
        (23.3, 27),
        (20, 28.3),
        (16, 28.75),
        (12, 28.3),
        (8.7, 27),
        (6, 25),
        (4.3, 22.6),
        (3.6, 20),
        (3.9, 17.4),
    )
    draw.polygon([((20 + x) * z, (18 + y) * z) for x, y in outline], fill=palette.ink)
    for x in (31, 41):
        draw.rounded_rectangle(
            ((x - 1.25) * z, 32.75 * z, (x + 1.25) * z, 39.25 * z), 1.25 * z, fill=palette.paper
        )


def banner(
    name: str, app: str, scale: float, available: int, palette: Palette = DAY
) -> tuple[Image.Image, Image.Image]:
    """生成居中的前台提示条及右侧独立停止按钮，窄屏优先保留操作提示。"""
    z = _ZOOM
    font, sub = _font(15, bold=True), _font(12)
    width = min(414, int(available / scale) - 20)
    if width < 304:
        raise OSError("目标显示器过窄，无法完整呈现停止提示。")
    card = Image.new("RGBA", (width * z, 74 * z))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((10 * z, 10 * z, (width - 10) * z, 67 * z), 17 * z, fill=palette.shadow)
    card = card.filter(ImageFilter.GaussianBlur(4 * z))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle(
        (8 * z, 6 * z, (width - 8) * z, 64 * z),
        18 * z,
        fill=palette.paper,
        outline=palette.line,
        width=z,
    )
    _brand_mark(draw, palette)

    # 保留完整的操作和快捷键，长角色名与应用名分别按剩余宽度省略。
    key = width - 133
    room = key - 60 - 10
    action = "正在操作电脑"
    actor = _label(name, font, room - round(font.getlength(" " + action) / z))
    draw.text(
        (60 * z, 24 * z), f"{actor} {action}".strip(), font=font, fill=palette.ink, anchor="lm"
    )
    draw.ellipse((61 * z, 44 * z, 67 * z, 50 * z), fill=palette.accent)
    draw.text(
        (73 * z, 46 * z),
        _label(app or "前台控制", sub, room - 13),
        font=sub,
        fill=palette.muted,
        anchor="lm",
    )
    draw.rounded_rectangle(
        (key * z, 24 * z, (key + 37) * z, 46 * z), 6 * z, outline=palette.line, width=z
    )
    draw.text(((key + 18.5) * z, 34 * z), "Esc", font=sub, fill=palette.muted, anchor="mm")

    button = Image.new("RGBA", (69 * z, 34 * z))
    draw = ImageDraw.Draw(button)
    draw.rounded_rectangle(
        (0, 0, 69 * z - 1, 34 * z - 1), 11 * z, fill=palette.paper, outline=palette.line, width=z
    )
    draw.rounded_rectangle((12 * z, 13 * z, 20 * z, 21 * z), 1.5 * z, fill=palette.danger)
    draw.text((42 * z, 16 * z), "停止", font=_font(13, bold=True), fill=palette.danger, anchor="mm")
    return _resize(card, scale), _resize(button, scale)


def pointer(name: str, scale: float, palette: Palette = DAY) -> Image.Image:
    """绘制点击穿透的橙色箭头与纸面角色标签，尖端位于左上角。"""
    z = _ZOOM
    font = _font(12, bold=True)
    label = _label(name, font, 124)
    width = 38 + round(font.getlength(label) / z)
    image = Image.new("RGBA", (width * z, 48 * z))
    draw = ImageDraw.Draw(image)
    shape = [(z, z), (22 * z, 14 * z), (12 * z, 16 * z), (8 * z, 25 * z), (z, z)]
    draw.polygon(shape, fill=palette.accent)
    draw.line(shape, fill=palette.paper, width=2 * z, joint="curve")
    draw.rounded_rectangle(
        (16 * z, 21 * z, (width - 1) * z, 46 * z),
        9 * z,
        fill=palette.paper,
        outline=palette.accent,
        width=z,
    )
    draw.text((26 * z, 33 * z), label, font=font, fill=palette.ink, anchor="lm")
    return _resize(image, scale)


def border(length: int, scale: float, palette: Palette = DAY) -> Image.Image:
    """一条渐隐边缘可经镜像和旋转覆盖四边，避免创建整屏位图。"""
    height = max(6, round(12 * scale))
    strip = Image.new("RGBA", (length, height))
    draw = ImageDraw.Draw(strip)
    accent = ImageColor.getrgb(palette.accent)
    for y in range(height):
        alpha = 255 if y < 3 * scale else round(100 * (1 - y / height) ** 2)
        draw.line((0, y, length - 1, y), fill=(*accent, alpha))
    return strip
