"""Bounded human-initiated peer exchanges; all external sends are stubbed."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import stat
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from test_yaniko_discord_relay import relay, message, TOKEN, USER, CHANNEL, GUILD, BOT

PEER = USER + 40
INVITATION = 10001


class PeerConfigTests(unittest.TestCase):
    def test_peer_file_rejects_writable_foreign_or_malformed_settings(self):
        with tempfile.TemporaryFile(mode='w+') as stream:
            stream.write(str(PEER)+'\n');stream.flush()
            for owner, mode in ((0, 0o644), (1000, 0o644), (0, 0o666)):
                stream.seek(0)
                info=NS(st_mode=stat.S_IFREG | mode, st_uid=owner, st_size=18)
                with patch.object(relay.os, 'open', return_value=os.dup(stream.fileno())), \
                     patch.object(relay.os, 'fstat', return_value=info):
                    if owner == 0 and mode == 0o644:
                        self.assertEqual(relay.read_peer_id(), PEER)
                    else:
                        with self.assertRaises(relay.CredentialError):relay.read_peer_id()
        for value in (' 12345678901234567', '12345678901234567\n\n', '0'*17):
            with self.assertRaises(relay.CredentialError):relay.parse_discord_id(value)


class PeerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sleeper = patch.object(relay.asyncio, "sleep", new_callable=AsyncMock)
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.now = 10
        self.settings = relay.Settings(TOKEN, USER, CHANNEL, GUILD, peer_bot_id=PEER)
        self.broker = AsyncMock(return_value='완료')
        self.app = relay.Relay(self.settings, broker=self.broker, clock=lambda: self.now)
        self.sent_at = datetime.now(timezone.utc)
        self.send = AsyncMock(return_value=NS(id=INVITATION, created_at=self.sent_at))

    async def invite(self, question='소개', **changes):
        await self.app.handle(message(f'<@{BOT}> /peer {question}', **changes), BOT, self.send)

    def response(self, **changes):
        values = dict(id=20001, author=NS(id=PEER, bot=True, display_name='합성 봇'),
                      reference=NS(message_id=INVITATION), mentions=[],
                      created_at=self.sent_at + timedelta(seconds=1))
        values.update(changes)
        return message('나는 합성 봇이며 차분한 말투로 정보를 정리한다.', **values)

    async def test_two_replies_are_charged_before_io_and_never_remention(self):
        await self.invite()
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.kwargs, {'peer_id': PEER})
        self.broker.assert_not_awaited()
        async def answer(query):
            self.assertIn(self.app.peer_response_count, (1, 2))
            await self.app.handle(self.response(id=20002), BOT, self.send)
            return '저장 완료'
        self.broker.side_effect = answer
        await self.app.handle(self.response(), BOT, self.send)
        await self.app.handle(self.response(), BOT, self.send)
        await self.app.handle(self.response(id=20003), BOT, self.send)
        await self.app.handle(self.response(id=20004), BOT, self.send)
        self.assertEqual(self.broker.await_count, 2)
        self.assertEqual(self.send.await_count, 3)
        self.assertIsNone(self.app.peer_exchange)
        self.assertTrue(self.app.peer_cooling_down())
        self.assertEqual(self.send.await_args.kwargs, {})
        self.assertIn('target=user', self.broker.await_args.args[0])
        self.assertIn(str(PEER), self.broker.await_args.args[0])

    async def test_unrelated_authors_channels_references_and_webhooks_are_denied(self):
        await self.invite()
        for change in ({'author': NS(id=PEER+1, bot=True)}, {'author': NS(id=BOT, bot=True)},
                       {'guild': None}, {'guild': NS(id=GUILD+1)}, {'webhook_id': 1},
                       {'channel': NS(id=CHANNEL+1)}, {'reference': None},
                       {'reference': NS(message_id=INVITATION+1)}, {'attachments': [object()]},
                       {'created_at': self.sent_at - timedelta(seconds=1)}):
            with self.subTest(change=change):
                await self.app.handle(self.response(**change), BOT, self.send)
                self.assertIsNotNone(self.app.active_peer())
        self.broker.assert_not_awaited()

    async def test_only_invitation_thread_is_accepted_without_mention(self):
        await self.invite()
        thread = NS(id=INVITATION, parent_id=CHANNEL, guild=NS(id=GUILD))
        self.assertTrue(self.app.peer_thread_allowed(thread))
        wrong = NS(id=INVITATION+1, parent_id=CHANNEL, guild=NS(id=GUILD))
        await self.app.handle(self.response(channel=wrong, reference=None), BOT, self.send)
        self.broker.assert_not_awaited()
        await self.app.handle(self.response(channel=thread, reference=None), BOT, self.send)
        self.broker.assert_awaited_once()
        self.assertTrue(self.app.peer_thread_allowed(thread))
        await self.app.handle(self.response(id=20002, channel=thread, reference=None), BOT, self.send)
        self.assertFalse(self.app.peer_thread_allowed(thread))

    async def test_cooldown_is_three_minutes_after_second_reply_not_before_model(self):
        await self.invite()
        await self.app.handle(self.response(), BOT, self.send)
        async def slow(query):
            self.now += 30
            return '두 번째 완료'
        self.broker.side_effect = slow
        await self.app.handle(self.response(id=20002), BOT, self.send)
        deadline=self.now+180
        self.assertEqual(self.app.peer_cooldown_until, deadline)
        await self.invite('취소', id=3)
        await self.invite(id=4)
        self.assertIsNone(self.app.peer_exchange)
        self.now=deadline-1
        await self.invite(id=5)
        self.assertIsNone(self.app.peer_exchange)
        self.now=deadline
        await self.invite(id=6)
        self.assertIsNotNone(self.app.peer_exchange)
        self.assertEqual(self.app.peer_response_count, 0)

    async def test_new_human_request_does_not_reset_bot_response_counter(self):
        await self.invite()
        await self.app.handle(self.response(), BOT, self.send)
        await self.invite('취소', id=2)
        await self.invite(id=3)
        self.assertEqual(self.app.peer_response_count, 1)
        await self.app.handle(self.response(id=20002), BOT, self.send)
        self.assertTrue(self.app.peer_cooling_down())

    async def test_thread_scope_answers_ordinary_chat_but_rejects_other_parent(self):
        thread = NS(id=CHANNEL+99, parent_id=CHANNEL, guild=NS(id=GUILD))
        with patch.object(relay, 'safe_log'):
            await self.app.handle(message(channel=thread), BOT, self.send)
        self.broker.assert_awaited_once()
        self.send.assert_awaited_once()
        await self.invite(channel=NS(id=CHANNEL+99, parent_id=CHANNEL+1, guild=NS(id=GUILD)))
        self.assertIsNone(self.app.peer_exchange)

    async def test_expiry_cancel_restart_and_no_unsolicited_peer_response(self):
        await self.app.handle(self.response(), BOT, self.send)
        self.broker.assert_not_awaited()
        await self.invite()
        self.now += 120
        await self.app.handle(self.response(), BOT, self.send)
        self.assertIsNone(self.app.peer_exchange)
        await self.invite(id=2)
        await self.invite('취소', id=3)
        self.assertIsNone(self.app.peer_exchange)
        fresh = relay.Relay(self.settings, broker=self.broker)
        await fresh.handle(self.response(), BOT, self.send)
        self.broker.assert_not_awaited()

    async def test_failure_notifies_and_keeps_remaining_response_slot(self):
        await self.invite()
        self.broker.side_effect = RuntimeError('synthetic failure')
        with patch.object(relay, 'safe_log'):
            await self.app.handle(self.response(), BOT, self.send)
            self.assertIsNotNone(self.app.peer_exchange)
            self.assertIn('저장 완료는 아직 확인하지 못했다냐', self.send.await_args.args[1])
            await self.app.handle(self.response(id=20002), BOT, self.send)
        self.assertIsNone(self.app.peer_exchange)
        self.assertEqual(self.broker.await_count, 2)
        self.assertEqual(self.send.await_count, 3)

    async def test_split_title_and_body_are_collected_once(self):
        await self.invite()
        first = self.response(content='합성 소개 제목')
        async def collect(delay):
            self.assertEqual(delay, relay.PEER_COLLECT_SECONDS)
            await self.app.handle(self.response(id=20002, content='합성 소개 본문'), BOT, self.send)
        self.sleep.side_effect = collect
        await self.app.handle(first, BOT, self.send)
        self.broker.assert_awaited_once()
        query = self.broker.await_args.args[0]
        self.assertIn('합성 소개 제목', query)
        self.assertIn('합성 소개 본문', query)
        self.assertEqual(self.app.peer_response_count, 1)

    async def test_model_retry_retains_followup_arriving_during_processing(self):
        await self.invite()
        calls = 0
        async def broker(query):
            nonlocal calls
            calls += 1
            if calls == 1:
                await self.app.handle(self.response(id=20002, content='추가 본문'), BOT, self.send)
                raise relay.BrokerError('model_failed')
            return '확인했다냐'
        self.broker.side_effect = broker
        await self.app.handle(self.response(), BOT, self.send)
        self.assertEqual(calls, 3)
        self.assertIn('추가 본문', self.broker.await_args.args[0])
        self.assertEqual(self.app.peer_response_count, 2)
        self.assertTrue(self.app.peer_cooling_down())

    async def test_retry_is_bounded_and_does_not_retry_permanent_or_send_errors(self):
        for category, status, expected in [('model_failed', None, 2),
                ('model_http_failed', 429, 2), ('model_http_failed', 503, 2),
                ('model_http_failed', 401, 1), ('busy', None, 1)]:
            self.broker.reset_mock()
            self.broker.side_effect = relay.BrokerError(category, status)
            with self.assertRaises(relay.BrokerError):
                await self.app.model_reply('합성 질문')
            self.assertEqual(self.broker.await_count, expected)
        self.broker.reset_mock();self.broker.side_effect = None
        await self.invite()
        self.send.reset_mock();self.send.side_effect = RuntimeError('uncertain send')
        await self.app.handle(self.response(), BOT, self.send)
        self.broker.assert_awaited_once()
        self.send.assert_awaited_once()

    async def test_buffer_bounds_and_duplicates_during_collection(self):
        await self.invite()
        async def collect(delay):
            for i in range(12):
                await self.app.handle(self.response(id=21000+i, content='합성'+str(i)), BOT, self.send)
            await self.app.handle(self.response(id=21000, content='중복'), BOT, self.send)
            self.assertEqual(len(self.app.peer_pending), relay.PEER_MAX_PARTS)
        self.sleep.side_effect = collect
        await self.app.handle(self.response(), BOT, self.send)
        self.broker.assert_awaited_once()
        self.assertNotIn('중복', self.broker.await_args.args[0])
        self.assertFalse(self.app.peer_pending)

    async def test_cancel_during_collection_drops_buffer(self):
        await self.invite()
        async def cancel(delay):
            await self.invite('취소', id=9)
        self.sleep.side_effect = cancel
        await self.app.handle(self.response(), BOT, self.send)
        self.broker.assert_not_awaited()
        self.assertFalse(self.app.peer_pending)
        self.assertFalse(self.app.inflight)

    async def test_cancel_during_last_model_attempt_suppresses_reply(self):
        await self.invite()
        await self.app.handle(self.response(), BOT, self.send)
        async def cancel(query):
            await self.invite('취소', id=9)
            return '취소 뒤 결과'
        self.broker.side_effect = cancel
        await self.app.handle(self.response(id=20002), BOT, self.send)
        self.assertEqual(self.send.await_count, 3)
        self.assertNotIn('취소 뒤 결과', self.send.await_args.args[1])
        self.assertTrue(self.app.peer_cooling_down())

    async def test_only_humans_can_invite_and_one_window_at_a_time(self):
        await self.invite(author=NS(id=PEER, bot=True))
        self.send.assert_not_awaited()
        await self.invite(author=NS(id=USER+1, bot=False))
        original = self.app.peer_exchange
        self.assertIsNotNone(original)
        await self.invite(id=2)
        self.assertIs(self.app.peer_exchange, original)
        self.assertEqual(sum(bool(call.kwargs.get('peer_id')) for call in self.send.await_args_list), 1)

    async def test_pending_invitation_is_exclusive_and_cancel_cannot_resurrect_it(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def deliver(channel, text, *, peer_id=None):
            if peer_id:
                started.set()
                await release.wait()
                return NS(id=INVITATION, created_at=self.sent_at)

        self.send.side_effect = deliver
        first = asyncio.create_task(self.invite(id=11))
        await asyncio.wait_for(started.wait(), 2)
        overlapping = asyncio.create_task(self.invite(id=12))
        cancel = asyncio.create_task(self.invite('취소', id=13))
        await asyncio.wait_for(self.app.peer_invitation.wait(), 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, overlapping, cancel), 2)
        self.assertIsNone(self.app.peer_exchange)
        self.assertEqual(sum(bool(call.kwargs.get('peer_id')) for call in self.send.await_args_list), 1)
        await self.invite(id=14)
        self.assertIsNotNone(self.app.peer_exchange)

    async def test_peer_cannot_bypass_existing_hourly_limit(self):
        await self.invite()
        self.app.request_times.extend([self.now]*relay.MAX_PER_HOUR)
        await self.app.handle(self.response(), BOT, self.send)
        self.broker.assert_not_awaited()
        self.assertIsNone(self.app.peer_exchange)

    async def test_invitation_size_and_send_failure_fail_closed(self):
        await self.invite('😀'*600)
        self.assertLess(len(self.send.await_args.args[1].encode('utf-16-le'))//2, 1900)
        self.app.peer_exchange = None
        self.send.side_effect = RuntimeError('uncertain delivery')
        with patch.object(relay, 'safe_log'):
            await self.invite(id=2)
        self.assertIsNone(self.app.peer_exchange)
        self.assertFalse(self.app.inflight)


if __name__ == '__main__':
    unittest.main()
