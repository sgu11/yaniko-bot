"""Read-only benchmark commands served locally by the Discord relay."""
import unicodedata
from benchmark_data import DATA, FAST_DATA, LEGACY_GEMINI_BOT
from operator_cards import Card, Table, model_sort_key

OPTIONS = (
    ('/bench bot', '복합 질문·검색·분석 v2'),
    ('/bench ocr', '검증 OCR 텍스트 → 번역 JSON'),
    ('/bench fast', 'Sol 6.2 Fast·Ultrafast와 Astra 6.3 Fast 비교'),
    ('/bench gemini', 'Gemini 계열 대화·검색 및 OCR 번역'),
)
HELP = '벤치마크 조회 옵션\n' + '\n'.join(f'`{command}` — {label}' for command, label in OPTIONS)
QUALITY_NOTE = '성공 표본 기준. 품질은 첫 반복 점수(100점)다냐.'
BOT_NOTE = ('DeepSeek Fast·Ember·Helium 2026-12-19 · DeepSeek 2026-12-14 · Astra 2026-12-13\n'
            '혼합 자료 48과제 · low 요청. 시간은 완료 건, 품질은 실패를 포함한 전체 기준이다냐.')
BOT_TITLE = '복합 질문·검색·분석 v2'


def bench_card(query):
    parts = query.split()
    if not parts or parts[0] != '/bench':
        return None
    if len(parts) != 2 or parts[1] not in (*DATA, 'fast', 'gemini'):
        return Card('벤치마크 조회 옵션', (Table('', ('명령', '측정 항목'), OPTIONS),))
    option = parts[1]
    if option == 'fast':
        sections = []
        for title, entries in FAST_DATA.items():
            rows = tuple((r['profile'], r['returned'], f"{r['completed']}/{r['attempted']}",
                          f"{r['mean']:.2f}초", f"{r['p95']:.2f}초") for r in entries)
            sections.append(Table(title, ('요청 설정', '응답 등급', '완료/시도', '평균', 'p95'), rows))
        return Card('Fast · Ultrafast 응답 시간', tuple(sections),
                    '2026-12-13 · low 추론 · 완료한 과제 기준이다냐. Fast는 priority로 요청했다냐.\n'
                    '응답 등급은 API가 반환한 값이며 실제 처리 우선순위는 확인할 수 없다냐.')
    note = QUALITY_NOTE
    if option == 'gemini':
        gemini_ocr = [row for row in DATA['ocr'] if row['model'].rpartition('/')[2].startswith('gemini-')]
        sections = (benchmark_section('일반 대화·맥락·검색 v1', LEGACY_GEMINI_BOT),
                    benchmark_section('검증 OCR 텍스트 → 번역 JSON', gemini_ocr))
    elif option == 'bot':
        sections = (benchmark_section(BOT_TITLE, DATA['bot']),)
        note = BOT_NOTE
        for row in DATA['bot']:
            if row.get('retested'):
                note += f"\n{row['model']} {row['retested']}건은 재시험 점수와 시간을 반영했다냐."
    else:
        sections = (benchmark_section('검증 OCR 텍스트 → 번역 JSON', DATA[option]),)
    return Card('모델 벤치마크', sections, note)


def bench_reply(query):
    card = bench_card(query)
    if card is None:
        return None
    if not card.tables[0].title:
        return HELP
    sections = [section.title + '\n```\n' + table((section.headings, *section.rows)) + '\n```'
                for section in card.tables]
    if query.split()[1] == 'fast':
        sections.insert(0, card.title)
    return '\n'.join([*sections, card.note])


def benchmark_section(title, entries):
    rows = []
    for row in sorted(entries, key=lambda entry: model_sort_key(entry['model'])):
        rows.append((row['model'], f"{row['completed']}/{row['attempted']}",
                     *('—' if row[key] is None else f'{row[key]:.2f}초' for key in ('mean', 'p95')),
                     '—' if row['quality'] is None else f"{row['quality']:g}"))
    return Table(title, ('모델', '완료/시도', '평균', 'p95', '품질'), tuple(rows))


def table(rows):
    def width(value):
        return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in value)
    widths = [max(width(row[i]) for row in rows) for i in range(len(rows[0]))]
    border = '+-' + '+'.join('-' * size for size in widths) + '+'
    lines = [border]
    for row in rows:
        lines.append('| ' + '|'.join(value + ' ' * (size - width(value))
                                    for value, size in zip(row, widths)) + '|')
    lines.append(border)
    return '\n'.join(lines)
