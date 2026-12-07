import asyncio
import base64
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/yaniko'))
import attach_video as video
from test_yaniko_discord_relay import relay, message, SETTINGS, BOT, CHANNEL


class VideoReceiptTests(unittest.IsolatedAsyncioTestCase):
    def attachment(self):
        return NS(content_type='video/mp4', size=100, url='https://cdn.discordapp.com/attachments/1/2/v.mp4')

    async def test_nearest_video_does_not_fall_back_to_older_image(self):
        source=message(id=50, attachments=[self.attachment()],reference=NS(message_id=49,channel_id=CHANNEL))
        channel=NS(id=CHANNEL,fetch_message=AsyncMock(return_value=source))
        event=message(channel=channel,reference=NS(message_id=50,channel_id=CHANNEL))
        with patch('attach_video.receive_video',AsyncMock(side_effect=video.VideoAttachmentError('video_format'))):
            with self.assertRaises(video.VideoAttachmentError):await relay.receive_images(event)
        channel.fetch_message.assert_awaited_once_with(50)

    async def test_limits_fail_before_network(self):
        item=self.attachment();item.size=video.MAX_BYTES+1
        with self.assertRaises(video.VideoAttachmentError) as e:await video.download(item)
        self.assertEqual(e.exception.category,'video_limit')
        item.size=100;item.url='https://example.com/video.mp4'
        with self.assertRaises(video.VideoAttachmentError):await video.download(item)
        with self.assertRaises(video.VideoAttachmentError):await video.prepare_video(b'not mp4')

    async def test_decoder_cancellation_kills_and_reaps(self):
        process=NS(stdout=NS(read=AsyncMock(side_effect=asyncio.CancelledError)),returncode=None,
                   kill=lambda:None,wait=AsyncMock(return_value=-9))
        from unittest.mock import Mock
        process.kill=Mock()
        with patch('asyncio.create_subprocess_exec',AsyncMock(return_value=process)):
            with self.assertRaises(asyncio.CancelledError):await video.run_decoder(['decoder'],3,100)
        process.kill.assert_called_once();process.wait.assert_awaited_once()
