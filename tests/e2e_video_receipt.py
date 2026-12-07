"""Real MP4 decoder/normalizer boundary checks on Oracle; no model or Discord I/O."""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch


async def main(args):
    sys.path.insert(0, str(args.source / 'scripts/yaniko' if args.source
                           else Path('/usr/local/libexec/yaniko-bot-discord')))
    import attach_video as attach
    import bilibili_video as bili
    import aiohttp
    from generated_video import validate_video, VideoError

    def fixture(duration):
        return subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-nostdin',
            '-f', 'lavfi', '-i', 'color=blue:s=64x64:r=1', '-f', 'lavfi',
            '-i', 'sine=frequency=440:sample_rate=16000', '-t', str(duration - 1.128),
            '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast', '-c:a', 'aac', '-b:a', '24k',
            '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True).stdout

    def metadata(raw):
        fd = os.memfd_create('synthetic-receipt')
        try:
            os.write(fd, raw)
            result = subprocess.run(['/usr/bin/ffprobe', '-v', 'error',
                '-show_entries', 'format=duration:stream=codec_type', '-of', 'json',
                f'/proc/self/fd/{fd}'], pass_fds=(fd,), capture_output=True, check=True)
            return json.loads(result.stdout)
        finally:
            os.close(fd)

    small = fixture(2)
    result = await attach.prepare_video(small)
    assert base64.b64decode(result.b64) == small
    state = {'videoData': {'bvid': 'BV126nt6GE4W', 'pages': [
        {'page': 1, 'cid': 123, 'duration': 2}]},
        'defaultWbiKey': {'wbiImgKey': 'a' * 32, 'wbiSubKey': 'b' * 32}}
    media_url = 'https://fixture.bilivideo.com/video.mp4'
    requests = []
    class Response:
        status = 200
        content_length = None
        def __init__(self, raw):
            self.raw = raw
            self.content = self
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def iter_chunked(self, size):
            for offset in range(0, len(self.raw), 113):
                yield self.raw[offset:offset + 113]
    class Session:
        def __init__(self, **kwargs):
            assert kwargs['trust_env'] is False
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, url, *, allow_redirects):
            assert allow_redirects is False
            requests.append(url)
            if url.startswith('https://www.bilibili.com/'):
                return Response(('window.__INITIAL_STATE__=' + json.dumps(state) + ';').encode())
            if url.startswith('https://api.bilibili.com/x/player/wbi/playurl?'):
                assert 'cid=123' in url and 'w_rid=' in url
                return Response(json.dumps({'code': 0, 'data': {'timelength': 2000,
                    'durl': [{'url': media_url, 'size': len(small)}]}}).encode())
            assert url == media_url
            return Response(small)
    with patch.object(aiohttp, 'ClientSession', Session):
        result = await bili.receive('https://www.bilibili.com/video/BV126nt6GE4W/')
        assert base64.b64decode(result.b64) == small and len(requests) == 3
        media_url = 'https://upos-hz-mirrorakam.akamaized.net/video.mp4'
        result = await bili.receive('https://www.bilibili.com/video/BV126nt6GE4W/')
        assert base64.b64decode(result.b64) == small
        media_url = 'https://arbitrary.akamaized.net/private.mp4'
        requests.clear()
        try:
            await bili.receive('https://www.bilibili.com/video/BV126nt6GE4W/')
        except attach.VideoAttachmentError as exc:
            assert exc.category == 'video_download' and exc.phase == 'media_url'
        else:
            raise AssertionError('foreign media host accepted')
        assert len(requests) == 2
        state['videoData']['bvid'] = 'BV0000000000'
        requests.clear()
        try:
            await bili.receive('https://www.bilibili.com/video/BV126nt6GE4W/')
        except attach.VideoAttachmentError:
            pass
        else:
            raise AssertionError('wrong source video accepted')
        assert len(requests) == 1
    for seconds in (61, 1200):
        original = fixture(seconds)
        result = await attach.prepare_video(original)
        normalized = base64.b64decode(result.b64)
        validate_video(normalized)
        meta = metadata(normalized)
        assert abs(float(meta['format']['duration']) - seconds) < 2
        assert {s['codec_type'] for s in meta['streams']} == {'video', 'audio'}
        assert normalized != original and len(normalized) <= 8 * 1024 * 1024
    try:
        await attach.prepare_video(fixture(1202))
    except attach.VideoAttachmentError as exc:
        assert exc.category == 'video_limit'
    else:
        raise AssertionError('overlong source accepted')
    try:
        await attach.download(NS(size=attach.MAX_BYTES + 1))
    except attach.VideoAttachmentError as exc:
        assert exc.category == 'video_limit'
    else:
        raise AssertionError('oversize source accepted')
    large = small + (9 * 1024 * 1024).to_bytes(4, 'big') + b'free' + bytes(9 * 1024 * 1024 - 8)
    try:
        validate_video(large)
    except VideoError:
        pass
    else:
        raise AssertionError('model wire limit widened')
    with patch.object(attach, 'download', return_value=large):
        result = await attach.receive_video(NS())
    validate_video(base64.b64decode(result.b64))
    print('PASS: real MP4 receipt >8MiB and 61/1200 seconds -> full audio/video <=8MiB; small original preserved')
    print('PASS: >32MiB and >1200 seconds rejected; existing model wire bound preserved')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    asyncio.run(main(parser.parse_args()))
