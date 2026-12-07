"""Oracle root-only video error workflow; real relay/worker/proxy Unix sockets.

Stub HTTPS responses only. No live model jobs, credentials or Discord sends.
--source loads a reviewed checkout; otherwise verify installed artifacts.
"""
import argparse
import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def main(args):
    assert os.geteuid() == 0, 'run on Oracle as root for the existing peer-UID boundary'
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import generated_video as video
    import generated_image, image_profiles, model_profiles, video_analysis, x_post, naver_stock
    proxy = load('video_error_proxy', root / 'model-proxy.py' if args.source else '/usr/local/libexec/yaniko-bot-model-proxy')
    worker = load('video_error_worker', root / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    relay = load('video_error_relay', root / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    assert proxy.generated_video is video and worker.generated_video is video
    marker = 'PRIVATE_DIAGNOSTIC_SENTINEL'
    start = (200, {'request_id': 'synthetic-job'})
    cases = [
        ('poll_content', [start, (400, {'error': 'Video generation rejected by content moderation. ' + marker})], 'content_rejected', 'poll', 400),
        ('submit_content_code', [(403, {'error': {'code': 'content_policy_violation', 'message': marker}})], 'content_rejected', 'submit', 403),
        ('failed_state_content', [start, (200, {'status': 'failed', 'error': {'code': 'moderation_blocked'}})], 'content_rejected', 'poll', 200),
        ('poll_generic', [start, (400, {'error': 'Invalid request id ' + marker})], 'status_unavailable', 'poll', 400),
        ('moderation_service_unavailable', [start, (400, {'error': 'Content moderation service unavailable ' + marker})], 'status_unavailable', 'poll', 400),
        ('moderation_service_failed', [start, (400, {'error': 'Request rejected: content moderation service failed ' + marker})], 'status_unavailable', 'poll', 400),
        ('not_blocked', [start, (400, {'error': 'Content moderation did not block or reject this request ' + marker})], 'status_unavailable', 'poll', 400),
        ('submit_generic', [(400, {'error': marker})], 'provider_rejected', 'submit', 400),
        ('authentication', [(401, {'error': marker})], 'provider_auth_failed', 'submit', 401),
        ('provider_limit', [start, (429, {'error': marker})], 'provider_rate_limit', 'poll', 429),
        ('malformed_error', [start, (400, b'not json ' + marker.encode())], 'status_unavailable', 'poll', 400),
        ('oversize_error', [start, (400, b'x' * 8193)], 'status_unavailable', 'poll', 400),
        ('poll_timeout', [start, TimeoutError()], 'timeout', 'poll', None),
    ]
    guild_id, channel_id, user_id, bot_id = (10000000000000000 + n for n in range(1, 5))
    settings = relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id)
    with tempfile.TemporaryDirectory(prefix='video-errors-') as temp:
        backend = proxy.Server(temp + '/backend.sock', proxy.Handler)
        backend.image_credential = 'synthetic-key'
        backend.ledger_dir = temp
        proxy_server = proxy.UsageServer(temp + '/proxy.sock', proxy.UsageHandler)
        proxy_server.model_server = backend
        proxy_server.ledger_dir = temp
        worker_server = worker.Server(temp + '/worker.sock', worker.Handler)
        servers = (proxy_server, worker_server)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for thread in threads:
            thread.start()
        try:
            with patch.object(video, 'PROXY_SOCKET', temp + '/proxy.sock'), patch.object(relay, 'WORKER_SOCKET', temp + '/worker.sock'):
                for name, responses, category, phase, status in cases:
                    pending, calls = list(responses), []

                    def https(host, **kwargs):
                        assert host == 'cpa.example.invalid'
                        value = pending.pop(0)
                        conn = Mock()
                        def request(method, route, *args):
                            assert method in ('POST', 'GET') and route.startswith('/v1/videos/')
                            calls.append(method)
                        conn.request.side_effect = request
                        if isinstance(value, Exception):
                            conn.getresponse.side_effect = value
                        else:
                            response = Mock(status=value[0])
                            body = value[1] if isinstance(value[1], bytes) else json.dumps(value[1]).encode()
                            response.read1 = io.BytesIO(body).read
                            conn.getresponse.return_value = response
                        return conn

                    channel = NS(id=channel_id, send=AsyncMock(return_value=NS(id=100)))
                    event = NS(id=1, content=f'<@{bot_id}> 파란 큐브가 도는 3초 영상 만들어줘',
                               channel=channel, guild=NS(id=guild_id), author=NS(id=user_id, bot=False),
                               mentions=[NS(id=bot_id)], attachments=[], webhook_id=None, reference=None,
                               created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
                               to_reference=lambda **_: NS(message_id=1, channel_id=channel_id))
                    async def send(target, text, *, failed=False):
                        assert failed and text == video.ERROR_TEXT[category]
                        return await relay.send_text(target, text, reply_source=relay.response_reference(event, failed=failed))
                    app = relay.Relay(settings)
                    logs = io.StringIO()
                    with patch.object(video, 'CPA_HOST', 'cpa.example.invalid'), \
                            patch.object(video.http.client, 'HTTPSConnection', side_effect=https), contextlib.redirect_stdout(logs):
                        await app.handle(event, bot_id, send)
                    assert not pending and calls.count('POST') == 1
                    assert calls.count('GET') == len(responses) - 1
                    channel.send.assert_awaited_once()
                    assert channel.send.await_args.kwargs['reference'].message_id == event.id
                    assert not channel.send.await_args.kwargs['allowed_mentions'].replied_user
                    assert not app.conversation.turns and app.completed == 0
                    assert worker_server.wait_idle(2)
                    assert marker not in logs.getvalue()
                    records = [json.loads(line) for line in logs.getvalue().splitlines()]
                    failure = [r for r in records if r.get('category') == 'video_failed']
                    expected = {'category': 'video_failed', 'error_category': category, 'phase': phase}
                    if status is not None:
                        expected['upstream_status'] = status
                    assert failure == [expected], (name, failure)
                    print(json.dumps({'case': name, 'category': category, 'phase': phase, 'passed': True}), flush=True)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()
            backend.server_close()
            for thread in threads:
                thread.join()
    print('PASS: video classification, fixed private-safe diagnostics, failure replies, no retries')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    asyncio.run(main(parser.parse_args()))
