"""Fixed video provider, queue boundary and Discord attachment contracts."""
from contextlib import closing
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts/yaniko'))
import generated_video as v
from test_yaniko_discord_relay import relay,SETTINGS,message,BOT
from test_yaniko_discord_worker import w
from test_yaniko_proxy import proxy

def movie():
    return b''.join((12).to_bytes(4,'big')+kind+b'test' for kind in (b'ftyp',b'moov',b'mdat'))

def payload():return v.request_payload('파란 큐브가 도는 3초 영상 만들어줘')

class VideoTests(unittest.TestCase):
    def test_route_and_parameter_boundaries(self):
        for text in ('고양이 영상 만들어줘','이 사진을 세로 비디오로 바꿔줘'):
            self.assertTrue(v.requested(text))
        for text in ('이 영상 설명해줘','영상을 만들지 말고 분석만 해줘','고양이 이미지 만들어줘'):
            self.assertFalse(v.requested(text))
        self.assertEqual(payload()['duration'],3)
        self.assertEqual(v.request_payload('세로 영상 만들어줘')['aspect_ratio'],'9:16')
        for text in ('0초 영상 만들어줘','16초 영상 만들어줘','-3초 영상 만들어줘','0.5초 영상 만들어줘'):
            with self.assertRaises(v.VideoError):v.request_payload(text)
        for bad in (dict(payload(),model='other'),dict(payload(),url='https://private'),dict(payload(),duration=True)):
            with self.assertRaises(v.VideoError):v.validate_request(bad)

    def test_provider_creates_once_polls_and_requires_fixed_model(self):
        responses=[{'request_id':'fixture-id'},{'status':'pending'},
                   {'status':'done','model':v.MODEL,'video':{'url':'https://vidgen.x.ai/fixture.mp4','respect_moderation':True}}]
        with patch.object(v,'_api',side_effect=responses) as api,patch.object(v.time,'sleep'),patch.object(v,'download_url',return_value=movie()) as download:
            self.assertEqual(v.generate('fixture-key',payload()),movie())
        self.assertEqual([c.args[1] for c in api.call_args_list],['POST','GET','GET'])
        self.assertEqual(api.call_args_list[0].args[3]['model'],v.MODEL)
        from test_yaniko_generated_image import fixture
        source=fixture()
        with patch.object(v,'_api',side_effect=[responses[0],responses[2]]) as api,patch.object(v,'download_url',return_value=movie()):
            v.generate('fixture-key',v.request_payload('이미지를 영상으로 만들어줘',[source]))
        self.assertEqual(api.call_args_list[0].args[3]['image']['url'],'data:'+source['mime']+';base64,'+source['b64'])
        for result in ({'status':'failed'}, {'status':'done','model':'wrong','video':{}}, {'status':'done','model':v.MODEL,'video':{'respect_moderation':False}}):
            with patch.object(v,'_api',side_effect=[responses[0],result]) as api,patch.object(v,'download_url') as download:
                with self.assertRaises(v.VideoError):v.generate('fixture-key',payload())
                self.assertEqual(api.call_count,2);download.assert_not_called()

    def test_download_rejects_foreign_hosts_and_bad_mp4(self):
        for url in ('http://vidgen.x.ai/x','https://vidgen.x.ai.evil/x','https://127.0.0.1/x','https://u:p@vidgen.x.ai/x','https://vidgen.x.ai:444/x'):
            with patch.object(v.http.client,'HTTPSConnection') as factory:
                with self.assertRaises(v.VideoError):v.download_url(url,99999999999)
                factory.assert_not_called()
        self.assertEqual(v.validate_video(movie()),movie())
        for raw in (b'fake',movie()[:-1],movie()+b'extra',movie()[12:]):
            with self.assertRaises(v.VideoError):v.validate_video(raw)

class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_discord_file_reply_and_no_retry_after_uncertain_send(self):
        import discord
        channel=NS(id=123,guild=NS(me=object()),permissions_for=lambda _:NS(attach_files=True),send=AsyncMock())
        source=NS(channel=channel,to_reference=lambda **kw:discord.MessageReference(message_id=456,channel_id=123,**kw))
        await v.send_video(channel,'done',movie(),reply_source=source)
        args=channel.send.await_args.kwargs
        self.assertEqual(args['reference'].message_id,456);self.assertFalse(args['allowed_mentions'].replied_user)
        self.assertEqual(args['file'].filename,'generated-video.mp4');self.assertTrue(args['file'].fp.closed)
        channel.send=AsyncMock(side_effect=OSError('uncertain'))
        with self.assertRaises(OSError):await v.send_video(channel,'done',movie(),reply_source=source)
        channel.send.assert_awaited_once()

    async def test_disabled_creation_bypasses_media_and_model(self):
        broker, images, send = AsyncMock(), AsyncMock(), AsyncMock()
        app = relay.Relay(SETTINGS, broker=broker, images=images)
        event = message(f'<@{BOT}> 파란 큐브가 도는 3초 영상 만들어줘')
        with patch.object(v, 'request_video') as upstream:
            await app.handle(event, BOT, send)
        send.assert_awaited_once_with(event.channel, '지금은 영상 생성이 비활성화돼 있다냐.')
        upstream.assert_not_called()
        images.assert_not_awaited()
        broker.assert_not_awaited()
        self.assertFalse(app.conversation.turns)


class EndpointTests(unittest.TestCase):
    def test_worker_and_proxy_reject_disabled_video_creation(self):
        for boundary, server_type, handler, status in (
                ('worker', w.Server, w.Handler, 404),
                ('model proxy', proxy.Server, proxy.Handler, 404),
                ('usage proxy', proxy.UsageServer, proxy.UsageHandler, 403)):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                endpoint = directory + '/video.sock'
                with server_type(endpoint, handler) as server:
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        with patch.object(proxy, 'peer_uid', return_value=1003), \
                                patch.object(v, 'generate') as generate, \
                                patch.object(v, 'request_video') as request_video, \
                                patch.object(v.http.client, 'HTTPSConnection') as upstream:
                            with closing(v.UnixConnection(endpoint, timeout=3)) as client:
                                client.request('POST', '/v1/video', json.dumps(payload()),
                                               {'Content-Type': 'application/json', 'X-Hermes-Operator': '1'})
                                response = client.getresponse()
                                self.assertEqual(response.status, status)
                                response.read()
                        generate.assert_not_called()
                        request_video.assert_not_called()
                        upstream.assert_not_called()
                    finally:
                        server.shutdown()
                        thread.join()
