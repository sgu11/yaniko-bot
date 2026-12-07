"""Bounded Pillow cards for locally computed Discord command results."""
from dataclasses import dataclass
from functools import lru_cache
import io
import threading

WIDTH = 1056
PAD = 36
ROW_HEIGHT = 36
MAX_HEIGHT = 4000
MAX_BYTES = 2 * 1024 * 1024
_RENDER_LOCK = threading.Lock()


@dataclass(frozen=True)
class Table:
    title: str
    headings: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Card:
    title: str
    tables: tuple[Table, ...]
    note: str = ''


def model_sort_key(model):
    return model.rpartition('/')[2].casefold(), model.casefold(), model


def render_card(card):
    with _RENDER_LOCK:
        return _render_cached(card)


@lru_cache(maxsize=16)
def _render_cached(card):
    from PIL import Image, ImageDraw, ImageFont
    from stock_chart import BOLD_FONT_PATH, FONT_PATH

    title_font = ImageFont.truetype(BOLD_FONT_PATH, 37)
    header_font = ImageFont.truetype(BOLD_FONT_PATH, 21)
    body_font = ImageFont.truetype(FONT_PATH, 21)
    note_font = ImageFont.truetype(FONT_PATH, 18)
    notes = []
    for paragraph in card.note.splitlines():
        line = ''
        for word in paragraph.split():
            candidate = f'{line} {word}' if line else word
            if line and note_font.getlength(candidate) > WIDTH - 2 * PAD:
                notes.append(line)
                line = word
            else:
                line = candidate
        if line:
            notes.append(line)
    height = 112 + sum(15 + ROW_HEIGHT * (len(t.rows) + 1) + (38 if t.title else 0)
                       for t in card.tables) + (28 + 26 * len(notes) if notes else 4)
    if not card.tables or height > MAX_HEIGHT:
        raise ValueError('operator card size rejected')
    image = Image.new('RGB', (WIDTH, height), '#F0F4F8')
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 88), fill='#183749')
    draw.text((PAD, 44), card.title, font=title_font, fill='#FFFFFF', anchor='lm')
    y = 108
    for table in card.tables:
        if table.title:
            draw.text((PAD, y + 15), table.title, font=header_font, fill='#183749', anchor='lm')
            y += 38
        groups = tuple(zip(table.headings, *table.rows, strict=True))
        widths = [int(max(max(draw.textlength(cell, font=body_font),
                              draw.textlength(cell, font=header_font)) for cell in group)) + 34
                  for group in groups]
        remaining = WIDTH - 2 * PAD - sum(widths)
        if remaining < 0:
            raise ValueError('operator card columns too wide')
        share, extra = divmod(remaining, len(widths))
        widths = [width + share + (index < extra) for index, width in enumerate(widths)]
        for row_number, row in enumerate((table.headings, *table.rows)):
            header = row_number == 0
            fill = '#D6E5EB' if header else ('#FFFFFF' if row_number % 2 else '#E8F0F5')
            draw.rectangle((PAD, y, WIDTH - PAD, y + ROW_HEIGHT - 1), fill=fill)
            x = PAD
            for column, (cell, width) in enumerate(zip(row, widths, strict=True)):
                right = len(widths) > 2 and column > 0
                draw.text((x + width - 16 if right else x + 16, y + ROW_HEIGHT // 2), cell,
                          font=header_font if header else body_font, fill='#173344',
                          anchor='rm' if right else 'lm')
                x += width
            y += ROW_HEIGHT
        y += 15
    for line in notes:
        draw.text((PAD, y + 13), line, font=note_font, fill='#425C6D', anchor='lm')
        y += 26
    with io.BytesIO() as output:
        image.save(output, format='PNG')
        png = output.getvalue()
    if len(png) > MAX_BYTES:
        raise ValueError('operator card payload too large')
    return png
