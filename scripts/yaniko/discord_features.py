"""Private, channel-scoped Discord selections and verified public research."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

STATE_DIRECTORY = 'yaniko-bot-discord-features'
MAINTENANCE_LIMIT = 32
MAINTENANCE_TTL = 24 * 3600
NOTE_LIMIT = 12
VERSION_LIMIT = 5
BODY_LIMIT = 64000
AUTOMATIC_TTL = 7 * 86400
CONTINUATION = re.compile(
    r'(?:(?:아까|방금|지난\s*번|이전|직전)\s*(?:그\s*)?)?'
    r'(?P<topic>조사(?:\s*노트)?|비교|조회|시황|가격)\s*(?:결과\s*)?(?:를?\s*)?'
    r'(?:이어서|다시|최신으로|업데이트)'
    r'(?:\s*(?:이어|갱신|조회|확인|알려|보여|비교|업데이트|해|줘|주세요))*[?!.]*', re.I)



class DiscordFeatures:
    def __init__(self, directory):
        self.path = Path(directory) / 'features.sqlite3'
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS maintenance_queue (
                    message INTEGER PRIMARY KEY, channel INTEGER NOT NULL,
                    stack INTEGER NOT NULL, queued_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS characters (
                    scope TEXT PRIMARY KEY, persona TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS research (
                    scope TEXT NOT NULL, note TEXT NOT NULL, revision INTEGER NOT NULL,
                    operation TEXT NOT NULL, saved_at INTEGER NOT NULL, snapshot TEXT NOT NULL,
                    PRIMARY KEY(scope, note, revision), UNIQUE(scope, operation)
                );
                CREATE TABLE IF NOT EXISTS research_auto (
                    scope TEXT NOT NULL, note TEXT NOT NULL, reader TEXT NOT NULL, revision INTEGER NOT NULL,
                    operation TEXT NOT NULL, saved_at INTEGER NOT NULL, snapshot TEXT NOT NULL,
                    PRIMARY KEY(scope, note, revision), UNIQUE(scope, operation)
                );
                CREATE INDEX IF NOT EXISTS research_reader ON research_auto(scope, reader, saved_at);
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def defer_question(self, stack, channel, message):
        """Only Discord references survive a gateway restart, never question text."""
        with closing(self.connect()) as db, db:
            now = int(time.time())
            db.execute('DELETE FROM maintenance_queue WHERE queued_at < ?', (now - MAINTENANCE_TTL,))
            if db.execute('SELECT 1 FROM maintenance_queue WHERE message=?', (message,)).fetchone():
                return False
            if db.execute('SELECT count(*) FROM maintenance_queue WHERE stack=?', (stack,)).fetchone()[0] >= MAINTENANCE_LIMIT:
                raise ValueError('maintenance queue full')
            db.execute('INSERT INTO maintenance_queue VALUES (?, ?, ?, ?)', (message, channel, stack, now))
            return True

    def deferred_questions(self):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM maintenance_queue WHERE queued_at < ?', (int(time.time()) - MAINTENANCE_TTL,))
            return db.execute('SELECT stack, channel, message FROM maintenance_queue ORDER BY message').fetchall()

    def finish_question(self, message):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM maintenance_queue WHERE message=?', (message,))

    def character(self, scope):
        with closing(self.connect()) as db:
            row = db.execute('SELECT persona FROM characters WHERE scope=?', (scope,)).fetchone()
        return row[0] if row else 'yaniko'

    def set_character(self, scope, persona):
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO characters VALUES (?, ?)', (scope, persona))

    @staticmethod
    def reader(scope, author):
        return hashlib.sha256(f'{scope}/{author}'.encode()).hexdigest()

    def notes(self, scope, author=None):
        with closing(self.connect()) as db:
            legacy = db.execute(
                'SELECT r.note, r.revision, r.snapshot, r.saved_at FROM research r WHERE r.scope=? '
                'AND r.revision=(SELECT MAX(revision) FROM research WHERE scope=r.scope AND note=r.note)',
                (scope,)).fetchall()
            automatic = db.execute(
                'SELECT r.note, r.revision, r.snapshot, r.saved_at FROM research_auto r '
                'WHERE r.scope=? AND r.reader=? AND r.saved_at>? '
                'AND r.revision=(SELECT MAX(revision) FROM research_auto WHERE scope=r.scope AND note=r.note)',  (scope, self.reader(scope, author),
                                                       int(time.time()) - AUTOMATIC_TTL)).fetchall()
        return [(note, rev, note_labels(json.loads(snapshot)))
                for note, rev, snapshot, _ in sorted(legacy + automatic, key=lambda row: row[3], reverse=True)]

    def get(self, scope, note, revision=None, *, author=None):
        with closing(self.connect()) as db:
            row = db.execute(
                'SELECT revision, snapshot FROM research_auto WHERE scope=? AND note=? AND reader=? '
                'AND (SELECT MAX(saved_at) FROM research_auto WHERE scope=? AND note=?)>? '
                'AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1',
                (scope, note, self.reader(scope, author), scope, note, int(time.time()) - AUTOMATIC_TTL,
                 revision, revision)).fetchone()
            if row is None:
                row = db.execute(
                    'SELECT revision, snapshot FROM research WHERE scope=? AND note=? '
                    'AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1',
                    (scope, note, revision, revision)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def latest(self, scope, author, topic):
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT r.note, r.revision, r.snapshot FROM research_auto r '
                'WHERE r.scope=? AND r.reader=? AND r.saved_at>? '
                'AND r.revision=(SELECT MAX(revision) FROM research_auto WHERE scope=r.scope AND note=r.note) '
                'ORDER BY r.saved_at DESC, r.rowid DESC',
                (scope, self.reader(scope, author), int(time.time()) - AUTOMATIC_TTL)).fetchall()
        kinds = {'시황': {'market_indices'}, '가격': {'market_assets', 'market_stock', None},
                 '비교': {'market_indices', None}}.get(topic)
        for note, revision, body in rows:
            snapshot = json.loads(body)
            if kinds is None or snapshot['plan'].get('kind') in kinds:
                return note, revision, snapshot
        return None

    def save(self, scope, operation, snapshot, note=None, *, author):
        body = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))
        if len(body.encode()) > BODY_LIMIT:
            raise ValueError('research snapshot too large')
        reader, now = self.reader(scope, author), int(time.time())
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if note is None:
                key = {k: v for k, v in snapshot['plan'].items() if k != 'router_ids'}
                identity = json.dumps(key, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                note = hashlib.sha256(f'{scope}/{reader}/{identity}'.encode()).hexdigest()[:10]
            elif db.execute('SELECT 1 FROM research WHERE scope=? AND note=?', (scope, note)).fetchone():
                return self.revise_legacy(db, scope, str(operation), body, note, now)

            previous = db.execute('SELECT note, revision FROM research_auto WHERE scope=? AND operation=?',
                                  (scope, str(operation))).fetchone()
            if previous:
                return previous
            latest = db.execute('SELECT MAX(revision) FROM research_auto WHERE scope=? AND note=? AND reader=?',
                                (scope, note, reader)).fetchone()[0]
            revision = (latest or 0) + 1
            db.execute('INSERT INTO research_auto VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (scope, note, reader, revision, str(operation), now, body))
            db.execute('DELETE FROM research_auto WHERE scope=? AND note=? AND revision<=?',
                       (scope, note, revision - VERSION_LIMIT))
            expired = db.execute('SELECT scope, note FROM research_auto GROUP BY scope, note HAVING MAX(saved_at)<=?',
                                 (now - AUTOMATIC_TTL,)).fetchall()
            excess = db.execute(
                'SELECT scope, note FROM research_auto WHERE scope=? GROUP BY scope,note '
                'ORDER BY MAX(saved_at) DESC, MAX(rowid) DESC LIMIT -1 OFFSET ?', (scope, NOTE_LIMIT)).fetchall()
            db.executemany('DELETE FROM research_auto WHERE scope=? AND note=?', expired + excess)
        return note, revision

    @staticmethod
    def revise_legacy(db, scope, operation, body, note, now):
        previous = db.execute('SELECT note, revision FROM research WHERE scope=? AND operation=?',
                              (scope, operation)).fetchone()
        if previous:
            return previous
        latest, = db.execute('SELECT MAX(revision) FROM research WHERE scope=? AND note=?', (scope, note)).fetchone()
        revision = latest + 1
        db.execute('INSERT INTO research VALUES (?, ?, ?, ?, ?, ?)', (scope, note, revision, operation, now, body))
        db.execute('DELETE FROM research WHERE scope=? AND note=? AND revision<=?', (scope, note, revision - VERSION_LIMIT))
        return note, revision

    def forget(self, scope, note):
        with closing(self.connect()) as db, db:
            automatic = db.execute('DELETE FROM research_auto WHERE scope=? AND note=?', (scope, note)).rowcount
            legacy = db.execute('DELETE FROM research WHERE scope=? AND note=?', (scope, note)).rowcount
            return automatic + legacy > 0


def comparison_snapshot(facts):
    if facts and 'research_observations' in facts:
        facts = facts['research_observations']
    if not facts or facts.get('kind') != 'model_catalog' or not facts.get('models'):
        return None
    plan = facts.get('research_plan')
    return {'plan': plan, 'observations': {k: v for k, v in facts.items() if k != 'research_plan'}} if plan else None


def public_snapshot(plan, observations, display, observed_at):
    return {'plan': plan, 'observations': observations, 'display': display[:6400],
            'observed_at': observed_at.isoformat(timespec='seconds')}


def note_labels(snapshot):
    plan = snapshot['plan']
    return plan.get('models') or [plan['label']]


def note_summary(snapshot):
    if 'display' in snapshot:
        return f"자료 기록 시각 · {snapshot['observed_at']}\n" + snapshot['display']
    facts = snapshot['observations']
    plan = snapshot['plan']
    rows = {row['matched_id']: row for row in facts.get('models', [])}
    lines = []
    for identifier in plan['models']:
        row = rows.get(identifier, {})
        router, dev = row.get('openrouter', {}), row.get('models_dev', {})
        fields = {}
        version = router.get('catalog_version') or dev.get('release_date')
        if version:
            fields['버전·출시'] = version
        price = router.get('usd_per_million_tokens', {})
        offers = []
        unit = 'USD/100만 토큰, 입력/출력'
        if {'prompt', 'completion'} <= price.keys():
            offers.append(f"OpenRouter ${price['prompt']}/${price['completion']}")
        for offer in dev.get('provider_offers', [])[:2]:
            rate = offer['usd_per_million_tokens']
            if {'input', 'output'} <= rate.keys():
                offers.append(f"models.dev {offer['provider']} ${rate['input']}/${rate['output']}")
        if offers:
            fields['요금'] = ', '.join(offers) + f' ({unit})'
        if extra := router.get('other_pricing_as_published'):
            label = ', '.join(f'{key}={rate}' for key, rate in list(extra.items())[:3])
            suffix = f' 외 {len(extra) - 3}개' if len(extra) > 3 else ''
            fields['요금'] = fields.get('요금', '토큰 단가 미확인') + f' · OpenRouter 별도 요금 (원단위) {label}{suffix}'
        context = router.get('limits', {}).get('context') or dev.get('limits', {}).get('context')
        if context:
            fields['컨텍스트'] = f'{context:,}'
        aa = router.get('artificial_analysis', {})
        metric = plan.get('metric') or 'intelligence_index'
        if metric in aa:
            fields['벤치마크'] = f'AA {metric} {aa[metric]}'
        elif aa or router.get('design_arena') or dev.get('publisher_reported_benchmarks'):
            fields['벤치마크'] = '일부 확인'
        expected = ('버전·출시', '요금', '컨텍스트') + (('벤치마크',) if plan['benchmark'] else ())
        lines.append(f"`{identifier}` · " + ' · '.join(
            f'{name} {fields.get(name, "미확인")}' for name in expected))
    for source, observed in facts.get('catalogs', {}).items():
        lines.append(f'[{source.split("/")[2]}]({source}) · {observed}')
    for source in facts.get('unavailable_catalogs', []):
        lines.append(f'[{source.split("/")[2]}]({source}) · 조회 실패')
    return '\n'.join(lines)
