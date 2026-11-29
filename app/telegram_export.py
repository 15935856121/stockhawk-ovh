"""Render the share-only data as a PNG with no source-message metadata."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .i18n import T, get_lang, relang
from .telegram_message import ShareCard

WIDTH = 820
LEFT, RIGHT = 48, WIDTH - 48
INK = "#1b2440"
SUBTLE = "#4b5d77"
ACCENT = "#23559c"
PALE = "#e8f1ff"
RULE = "#d8e2f0"
FONT_PAIRS = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
     "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2, 2),
    ("/System/Library/Fonts/Hiragino Sans GB.ttc",
     "/System/Library/Fonts/Hiragino Sans GB.ttc", 0, 1),
)


@lru_cache(maxsize=1)
def _font_pair():
    for regular, bold, regular_index, bold_index in FONT_PAIRS:
        if Path(regular).is_file() and Path(bold).is_file():
            return (regular, regular_index), (bold, bold_index)
    raise OSError("No supported CJK font installed")


def _font(size, bold=False):
    path, index = _font_pair()[int(bold)]
    return ImageFont.truetype(path, size, index=index)


@lru_cache(maxsize=1)
def _logo():
    with Image.open(Path(__file__).parent / "static/brand/stockhawk-icon-192.png") as image:
        return image.convert("RGBA").resize((48, 48), Image.Resampling.LANCZOS)


def _wrap(text, font, width, limit):
    text = " ".join(relang(text, get_lang()).split())[:1200]
    lines = []
    while text and len(lines) < limit:
        end = 1
        while end < len(text) and font.getlength(text[:end + 1]) <= width:
            end += 1
        space = text.rfind(" ", 0, end)
        if end < len(text) and space >= end * 0.65:
            end = space
        lines.append(text[:end].rstrip(" ·"))
        text = text[end:].lstrip()
        if text.startswith("· "):
            text = text[2:]
    if text and lines:
        line = lines[-1]
        while line and font.getlength(line + "…") > width:
            line = line[:-1]
        lines[-1] = line.rstrip() + "…"
    return lines


def _draw_lines(draw, x, y, lines, font, color, step):
    for index, line in enumerate(lines):
        draw.text((x, y + index * step), line, font=font, fill=color, anchor="lt")


def render_png(card: ShareCard) -> bytes:
    title_font, value_font, label_font = _font(48, True), _font(33), _font(28, True)
    title = _wrap(card.title, title_font, RIGHT - LEFT, 2)
    value_x = LEFT + 202
    rows = [(_wrap(label, label_font, 190, 2), _wrap(value, value_font, RIGHT - value_x, 3))
            for label, value in card.fields if value]
    row_heights = [max(len(labels) * 39, len(values) * 44) + 30 for labels, values in rows]
    body_y = 140 + len(title) * 63
    body_end = body_y + sum(row_heights)
    height = body_end + 48
    image = Image.new("RGB", (WIDTH, height), "#f2f6fb")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((16, 16, WIDTH - 16, height - 16), radius=30, fill="#ffffff", outline=RULE, width=2)
    draw.rounded_rectangle((26, 26, WIDTH - 26, body_y - 14), radius=23, fill=PALE)
    logo = _logo()
    image.paste(logo, (LEFT, 49), logo)
    draw.text((LEFT + 60, 59), "StockHawk", font=_font(28, True), fill=ACCENT, anchor="lt")
    badge = T("脱敏测试样例") if card.sample else T("脱敏分享")
    draw.text((RIGHT, 61), badge, font=_font(24), fill=ACCENT, anchor="rt")
    _draw_lines(draw, LEFT, 111, title, title_font, INK, 63)

    y = body_y
    for (labels, values), row_height in zip(rows, row_heights):
        _draw_lines(draw, LEFT, y + 16, labels, label_font, SUBTLE, 39)
        _draw_lines(draw, value_x, y + 14, values, value_font, INK, 44)
        y += row_height
        if y < body_end:
            draw.line((LEFT, y, RIGHT, y), fill=RULE, width=1)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
