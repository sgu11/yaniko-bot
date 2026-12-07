"""Bounded Discord MP4 receipt and validated original video, entirely in RAM."""
import asyncio
import base64
import json
import math
import os

from attach_image import AttachmentError, validate_target

MAX_BYTES = 32 * 1024 * 1024
MAX_DURATION = 1200
ERROR_TEXT = {
    'video_download': '영상을 내려받다 끊겼다냐. 잠깐 뒤에 다시 불러달라냐.',
    'video_limit': '영상은 32MiB, 20분 안으로 보내달라냐.',
    'video_format': '이 영상은 읽기 어렵다냐. MP4로 다시 보내달라냐.',
    'video_timeout': '영상을 읽을 준비를 하다 시간이 다 됐다냐. 조금 짧게 잘라서 보내달라냐.',
    'video_edit': '영상은 받았다냐. 아직 영상 자체를 이어 붙이거나 고치는 건 못 한다냐. 새 영상의 시작으로 쓸 장면을 이미지로 보내달라냐.',
}


class VideoAttachmentError(Exception):
    def __init__(self, category, *, phase=None):
        self.category = category
        self.phase = phase
        super().__init__(category)


class ReceivedVideo:
    def __init__(self, data, duration):
        self.b64 = base64.b64encode(data).decode('ascii')
        self.duration = duration


def video_attachment(message):
    files = getattr(message, 'attachments', None) or []
    if len(files) == 1 and getattr(files[0], 'content_type', None) == 'video/mp4':
        return files[0]
    return None


async def download(item):
    import aiohttp
    try:
        if type(item.size) is not int or not 0 < item.size <= MAX_BYTES:
            raise VideoAttachmentError('video_limit')
        validate_target(item.url)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),
                                         cookie_jar=aiohttp.DummyCookieJar(), trust_env=False) as session:
            for attempt in range(2):
                try:
                    async with session.get(item.url, allow_redirects=False) as response:
                        if response.status != 200:
                            if attempt == 0 and (response.status == 429 or response.status >= 500):
                                await asyncio.sleep(.25)
                                continue
                            raise VideoAttachmentError('video_download')
                        if response.content_length is not None and response.content_length > MAX_BYTES:
                            raise VideoAttachmentError('video_limit')
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            data.extend(chunk)
                            if len(data) > MAX_BYTES:
                                raise VideoAttachmentError('video_limit')
                        return bytes(data)
                except (TimeoutError, aiohttp.ClientError):
                    if attempt:
                        raise VideoAttachmentError('video_download') from None
                    await asyncio.sleep(.25)
    except AttachmentError:
        raise VideoAttachmentError('video_download') from None


async def run_decoder(args, fd, limit, timeout=20):
    process = await asyncio.create_subprocess_exec(*args, pass_fds=(fd,),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output = bytearray()
        async with asyncio.timeout(timeout):
            while chunk := await process.stdout.read(65536):
                output.extend(chunk)
                if len(output) > limit:
                    raise VideoAttachmentError('video_format')
            if await process.wait() != 0:
                raise VideoAttachmentError('video_format')
        return bytes(output)
    except TimeoutError:
        raise VideoAttachmentError('video_timeout') from None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def prepare_video(data):
    from generated_video import validate_video, VideoError
    try:
        validate_video(data, max_bytes=MAX_BYTES)
        fd = os.memfd_create('hermes-video', os.MFD_CLOEXEC)
        try:
            with os.fdopen(os.dup(fd), 'wb') as stream:
                stream.write(data)
            source = f'/proc/self/fd/{fd}'
            common = ['-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov']
            meta = json.loads(await run_decoder(['/usr/bin/ffprobe', *common,
                '-show_entries', 'format=duration:stream=codec_type,width,height',
                '-of', 'json', source], fd, 16384))
            duration = float(meta['format']['duration'])
            video = next(s for s in meta['streams'] if s['codec_type'] == 'video')
            if (not math.isfinite(duration) or not 0 < duration <= MAX_DURATION
                    or not 0 < video['width'] <= 4096 or not 0 < video['height'] <= 4096
                    or video['width'] * video['height'] > 8 * 1024 * 1024):
                raise VideoAttachmentError('video_limit')
            if len(data) > 8 * 1024 * 1024 or duration > 60:
                bitrate = max(24000, min(160000, int(7 * 1024 * 1024 * 8 / duration) - 32000))
                data = await run_decoder(['/usr/bin/ffmpeg', '-nostdin', *common,
                    '-threads', '1', '-i', source, '-map', '0:v:0', '-map', '0:a:0?',
                    '-vf', "fps=1,scale='min(480,iw)':-2", '-filter_threads', '1',
                    '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast',
                    '-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(bitrate * 2),
                    '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ac', '1', '-ar', '16000',
                    '-b:a', '24k', '-map_metadata', '-1', '-movflags', 'frag_keyframe+empty_moov',
                    '-f', 'mp4', 'pipe:1'], fd, 8 * 1024 * 1024, timeout=90)
                validate_video(data)
            return ReceivedVideo(data, duration)
        finally:
            os.close(fd)
    except VideoAttachmentError:
        raise
    except (VideoError, ValueError, KeyError, StopIteration, OSError, AttachmentError):
        raise VideoAttachmentError('video_format') from None


async def receive_video(item):
    try:
        async with asyncio.timeout(120):
            return await prepare_video(await download(item))
    except TimeoutError:
        raise VideoAttachmentError('video_timeout') from None
