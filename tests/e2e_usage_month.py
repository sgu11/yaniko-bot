"""Synthetic ledger-to-Discord formatting check for KST calendar months."""
import importlib.util
import json
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

root = Path(__file__).resolve().parents[1]
installed = '--installed' in sys.argv
helpers = Path('/usr/local/libexec/yaniko-bot-discord') if installed else root / 'scripts/yaniko'
sys.path.insert(0, str(helpers))
import usage_ledger
source = Path('/usr/local/libexec/yaniko-bot-discord-relay') if installed else helpers / 'discord-relay.py'
from importlib.machinery import SourceFileLoader
spec = importlib.util.spec_from_file_location('relay', source, loader=SourceFileLoader('relay', str(source)))
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)
kst = timezone(timedelta(hours=9))
with tempfile.TemporaryDirectory() as directory:
    rows = []
    def row(when, model):
        rows.append(json.dumps(dict(ts=int(when.timestamp()), model=model, input=100, cached=0, output=10, origin='discord'))+'\n')
    row(datetime(2026, 9, 30, 23, 59, 59, tzinfo=kst), 'previous-month')
    row(datetime(2026, 10, 1, tzinfo=kst), 'gpt-6-luna')
    row(datetime(2026, 10, 31, 23, 59, 59, tzinfo=kst), 'gpt-6-luna')
    row(datetime(2026, 11, 1, tzinfo=kst), 'next-month')
    Path(directory, 'usage-202609.jsonl').write_text(''.join(rows))
    result = usage_ledger.read_ledger(directory, datetime(2026, 10, 15, tzinfo=kst))
    assert set(result['totals']) == {'gpt-6-luna'}
    assert result['totals']['gpt-6-luna']['requests'] == 2
    message = relay.format_usage(result['totals'], {'rate':1400})
    assert len(message.splitlines()) == 1 and message.startswith('gpt-6-luna:')
    assert not usage_ledger.read_ledger(directory, datetime(2026, 12, 15, tzinfo=kst))['totals']
    row(datetime(2027, 1, 1, tzinfo=kst), 'january')
    row(datetime(2026, 12, 31, 23, 59, 59, tzinfo=kst), 'december')
    Path(directory, 'usage-202612.jsonl').write_text(''.join(rows[-2:]))
    assert set(usage_ledger.read_ledger(directory, datetime(2026, 12, 15, tzinfo=kst))['totals']) == {'december'}
    assert set(usage_ledger.read_ledger(directory, datetime(2027, 1, 15, tzinfo=kst))['totals']) == {'january'}
    row(datetime(2028, 2, 29, 23, 59, 59, tzinfo=kst), 'leap-day')
    row(datetime(2028, 3, 1, tzinfo=kst), 'march')
    Path(directory, 'usage-202802.jsonl').write_text(''.join(rows[-2:]))
    assert set(usage_ledger.read_ledger(directory, datetime(2028, 2, 15, tzinfo=kst))['totals']) == {'leap-day'}
print(json.dumps({'ok': True, 'installed': installed, 'month_boundaries': True, 'only_used_models': True, 'year_rollover': True, 'leap_year': True}))
