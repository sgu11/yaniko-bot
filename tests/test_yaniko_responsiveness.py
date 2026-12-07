"""Observed regression contracts, synthetic inputs only; no external sends."""
import asyncio
import importlib.util
import io
import json
import socket
import struct
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from test_yaniko_discord_relay import relay, message, SETTINGS, BOT, USER, CHANNEL, SENDER

ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.logs = patch('builtins.print')
        self.logs_result = self.logs.start()
        self.addCleanup(self.logs.stop)

    async def test_fifo_bound_one_pending_per_sender_fast_path_and_fresh_history(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        clock = 0
        async def broker(query):
            calls.append(query)
            entered.set()
            if len(calls) == 1:
                await release.wait()
            return '첫 결과' if len(calls) == 1 else '다음 결과'
        app = relay.Relay(SETTINGS, broker=broker, fx=AsyncMock(), clock=lambda: clock)
        send = AsyncMock()
        active = asyncio.create_task(app.handle(message(id=1), BOT, send))
        await entered.wait()
        waiting = [asyncio.create_task(app.handle(message(f'<@{BOT}> 후속 {n}', id=n,
                    author=NS(id=USER+n, bot=False)), BOT, send)) for n in (2, 3, 4)]
        await asyncio.sleep(0)
        self.assertEqual(len(app.pending), 3)
        await app.handle(message(id=5, author=NS(id=USER+2, bot=False)), BOT, send)
        self.assertIn('이미', send.await_args.args[1])
        await app.handle(message(id=6, author=NS(id=USER+6, bot=False)), BOT, send)
        self.assertIn('꽉', send.await_args.args[1])
        send.reset_mock()
        await app.handle(message(f'<@{BOT}> /help', id=7), BOT, send)
        chunks = [call.args[1] for call in send.await_args_list]
        self.assertEqual(chunks, relay.reply_chunks(relay.help_text()))
        self.assertIn('/usage', '\n'.join(chunks))
        self.assertEqual(len(app.pending), 3)
        self.assertEqual(len(app.request_times), 1)
        clock = 91
        release.set()
        await asyncio.gather(active, *waiting)
        self.assertEqual(len(calls), 4)
        self.assertIn('첫 결과', calls[1])
        self.assertIn('후속 2', calls[2])
        self.assertFalse(app.inflight)
        self.assertFalse(app.pending)
        app.fx_fetch.assert_not_awaited()

    async def test_expiration_and_cancelled_waiter_release_capacity(self):
        app = relay.Relay(SETTINGS, broker=AsyncMock(return_value='답'))
        send, signal = AsyncMock(), AsyncMock()
        async with app.model_slot(USER):
            with patch.object(relay, 'QUEUE_TTL', .01):
                await app.handle(message(id=2), BOT, send, signal=signal)
            self.assertIn('120초', send.await_args.args[1])
            event = json.loads(next(call.args[0] for call in reversed(self.logs_result.call_args_list)
                                    if '"relay_turn"' in call.args[0]))
            self.assertGreater(event['wait_ms'], 0)
            self.assertTrue(app.inflight)
            self.assertFalse(app.pending)
            task = asyncio.create_task(app.handle(message(id=3), BOT, send))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(app.pending)
        self.assertFalse(app.inflight)
        self.assertEqual([c.args[0] for c in signal.await_args_list], ['queued', 'dequeued', 'rejected'])

    async def test_quiesce_keeps_accepted_pending_and_rejects_new_work(self):
        app = relay.Relay(SETTINGS, broker=AsyncMock(return_value='답'))
        send = AsyncMock()
        async with app.model_slot(USER):
            task = asyncio.create_task(app.handle(message(id=2), BOT, send))
            await asyncio.sleep(0)
            app.accepting = False
            await app.handle(message(id=3), BOT, send)
            self.assertIn('점검', send.await_args.args[1])
            self.assertEqual(app.health()['pending'], 1)
        await task
        self.assertFalse(app.inflight)
        self.assertEqual(app.completed, 1)

    async def test_cancelled_dequeue_reaction_hands_reserved_slot_to_next_waiter(self):
        app = relay.Relay(SETTINGS)
        queued, dequeued = asyncio.Event(), asyncio.Event()
        trace = []

        async def signal(phase):
            if phase == 'queued':
                queued.set()
                await asyncio.Future()
            dequeued.set()
            await asyncio.Future()

        async def turn(user, callback=None):
            async with app.model_slot(user, callback):
                trace.append(user)

        async with app.model_slot(USER):
            first = asyncio.create_task(turn(USER + 1, signal))
            await asyncio.wait_for(queued.wait(), 2)
            second = asyncio.create_task(turn(USER + 2))
            await asyncio.sleep(0)
            self.assertEqual(len(app.pending), 2)
        first.cancel()
        await asyncio.wait_for(dequeued.wait(), 2)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 2)
        self.assertEqual(trace, [USER + 2])
        self.assertFalse(app.inflight)
        self.assertFalse(app.pending)

    async def test_fast_external_concurrency_and_no_model_quota(self):
        release, both = asyncio.Event(), asyncio.Event()
        started = 0
        async def news(query):
            nonlocal started
            started += 1
            if started == 2:
                both.set()
            await release.wait()
            return {'ok': True, 'items': [], 'text': '기사'}
        app = relay.Relay(SETTINGS, news=news)
        send = AsyncMock()
        tasks = [asyncio.create_task(app.handle(message(f'<@{BOT}> /news 합성', id=n), BOT, send)) for n in (1, 2)]
        await both.wait()
        await app.handle(message(f'<@{BOT}> /news 합성', id=3), BOT, send)
        self.assertIn('두 건', send.await_args.args[1])
        self.assertEqual(len(app.request_times), 0)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(app.fast_active, 0)

    async def test_chunks_do_not_interleave_with_another_complete_answer(self):
        app = relay.Relay(SETTINGS)
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []
        async def send(channel, text):
            sent.append(text)
            if len(sent) == 1:
                entered.set()
                await release.wait()
        first = asyncio.create_task(app.send_answer(send, NS(), 'a'*3000))
        await entered.wait()
        second = asyncio.create_task(app.send_answer(send, NS(), 'b'))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(sent[-1], 'b')
        self.assertEqual(''.join(sent[:-1]), 'a'*3000)


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def test_reply_to_other_bot_or_channel_is_not_admitted(self):
        app = relay.Relay(SETTINGS)
        for reference in (NS(message_id=1, channel_id=CHANNEL+1, resolved=NS(author=NS(id=BOT))),
                          NS(message_id=1, channel_id=CHANNEL, resolved=NS(author=NS(id=BOT+1)))):
            self.assertIsNone(relay.approved_query(message('질문', mentions=[], reference=reference), SETTINGS, BOT, app.started_at))

class CapabilityTests(unittest.TestCase):
    def test_tool_metrics_use_execution_callbacks_and_do_not_emit_private_data(self):
        import time
        runner = module('metrics_runner', 'scripts/yaniko/discord-turn.py')
        output = io.BytesIO()
        turn = runner.TurnResult(output, 1, time.monotonic())
        turn.tool_started('private-id', 'memory', {'secret': 'private'})
        turn.tool_completed('private-id', 'memory', {'secret': 'private'}, 'private result')
        self.assertEqual(output.getvalue(), b'')
        turn.finish({'final_response': '합성 답변'}, 0)
        metrics = json.loads(output.getvalue().splitlines()[0])
        self.assertEqual(metrics['tool_calls_started'], 1)
        self.assertEqual(metrics['tool_calls_completed'], 1)
        self.assertIsInstance(metrics['tool_ms'], int)
        self.assertNotIn('private', output.getvalue().decode())

    def test_reaction_diagnostics_never_stringify_private_exception(self):
        exc = RuntimeError('PRIVATE MESSAGE')
        exc.status, exc.code = 400, 10014
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            relay.reaction_failure(exc, 'add', 'complete')
        self.assertEqual(json.loads(output.getvalue()), {'category': 'reaction_failed', 'operation': 'add', 'phase': 'complete', 'http_status': 400, 'discord_code': 10014})
        self.assertEqual(relay.SUCCESS_REACTION, '🤖')


class ControlTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Oracle Linux peer credential contract')
    async def test_only_root_can_quiesce_and_status_is_value_free(self):
        from unittest.mock import Mock
        for uid in (1000, 0):
            app = relay.Relay(SETTINGS)
            reader = asyncio.StreamReader()
            reader.feed_data(b'quiesce\n')
            reader.feed_eof()
            writer = Mock()
            writer.get_extra_info.return_value.getsockopt.return_value = struct.pack('3i', 100, uid, uid)
            writer.drain, writer.wait_closed = AsyncMock(), AsyncMock()
            await app.control(reader, writer)
            self.assertEqual(app.accepting, uid != 0)
            if uid:
                writer.write.assert_not_called()
            else:
                state = json.loads(writer.write.call_args.args[0])
                self.assertTrue(all(type(value) in (bool, int) for value in state.values()))

    def test_drained_includes_every_accepted_work_lane(self):
        admin = module('lab_admin', 'scripts/yaniko/discord-admin.py')
        app = relay.Relay(SETTINGS)
        app.accepting = False
        state = app.health()
        self.assertTrue(admin.drained(state))
        for key in ('accepting', 'inflight', 'pending', 'fast_active', 'peer_collecting'):
            with self.subTest(key=key):
                self.assertFalse(admin.drained(dict(state, **{key: 1})))


class ReplyChainTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_cross_channel_cycle_and_oversize_fail_closed(self):
        current = message('current', id=4, reference=NS(message_id=3,channel_id=CHANNEL))
        for source in (message('cycle',id=3,reference=NS(message_id=4,channel_id=CHANNEL)),
                       message('cross',id=3,reference=NS(message_id=2,channel_id=CHANNEL+1)),
                       message('long'*5000,id=3)):
            current.channel.fetch_message = AsyncMock(return_value=source)
            with self.assertRaises(relay.ReplyContextError):await relay.reply_history(current)
        current.channel.fetch_message = AsyncMock(side_effect=OSError('private'))
        with self.assertRaises(relay.ReplyContextError):await relay.reply_history(current)
        with self.assertRaises(relay.ReplyContextError):
            relay.Conversation().query('current',SENDER,reply_chain=[{'text':'x'*relay.MAX_QUERY}])

    async def test_text_and_image_delivery_reference_without_author_ping(self):
        import discord
        from test_yaniko_generated_image import fixture
        from unittest.mock import Mock
        import generated_image as g
        reference = discord.MessageReference(message_id=1,channel_id=CHANNEL,fail_if_not_exists=False)
        channel = NS(id=CHANNEL,guild=NS(me=object()),permissions_for=lambda _:NS(attach_files=True),send=AsyncMock())
        source = message(channel=channel,to_reference=Mock(return_value=reference))
        await relay.send_text(channel,'answer',reply_source=source)
        kwargs=channel.send.await_args.kwargs
        self.assertIs(kwargs['reference'],reference);self.assertFalse(kwargs['allowed_mentions'].replied_user)
        await g.send_image(channel,'image',fixture(),reply_source=source)
        kwargs=channel.send.await_args.kwargs
        self.assertIs(kwargs['reference'],reference);self.assertFalse(kwargs['allowed_mentions'].replied_user)
        self.assertTrue(kwargs['file'].fp.closed)
