"""Render bounded Discord tables and Pele diagrams in the host proxy."""
import base64
from io import BytesIO
from pathlib import Path
import re
import subprocess
import threading
import unicodedata

from data_chart import MAX_PNG

PELE_DIR = Path('/opt/yaniko-bot-pele')
TABLE_FONT_DIR = Path('/opt/yaniko-bot-discord-fonts')
_pele_slot = threading.Lock()
WIDTH = 1280
MAX_HEIGHT = 1800
NUMBER = re.compile(r'[+−-]?[0-9][0-9,.]*(?:\s?(?:%|bp|배|원|명|건))?\Z')
WRAP_PARTS = re.compile(r'\s+|[^\s·]+·?|·')


def _text(value, maximum, *, multiline=False, required=True):
    if (not isinstance(value, str) or len(value) > maximum
            or required and not value.strip()
            or any(unicodedata.category(char) in ('Cc', 'Cs')
                   and not (multiline and char in '\r\n\t') for char in value)):
        raise ValueError('invalid label')
    return value.strip()


def _png_result(raw, **metadata):
    if not raw.startswith(b'\x89PNG\r\n\x1a\n') or len(raw) > MAX_PNG:
        return {'ok': False, 'error_category': 'visualization_image_limit'}
    return {'ok': True, 'image': {'mime': 'image/png', 'b64': base64.b64encode(raw).decode('ascii')},
            **metadata}


def render_pele(args):
    try:
        if not isinstance(args, dict) or set(args) != {'source'}:
            raise ValueError()
        source = _text(args['source'], 12_000, multiline=True)
    except ValueError:
        return {'ok': False, 'error_category': 'visualization_arguments_invalid'}
    if not _pele_slot.acquire(blocking=False):
        return {'ok': False, 'error_category': 'visualization_busy'}
    try:
        result = subprocess.run(
            ['/usr/bin/node', '--max-old-space-size=72', '--permission',
             f'--allow-fs-read={PELE_DIR}/', '--allow-fs-read=/opt/yaniko-bot-discord-fonts/',
             '--allow-addons', str(PELE_DIR / 'render.mjs')],
            input=source.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=PELE_DIR, env={'LANG': 'C.UTF-8'}, timeout=8, check=False)
        if result.returncode:
            return {'ok': False, 'error_category': 'pele_source_or_layout_invalid'}
        return _png_result(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return {'ok': False, 'error_category': 'pele_unavailable'}
    finally:
        _pele_slot.release()


def _wrap(draw, text, font, width):
    lines = []
    for paragraph in text.replace('\t', ' ').splitlines() or ['']:
        line = ''
        space = ''
        for word in WRAP_PARTS.findall(paragraph):
            if word.isspace():
                space = ' ' if line else ''
                continue
            candidate = line + space + word
            space = ''
            if draw.textlength(candidate, font=font) <= width:
                line = candidate
                continue
            if line:
                lines.append(line)
            if draw.textlength(word, font=font) <= width:
                line = word
                continue
            line = ''
            for char in word:
                if line and draw.textlength(line + char, font=font) > width:
                    lines.append(line)
                    line = ''
                line += char
        lines.append(line)
    return lines


def render_table(args):
    try:
        if (not isinstance(args, dict) or set(args) - {'title', 'headers', 'rows', 'note'}
                or not {'title', 'headers', 'rows'} <= set(args)):
            raise ValueError()
        title = _text(args['title'], 120)
        note = _text(args.get('note', ''), 220, required=False)
        headers, rows = args['headers'], args['rows']
        if (not isinstance(headers, list) or not 1 <= len(headers) <= 6
                or not isinstance(rows, list) or not 1 <= len(rows) <= 20
                or any(not isinstance(row, list) or len(row) != len(headers) for row in rows)):
            raise ValueError()
        headers = [_text(header, 40) for header in headers]
        rows = [[_text(cell, 180, multiline=True, required=False) or '—' for cell in row] for row in rows]
    except ValueError:
        return {'ok': False, 'error_category': 'visualization_arguments_invalid'}
    try:
        return _draw_table(title, headers, rows, note)
    except (OSError, ValueError):
        return {'ok': False, 'error_category': 'table_render_failed'}


def _draw_table(title, headers, rows, note):
    from PIL import Image, ImageDraw, ImageFont

    # Pillow does not fall back to another font for missing glyphs.
    regular = ImageFont.truetype(TABLE_FONT_DIR / 'NotoSansCJKjp-Regular.otf', 27)
    heading = ImageFont.truetype(TABLE_FONT_DIR / 'NotoSansCJKjp-Bold.otf', 27)
    title_font = heading.font_variant(size=35)
    small = regular.font_variant(size=22)
    draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    margin, inset = 24, 12
    body_width = WIDTH - margin * 2
    title_lines = _wrap(draw, title, title_font, body_width)
    note_lines = _wrap(draw, note, small, body_width) if note else []
    columns = list(zip(*rows))
    numeric = [
        any(cell != '—' for cell in column)
        and all(cell == '—' or NUMBER.fullmatch(cell) for cell in column)
        for column in columns
    ]
    preferred = [
        min(body_width * .55, max(125, 2 * inset + max(
            draw.textlength(header, font=heading),
            *(draw.textlength(line, font=regular) for cell in column for line in cell.splitlines()),
        ))) for header, column in zip(headers, columns)
    ]
    minimum = min(125, body_width // len(headers))
    demand = [width - minimum + 1 for width in preferred]
    extra = body_width - minimum * len(headers)
    widths = [minimum + int(extra * weight / sum(demand)) for weight in demand]
    widths[-1] += body_width - sum(widths)

    layout = []
    for index, row in enumerate([headers, *rows]):
        font = heading if index == 0 else regular
        cells = [_wrap(draw, cell, font, width - 2 * inset) for cell, width in zip(row, widths)]
        layout.append((cells, 18 + 32 * max(map(len, cells))))
    table_top = margin + 42 * len(title_lines) + 14
    height = table_top + sum(box_height for _, box_height in layout) + margin
    if note:
        height += 12 + 28 * len(note_lines)
    if height > MAX_HEIGHT:
        return {'ok': False, 'error_category': 'table_too_tall'}

    image = Image.new('RGB', (WIDTH, height), '#FFFFFF')
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(title_lines):
        draw.text((margin, margin + index * 42), line, font=title_font, fill='#10243B', anchor='lt')
    y = table_top
    for index, (cells, box_height) in enumerate(layout):
        background = '#213C5A' if index == 0 else '#F0F5FA' if index % 2 else '#FFFFFF'
        ink, font = ('#FFFFFF', heading) if index == 0 else ('#142A43', regular)
        draw.rectangle((margin, y, WIDTH - margin - 1, y + box_height - 1), fill=background)
        x = margin
        for lines, width, right in zip(cells, widths, numeric):
            if x != margin:
                draw.line((x, y, x, y + box_height - 1), fill='#55708C' if index == 0 else '#D7E2ED')
            for line_index, line in enumerate(lines):
                left = x + width - inset if right else x + inset
                draw.text((left, y + 10 + line_index * 32), line, font=font, fill=ink,
                          anchor='rt' if right else 'lt')
            x += width
        y += box_height
    for index, line in enumerate(note_lines):
        draw.text((margin, y + 12 + index * 28), line, font=small, fill='#41566D', anchor='lt')
    with BytesIO() as buffer:
        image.save(buffer, 'PNG')
        return _png_result(buffer.getvalue(), count=len(rows), width=WIDTH, height=height)
