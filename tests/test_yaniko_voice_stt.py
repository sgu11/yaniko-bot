import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/yaniko'))
import voice_stt as stt
from test_yaniko_discord_relay import relay, SETTINGS, message, BOT, CHANNEL

FILE = '00000000-0000-4000-8000-000000000001'
JOB = '00000000-0000-4000-8000-000000000002'


def audio(**changes):
    values = dict(content_type='audio/ogg', size=100, duration=3.0,
                  url='https://cdn.discordapp.com/attachments/1/2/voice.ogg?ex=synthetic')
    values.update(changes)
    return NS(**values)


class MetadataTests(unittest.TestCase):
    def test_readonly_systemd_credential_copy(self):
        import os
        import stat
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / 'soniox-key'
            p.write_text('synthetic-soniox-key')
            with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': temp}), \
                 patch.object(stt.os, 'fstat', return_value=NS(st_mode=stat.S_IFREG | 0o440,
                              st_uid=0, st_gid=0, st_size=p.stat().st_size)), \
                 patch.object(stt.os, 'fstatvfs', return_value=NS(f_flag=os.ST_RDONLY)):
                self.assertEqual(stt.read_key(), 'synthetic-soniox-key')
                with patch.object(stt.os, 'fstatvfs', return_value=NS(f_flag=0)):
                    with self.assertRaises(stt.SttError):
                        stt.read_key()

    def test_audio_bounds_and_destination(self):
        self.assertIsNotNone(stt.audio_attachment(NS(attachments=[audio()])))
        for change in ({'size': stt.MAX_BYTES + 1}, {'duration': 301}, {'duration': float('nan')},
                       {'url': 'https://evil.invalid/file'}, {'content_type': 'text/plain'}):
            self.assertIsNone(stt.audio_attachment(NS(attachments=[audio(**change)])))
        self.assertIsNone(stt.audio_attachment(NS(attachments=[audio(), audio()])))

class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.adapter = stt.SonioxStt(self.temp.name, key_reader=lambda: 'synthetic',
                                    config_reader=lambda: {'model': stt.MODEL, 'language_hints': ['ko'],
                                                           'language_hints_strict': True})

    def record(self, **changes):
        record = dict(reference='discord-stt-' + 'a' * 32, created=time.time() - 7200,
                      file=FILE, transcription=JOB, upload_started=True, create_started=True)
        record.update(changes)
        p = Path(self.temp.name) / (record['reference'] + '.json')
        self.adapter.save(p, record)
        return p

    async def test_success_returns_before_cleanup_and_records_no_content(self):
        async def request(method, route, **kwargs):
            if route == '/files': return {'id': FILE}
            if route == '/transcriptions':
                self.assertEqual(kwargs['json']['language_hints'], ['ko'])
                return {'id': JOB}
            if route.endswith('/transcript'): return {'text': '합성 전사 결과'}
            return {'status': 'completed', 'audio_duration_ms': 3000}
        self.adapter.request = AsyncMock(side_effect=request)
        text = await self.adapter.transcribe_audio(b'OggSsynthetic')
        self.assertEqual(text, '합성 전사 결과')
        self.assertFalse(any(call.args[0] == 'DELETE' for call in self.adapter.request.call_args_list))
        pending = list(Path(self.temp.name).glob('*.json'))
        self.assertEqual(len(pending), 1)
        self.assertNotIn('합성', pending[0].read_text())
        self.assertEqual(pending[0].stat().st_mode & 0o777, 0o600)
        self.adapter.request = AsyncMock(return_value={})
        self.assertEqual(await self.adapter.cleanup_once(), 0)
        self.assertEqual([c.args for c in self.adapter.request.call_args_list],
                         [('DELETE', '/transcriptions/' + JOB), ('DELETE', '/files/' + FILE)])
        self.assertFalse(pending[0].exists())

    async def test_failed_delete_survives_restart(self):
        p = self.record()
        self.adapter.request = AsyncMock(side_effect=stt.SttError())
        self.assertEqual(await self.adapter.cleanup_once(), 1)
        self.assertTrue(p.exists())
        restarted = stt.SonioxStt(self.temp.name)
        restarted.request = AsyncMock(return_value={})
        self.assertEqual(await restarted.cleanup_once(), 0)
        self.assertFalse(p.exists())

    async def test_uncertain_upload_only_deletes_matching_reference(self):
        p = self.record(file=None, transcription=None, create_started=False)
        reference = p.stem
        self.adapter.request = AsyncMock(side_effect=[
            {'files': [{'id': FILE, 'filename': reference + '.audio'},
                       {'id': JOB, 'filename': 'unrelated.audio'}], 'next_page_cursor': None}, {}])
        self.assertEqual(await self.adapter.cleanup_once(), 0)
        self.assertEqual(self.adapter.request.call_args_list[-1].args, ('DELETE', '/files/' + FILE))
        self.assertEqual(self.adapter.request.call_count, 2)

    async def test_active_operation_never_cleaned(self):
        p = self.record()
        self.adapter.active.add(p.name)
        self.adapter.request = AsyncMock()
        self.assertEqual(await self.adapter.cleanup_once(), 0)
        self.adapter.request.assert_not_awaited()
        self.assertTrue(p.exists())

    async def test_cancelled_poll_leaves_cleanup_receipt(self):
        self.adapter.request = AsyncMock(side_effect=[{'id': FILE}, {'id': JOB}, asyncio.CancelledError()])
        with self.assertRaises(asyncio.CancelledError):
            await self.adapter.transcribe_audio(b'OggSsynthetic')
        self.assertEqual(len(list(Path(self.temp.name).glob('*.json'))), 1)
        self.assertFalse(self.adapter.active)
        self.assertTrue(self.adapter.wakeup.is_set())


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        gate = patch.object(relay, 'STT_CHANNEL_ID', CHANNEL)
        gate.start()
        self.addCleanup(gate.stop)

    async def test_transcript_never_invokes_hermes_or_history(self):
        broker, transcribe, send = AsyncMock(), AsyncMock(return_value='전사문 그대로'), AsyncMock()
        app = relay.Relay(SETTINGS, broker=broker, stt=transcribe)
        msg = message('', attachments=[audio()], mentions=[])
        await app.handle(msg, BOT, send)
        transcribe.assert_awaited_once()
        broker.assert_not_awaited()
        self.assertFalse(app.conversation.turns)
        self.assertFalse(app.sent_context)
        self.assertEqual(send.call_args.args[1], '🎙️ **사용자:** 전사문 그대로')
        self.assertIs(send.call_args.kwargs['stt_source'], msg)
        await app.handle(msg, BOT, send)
        self.assertEqual(transcribe.await_count, 1)

    async def test_transcript_send_uses_source_reply_and_restricted_mentions(self):
        import discord
        channel = NS(id=CHANNEL, send=AsyncMock())
        reference = discord.MessageReference(message_id=123, channel_id=CHANNEL, fail_if_not_exists=False)
        msg = message('', channel=channel, author=NS(id=111, bot=False), to_reference=Mock(return_value=reference))
        with patch.object(relay, 'STT_CHANNEL_MENTIONS', {CHANNEL: {111: 222}}):
            await relay.send_transcript(msg, '<@222> 전사문', mention_id=222)
            kwargs = channel.send.call_args.kwargs
            self.assertIs(kwargs['reference'], reference)
            allowed = kwargs['allowed_mentions']
            self.assertEqual([user.id for user in allowed.users], [222])
            self.assertFalse(allowed.everyone or allowed.roles or allowed.replied_user)
            msg.to_reference.assert_called_once_with(fail_if_not_exists=False)
            await relay.send_transcript(msg, '전사문')
            self.assertFalse(channel.send.call_args.kwargs['allowed_mentions'].users)
            with self.assertRaises(ValueError):
                await relay.send_transcript(msg, '전사문', mention_id=333)
        with patch.object(relay, 'STT_CHANNEL_MENTIONS', {CHANNEL + 1: {111: 222}}):
            with self.assertRaises(ValueError):
                await relay.send_transcript(msg, '전사문', mention_id=222)

    async def test_unapproved_and_draining_messages_never_transcribed(self):
        for changes in ({'channel': NS(id=CHANNEL + 10)},
                        {'channel': NS(id=CHANNEL + 10, parent_id=CHANNEL)},
                        {'webhook_id': 123}, {'guild': None}):
            transcribe, send = AsyncMock(), AsyncMock()
            app = relay.Relay(SETTINGS, broker=AsyncMock(), stt=transcribe)
            await app.handle(message('', attachments=[audio()], **changes), BOT, send)
            transcribe.assert_not_awaited()
            send.assert_not_awaited()
        app.accepting = False
        await app.handle(message('', attachments=[audio()]), BOT, send)
        transcribe.assert_not_awaited()

    async def test_drain_counts_stt_and_uncertain_send_not_retried(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(item):
            entered.set()
            await release.wait()
            return '전사문'
        app = relay.Relay(SETTINGS, broker=AsyncMock(), stt=transcribe)
        send = AsyncMock(side_effect=RuntimeError())
        task = asyncio.create_task(app.handle(message('', attachments=[audio()]), BOT, send))
        await entered.wait()
        self.assertEqual(app.fast_active, 1)
        release.set()
        await task
        self.assertEqual(app.fast_active, 0)
        send.assert_awaited_once()
        app.broker.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
