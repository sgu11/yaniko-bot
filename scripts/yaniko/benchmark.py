"""Read-only benchmark commands served locally by the Discord relay."""
import unicodedata
from benchmark_data import DATA, FAST_DATA, ULTRAFAST_MEANS
from operator_cards import Card, Table, model_sort_key

OPTIONS = (
    ('/bench bot', '일반 대화·맥락·검색'),
    ('/bench ocr', '검증 OCR 텍스트 → 번역 JSON'),
    ('/bench fast', '일반·Fast 비교와 Sol Ultrafast 측정'),
    ('/bench gemini', 'Gemini 계열 대화·검색 및 OCR 번역'),
)
HELP = '벤치마크 조회 옵션\n' + '\n'.join(f'`{command}` — {label}' for command, label in OPTIONS)
QUALITY_NOTE = '성공 표본 기준. 품질은 첫 반복 점수(100점)다냐.'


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
            rows = []
            for entry in sorted(entries, key=lambda row: model_sort_key(row['model'])):
                ultrafast = f'{ULTRAFAST_MEANS[title]:.2f}초' if entry['model'] == 'gpt-6.2-sol' else '—'
                rows.append((entry['model'], f"{entry['normal']:.2f}초", f"{entry['fast']:.2f}초",
                             ultrafast, f"{entry['change']:+.2f}%"))
            sections.append(Table(title, ('모델', '일반', 'Fast', 'Ultrafast', 'Fast 변화'), tuple(rows)))
        return Card('일반 · Fast · Ultrafast 평균 완료 시간', tuple(sections),
                    '모두 low 요청. Fast 변화는 같은 모델의 일반 대비 변화율이다냐. '
                    'Sol 6.2 일반·Fast는 교차 측정, Ultrafast는 별도 측정이다냐. '
                    '대화·검색은 각 80회, 번역·이미지는 각 10회다냐.')
    note = QUALITY_NOTE
    if option == 'gemini':
        gemini = {section: [row for row in DATA[section]
                            if row['model'].rpartition('/')[2].startswith('gemini-')]
                  for section in ('bot', 'ocr')}
        sections = tuple(benchmark_section(section, entries) for section, entries in gemini.items())
        if any('planned' in row for entries in gemini.values() for row in entries):
            note = ('일부 측정은 중단됐다냐. 표본 수와 과제 구성이 달라 속도 순위 비교는 보류한다냐. '
                    '—는 측정값 또는 점수 없음이다냐.\n' + note)
    else:
        sections = (benchmark_section(option, DATA[option]),)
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


def benchmark_section(option, entries):
    rows = []
    for row in sorted(entries, key=lambda entry: model_sort_key(entry['model'])):
        rows.append((row['model'], f"{row['completed']}/{row['attempted']}",
                     *('—' if row[key] is None else f'{row[key]:.2f}초' for key in ('mean', 'p95')),
                     '—' if row['quality'] is None else f"{row['quality']:g}"))
    title = '일반 대화·맥락·검색' if option == 'bot' else '검증 OCR 텍스트 → 번역 JSON'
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
