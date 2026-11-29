"""Render a StockHawk notification as a real Telegram photo."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .i18n import T, get_lang, relang
from .telegram_message import TelegramCard

WIDTH = 820
LEFT, RIGHT = 48, WIDTH - 48
COLORS = {
    "stock": ("#eaf2ff", "#174baa", "#dbe9ff"),
    "order": ("#edf1fe", "#364a9b", "#dbe2fb"),
    "paid": ("#e8f6ef", "#11644e", "#d3eee1"),
    "delivered": ("#eaf5fa", "#155778", "#d8edf5"),
    "system": ("#fff4e6", "#80501a", "#fbe8ca"),
    "sold": ("#eef1f5", "#49576b", "#e3e7ec"),
}
INK = "#182238"
MUTED = "#506079"
LINE = "#dbe3ed"
FONT_PAIRS = (
    (Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
     Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"), 2, 2),
    (Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
     Path("/System/Library/Fonts/Hiragino Sans GB.ttc"), 0, 1),
    (Path("/System/Library/Fonts/STHeiti Light.ttc"),
     Path("/System/Library/Fonts/STHeiti Medium.ttc"), 0, 0),
)


@lru_cache(maxsize=1)
def _font_pair():
    for regular, bold, regular_index, bold_index in FONT_PAIRS:
        if regular.is_file() and bold.is_file():
            return (str(regular), regular_index), (str(bold), bold_index)
    raise OSError("No supported CJK font installed")


def _font(size, bold=False):
    path, index = _font_pair()[int(bold)]
    return ImageFont.truetype(path, size=size, index=index)


@lru_cache(maxsize=1)
def _logo():
    with Image.open(Path(__file__).parent / "static/brand/stockhawk-icon-192.png") as file:
        return file.convert("RGBA").resize((50, 50), Image.Resampling.LANCZOS)


def _wrap(text, font, width, limit):
    text = relang(text, get_lang()).replace("\t", " ").strip()[:2400]
    lines = []
    while text and len(lines) < limit:
        start, newline, rest = text.partition("\n")
        if font.getlength(start) <= width:
            lines.append(start)
            text = rest.strip() if newline else ""
            continue
        end = 1
        while end < len(start) and font.getlength(start[:end + 1]) <= width:
            end += 1
        space = start.rfind(" ", 0, end)
        if space >= end * 0.7:
            end = space
        lines.append(text[:end].rstrip())
        text = text[end:].lstrip()
    if text and lines:
        line = lines[-1]
        while line and font.getlength(line + "…") > width:
            line = line[:-1]
        lines[-1] = line.rstrip() + "…"
    return lines


def _draw_lines(draw, x, y, lines, font, color, step):
    for line in lines:
        draw.text((x, y), line, font=font, fill=color, anchor="lt")
        y += step
    return y


def render(card: TelegramCard, category: str, *, sold_at: str = "") -> bytes:
    background, accent, tint = COLORS["sold" if sold_at else category if category in COLORS else "system"]
    title_font, value_font, label_font, small_font = _font(49, True), _font(31), _font(28, True), _font(24)
    body_width = RIGHT - LEFT
    value_x = LEFT + 216
    title = _wrap(card.title, title_font, body_width, 3)
    rows = []
    for label, value in card.fields:
        if value:
            rows.append((_wrap(label, label_font, 190, 2), _wrap(value, value_font, RIGHT - value_x, 4)))
    notes = _wrap("\n".join(relang(note, get_lang()) for note in card.notes if note), value_font, body_width - 36, 12)
    footer_text = [relang(card.context, get_lang())] if card.context else []
    if sold_at:
        footer_text.append(T("售罄时间：{0}", sold_at))
    footer = _wrap("\n".join(footer_text), small_font, body_width, 4)

    body_y = 137 + 63 * len(title)
    row_heights = [max(len(labels) * 39, len(values) * 43) + 26 for labels, values in rows]
    notes_height = len(notes) * 43 + 34 if notes else 0
    footer_height = len(footer) * 35 + 30 if footer else 0
    height = body_y + sum(row_heights) + notes_height + footer_height + 51
    image = Image.new("RGB", (WIDTH, height), background)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((18, 18, WIDTH - 18, height - 18), radius=32, fill="#ffffff", outline=LINE, width=2)
    draw.rounded_rectangle((28, 28, WIDTH - 28, body_y - 12), radius=25, fill=tint)
    logo = _logo()
    image.paste(logo, (LEFT, 52), logo)
    draw.text((LEFT + 62, 62), "StockHawk", font=_font(27, True), fill=accent, anchor="lt")
    _draw_lines(draw, LEFT, 114, title, title_font, INK, 63)

    y = body_y + 7
    for (labels, values), row_height in zip(rows, row_heights):
        _draw_lines(draw, LEFT, y + 13, labels, label_font, MUTED, 39)
        _draw_lines(draw, value_x, y + 12, values, value_font, MUTED if sold_at else INK, 43)
        if sold_at:
            for i, value in enumerate(values):
                line_y = y + 28 + i * 43
                draw.line((value_x, line_y, value_x + value_font.getlength(value), line_y), fill=MUTED, width=2)
        y += row_height
        draw.line((LEFT, y, RIGHT, y), fill=LINE, width=1)
    if notes:
        draw.rounded_rectangle((LEFT, y + 11, RIGHT, y + notes_height), radius=14, fill=background)
        _draw_lines(draw, LEFT + 18, y + 26, notes, value_font, INK, 43)
        y += notes_height
    if footer:
        _draw_lines(draw, LEFT, y + 24, footer, small_font, accent, 35)

    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
