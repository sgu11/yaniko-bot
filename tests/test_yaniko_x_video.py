import copy
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from test_yaniko_x_post import x_post, node, URL
from test_yaniko_discord_relay import relay, message, SETTINGS, BOT
from attach_video import ReceivedVideo, VideoAttachmentError, MAX_BYTES
import video_analysis

VIDEO='https://video.twimg.com/ext_tw_video/123/pu/vid/avc1/320x180/test.mp4?tag=12'
def video_node(identifier):
    value=node(identifier)
    value['legacy']['extended_entities']['media']=[{'type':'video','video_info':{'variants':[
        {'content_type':'application/x-mpegURL','url':'https://video.twimg.com/list.m3u8'},
        {'content_type':'video/mp4','url':VIDEO,'bitrate':256000},
        {'content_type':'video/mp4','url':VIDEO.replace('320x180','1280x720'),'bitrate':2000000}]}}]
    return value

def result():
    return x_post.project_detail({'data':[video_node('123'),video_node('321')]},{'url':URL})

class XVideoTests(unittest.IsolatedAsyncioTestCase):
    def test_projection_identity_mp4_selection_and_url_rejection(self):
        value=result()
        self.assertEqual(value['post']['video_urls'],[VIDEO])
        self.assertEqual(value['quoted_posts'],[])
        self.assertEqual(value['post']['media_urls'],[])
        for url in ('http://video.twimg.com/a.mp4',VIDEO.replace('video.twimg.com','video.twimg.com.evil'),
                    VIDEO.replace('test.mp4','../test.mp4'),VIDEO+'#x','https://127.0.0.1/a.mp4'):
            bad=copy.deepcopy(value);bad['post']['video_urls']=[url]
            with self.assertRaises(ValueError):x_post.validate_result(bad,{'url':URL})

    async def test_receive_same_channel_reply_focal_video_and_body_only(self):
        channel=NS(id=1,fetch_message=AsyncMock(return_value=NS(id=1,content=URL,channel=NS(id=1))))
        event=NS(id=2,content='본문 번역과 영상 내용 요약좀',channel=channel,reference=NS(channel_id=1,message_id=1))
        video=ReceivedVideo(b'synthetic',1)
        with patch.object(x_post,'fetch_post',return_value=result()),patch.object(x_post,'fetch_video',AsyncMock(return_value=video)) as fetch:
            context,media=await x_post.receive_context(event,event.content,worker_socket='/synthetic')
            self.assertIs(media,video);self.assertIn('원문 123',context);fetch.assert_awaited_once_with(VIDEO)
            fetch.reset_mock()
            _,media=await x_post.receive_context(event,'본문만 번역, 영상 빼고',worker_socket='/synthetic')
            self.assertEqual(media,[]);fetch.assert_not_awaited()

    async def test_download_no_redirects_bounded_bytes_and_preparation(self):
        class Chunks:
            async def iter_chunked(self,n):
                yield b'x'*(MAX_BYTES+1)
        response=NS(status=200,content_length=None,content=Chunks())
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def get(*args,**kwargs):
            self.assertFalse(kwargs['allow_redirects']);yield response
        session=NS(get=get)
        @asynccontextmanager
        async def client(*args,**kwargs):
            self.assertFalse(kwargs['trust_env']);yield session
        with patch('aiohttp.ClientSession',client),patch('attach_video.prepare_video',AsyncMock()) as prepare:
            with self.assertRaises(VideoAttachmentError) as exc:await x_post.fetch_video(VIDEO)
            self.assertEqual(exc.exception.category,'video_limit');prepare.assert_not_awaited()
            response.status=302
            with self.assertRaises(VideoAttachmentError):await x_post.fetch_video(VIDEO)
            response.status=200
            class Small:
                async def iter_chunked(self,n):yield b'synthetic-mp4'
            response.content=Small()
            await x_post.fetch_video(VIDEO)
            prepare.assert_awaited_once_with(b'synthetic-mp4')
