"""MLB's official schedule feed projected onto a requested Korean calendar day."""
from datetime import date, datetime, time, timedelta
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')
ET = ZoneInfo('America/New_York')
ENDPOINT = 'https://statsapi.mlb.com/api/v1/schedule'
SOURCE = 'https://www.mlb.com/scores'
DAY = r'오늘|어제|내일|[0-9]{4}-[0-9]{2}-[0-9]{2}'
REQUEST = re.compile(rf'(?:({DAY})\s+MLB|MLB\s+({DAY}))\s+(?:경기\s*)?(일정|결과)', re.I)
TEAM = re.compile(r"[\w .’'-]{1,60}")
STATE_LABELS = {
    'Scheduled': '예정', 'Pre-Game': '경기 전', 'Warmup': '워밍업',
    'In Progress': '진행 중', 'Manager Challenge': '진행 중', 'Game Over': '종료 처리 중',
    'Final': '종료', 'Completed Early': '조기 종료',
    'Postponed': '연기', 'Cancelled': '취소', 'Suspended': '중단',
    'Delayed': '지연', 'Delayed Start': '시작 지연',
}
FINAL = {'Final', 'Completed Early'}


def positive_int(value, maximum):
    return type(value) is int and 1 <= value <= maximum


def game_data(game, game_day):
    stamp = datetime.fromisoformat(game['gameDate'])
    if stamp.tzinfo is None or game['officialDate'] != game_day or not positive_int(game['gamePk'], 10**9):
        raise ValueError('game_identity')
    number = game['gameNumber']
    if not positive_int(number, 3):
        raise ValueError('game_number')
    status = game['status']
    if status.get('startTimeTBD') is not False:
        raise ValueError('unknown_start_time')
    state = status['detailedState'].split(':', 1)[0]
    label = STATE_LABELS.get(state)
    if label is None:
        raise ValueError('game_status')
    row = {'id': game['gamePk'], 'game_number': number, 'official_date': game_day,
           'start_kst': stamp.astimezone(KST).isoformat(timespec='minutes'), 'status': label,
           'finished': state in FINAL and status['abstractGameState'] == 'Final'}
    team_ids = set()
    for side in ('away', 'home'):
        entry = game['teams'][side]
        team = entry['team']
        if not positive_int(team['id'], 10**6) or team['id'] in team_ids or not TEAM.fullmatch(team['name']):
            raise ValueError('team_identity')
        team_ids.add(team['id'])
        row[side] = team['name']
        if row['finished']:
            score = entry['score']
            if type(score) is not int or not 0 <= score <= 100:
                raise ValueError('final_score')
            row[side + '_score'] = score
    if state in FINAL and not row['finished']:
        raise ValueError('final_state')
    return row


def select_games(value, day, start_date, end_date):
    result, dates, ids = [], set(), set()
    if (type(value.get('totalGames')) is not int or not 0 <= value['totalGames'] <= 64
            or not isinstance(value.get('dates'), list) or len(value['dates']) > 2):
        raise ValueError('feed_shape')
    for entry in value['dates']:
        official = entry['date']
        games = entry['games']
        if (official in dates or not start_date <= official <= end_date or not isinstance(games, list)
                or type(entry.get('totalGames')) is not int or len(games) != entry['totalGames']
                or len(games) + len(ids) > 64):
            raise ValueError('feed_date')
        dates.add(official)
        for game in games:
            row = game_data(game, official)
            if row['id'] in ids:
                raise ValueError('duplicate_game')
            ids.add(row['id'])
            if date.fromisoformat(row['start_kst'][:10]) == day:
                result.append(row)
    if len(ids) != value['totalGames']:
        raise ValueError('feed_coverage')
    return sorted(result, key=lambda item: (item['start_kst'], item['game_number'], item['id']))


async def lookup(day_before, day_after, kind, *, now, get_json):
    text = day_before or day_after
    local_day = now.astimezone(KST).date()
    offset = {'어제': -1, '오늘': 0, '내일': 1}.get(text)
    day = date.fromisoformat(text) if offset is None else local_day + timedelta(days=offset)
    start = datetime.combine(day, time.min, KST)
    start_date = start.astimezone(ET).date().isoformat()
    end_date = (start + timedelta(days=1) - timedelta(microseconds=1)).astimezone(ET).date().isoformat()
    value = await get_json(ENDPOINT + '?' + urlencode({'sportId': 1, 'startDate': start_date, 'endDate': end_date}))
    if value is None:
        return None
    all_games = select_games(value, day, start_date, end_date)
    games = [row for row in all_games if kind == '일정' or row['finished']]
    label = f'{day.isoformat()} 한국 시각 기준 MLB 경기 {kind}'
    lines = []
    for row in games:
        matchup = f"{row['away']} @ {row['home']}"
        if kind == '결과':
            matchup = f"{row['away']} {row['away_score']}–{row['home_score']} {row['home']}"
        number = f" · {row['game_number']}차전" if row['game_number'] > 1 else ''
        lines.append(f"- {row['start_kst'][11:16]} {matchup} · {row['status']}{number}")
    if not lines:
        reply = f'{label}에 등록된 경기가 없다냐.' if not all_games else f'{label}에서 종료가 확인된 경기는 아직 없다냐.'
    else:
        reply = f'{label}이다냐.\n\n' + '\n'.join(lines)
    return ({'source': SOURCE, 'date_kst': day.isoformat(), 'kind': kind, 'games': games,
             'total_games_kst': len(all_games)}, reply)
