"""Generation, framing and real Discord file construction; network is stubbed."""
import asyncio
import base64
import importlib.util
import io
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
import generated_image as g
from test_yaniko_discord_relay import relay, SETTINGS, message, BOT
from test_yaniko_discord_worker import w, local_process, close_process
import test_yaniko_proxy as proxy_tests
proxy = proxy_tests.proxy


def fixture():
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (32, 32), 'blue').save(stream, 'PNG')
    return {'mime': 'image/png', 'b64': base64.b64encode(stream.getvalue()).decode()}


class GeneratedImageTests(unittest.TestCase):
    def tearDown(self):
        g.end_turn()

    def test_format_size_and_url_rejection(self):
        self.assertTrue(g.validate_image(fixture()).startswith(b'\x89PNG'))
        for item in ({'url': 'https://invalid'}, {'mime': 'image/png', 'b64': '***'},
                     {'mime': 'text/html', 'b64': 'QUJD'},
                     {'mime': 'image/png', 'b64': 'A' * (g.MAX_B64 + 1)}):
            with self.assertRaises(ValueError):
                g.validate_image(item)
        normalized = g.normalize_image(fixture()['b64'])
        self.assertLess(len(g.validate_image(normalized)), g.MAX_BYTES)

    def test_one_call_no_payload_in_tool_result_and_no_cross_turn_image(self):
        response = Mock(status=200)
        response.read.return_value = json.dumps({'data': [{'b64_json': fixture()['b64']}]}).encode()
        conn = Mock()
        conn.getresponse.return_value = response
        with patch.object(g.http.client, 'HTTPConnection', return_value=conn):
            self.assertFalse(g.generate({'prompt': 'blue circle'})['ok'])
            g.begin_turn()
            result = g.generate({'prompt': '파란 원'})
            self.assertTrue(result['ok'])
            self.assertNotIn('b64', json.dumps(result))
            self.assertFalse(g.generate({'prompt': 'again'})['ok'])
            self.assertEqual(conn.request.call_count, 1)
            self.assertIsNotNone(g.take_image())
            g.end_turn()
            g.begin_turn()
            self.assertIsNone(g.take_image())

    def test_edit_uses_only_selected_current_attachment_and_clears_it(self):
        source = fixture()
        response = Mock(status=200)
        response.read.return_value = json.dumps({'data': [{'b64_json': source['b64']}]}).encode()
        conn = Mock()
        conn.getresponse.return_value = response
        with patch.object(g.http.client, 'HTTPConnection', return_value=conn):
            g.begin_turn([source])
            self.assertFalse(g.generate({'prompt': 'translate', 'source_image': 2})['ok'])
            self.assertFalse(g.generate({'prompt': 'translate', 'source_image': True})['ok'])
            conn.request.assert_not_called()
            self.assertTrue(g.generate({'prompt': 'translate', 'source_image': 1})['ok'])
            args = conn.request.call_args.args
            self.assertEqual(args[1], '/v1/images/edits')
            self.assertEqual(json.loads(args[2]), {'prompt': 'translate', 'image': source})
            self.assertFalse(g.generate({'prompt': 'again', 'source_image': 1})['ok'])
            g.end_turn()
            g.begin_turn()
            self.assertEqual(g.generate({'prompt': 'translate', 'source_image': 1})['error_category'],
                             'current_attachment_required')
            self.assertEqual(conn.request.call_count, 1)
        instructions = json.loads(g.provider_prompt({'prompt': 'translate'}, editing=True))
        self.assertEqual(instructions['render_rule'], g.EDIT_RENDER_RULE)
        self.assertNotIn('artifact_rule', instructions)

    def test_failed_generation_is_not_retried(self):
        g.begin_turn()
        with patch.object(g.http.client, 'HTTPConnection') as factory:
            factory.return_value.getresponse.side_effect = TimeoutError('private diagnostic')
            self.assertEqual(g.generate({'prompt': 'circle'})['error_category'], 'image_generation_failed')
            self.assertEqual(g.generate({'prompt': 'circle'})['error_category'], 'one_image_per_turn')
            self.assertEqual(factory.call_count, 1)

    def test_late_result_cannot_attach_to_next_turn(self):
        g.begin_turn()
        def late_read(_limit):
            g.end_turn()
            g.begin_turn()
            return json.dumps({'data': [{'b64_json': fixture()['b64']}]}).encode()
        with patch.object(g.http.client, 'HTTPConnection') as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = late_read
            self.assertEqual(g.generate({'prompt': 'circle'})['error_category'], 'image_turn_ended')
            self.assertIsNone(g.take_image())

    def test_error_messages_are_fixed_and_turn_local(self):
        for status, category in ((400, 'image_content_rejected'), (400, 'image_request_rejected'), (400, 'image_payload_rejected'),
                                 (429, 'image_upstream_rate_limit'), (429, 'image_hourly_limit'),
                                 (429, 'image_proxy_busy')):
            g.begin_turn()
            response = Mock(status=status)
            response.read.return_value = json.dumps({'error_category': category, 'message': 'PRIVATE'}).encode()
            conn = Mock()
            conn.getresponse.return_value = response
            with patch.object(g.http.client, 'HTTPConnection', return_value=conn):
                result = g.generate({'prompt': 'circle'})
            self.assertEqual(result['error_category'], category)
            self.assertEqual(g.error_text(), g.ERROR_TEXT[category])
            self.assertNotIn('PRIVATE', json.dumps(result))
            g.begin_turn()
            self.assertIsNone(g.error_text())
        old_epoch = g._epoch
        g.begin_turn()
        g.generation_error('image_content_rejected', old_epoch)
        self.assertIsNone(g.error_text())

    def test_runner_uses_fixed_failure_instead_of_model_claim(self):
        spec = importlib.util.spec_from_file_location('image_error_runner', ROOT / 'scripts/yaniko/discord-turn.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        g.begin_turn()
        g.generation_error('image_content_rejected', g._epoch)
        output = io.BytesIO()
        turn = runner.TurnResult(output, 1, time.monotonic())
        turn.finish({'final_response': 'PRIVATE invented cause'}, 0)
        final = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(final['text'], g.ERROR_TEXT['image_content_rejected'])
        self.assertNotIn('generated_image', final)
        w.decode_event(json.dumps(final).encode(), 1)

    def test_worker_preserves_attachment_and_rejects_extra_fields(self):
        result = {'type': 'final', 'sequence': 1, 'ok': True, 'text': '완성', 'generated_image': fixture()}
        parsed = w.decode_event(json.dumps(result).encode(), 1)
        self.assertEqual(parsed['generated_image'], fixture())
        proc = local_process('import sys,json\nsys.stdin.readline()\nprint(' + repr(json.dumps(result)) + ',flush=True)\n')
        try:
            answer = w.exchange(proc, 'draw', None, 1, threading.Event())
            relay.validate_answer(answer)
            self.assertEqual(answer['generated_image'], fixture())
        finally:
            close_process(proc)
        result['generated_image']['url'] = 'https://invalid'
        with self.assertRaises(w.TurnError):
            w.decode_event(json.dumps(result).encode(), 1)

    def test_translation_and_variation_skip_agent_and_failure_does_not_leak_image(self):
        import image_tasks
        spec = importlib.util.spec_from_file_location('image_task_runner', ROOT / 'scripts/yaniko/discord-turn.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        frames = b''.join(json.dumps({'sequence': n, 'query': '바꿔줘', 'images': [fixture()],
                                     'image_edit': True, 'image_task': task}).encode() + b'\n'
                          for n, task in enumerate(('translate', 'translate', 'variation'), 1))
        def translate(query, image):
            self.assertEqual(image, fixture())
            g._image = fixture()
            if translate.calls:
                raise image_tasks.TranslationError('rejected')
            translate.calls += 1
            return {'ok': True}
        translate.calls = 0
        def variant(args):
            self.assertIn('variant', args['render_style'])
            g._image = fixture()
            return {'ok': True}
        output = io.BytesIO()
        with patch.object(runner, 'create_agent') as create, patch.object(image_tasks, 'translate_image', side_effect=translate), patch.object(g, 'generate', side_effect=variant) as generate:
            self.assertEqual(runner.serve(io.BytesIO(frames), output), 0)
        create.assert_not_called()
        generate.assert_called_once()
        finals = [json.loads(row) for row in output.getvalue().splitlines() if json.loads(row)['type'] == 'final']
        self.assertEqual([r['sequence'] for r in finals], [1, 2, 3])
        self.assertIn('generated_image', finals[0])
        self.assertNotIn('generated_image', finals[1])
        self.assertIn('generated_image', finals[2])
        self.assertEqual(g._sources, [])


class ImageProxyTests(unittest.TestCase):
    setUp = proxy_tests.ProxyTests.setUp
    tearDown = proxy_tests.ProxyTests.tearDown
    request = proxy_tests.ProxyTests.request

    def test_local_rejection_identifies_stage_without_sending_or_logging_payload(self):
        cases=[({'prompt':'PRIVATE','image':None},'source'),
               ({'prompt':'PRIVATE','render_style':'x'*1001,'image':fixture()},'prompt')]
        for payload,stage in cases:
            with patch.object(proxy.http.client,'HTTPSConnection') as upstream, \
                 patch.object(proxy,'safe_diagnostic') as log:
                code,_,raw=self.request('POST','/v1/images/edits',json.dumps(payload))
            self.assertEqual(code,400)
            self.assertEqual(json.loads(raw),{'error_category':'image_payload_rejected'})
            upstream.assert_not_called()
            log.assert_called_once_with('image_request_'+stage+'_rejected')
            self.assertNotIn('PRIVATE',str(log.call_args))

    def test_redirect_url_and_mismatched_model_fail_closed(self):
        for status, data in ((302, {}), (200, {'data': [{'url': 'https://invalid'}]}),
                             (200, {'model': 'wrong', 'data': [{'b64_json': fixture()['b64']}]})):
            response = Mock(status=status)
            response.getheader.return_value = 'application/json'
            response.read1.side_effect = [json.dumps(data).encode(), b''] * 2
            conn = Mock()
            conn.getresponse.return_value = response
            with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as factory:
                code, _, raw = self.request('POST', '/v1/images/generations', json.dumps({'prompt': 'circle'}))
            self.assertEqual(code, 502)
            self.assertNotIn(b'https://invalid', raw)
            self.assertEqual(factory.call_count, 1 if status == 302 else 2)
            if status == 302:
                response.read1.assert_not_called()

    def test_upstream_error_classification_without_raw_text(self):
        cases = [(400, {'error': {'message': 'Request rejected by content moderation PRIVATE'}}, 'image_content_rejected'),
                 (400, {'error': {'message': 'PRIVATE invalid parameter'}}, 'image_request_rejected'),
                 (400, {'error': {'message': 'content moderation service unavailable'}}, 'image_request_rejected'),
                 (429, {'error': {'message': 'PRIVATE quota'}}, 'image_upstream_rate_limit')]
        for status, body, category in cases:
            response = Mock(status=status)
            response.getheader.return_value = 'application/json'
            response.read1.side_effect = [json.dumps(body).encode(),b''] * 2
            conn = Mock()
            conn.getresponse.return_value = response
            with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as factory:
                code, _, raw = self.request('POST', '/v1/images/generations', json.dumps({'prompt': 'circle'}))
            self.assertEqual(code, status)
            self.assertEqual(json.loads(raw), {'error_category': category})
            self.assertEqual(factory.call_count, 2 if status == 429 else 1)
        with patch.object(self.server, 'reserve_image_call', return_value=False):
            code, _, raw = self.request('POST', '/v1/images/generations', json.dumps({'prompt': 'circle'}))
        self.assertEqual(code, 429)
        self.assertEqual(json.loads(raw)['error_category'], 'image_hourly_limit')

    def test_image_route_fixed_model_credentials_and_limits(self):
        self.server.ledger_dir = self.temp.name
        self.assertTrue(self.server.register_usage_turn('a' * 32, 'discord'))
        response = Mock(status=200)
        response.getheader.return_value = 'application/json'
        response.read1.side_effect = [json.dumps({'data': [{'b64_json': fixture()['b64']}]}).encode(), b'']
        conn = Mock()
        conn.getresponse.return_value = response
        with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as factory:
            with patch.object(proxy_tests.UnixClient, 'usage_turn', 'a' * 32):
                status, _, raw = self.request('POST', '/v1/images/generations',
                                              json.dumps({'prompt': 'circle', 'image_profile': 'flare'}),
                                              {'Authorization': 'Bearer untrusted'})
        self.assertEqual(status, 200)
        factory.assert_called_once()
        self.assertEqual(factory.call_args.args[0], proxy_tests.model_profiles.LITELLM_HOST)
        args = conn.request.call_args.args
        self.assertEqual(args[:2], ('POST', '/v1/images/generations'))
        sent = json.loads(args[2])
        self.assertEqual(sent['model'], 'openai/gpt-image-2.6-flare')
        self.assertEqual(sent['size'], '1024x1024')
        self.assertEqual(sent['quality'], 'low')
        self.assertEqual(sent['n'], 1)
        self.assertEqual(json.loads(sent['prompt']), {'prompt': 'circle', 'artifact_rule': g.ARTIFACT_RULE,
                                                      'anatomy_rule': g.ANATOMY_RULE,
                                                      'negative_rule': g.NEGATIVE_ANATOMY_RULE})
        self.assertEqual(args[3]['Authorization'], 'Bearer fixture-litellm-key')
        self.assertEqual(set(json.loads(raw)), {'data'})
        ledger = next(Path(self.temp.name).glob('usage-*.jsonl')).read_text()
        record = json.loads(ledger)
        self.assertEqual(record['images'], 1)
        self.assertEqual(record['kind'], 'image_generation')
        self.assertEqual(record['resolution'], '1k')
        self.assertNotIn('b64_json', ledger)
        self.assertNotIn('circle', ledger)
        totals = w.aggregate_lines(ledger)
        self.assertEqual(totals['gpt-image-2.6-flare']['requests'], 1)
        self.assertIn('gpt-image-2.6-flare: 1장 → 8원', relay.format_usage(totals, {'rate': 1400.0}))
        with patch.object(proxy.http.client, 'HTTPSConnection') as upstream:
            for data in ({'prompt': 'circle', 'model': 'other'}, {'prompt': '', 'url': 'https://invalid'},
                         {'prompt': 'circle', 'image_profile': 'grok-imagine'}):
                self.assertEqual(self.request('POST', '/v1/images/generations', json.dumps(data))[0], 400)
            upstream.assert_not_called()
        for _ in range(59):
            self.assertTrue(self.server.reserve_image_call())
        self.assertFalse(self.server.reserve_image_call())
        with patch.object(proxy.time, 'monotonic', return_value=self.server.image_calls[-1] + 3600):
            self.assertTrue(self.server.reserve_image_call())

    def test_image_edit_uses_auto_size_to_preserve_source_aspect_ratio(self):
        response = Mock(status=200)
        response.getheader.return_value = 'application/json'
        response.read1.side_effect = [json.dumps({'data': [{'b64_json': fixture()['b64']}]}).encode(), b'']
        conn = Mock()
        conn.getresponse.return_value = response
        with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn):
            status, _, _ = self.request('POST', '/v1/images/edits',
                                        json.dumps({'prompt': 'translate text', 'image': fixture(),
                                                    'image_profile': 'sunburst'}))
        self.assertEqual(status, 200)
        args = conn.request.call_args.args
        self.assertEqual(args[:2], ('POST', '/v1/images/edits'))
        self.assertIn(b'name="size"\r\n\r\nauto\r\n', args[2])


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(importlib.util.find_spec("discord"), "requires pinned Oracle discord.py")
    async def test_single_and_batch_images_attach_to_dm(self):
        channel = NS(id=123, guild=None, send=AsyncMock())
        reference = object()
        source = NS(channel=channel, to_reference=lambda **_: reference)
        image = fixture()

        await g.send_image(channel, '번역', image, reply_source=source)
        await g.send_images(channel, '번역', [{'number': 2, 'image': image}], reply_source=source)

        single, batch = [call.kwargs for call in channel.send.await_args_list]
        self.assertIs(single['reference'], reference)
        self.assertIs(batch['reference'], reference)
        self.assertEqual(single['file'].filename, 'generated-image.png')
        self.assertEqual([file.filename for file in batch['files']], ['translated-photo-2.png'])

    @unittest.skipUnless(importlib.util.find_spec("discord"), "requires pinned Oracle discord.py")
    async def test_real_discord_file_closed_on_success_and_failure(self):
        channel = NS(guild=NS(me=object()), permissions_for=lambda _: NS(attach_files=True))
        captured = []
        async def send(text, **kwargs):
            captured.append(kwargs['file'])
            self.assertEqual(text, '완성')
            self.assertEqual(kwargs['file'].filename, 'generated-image.png')
            self.assertTrue(kwargs['file'].fp.read().startswith(b'\x89PNG'))
        channel.send = send
        await g.send_image(channel, '완성', fixture())
        self.assertTrue(captured[0].fp.closed)
        async def fail(text, **kwargs):
            captured.append(kwargs['file'])
            raise OSError('private error')
        channel.send = fail
        with self.assertRaises(OSError):
            await g.send_image(channel, '완성', fixture())
        self.assertTrue(captured[-1].fp.closed)

    async def test_relay_attaches_once_and_never_retries_send(self):
        answer = g.ImageReply('완성', fixture())
        app = relay.Relay(SETTINGS, broker=AsyncMock(return_value=answer))
        send = AsyncMock()
        await app.handle(message(content='<@' + str(BOT) + '> 파란 원을 그려줘'), BOT, send)
        self.assertEqual(send.await_count, 1)
        self.assertEqual(send.call_args.kwargs['image'], fixture())
        self.assertNotIn('b64', json.dumps(list(app.conversation.turns), ensure_ascii=False))
        send = AsyncMock(side_effect=OSError())
        with self.assertRaises(relay.DeliveryError):
            await app.send_answer(send, NS(), answer)
        self.assertEqual(send.await_count, 1)

    async def test_image_turn_failure_not_retried(self):
        broker = AsyncMock(side_effect=relay.BrokerError('image_turn_failed'))
        app = relay.Relay(SETTINGS, broker=broker)
        with self.assertRaises(relay.BrokerError):
            await app.model_reply('draw')
        self.assertEqual(broker.await_count, 1)
