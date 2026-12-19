import asyncio
import base64
from contextlib import asynccontextmanager
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timedelta, timezone

SOURCE = Path(__file__).resolve().parents[1] / 'scripts/yaniko/discord-relay.py'
SPEC = importlib.util.spec_from_file_location('hermes_discord_relay', SOURCE)
relay = importlib.util.module_from_spec(SPEC)
import sys
sys.path.insert(0, str(SOURCE.parent))
import generated_image
import image_tasks
_NAV_SPEC = importlib.util.spec_from_file_location('naver_stock', SOURCE.parent / 'naver_stock.py')
_NAV = importlib.util.module_from_spec(_NAV_SPEC)
sys.modules['naver_stock'] = _NAV
_NAV_SPEC.loader.exec_module(_NAV)
sys.modules[SPEC.name] = relay
SPEC.loader.exec_module(relay)

TOKEN = 'synthetic-token-' * 5
USER, CHANNEL, GUILD, BOT = (10000000000000000 + n for n in range(1, 5))
SETTINGS = relay.Settings(TOKEN, USER, CHANNEL, GUILD)
SENDER = {'discord_user_id': str(USER), 'display_name': '합성 사용자', 'is_bot': False}
CREDS = f'DISCORD_BOT_TOKEN={TOKEN}\nDISCORD_USER_ID={USER}\nDISCORD_CHANNEL_ID={CHANNEL}\nDISCORD_SERVER_ID={GUILD}\n'


def message(text=None, **changes):
    values = dict(id=1, guild=NS(id=GUILD), channel=NS(id=CHANNEL), author=NS(id=USER, bot=False),
                  webhook_id=None, created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
                  mentions=[NS(id=BOT)], content=text if text is not None else f'<@{BOT}> 질문', attachments=[])
    values.update(changes)
    values.setdefault('to_reference', lambda **_: NS(message_id=values['id'], channel_id=values['channel'].id))
    return NS(**values)


class CredentialTests(unittest.TestCase):
    def test_exact_metadata_and_repr_never_exposes_values(self):
        parsed = relay.parse_credentials(CREDS)
        self.assertEqual(parsed, SETTINGS)
        self.assertNotIn(TOKEN, repr(parsed))
        self.assertNotIn(str(USER), repr(parsed))

    def test_reject_missing_duplicate_unknown_and_injected_fields(self):
        for text in (CREDS + 'UNKNOWN=x\n', CREDS + f'DISCORD_USER_ID={USER}\n',
                     CREDS.replace(f'DISCORD_CHANNEL_ID={CHANNEL}\n', ''),
                     CREDS.replace(TOKEN, '"' + TOKEN + '"'), CREDS.replace(TOKEN, TOKEN + ' '),
                     CREDS.replace(str(USER), 'not-an-id'), CREDS.replace(TOKEN, 'short')):
            with self.subTest(case=len(text)), self.assertRaises(relay.CredentialError):
                relay.parse_credentials(text)

    def test_additional_users_preserve_primary_and_hide_identifiers(self):
        additions = (USER + 10, USER + 11, USER + 12)
        parsed = relay.parse_credentials(CREDS + 'DISCORD_ALLOWED_USER_IDS=' + ','.join(map(str, additions)) + '\n')
        self.assertEqual(parsed.additional_user_ids, frozenset(additions))
        for user in (USER, *additions):
            self.assertTrue(parsed.allows_user(user))
            self.assertNotIn(str(user), repr(parsed))
        self.assertTrue(parsed.allows_user(USER + 13))

    def test_additional_user_list_fails_closed(self):
        other = str(USER + 10)
        for value in ('', other + ',', ',' + other, other + ',,' + str(USER + 11),
                      ' ' + other, other + ' ', '"' + other + '"', 'all',
                      '-1', '0' * 17, '18446744073709551616', other + ',' + other,
                      other + ',0' + other, str(USER), other + ',' + str(USER),
                      ','.join(str(USER + 10 + n) for n in range(32))):
            with self.subTest(value=value), self.assertRaises(relay.CredentialError):
                relay.parse_credentials(CREDS + 'DISCORD_ALLOWED_USER_IDS=' + value + '\n')
        with self.assertRaises(relay.CredentialError):
            relay.parse_credentials(CREDS + f'DISCORD_ALLOWED_USER_IDS={other}\nDISCORD_ALLOWED_USER_IDS={other}\n')

    def test_managed_root_0440_requires_readonly_mount(self):
        with tempfile.TemporaryFile(mode='w+') as stream:
            stream.write(CREDS)
            stream.flush()
            for readonly in (True, False):
                stream.seek(0)
                metadata = NS(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=0, st_size=len(CREDS))
                with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': '/run/credentials/yaniko-bot-discord.service'}), \
                     patch.object(relay.os, 'open', return_value=os.dup(stream.fileno())) as opened, \
                     patch.object(relay.os, 'fstat', return_value=metadata), \
                     patch.object(relay.os, 'fstatvfs', return_value=NS(f_flag=os.ST_RDONLY if readonly else 0)):
                    if readonly:
                        self.assertEqual(relay.read_credentials(), SETTINGS)
                    else:
                        with self.assertRaises(relay.CredentialError):
                            relay.read_credentials()
                    self.assertTrue(opened.call_args.args[1] & os.O_NOFOLLOW)

    def test_untrusted_credential_directory_fails_before_open(self):
        with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': '/tmp/credentials'}), \
             patch.object(relay.os, 'open') as opened:
            with self.assertRaises(relay.CredentialError):
                relay.read_credentials()
            opened.assert_not_called()


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime.now(timezone.utc)

    def approved(self, candidate):
        return relay.approved_query(candidate, SETTINGS, BOT, self.start)

    def test_channel_guild_and_real_mention_required_for_any_human(self):
        self.assertEqual(self.approved(message()), '질문')
        self.assertEqual(self.approved(message(f'<@!{BOT}> 질문')), '질문')
        self.assertEqual(self.approved(message(author=NS(id=USER+1, bot=False))), '질문')
        for changes in ({'guild': NS(id=GUILD+1)}, {'channel': NS(id=CHANNEL+1)},
                        {'guild': NS(id=GUILD+1), 'channel': NS(id=CHANNEL+1)},
                        {'guild': None}, {'author': NS(id=USER, bot=True)},
                        {'webhook_id': 123}, {'mentions': []}, {'content': '멘션 없음'},
                        {'created_at': self.start - timedelta(seconds=1)}, {'attachments': [object()]}):
            with self.subTest(keys=list(changes)):
                self.assertIsNone(self.approved(message(**changes)))

    def test_only_own_mention_removed_and_payload_stays_literal(self):
        text = '$(curl https://example.invalid); <@999> "quoted"\n다음 줄'
        self.assertEqual(self.approved(message(f'<@{BOT}> {text}')), text)
        self.assertIsNone(self.approved(message(f'<@{BOT}> ' + 'a'*4001)))
        self.assertIsNone(self.approved(message(f'<@{BOT}> ')))

class ConversationTests(unittest.TestCase):
    def test_long_current_input_evicts_query_history_without_mutating_memory(self):
        for character in ('"', '\\', '\n', '한', '😀'):
            with self.subTest(character=repr(character)):
                context = relay.Conversation()
                for n in range(3):
                    context.remember(f'user {n}', character * 3950, SENDER)
                before = context.encode(context.turns)
                current = character * 4000
                query = context.query(current, SENDER)
                self.assertLessEqual(len(query), 16000)
                wire = json.dumps({'query': query}, ensure_ascii=False,
                                  separators=(',', ':')).encode('utf-8')
                self.assertLessEqual(len(wire), 65536)
                actual = json.loads(query.split('현재 사용자 메시지(JSON):\n')[1])
                self.assertEqual(actual, {'sender': SENDER, 'user': current})
                self.assertEqual(context.encode(context.turns), before)


class ResearchPhotoTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_resolver_rejects_mixed_dns_answers(self):
        import aiohttp

        answers = [{'host': '8.8.8.8', 'family': socket.AF_INET},
                   {'host': 'fd00::1', 'family': socket.AF_INET6}]
        with patch.object(aiohttp.ThreadedResolver, 'resolve', AsyncMock(return_value=answers)):
            resolver = relay.research_photos.PublicResolver()
            try:
                with self.assertRaises(OSError):
                    await resolver.resolve('publisher.example', 443)
            finally:
                await resolver.close()


class VoiceReplyTests(unittest.IsolatedAsyncioTestCase):
    def setup_request(self, text, *, in_thread=False):
        permissions = NS(attach_files=True, send_messages_in_threads=True, create_public_threads=True)
        guild = NS(id=GUILD, me=NS())
        channel = NS(id=CHANNEL, guild=guild, permissions_for=lambda _: permissions, send=AsyncMock())
        if in_thread:
            channel.id = CHANNEL + 100
            channel.parent_id = CHANNEL
        req = message(text, channel=channel, guild=guild, mentions=[NS(id=BOT)] if f"<@{BOT}>" in text else [], thread=None, create_thread=AsyncMock())
        app = relay.Relay(SETTINGS, broker=AsyncMock(), tts=NS(synthesize=AsyncMock(return_value=b'wav')))
        return app, req, app.sender(NS(id=BOT), req)[0]

    def link_answer(self, req, text):
        answer = NS(id=2, author=NS(id=BOT, bot=True), channel=req.channel, webhook_id=None,
                    content=text, thread=None, create_thread=AsyncMock())
        req.reference = NS(channel_id=req.channel.id, message_id=answer.id, resolved=answer)
        return answer

    async def test_speech_invocation_and_permissions(self):
        for text in ('tts', 'TTS 안녕', 'tts 기능이 뭐야?'):
            app, req, send = self.setup_request(text)
            await app.handle(req, BOT, send)
            app.broker.assert_not_awaited()
            app.tts.synthesize.assert_not_awaited()
            req.channel.send.assert_not_awaited()
        app, req, send = self.setup_request('tts 안녕', in_thread=True)
        self.link_answer(req, '안녕').author.id = USER
        await app.handle(req, BOT, send)
        app.tts.synthesize.assert_not_awaited()
        req.channel.send.assert_not_awaited()
        app, req, send = self.setup_request(f'<@{BOT}> tts [happy] 안녕')
        req.channel.permissions_for(None).create_public_threads = False
        await app.handle(req, BOT, send)
        self.assertEqual(req.channel.send.await_args.kwargs['file'].filename, 'yaniko.wav')
        req.create_thread.assert_not_awaited()
        for command in ('tts [unknown] 안녕', 'tts [warm', 'tts full 대본'):
            with self.assertRaises(ValueError):
                relay.voice_tts.parse_request(command)
        self.assertIsNone(relay.voice_tts.voice_command(f'<@{BOT}> tts 기능이 뭐야?', BOT))

    async def test_speech_queue_and_modes(self):
        app, req, send = self.setup_request('tts full [warm]', in_thread=True)
        source = '테스트 문장이다냐. ' * 130
        self.link_answer(req, source)
        send = AsyncMock()
        signal = AsyncMock()
        queue = app.speech_queue
        async with queue.lock:
            queue.pending.add(99)
            task = asyncio.create_task(app.handle(req, BOT, send, signal=signal))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            signal.assert_awaited_once_with('queued')
            self.assertEqual(app.fast_active, 1)
            await app.handle(req, BOT, send)
            app.tts.synthesize.assert_not_awaited()
            queue.pending.clear()
        await task
        self.assertEqual(signal.await_args.args, ('dequeued',))
        self.assertFalse(queue.pending)
        self.assertEqual(send.await_count, 3)
        self.assertEqual(' '.join(c.args[0].removeprefix('[warm] ') for c in app.tts.synthesize.await_args_list), source.strip())
        app, req, send = self.setup_request('tts summary')
        self.link_answer(req, '짧은 문장이다냐.')
        app.broker.return_value = '{"script":"요약이다냐."}'
        await app.handle(req, BOT, send)
        app.tts.synthesize.assert_awaited_once_with('요약이다냐.')
        self.assertEqual(req.channel.send.await_args.args, ('음성 요약',))
        self.assertEqual(relay.voice_tts.pronounce('API 3.5% ₩12,500 RTX 5090 2026-12-15'),
                         '에이피아이 삼 점 오 퍼센트 일만이천오백 원 알티엑스 오공구공 이천이십육년십이월십오일')

    async def test_magic_word_reads_tagged_script_into_request_thread(self):
        script = '[happy] 안녕! [whisper] 비밀이야.'
        app, req, send = self.setup_request(f'<@{BOT}> TTS ' + script)
        thread = NS(id=req.id, parent_id=CHANNEL, send=AsyncMock())
        req.create_thread.return_value = thread

        await app.handle(req, BOT, send)
        await app.handle(req, BOT, send)

        app.broker.assert_not_awaited()
        app.tts.synthesize.assert_awaited_once_with(script)
        req.create_thread.assert_awaited_once_with(name='야니코 음성 답변')
        req.channel.send.assert_not_awaited()
        thread.send.assert_awaited_once()
        file = thread.send.await_args.kwargs['file']
        self.assertEqual(file.filename, 'yaniko.wav')
        self.assertTrue(file.fp.closed)
        self.assertEqual(app.fast_active, 0)

    async def test_reply_reads_earlier_bot_answer_without_model_or_new_thread(self):
        app, req, send = self.setup_request(f'<@{BOT}> tts [calm]', in_thread=True)
        answer = NS(id=2, author=NS(id=BOT, bot=True), channel=req.channel, webhook_id=None,
                    content='**반갑다냐!** [자료](https://example.com)', to_reference=lambda **_: NS(message_id=2))
        req.reference = NS(channel_id=req.channel.id, message_id=answer.id, resolved=None)
        req.channel.fetch_message = AsyncMock(return_value=answer)

        async def synthesize(_):
            req.channel.send.assert_not_awaited()
            self.assertFalse(app.inflight)
            self.assertGreater(app.fast_active, 0)
            return b'wav'

        app.tts.synthesize.side_effect = synthesize
        await app.handle(req, BOT, send)

        req.channel.fetch_message.assert_awaited_once_with(answer.id)
        app.broker.assert_not_awaited()
        app.tts.synthesize.assert_awaited_once_with('[calm] 반갑다냐! 자료')
        req.channel.send.assert_awaited_once()
        self.assertEqual(req.channel.send.await_args.kwargs['reference'].message_id, answer.id)
        req.create_thread.assert_not_awaited()

    async def test_invalid_or_unapproved_script_never_reaches_fish_audio(self):
        app, req, send = self.setup_request(f'<@{BOT}> tts [happy]')
        await app.handle(req, BOT, send)
        req.channel.send.assert_awaited_once()
        req.channel.send.reset_mock()
        req.content = 'tts [happy] 안녕!'
        req.id += 1
        req.channel.id += 1

        await app.handle(req, BOT, send)

        req.channel.send.assert_not_awaited()
        req.create_thread.assert_not_awaited()
        app.tts.synthesize.assert_not_awaited()
        app.broker.assert_not_awaited()

    async def test_plain_tts_uses_xiaozhi_styles_and_anchors_to_the_answer(self):
        app, req, send = self.setup_request('tts')
        answer = NS(id=2, author=NS(id=BOT, bot=True), channel=req.channel, webhook_id=None,
                    content=('급등이 아니라 반대다냐. 방향이 바뀌었다냐.\n\n'
                             '곧 고용지표가 나올 수 있다냐.\n\n여기까지다냐. 다음에 보자냐.'),
                    thread=None, create_thread=AsyncMock())
        thread = NS(id=answer.id, parent_id=CHANNEL, send=AsyncMock())
        answer.create_thread.return_value = thread
        req.reference = NS(channel_id=CHANNEL, message_id=answer.id, resolved=answer)
        app.broker.return_value = '{"0":["smug","chuckle"],"2":["calm","short_pause"],"3":["neutral"]}'

        await app.handle(req, BOT, send)

        app.broker.assert_awaited_once_with(answer.content, tts_style=True, summary=False)
        app.tts.synthesize.assert_awaited_once_with(
            '[playfully smug] [chuckling] 급등이 아니라 반대다냐. [playfully smug] 방향이 바뀌었다냐.\n\n'
            '[calm, matter-of-fact] [short pause] 곧 고용지표가 나올 수 있다냐.\n\n'
            '[neutral] 여기까지다냐. 다음에 보자냐.')
        req.create_thread.assert_not_awaited()
        answer.create_thread.assert_awaited_once()
        thread.send.assert_awaited_once()

    async def test_voice_summary_boundary_switches_to_a_direct_reply(self):
        summary = '핵심은 다음 달 적용 일정이 확정됐다는 점이다냐.'
        for size in (600, 601):
            with self.subTest(size=size):
                app, req, send = self.setup_request('tts')
                source = '가' * size
                answer = self.link_answer(req, f'**{source}**')
                thread = NS(id=answer.id, parent_id=CHANNEL, send=AsyncMock())
                answer.create_thread.return_value = thread
                app.broker.return_value = ('{}' if size == 600 else
                                           json.dumps({'script': summary, 'directions': {'0': ['calm']}}))

                await app.handle(req, BOT, send)

                app.broker.assert_awaited_once_with(source, tts_style=True, summary=size > 600)
                if size == 600:
                    app.tts.synthesize.assert_awaited_once_with(source)
                    answer.create_thread.assert_awaited_once()
                    thread.send.assert_awaited_once()
                    req.channel.send.assert_not_awaited()
                else:
                    app.tts.synthesize.assert_awaited_once_with(f'[calm, matter-of-fact] {summary}')
                    answer.create_thread.assert_not_awaited()
                    req.channel.send.assert_awaited_once()
                    upload = req.channel.send.await_args
                    self.assertEqual(upload.args, ('음성 요약',))
                    self.assertEqual(upload.kwargs['reference'].message_id, req.id)
                    self.assertEqual(upload.kwargs['file'].filename, 'yaniko.wav')

    async def test_long_tts_uses_the_whole_message_and_preserves_manual_tone(self):
        app, req, send = self.setup_request('tts [whisper]')
        req.channel.permissions_for = lambda _: NS(attach_files=True, create_public_threads=False)
        source = '세부 설명이다냐. ' * 145 + '최종 적용일은 12월 3일이다냐.'
        answer = self.link_answer(req, source)
        summary = '예정대로 12월 3일부터 적용한다냐.'
        app.broker.return_value = json.dumps({'script': summary, 'directions': {'0': ['excited']}})

        await app.handle(req, BOT, send)

        app.broker.assert_awaited_once_with(source, tts_style=True, summary=True)
        app.tts.synthesize.assert_awaited_once_with(f'[whisper] {summary}')
        answer.create_thread.assert_not_awaited()
        self.assertEqual(req.channel.send.await_args.kwargs['reference'].message_id, req.id)

    async def test_invalid_voice_summary_reads_a_bounded_excerpt_and_labels_it(self):
        app, req, send = self.setup_request('tts')
        sentence = '완성된 첫 문장이다냐.'
        source = ' '.join([sentence] * 60)
        self.link_answer(req, source)
        app.broker.return_value = json.dumps({'script': '가' * 201, 'directions': {}})

        await app.handle(req, BOT, send)

        app.tts.synthesize.assert_awaited_once()
        audio = app.tts.synthesize.await_args.args[0]
        self.assertLessEqual(len(audio), 200)
        self.assertTrue(source.startswith(audio))
        self.assertTrue(audio.endswith(sentence))
        self.assertEqual(req.channel.send.await_args.args, ('답변 앞부분',))
        self.assertEqual(req.channel.send.await_args.kwargs['reference'].message_id, req.id)

    def test_voice_directions_bound_carry_and_keep_the_selected_cue(self):
        tts = relay.voice_tts
        script = ('다음이다냐. ' * 148).strip()
        plan = {'0': ['warm'], '100': ['emphasis']}
        marked = tts.apply_styles(script, plan)

        self.assertLessEqual(len(marked), tts.MAX_TEXT)
        self.assertEqual(marked.count('[emphasis]'), 1)
        self.assertIn('[warm, friendly] 다음이다냐. [warm, friendly] 다음이다냐.', marked)
        for invalid in ({'0': ['warm', 'calm']}, {'0': ['sigh', 'emphasis']},
                        {'0': ['audience laughing']}, {'999': ['warm']}):
            with self.subTest(invalid=invalid), self.assertRaises(tts.TtsError):
                tts.apply_styles(script, invalid)

    async def test_deleted_answer_is_rejected_before_synthesis(self):
        import discord

        app, req, send = self.setup_request(f'<@{BOT}> tts')
        req.reference = discord.MessageReference(message_id=2, channel_id=CHANNEL)
        req.reference.resolved = discord.DeletedReferencedMessage(req.reference)

        await app.handle(req, BOT, send)

        req.channel.send.assert_awaited_once()
        self.assertIn('답장해달라냐', req.channel.send.await_args.args[0])
        app.broker.assert_not_awaited()
        app.tts.synthesize.assert_not_awaited()


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_research_photo_and_chart_share_the_final_discord_reply(self):
        import discord
        from io import BytesIO
        from PIL import Image

        req = message(f'<@{BOT}> 가벼운 esp32 e-ink 기기로 이북리더 자작할만한 제품 추천이나 참고 사례들 있나?')
        req.to_reference = lambda **_: discord.MessageReference(message_id=req.id, channel_id=CHANNEL)
        req.channel.send = AsyncMock(return_value=NS(id=2, channel=req.channel))
        chart = BytesIO()
        Image.new('RGB', (100, 100), 'white').save(chart, 'PNG')
        evidence = '추천한다냐.\n\n사진 자료 · [Reader X4 (공식 스토어)](https://manufacturer.example/x4)'
        broker = AsyncMock(return_value=relay.ChartReply(evidence, {
            'mime': 'image/png', 'b64': base64.b64encode(chart.getvalue()).decode('ascii')}))
        app = relay.Relay(SETTINGS, broker=broker)
        send, *_ = app.sender(USER, req)
        photo = BytesIO()
        Image.new('RGB', (240, 240), 'gray').save(photo, 'JPEG')
        with patch.object(relay.research_photos, 'collect', AsyncMock(return_value=[
                ('Reader X4', 'https://manufacturer.example/x4', photo.getvalue())])) as collect:
            await app.handle(req, BOT, send)
        self.assertIn(relay.research_photos.PHOTO_GUIDANCE, broker.await_args.args[0])
        collect.assert_awaited_once_with([('Reader X4', 'https://manufacturer.example/x4')])
        req.channel.send.assert_awaited_once()
        text, = req.channel.send.await_args.args
        self.assertIn('사진 출처 · Reader X4', text)
        self.assertNotIn('https://', text)
        self.assertNotIn('사진 자료', text)
        files = req.channel.send.await_args.kwargs['files']
        self.assertEqual([file.filename for file in files], ['chart.png', 'reference-photo-1.jpg'])
        self.assertEqual(files[1].description, 'Reader X4')
        self.assertTrue(all(file.fp.closed for file in files))

    async def test_research_photo_opt_out_and_download_failure_keep_answer(self):
        for query, allowed in [('금각사 소개해줘', True), ('금각사 소개해줘. 사진은 빼줘.', False),
                               ('금각사 소개를 JSON으로 알려줘', False)]:
            with self.subTest(query=query):
                output = '금각사다냐.'
                if allowed:
                    output += '\n\n사진 자료 · [금각사](https://tourism.example/kinkakuji)'
                broker = AsyncMock(return_value=output)
                app = relay.Relay(SETTINGS, broker=broker)
                send = AsyncMock()
                with patch.object(relay.research_photos, 'collect', AsyncMock(return_value=[])) as collect:
                    await app.handle(message(f'<@{BOT}> {query}'), BOT, send)
                self.assertEqual(collect.await_count, int(allowed))
                self.assertEqual(relay.research_photos.PHOTO_GUIDANCE in broker.await_args.args[0], allowed)
                self.assertEqual(send.await_args.args[1], '금각사다냐.')
                self.assertNotIn('photos', send.await_args.kwargs)

    async def test_shared_conversation_preserves_current_and_previous_senders(self):
        other = USER + 10
        settings = relay.Settings(TOKEN, USER, CHANNEL, GUILD, frozenset({other}))
        broker = AsyncMock(side_effect=['first answer', 'second answer', 'third answer', 'fourth answer'])
        app = relay.Relay(settings, broker=broker)
        with patch.object(relay, 'safe_log'):
            for number, (author, text) in enumerate(((USER, 'primary text'), (other, 'additional text'),
                                                   (USER, 'primary followup'), (other, 'additional followup')), 1):
                await app.handle(message(f'<@{BOT}> {text}', id=number, author=NS(id=author, bot=False)),
                                 BOT, AsyncMock())
        queries = [call.args[0] for call in broker.await_args_list]
        self.assertEqual(json.loads(queries[0].split('현재 사용자 메시지(JSON):\n', 1)[1])['user'], 'primary text')
        self.assertIn('primary text', queries[1])
        self.assertIn('first answer', queries[1])
        self.assertIn('additional text', queries[2])
        self.assertIn('second answer', queries[2])
        self.assertIn('primary followup', queries[3])
        for query in queries:
            for identifier in (CHANNEL, GUILD, BOT):
                self.assertNotIn(str(identifier), query)
        self.assertEqual([turn['sender']['discord_user_id'] for turn in app.conversation.turns],
                         list(map(str, (USER, other, USER, other))))
        for query, author in zip(queries, (USER, other, USER, other)):
            current = json.loads(query.split('현재 사용자 메시지(JSON):\n')[1])
            self.assertEqual(current['sender']['discord_user_id'], str(author))
        self.assertEqual(len(app.conversation.turns), 4)
        self.assertEqual(len(app.request_times), 4)

    async def test_chart_delivery_failure_is_not_reported_as_provider_failure(self):
        app = relay.Relay(SETTINGS, stocks=AsyncMock(return_value={'ok': True, 'text': '차트다냐.', 'png': b'PNG'}))
        send = AsyncMock()
        with patch.object(relay, 'stock_request', return_value={'ok': True, 'term': '삼성전자'}), patch.object(relay, 'safe_log') as logged:
            await app.handle(message('$삼성전자', mentions=[]), BOT, send,
                             send_file=AsyncMock(side_effect=relay.ChartDeliveryError()))
        send.assert_not_called()
        logged.assert_called_once_with('send_failed')
        self.assertFalse(app.inflight)
        self.assertEqual(app.completed, 0)

    async def test_stock_authorization_precedes_parsing_and_feedback(self):
        app = relay.Relay(SETTINGS)
        with patch.object(relay, 'stock_request') as parser:
            await app.handle(message('$AAPL', author=NS(id=USER+1, bot=True)), BOT, AsyncMock())
        parser.assert_not_called()
        self.assertFalse(app.stock_times)

    async def test_failures_and_blocked_messages_do_not_enter_memory(self):
        for broker, send in ((AsyncMock(side_effect=RuntimeError('private')), AsyncMock()),
                             (AsyncMock(return_value='answer'), AsyncMock(side_effect=RuntimeError('private')))):
            app = relay.Relay(SETTINGS, broker=broker)
            with patch.object(relay, 'safe_log'):
                await app.handle(message(), BOT, send)
            self.assertFalse(app.conversation.turns)
            self.assertFalse(app.inflight)
        broker = AsyncMock(return_value='answer')
        app = relay.Relay(SETTINGS, broker=broker)
        await app.handle(message(attachments=[object()]), BOT, AsyncMock())
        broker.assert_not_called()

    async def test_answer_is_sent_once_only_after_broker_completes(self):
        started, finish = asyncio.Event(), asyncio.Event()
        send = AsyncMock()
        async def broker(query):
            started.set()
            await finish.wait()
            return '완성 답변'
        app = relay.Relay(SETTINGS, broker=broker)
        with patch.object(relay, 'safe_log'):
            task = asyncio.create_task(app.handle(message(), BOT, send))
            await started.wait()
            send.assert_not_awaited()
            self.assertFalse(app.conversation.turns)
            finish.set()
            await task
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[1], '완성 답변')
        self.assertEqual(app.completed, 1)
        self.assertEqual(app.conversation.turns[0]['assistant'], '완성 답변')

    async def test_cancelled_answer_sends_nothing_and_clears_inflight(self):
        send = AsyncMock()
        app = relay.Relay(SETTINGS, broker=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await app.handle(message(), BOT, send)
        send.assert_not_awaited()
        self.assertFalse(app.conversation.turns)
        self.assertFalse(app.inflight)
        self.assertEqual(app.completed, 0)

    async def test_single_inflight_duplicate_and_hourly_limit(self):
        pending = asyncio.Event()
        async def blocked(query):
            await pending.wait()
            return 'answer'
        app = relay.Relay(SETTINGS, broker=blocked)
        with patch.object(relay, 'safe_log'):
            task = asyncio.create_task(app.handle(message(id=1), BOT, AsyncMock()))
            await asyncio.sleep(0)
            queued = asyncio.create_task(app.handle(message(id=2), BOT, AsyncMock()))
            await asyncio.sleep(0)
            self.assertEqual(len(app.request_times), 1)
            pending.set()
            await asyncio.gather(task, queued)
            await app.handle(message(id=1), BOT, AsyncMock())
            self.assertEqual(len(app.request_times), 2)
            now = [1000]
            broker = AsyncMock(return_value='answer')
            app = relay.Relay(SETTINGS, broker=broker, clock=lambda: now[0])
            for n in range(relay.MAX_PER_HOUR + 5):
                await app.handle(message(id=n), BOT, AsyncMock())
            self.assertEqual(broker.await_count, relay.MAX_PER_HOUR)
            now[0] += 3601
            await app.handle(message(id=1000), BOT, AsyncMock())
            self.assertEqual(broker.await_count, relay.MAX_PER_HOUR + 1)


class ThreadMentionTests(unittest.IsolatedAsyncioTestCase):
    THREAD = CHANNEL + 99

    def thread(self, text=None, **changes):
        values = dict(channel=NS(id=self.THREAD, parent_id=CHANNEL, guild=NS(id=GUILD)))
        values.update(changes)
        return message(text, **values)

    async def test_thread_mentionless_chat_answered_with_scope_guards(self):
        for changes, accepted in (({}, True),
                ({'channel': NS(id=CHANNEL)}, False),
                ({'channel': NS(id=self.THREAD, parent_id=CHANNEL + 1)}, False),
                ({'guild': NS(id=GUILD + 1)}, False),
                ({'author': NS(id=USER, bot=True)}, False),
                ({'webhook_id': 42}, False),
                ({'content': ''}, False),
                ({'content': 'x' * (relay.MAX_INPUT + 1)}, False)):
            with self.subTest(changes=changes):
                broker, send = AsyncMock(return_value='스레드 답변'), AsyncMock()
                app = relay.Relay(SETTINGS, broker=broker)
                event = self.thread('그거 알려줘', mentions=[])
                for key, value in changes.items():
                    setattr(event, key, value)
                with patch.object(relay, 'safe_log'):
                    await app.handle(event, BOT, send)
                self.assertEqual(broker.await_count, int(accepted))
                self.assertEqual(send.await_count, int(accepted))

    async def test_wrong_parent_thread_ignored(self):
        broker, send = AsyncMock(), AsyncMock()
        app = relay.Relay(SETTINGS, broker=broker)
        other = NS(id=self.THREAD, parent_id=CHANNEL + 1, guild=NS(id=GUILD))
        with patch.object(relay, 'safe_log'):
            await app.handle(self.thread(f'<@{BOT}> 질문', channel=other), BOT, send)
        broker.assert_not_awaited()
        send.assert_not_awaited()


class JudgeFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = [1000.0]

    def app(self, broker):
        return relay.Relay(SETTINGS, broker=broker, clock=lambda: self.now[0])

    def mentioned(self, text, number, author=USER):
        return message(f'<@{BOT}> {text}', id=number,
                       author=NS(id=author, bot=False))

    def plain(self, text, number, author=USER, **changes):
        values = dict(id=number, mentions=[], author=NS(id=author, bot=False))
        values.update(changes)
        return message(text, **values)

    def logged(self, mocked_print):
        return [json.loads(call.args[0]) for call in mocked_print.call_args_list
                if isinstance(call.args[0], str) and call.args[0].startswith('{')]

    async def test_mention_less_ignored_without_window(self):
        broker = AsyncMock(return_value='답변')
        send = AsyncMock()
        app = self.app(broker)
        with patch.object(relay, 'safe_log'), patch('builtins.print') as logged:
            await app.handle(self.mentioned('질문', 1), BOT, send)
            await app.handle(self.plain('그거 알려줘', 2), BOT, send)
            await app.handle(self.plain('밥 먹었어?', 3), BOT, send)
        broker.assert_awaited_once()
        self.assertEqual(send.await_count, 1)
        self.assertEqual(len(app.conversation.turns), 1)
        self.assertEqual(app.completed, 1)
        self.assertIsNone(app.followup)
        self.assertEqual([event['category'] for event in self.logged(logged)], ['relay_turn'])

class ImageFlowTests(unittest.TestCase):
    def photo(self):
        return NS(content_type='image/png', size=1000,
                  url='https://cdn.discordapp.com/attachments/1/2/a.png', filename='a.png')

    def test_image_message_forwards_images_outside_text(self):
        async def go():
            broker, send = AsyncMock(return_value='합성 답변'), AsyncMock()
            images = [{'mime': 'image/jpeg', 'b64': 'QUJD'}]
            app = relay.Relay(SETTINGS, broker=broker, images=AsyncMock(return_value=images))
            event = message(f'<@{BOT}> 이 표 어때', id=1, attachments=[self.photo()])
            with patch.object(relay, 'safe_log') as logged:
                await app.handle(event, BOT, send)
            broker.assert_awaited_once()
            sent_query, sent_images = broker.await_args.args
            self.assertIn('이 표 어때', sent_query)
            self.assertNotIn('QUJD', sent_query)
            self.assertEqual(sent_images, images)
            body = send.await_args.args[1]
            self.assertEqual(body, '합성 답변')
            self.assertEqual(app.completed, 1)
            self.assertEqual(len(app.request_times), 1)
            self.assertIn('attachment_received', [call.args[0] for call in logged.call_args_list])
            remembered = app.conversation.turns[0]
            self.assertEqual(remembered['assistant'], '합성 답변')
            self.assertNotIn('a.png', json.dumps(list(app.conversation.turns)))
        asyncio.run(go())

    def test_image_download_failure_answers_without_model_or_memory(self):
        async def go():
            broker, send = AsyncMock(return_value='합성 답변'), AsyncMock()
            app = relay.Relay(SETTINGS, broker=broker,
                              images=AsyncMock(side_effect=RuntimeError('private')))
            event = message(f'<@{BOT}> 이 표 어때', id=1, attachments=[self.photo()])
            with patch.object(relay, 'safe_log') as logged:
                await app.handle(event, BOT, send)
            broker.assert_not_awaited()
            app.images.assert_awaited_once_with(event)
            send.assert_awaited_once()
            body = send.await_args.args[1]
            self.assertIn('받지 못했다냐', body)
            self.assertNotIn('private', body)
            self.assertFalse(app.conversation.turns)
            self.assertEqual(app.completed, 0)
            self.assertFalse(app.request_times)
            self.assertFalse(app.inflight)
            self.assertEqual(app.prefetch_active, 0)
            self.assertIn('attachment_failed', [call.args[0] for call in logged.call_args_list])
        asyncio.run(go())

class DiscordClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_minimal_client_and_every_send_disable_mentions(self):
        fake = NS()
        async def network_send(*args, **kwargs):
            await asyncio.sleep(0)
        class TextChannel:
            id = CHANNEL
            guild = NS(id=GUILD, me=object())
            send = AsyncMock(side_effect=network_send)
            typing_state = NS(__aenter__=AsyncMock(), __aexit__=AsyncMock())
            def typing(self):
                return self.typing_state
            def permissions_for(self, member):
                return NS(view_channel=True, send_messages=True, attach_files=True,
                          add_reactions=True, read_message_history=True)
        channel = TextChannel()
        class Client:
            def __init__(self, **options):
                fake.instance = self
                self.options = options
                self.user = NS(id=BOT, bot=True)
                self.closed = False
            def get_channel(self, identifier):
                return channel
            def run(self, token, **options):
                self.run_options = options
            async def close(self):
                self.closed = True
        fake.Client, fake.TextChannel = Client, TextChannel
        fake.Intents = NS(none=lambda: NS(members=False))
        fake.MemberCacheFlags = NS(none=lambda: None)
        fake.AllowedMentions = NS(none=lambda: NS(everyone=False, users=False, roles=False, replied_user=False))
        class File:
            def __init__(self, fp, **kwargs):
                self.data, self.options = fp.read(), kwargs
                self.fp = fp
                self.closed = False
            def close(self):
                self.closed = True
        fake.File = File
        original = relay.Relay
        broker = AsyncMock(return_value='@everyone <@999> reply')
        stocks = AsyncMock(return_value={'ok': True, 'text': '주식 차트다냐.', 'png': b'PNG'})
        with patch.dict(sys.modules, {'discord': fake}), patch.object(relay, 'read_credentials', return_value=SETTINGS), \
             patch.object(relay, 'SonioxStt'), \
             patch.object(relay, 'Relay', side_effect=lambda settings, **kw: original(settings, broker=broker, stocks=stocks, **kw)), \
             patch.object(relay, 'safe_log'):
            self.assertEqual(relay.main(), 0)
            client = fake.instance
            await client.on_ready()
            event = message(channel=channel, add_reaction=AsyncMock(), remove_reaction=AsyncMock())
            await client.on_message(event)
            self.assertEqual(channel.send.await_count, 1)
            kwargs = channel.send.await_args.kwargs
            self.assertEqual(vars(kwargs['allowed_mentions']), dict(everyone=False, users=False, roles=False, replied_user=False))
            self.assertTrue(kwargs['suppress_embeds'])
            self.assertIsNone(client.options['max_messages'])
            self.assertTrue(client.options['intents'].message_content)
            self.assertFalse(client.options['intents'].members)
            self.assertFalse(client.options['chunk_guilds_at_startup'])
            self.assertIsNone(client.run_options['log_handler'])
            self.assertEqual([call.args[0] for call in event.add_reaction.await_args_list],
                             [relay.PROCESSING_REACTION, relay.SUCCESS_REACTION])
            event.remove_reaction.assert_awaited_once_with(relay.PROCESSING_REACTION, client.user)
            channel.typing_state.__aenter__.assert_awaited_once()
            channel.typing_state.__aexit__.assert_awaited_once()
            with patch.object(relay, 'stock_request', return_value={'ok': True, 'term': 'AAPL'}):
                await client.on_message(message('$AAPL', id=3, mentions=[], channel=channel,
                                                to_reference=lambda **kw: NS(message_id=3,channel_id=CHANNEL),
                                                add_reaction=AsyncMock(), remove_reaction=AsyncMock()))
            self.assertEqual(channel.send.await_args.args, ())
            image_kwargs = channel.send.await_args.kwargs
            self.assertEqual(image_kwargs['content'], '주식 차트다냐.')
            self.assertEqual(image_kwargs['file'].data, b'PNG')
            self.assertEqual(image_kwargs['file'].options['filename'], 'stock-chart.png')
            self.assertTrue(image_kwargs['file'].closed)
            self.assertTrue(image_kwargs['file'].fp.closed)
            self.assertFalse(hasattr(image_kwargs['file'], '__enter__'))
            self.assertFalse(image_kwargs['allowed_mentions'].everyone)
            self.assertEqual(broker.await_count, 1)
            broker.side_effect = RuntimeError('private')
            failed_event = message(id=4, channel=channel, add_reaction=AsyncMock(), remove_reaction=AsyncMock())
            await client.on_message(failed_event)
            self.assertEqual([call.args[0] for call in failed_event.add_reaction.await_args_list],
                             [relay.PROCESSING_REACTION, relay.FAILURE_REACTION])
            self.assertEqual(channel.typing_state.__aexit__.await_count, 3)
            broker.side_effect = None
            reaction_denied = message(id=5, channel=channel,
                                      add_reaction=AsyncMock(side_effect=PermissionError()),
                                      remove_reaction=AsyncMock(side_effect=PermissionError()))
            await client.on_message(reaction_denied)
            self.assertEqual(channel.typing_state.__aexit__.await_count, 4)
            sent = NS(edit=AsyncMock())
            channel.send.return_value = sent
            broker.return_value = '@everyone final'
            await client.on_message(message(id=6, channel=channel,
                                            add_reaction=AsyncMock(), remove_reaction=AsyncMock()))
            sent.edit.assert_not_awaited()
            self.assertEqual(channel.send.await_args.args, ('@everyone final',))
            self.assertEqual(broker.await_args.kwargs, {})
            channel.guild = NS(id=GUILD+1, me=object())
            await client.on_ready()
            await client.on_message(message(id=2, channel=channel))
            self.assertTrue(client.closed)
            self.assertEqual(channel.send.await_count, 5)


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, response):
        received = []
        async def serve(reader, writer):
            head = await reader.readuntil(b'\r\n\r\n')
            length = int(next(line.split(b':')[1] for line in head.split(b'\r\n') if line.startswith(b'Content-Length:')))
            received.append((head.split(b'\r\n')[0], json.loads(await reader.readexactly(length))))
            writer.write(response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory)/'worker.sock')
            server = await asyncio.start_unix_server(serve, path)
            try:
                with patch.object(relay, 'WORKER_SOCKET', path):
                    result = await relay.broker_query('$(id) https://example.invalid')
                return result, received
            finally:
                server.close()
                await server.wait_closed()

    async def test_fixed_local_endpoint_and_json_only(self):
        body = json.dumps({'ok': True, 'text': 'answer'}).encode()
        result, received = await self.exchange(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
        self.assertEqual(result, 'answer')
        self.assertEqual(received, [(b'POST /v1/chat HTTP/1.1', {'query': '$(id) https://example.invalid', 'origin': 'other'})])

    async def test_rejects_ndjson_even_with_a_complete_final(self):
        body = json.dumps({'type': 'final', 'ok': True, 'text': 'answer'}).encode() + b'\n'
        for framing in (b'Connection: close', b'Content-Length: ' + str(len(body)).encode()):
            response = (b'HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson; charset=utf-8\r\n'
                        + framing + b'\r\n\r\n' + body)
            with self.subTest(framing=framing), self.assertRaises(relay.BrokerError):
                await self.exchange(response)

    async def test_json_answers_validate_text_and_exact_fields(self):
        for result in ({'ok': True, 'text': 'bad\x00'},
                       {'ok': True, 'text': 'bad\x1b'},
                       {'ok': True, 'text': 'x' * 32001},
                       {'ok': True, 'text': 'answer', 'reasoning': 'hidden'},
                       {'type': 'final', 'ok': True, 'text': 'answer'}):
            body = json.dumps(result).encode()
            response = (b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: '
                        + str(len(body)).encode() + b'\r\n\r\n' + body)
            with self.subTest(keys=set(result)), self.assertRaises(relay.BrokerError):
                await self.exchange(response)

    async def test_invalid_responses_fail_closed_without_redirect(self):
        for response in (b'HTTP/1.1 302 Found\r\nLocation: https://example.invalid\r\n\r\n',
                         b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 9999999\r\n\r\n',
                         b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n',
                         b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}'):
            with self.subTest(response=response[:25]), self.assertRaises(relay.BrokerError):
                await self.exchange(response)


if __name__ == '__main__':
    unittest.main()


class ReferencedImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_captioned_reply_uses_photos_as_evidence_without_requesting_an_edit(self):
        parent = message('상태 표시가 바뀌었어.', id=50, attachments=[ImageFlowTests().photo()])
        for query in ('왜 그런 거야?', '이거 요약해줘', '한 줄 농담 만들어줘', '', '텍스트로만 번역해줘',
                      '텍스트만 뽑아줘', 'T1 이번 경기 워스트 누구야?'):
            with self.subTest(query=query):
                channel = NS(id=CHANNEL, fetch_message=AsyncMock())
                event = message(f'<@!{BOT}> {query}', channel=channel,
                                reference=NS(message_id=parent.id, channel_id=CHANNEL, resolved=parent))
                broker, edit = AsyncMock(return_value='확인했다냐.'), AsyncMock()
                app = relay.Relay(SETTINGS, broker=broker, image_edit=edit)
                with patch('attach_image.fetch_attachments', AsyncMock(return_value=[b'fixture'])) as fetch, \
                     patch('attach_image.prepare_for_model', return_value=b'jpeg'):
                    await app.handle(event, BOT, AsyncMock())
                channel.fetch_message.assert_not_awaited()
                fetch.assert_awaited_once_with(parent.attachments)
                edit.assert_not_awaited()
                prompt, images = broker.await_args.args
                self.assertIn(parent.content, prompt)
                self.assertIn(query or relay.CONTEXT_MENTION, prompt)
                self.assertNotIn(relay.DEFAULT_IMAGE_INSTRUCTION, prompt)
                self.assertNotIn(parent.attachments[0].url, prompt)
                self.assertEqual(images, [{'mime': 'image/jpeg', 'b64': 'anBlZw=='}])

    async def test_contextual_reply_respects_input_scope_and_never_scans_older_images(self):
        photo = ImageFlowTests().photo()
        older = message('이전 사진', id=49, attachments=[photo])
        for query, files in (('본문만 요약해줘', [photo]), ('사진은 빼고 글만 설명해줘', [photo]),
                             ('https://example.org/new 내용을 요약해줘', [photo]),
                             ('왜 그런 거야?', []), ('이거 어때?', [NS(content_type='application/pdf')])):
            with self.subTest(query=query):
                parent = message('이번 공지', id=50, attachments=files,
                                 reference=NS(message_id=older.id, channel_id=CHANNEL, resolved=older))
                channel = NS(id=CHANNEL, fetch_message=AsyncMock(return_value=parent))
                event = message(f'<@{BOT}> {query}', channel=channel,
                                reference=NS(message_id=parent.id, channel_id=CHANNEL))
                broker = AsyncMock(return_value='확인했다냐.')
                app = relay.Relay(SETTINGS, broker=broker, images=AsyncMock(return_value=[]))
                await app.handle(event, BOT, AsyncMock())
                channel.fetch_message.assert_awaited_once_with(parent.id)
                app.images.assert_not_awaited()
                self.assertIn(parent.content, broker.await_args.args[0])

    async def test_own_attachment_wins_and_cross_channel_is_not_fetched(self):
        channel = NS(id=CHANNEL, fetch_message=AsyncMock())
        for own, target in ((True, CHANNEL), (False, CHANNEL+1)):
            event = message(channel=channel, attachments=[ImageFlowTests().photo()] if own else [],
                            reference=NS(message_id=50, channel_id=target))
            with patch('attach_image.fetch_attachments', AsyncMock(return_value=[b'fixture'])), patch('attach_image.prepare_for_model', return_value=b'jpeg'):
                images = await relay.receive_images(event)
            self.assertEqual(bool(images), own)
        channel.fetch_message.assert_not_awaited()

    async def test_unmentioned_reference_is_not_fetched_but_bare_mention_is_admitted(self):
        channel = NS(id=CHANNEL, fetch_message=AsyncMock())
        event = message('한국어로 바꿔줘', mentions=[], channel=channel, reference=NS(message_id=50, channel_id=CHANNEL))
        app = relay.Relay(SETTINGS, broker=AsyncMock())
        await app.handle(event, BOT, AsyncMock())
        channel.fetch_message.assert_not_awaited()
        event.content, event.mentions = f'<@{BOT}>', [NS(id=BOT)]
        self.assertEqual(relay.approved_query(event, SETTINGS, BOT, app.started_at), '')

class AncestorImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_chain_without_image_and_invalid_ancestors(self):
        channel=NS(id=CHANNEL,fetch_message=AsyncMock())
        event=message(id=100,channel=channel,reference=NS(message_id=99,channel_id=CHANNEL))
        source=message(id=99)
        channel.fetch_message.return_value=source
        self.assertEqual(await relay.receive_images(event),[])
        for ref in (NS(message_id=100,channel_id=CHANNEL),NS(message_id=98,channel_id=CHANNEL+1)):
            source.reference=ref
            with self.assertRaises(ValueError):await relay.receive_images(event)
        channel.fetch_message.side_effect=lambda i: message(id=i,reference=NS(message_id=i-1,channel_id=CHANNEL))
        with self.assertRaises(ValueError):await relay.receive_images(event)
        self.assertEqual(channel.fetch_message.await_args.args[0],36)
