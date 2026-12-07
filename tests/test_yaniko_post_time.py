"""Regression coverage for X-relative dates across the Discord turn boundary."""
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import time
import unittest

import test_yaniko_discord_relay as relay_tests
import test_yaniko_discord_turn as runner_tests
import test_yaniko_discord_worker as worker_tests


BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'convert_time_plugin', BASE / 'config/yaniko/bundled-plugins/convert-time/__init__.py')
convert_time = importlib.util.module_from_spec(spec)
spec.loader.exec_module(convert_time)
relay, runner, worker = relay_tests.relay, runner_tests.runner, worker_tests.w
FIRST_URL = 'https://x.com/thsottiaux/status/2127647342405054646'
SECOND_URL = 'https://x.com/thsottiaux/status/2127987172976529572'


def post_time(url, local_time):
    return convert_time.convert({
        'post_url': url, 'source_timezone': 'America/Los_Angeles',
        'day_offset': 1, 'local_time': local_time,
    })


class PostTimeTests(unittest.TestCase):
    def test_each_announcement_uses_its_own_pacific_date(self):
        first, second = post_time(FIRST_URL, '16:00'), post_time(SECOND_URL, 'EOD')
        self.assertEqual(first['post_time']['posted_local'], '2026-11-30T22:13:50-08:00')
        self.assertEqual(first['candidates'], ['2026-12-02T09:00:00+09:00'])
        self.assertEqual(second['post_time']['local_date'], '2026-12-02')
        self.assertEqual(second['candidates'], ['2026-12-03T17:00:00+09:00'])

    def test_absolute_dst_conversion_and_invalid_relative_shapes(self):
        absolute = convert_time.convert({
            'datetime': '2026-11-01T01:30:00', 'source_timezone': 'America/Los_Angeles',
        })
        self.assertEqual(absolute['candidates'], ['2026-11-01T17:30:00+09:00', '2026-11-01T18:30:00+09:00'])
        self.assertFalse(post_time(FIRST_URL, '25:00')['ok'])
        self.assertFalse(post_time('https://example.com/status/2127647342405054646', '16:00')['ok'])

    def test_tool_receipt_crosses_worker_and_survives_next_day_followup(self):
        result = post_time(FIRST_URL, '16:00')
        output = io.BytesIO()
        turn = runner.TurnResult(output, 1, time.monotonic())
        turn.tool_started('test', 'convert_time', {})
        turn.tool_completed('test', 'convert_time', {}, json.dumps(result))
        turn.finish({'final_response': '12월 2일 오전 9시경'}, 0)
        event = worker.decode_event(output.getvalue().splitlines()[-1], 1)
        event.pop('type')
        relay.validate_answer(event)
        self.assertEqual(event['post_times'], [result['post_time']])

        conversation = relay.Conversation()
        sender = relay_tests.SENDER
        conversation.remember('티보 리셋 언제야?', event['text'], sender, post_times=event['post_times'])
        later = datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
        prompt = conversation.query('그럼 리셋 됐어?', sender, received_at=later)
        current, pairs = runner.split_conversation_history(prompt)
        self.assertEqual(len(pairs), 2)
        self.assertIn(FIRST_URL, current)
        self.assertIn('2026-12-02T09:00:00+09:00', current)
        self.assertIn('원글이 게시된 당시', runner.turn_policy(SimpleNamespace(), current, None))
        unrelated = conversation.query('서울 날씨는 어때?', sender, received_at=later)
        self.assertNotIn(runner.prompt_modules.POST_TIME_MARKER, unrelated)

    def test_followup_omits_source_urls_by_default(self):
        text = '첫 예고는 12월 2일 오전 9시경이고 다음 마감은 12월 3일 17시 전입니다.'
        draft = f'{text}\n\n[원문]({FIRST_URL})\n[원문]({SECOND_URL})'
        urls = (FIRST_URL, SECOND_URL)
        self.assertEqual(relay.omit_repeated_source_links(draft, '두 일정 알려줘', urls), text)
        self.assertEqual(relay.omit_repeated_source_links(draft, '원문 링크도 줘', urls), draft)

    def test_named_reset_uses_x_and_time_policy_without_an_x_keyword(self):
        conversation = relay.Conversation()
        prompt = conversation.query('코덱스 리셋 한다는 거 언제쯤이야?', relay_tests.SENDER)
        policy = runner.turn_policy(SimpleNamespace(), prompt, None)
        self.assertIn('x_account_timeline', policy)
        self.assertIn('day_offset', policy)
        self.assertIn('원글 링크는 사용자가 요청한 경우에만', policy)
        self.assertIn('조회 과정과 상투적인 확인 한계 설명은 생략', policy)
        self.assertTrue(runner.is_x_turn('티보 리셋 언제야?'))
        self.assertFalse(runner.is_x_turn('공유기 리셋하고 싶어'))
