"""Yaniko HTTP and Unix boundary tests with a fake Discord channel."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(SCRIPTS))
from discord_notify import NotifySink, configured_sink, start_server
from notify_protocol import BODY_LIMIT, WIRE_LIMIT, encode_line, load_targets

spec = importlib.util.spec_from_file_location('notify_ingress', SCRIPTS / 'notify-ingress.py')
http = importlib.util.module_from_spec(spec)
spec.loader.exec_module(http)

PLACEHOLDER = '000000000000000000'
TARGET = {'guild_id': PLACEHOLDER, 'channel_id': PLACEHOLDER}
TOKEN = b'x' * 32
BODY = b'{"target":"alerts","text":" hello ","source":"grok","severity":"warn"}'
INVALID_TITLES = ('x' * 101, '', '   ', None, 123, 'two\nlines', 'trailing\r\n', '\0',
                  '\tleading', 'control\x7f', 'separator\u2028', '\ud800')


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.forward = Mock(return_value=True)
        self.ingress = http.NotifyIngress(TOKEN, {'alerts': TARGET}, self.forward)
        self.server = http.Server(('127.0.0.1', 0), self.ingress)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, body=BODY, token=TOKEN.decode(), key=None, method='POST', path='/v1/notify', headers=None):
        request_headers = {'Content-Type': 'application/json'}
        if token is not None:
            request_headers['Authorization'] = 'Bearer ' + token
        if key is not None:
            request_headers['Idempotency-Key'] = key
        request_headers.update(headers or {})
        client = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            client.request(method, path, body=body, headers=request_headers)
            response = client.getresponse()
            return response.status, json.loads(response.read()), dict(response.getheaders())
        finally:
            client.close()

    def test_auth_health_and_format(self):
        self.assertEqual(self.request(method='GET', path='/healthz', token=None)[:2], (200, {'ok': True}))
        self.assertEqual(self.request(token=None)[0], 401)
        self.assertEqual(self.request(token='wrong')[0], 401)
        self.forward.assert_not_called()
        status, body, _ = self.request()
        self.assertEqual(status, 202)
        self.forward.assert_called_once_with({'target': 'alerts', **TARGET, 'text': '[warn] grok: hello', **body})

    def test_allowlist_and_body_validation(self):
        self.assertEqual(self.request(BODY.replace(b'alerts', b'unknown'))[0], 403)
        self.assertEqual(self.request(b' ' * 8193)[0], 413)
        self.assertEqual(self.request(encode_line({'target': 'alerts', 'text': 'x' * 1901}))[0], 400)
        for invalid in (b'[]', b'{', b'{"target":"alerts","text":"\\u0000"}',
                        b'{"target":"alerts","text":"\\ud800"}', b'{"target":"alerts","text":"a","extra":1}'):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request(invalid)[0], 400)
        self.assertEqual(self.request(headers={'Content-Type': 'text/plain'})[0], 400)
        self.assertEqual(self.request(method='PUT')[0], 405)
        self.assertEqual(self.request(path='/missing')[0], 404)
        self.forward.assert_not_called()

    def test_title_validation_and_trimming(self):
        for title in INVALID_TITLES:
            with self.subTest(title=title):
                raw = json.dumps(dict(json.loads(BODY), title=title)).encode()
                self.assertEqual(self.request(raw)[0], 400)
        self.forward.assert_not_called()
        for title in ('a', '🙂' * 100):
            with self.subTest(title=title):
                raw = encode_line(dict(json.loads(BODY), title=f'  {title}  '))
                status, receipt, _ = self.request(raw)
                self.assertEqual(status, 202)
                self.assertEqual(self.forward.call_args.args[0], {
                    'target': 'alerts', **TARGET, 'text': '[warn] grok: hello', 'title': title, **receipt,
                })

    def test_title_required_http_status_and_idempotency_retry(self):
        self.forward.side_effect = ['title_required', True]
        self.assertEqual(self.request(key='forum-retry')[:2], (400, {}))
        self.assertNotIn('forum-retry', self.ingress.keys.pending)
        self.assertNotIn('forum-retry', self.ingress.keys.completed)
        raw = encode_line(dict(json.loads(BODY), title='Incident'))
        result = self.request(raw, key='forum-retry')[:2]
        self.assertEqual(result[0], 202)
        self.assertEqual(self.request(raw, key='forum-retry')[:2], result)
        self.assertEqual(self.request(key='forum-retry')[0], 400)
        self.assertEqual(self.forward.call_count, 2)

    def test_rate_limit_and_retry_after(self):
        self.ingress.clock = lambda: 10
        for _ in range(10):
            self.assertEqual(self.request()[0], 202)
        status, _, headers = self.request()
        self.assertEqual((status, headers['Retry-After']), (429, '60'))
        self.assertEqual(self.forward.call_count, 10)

    def test_idempotency_conflict_and_retry_after_failure(self):
        first = self.request(key='same')
        self.assertEqual(first[0], 202)
        self.assertEqual(self.request(key='same')[:2], first[:2])
        self.assertEqual(self.request(BODY + b' ', key='same')[0], 400)
        self.assertEqual(self.request(key='bad key')[0], 400)
        self.assertEqual(self.forward.call_count, 1)
        self.forward.side_effect = OSError()
        self.assertEqual(self.request(key='retry')[0], 503)
        self.forward.side_effect = None
        self.assertEqual(self.request(key='retry')[0], 202)
        self.assertEqual(self.forward.call_count, 3)


class IngressTests(unittest.TestCase):
    def test_bind_and_credentials(self):
        self.assertEqual(http.bind_address({}), ('127.0.0.1', 8795))
        self.assertEqual(http.bind_address({'HERMES_NOTIFY_BIND': '192.0.2.1'}), ('192.0.2.1', 8795))
        self.assertEqual(http.bind_address({'YANIKO_NOTIFY_BIND': '127.0.0.2',
                                           'HERMES_NOTIFY_BIND': '192.0.2.1'}), ('127.0.0.2', 8795))
        for address in ('0.0.0.0', '::', '0:0:0:0:0:0:0:0', '::ffff:0.0.0.0'):
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    http.bind_address({'HERMES_NOTIFY_BIND': address})
        self.assertEqual(http.bind_address({'HERMES_NOTIFY_BIND': '0.0.0.0',
                                           'HERMES_NOTIFY_ALLOW_WILDCARD': '1'})[0], '0.0.0.0')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credential'
            path.write_bytes(TOKEN + b'\n')
            self.assertEqual(http.read_token(path), TOKEN)
            path.write_text('short')
            with self.assertRaises(ValueError):
                http.read_token(path)
            path.write_bytes(encode_line({'targets': {'alerts': TARGET}}))
            self.assertEqual(load_targets(path), {'alerts': TARGET})
            for targets in ({'Invalid': TARGET}, {'alerts': dict(TARGET, guild_id=0)},
                            {str(index): TARGET for index in range(33)}):
                path.write_bytes(encode_line({'targets': targets}))
                with self.assertRaises(ValueError):
                    load_targets(path)

    def test_missing_or_empty_gateway_targets_disable_sink(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': directory}), \
                patch('discord_notify.grp.getgrnam', return_value=SimpleNamespace(gr_gid=os.getgid())):
            self.assertIsNone(configured_sink(None, None))
            (Path(directory) / 'notify-targets.json').write_text('{"targets":{}}')
            self.assertIsNone(configured_sink(None, None))
            for broken in ('{"targets":', '{"targets":{"Bad":{}}}', '[]'):
                (Path(directory) / 'notify-targets.json').write_text(broken)
                with patch('builtins.print') as logged:
                    self.assertIsNone(configured_sink(None, None))
                logged.assert_called_once_with('{"category":"notify_targets_invalid"}', flush=True)
            (Path(directory) / 'notify-targets.json').unlink()
            (Path(directory) / 'notify-targets.json').mkdir()
            with patch('builtins.print'):
                self.assertIsNone(configured_sink(None, None))

    def test_forward_unix_reply_schema(self):
        with patch.object(http.socket, 'socket') as factory:
            stream = factory.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
            for reply, outcome in (
                ({'ok': True}, True),
                ({'ok': False, 'error': 'title_required'}, 'title_required'),
                ({'ok': False, 'error': 'send_failed'}, False),
                ({'ok': False}, False),
                ({'ok': 1}, False),
                ({'ok': 0, 'error': 'title_required'}, False),
                ({'ok': True, 'error': 'title_required'}, False),
                ({'ok': False, 'error': 'title_required', 'extra': 1}, False),
                ({'ok': False, 'error': 'unknown'}, False),
                ({'ok': False, 'error': ['title_required']}, False),
            ):
                with self.subTest(reply=reply):
                    stream.readline.return_value = encode_line(reply)
                    self.assertEqual(http.forward_unix('/fake/notify.sock', {}), outcome)

    def test_day_limit_and_expiration(self):
        rate = http.RateLimit()
        for minute in range(20):
            for _ in range(10):
                self.assertEqual(rate.admit(minute * 60), 0)
        self.assertEqual(rate.admit(1200), 85200)
        self.assertEqual(rate.admit(http.DAY), 0)

        forward = Mock(return_value=True)
        now = 0
        ingress = http.NotifyIngress(TOKEN, {'alerts': TARGET}, forward, clock=lambda: now)
        first = ingress.submit(BODY, 'key')
        now = http.DAY
        self.assertNotEqual(ingress.submit(BODY, 'key')[1], first[1])
        self.assertEqual(forward.call_count, 2)

    def test_concurrent_duplicate_only_forwards_once(self):
        entered = threading.Event()
        release = threading.Event()

        def send(_value):
            entered.set()
            return release.wait(2)

        forward = Mock(side_effect=send)
        ingress = http.NotifyIngress(TOKEN, {'alerts': TARGET}, forward)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(ingress.submit, BODY, 'same')
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(ingress.submit, BODY, 'same')
                self.assertEqual(ingress.submit(BODY + b' ', 'same')[0], 400)
            finally:
                release.set()
            result = first.result()
            self.assertEqual(result[0], 202)
            self.assertEqual(result, second.result())
        forward.assert_called_once()


class SinkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.send = AsyncMock()
        channel = SimpleNamespace(id=0, guild=SimpleNamespace(id=0), send=self.send)
        self.client = SimpleNamespace(is_ready=Mock(return_value=True), get_channel=Mock(return_value=channel),
                                      fetch_channel=AsyncMock(return_value=channel))
        self.no_mentions = object()
        self.sink = NotifySink(self.client, {'alerts': TARGET}, os.getgid(), lambda: self.no_mentions)
        self.payload = {'target': 'alerts', **TARGET, 'text': '@everyone test', 'id': str(uuid4())}

    async def test_recheck_and_send_options(self):
        for overrides in ({'target': 'unknown'}, {'channel_id': '000000000000000001'},
                          {'guild_id': '000000000000000001'}):
            self.assertEqual(await self.sink.deliver(encode_line(self.payload | overrides)), 'target_denied')
        self.send.assert_not_awaited()
        self.client.get_channel.return_value = None
        self.client.fetch_channel.return_value.guild.id = 1
        self.assertEqual(await self.sink.deliver(encode_line(self.payload)), 'channel_unavailable')
        self.client.fetch_channel.return_value.guild.id = 0
        self.assertIsNone(await self.sink.deliver(encode_line(self.payload)))
        self.send.assert_awaited_once_with(self.payload['text'], allowed_mentions=self.no_mentions,
                                          suppress_embeds=True)

    def forum_channel(self):
        channel = SimpleNamespace(id=0, guild=SimpleNamespace(id=0), type=SimpleNamespace(value=15),
                                  create_thread=AsyncMock())
        self.client.get_channel.return_value = channel
        return channel

    async def test_text_channel_ignores_title_and_prefers_send(self):
        channel = self.forum_channel()
        channel.send = self.send
        self.assertIsNone(await self.sink.deliver(encode_line(dict(self.payload, title='Ignored'))))
        self.send.assert_awaited_once_with(self.payload['text'], allowed_mentions=self.no_mentions,
                                          suppress_embeds=True)
        channel.create_thread.assert_not_called()

    async def test_forum_creates_thread_with_title(self):
        channel = self.forum_channel()
        self.assertIsNone(await self.sink.deliver(encode_line(dict(self.payload, title='  Incident  '))))
        channel.create_thread.assert_awaited_once_with(name='Incident', content=self.payload['text'],
                                                      allowed_mentions=self.no_mentions, suppress_embeds=True)

    async def test_forum_title_required(self):
        channel = self.forum_channel()
        self.assertEqual(await self.sink.deliver(encode_line(self.payload)), 'title_required')
        channel.create_thread.assert_not_called()

    async def test_forum_channel_mismatches(self):
        channel = self.forum_channel()
        raw = encode_line(dict(self.payload, title='Incident'))
        channel.guild.id = 1
        self.assertEqual(await self.sink.deliver(raw), 'channel_unavailable')
        channel.guild.id = 0
        channel.type.value = 16
        self.assertEqual(await self.sink.deliver(raw), 'channel_unavailable')
        channel.create_thread.assert_not_called()
        channel.type.value = 15
        channel.create_thread = None
        self.assertEqual(await self.sink.deliver(raw), 'channel_unavailable')

    async def test_forum_create_failure(self):
        channel = self.forum_channel()
        channel.create_thread.side_effect = RuntimeError()
        self.assertEqual(await self.sink.deliver(encode_line(dict(self.payload, title='Incident'))), 'send_failed')
        channel.create_thread.assert_awaited_once()

    async def test_wire_rejects_invalid_title_and_unknown_keys(self):
        channel = self.forum_channel()
        for title in INVALID_TITLES:
            with self.subTest(title=title):
                raw = json.dumps(dict(self.payload, title=title)).encode()
                self.assertEqual(await self.sink.deliver(raw), 'bad_request')
        for payload in (dict(self.payload, extra=True), dict(self.payload, title='Valid', extra=True)):
            self.assertEqual(await self.sink.deliver(encode_line(payload)), 'bad_request')
        channel.create_thread.assert_not_called()

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux peer credentials required')
    async def test_forum_unix_retry_with_maximum_title_and_text(self):
        channel = self.forum_channel()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'notify.sock')
            with patch.dict(os.environ, {'HERMES_DISCORD_NOTIFY_SOCK': path}):
                server = await start_server(self.sink)
            forward = Mock(side_effect=lambda payload: http.forward_unix(path, payload))
            ingress = http.NotifyIngress(TOKEN, {'alerts': TARGET}, forward)
            title, text, source = '🙂' * 100, '📣' * 1900, 's' * 32
            raw = encode_line({'target': 'alerts', 'text': text, 'title': title, 'source': source,
                               'severity': 'error'})
            self.assertLessEqual(len(raw), BODY_LIMIT)
            async with server:
                self.assertEqual(await asyncio.to_thread(ingress.submit, BODY, 'retry'), (400, {}, {}))
                channel.create_thread.assert_not_called()
                status, _, _ = await asyncio.to_thread(ingress.submit, raw, 'retry')
                self.assertEqual(status, 202)
                self.assertLessEqual(len(encode_line(forward.call_args.args[0])), WIRE_LIMIT)
            channel.create_thread.assert_awaited_once_with(name=title, content=f'[error] {source}: {text}',
                                                          allowed_mentions=self.no_mentions, suppress_embeds=True)

    async def test_peer_denied_before_reading(self):
        peer = Mock()
        peer.getsockopt.return_value = struct.pack('3i', 1, 1000, self.sink.gid + 1)
        writer = Mock()
        writer.get_extra_info.return_value = peer
        reader = AsyncMock()
        await self.sink.handle(reader, writer)
        reader.readline.assert_not_awaited()
        writer.write.assert_not_called()
        writer.close.assert_called_once()

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux peer credentials required')
    async def test_real_unix_forward_with_stubbed_discord_send(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'notify.sock'
            with patch.dict(os.environ, {'HERMES_DISCORD_NOTIFY_SOCK': str(path)}):
                server = await start_server(self.sink)
            async with server:
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o660)
                self.assertEqual(path.stat().st_gid, self.sink.gid)
                path = str(path)
                self.assertTrue(await asyncio.to_thread(http.forward_unix, path, self.payload))
                self.send.side_effect = RuntimeError()
                self.assertFalse(await asyncio.to_thread(http.forward_unix, path, self.payload))
            self.assertEqual(self.send.await_count, 2)


if __name__ == '__main__':
    unittest.main()
