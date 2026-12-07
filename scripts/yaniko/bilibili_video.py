"""Public Bilibili MP4 receipt; no cookies, redirects or persistent downloads."""
import asyncio
import json
import hashlib
import re
import time
from urllib.parse import urlsplit, parse_qs, urlencode

from attach_video import MAX_BYTES, MAX_DURATION, VideoAttachmentError, prepare_video

CDN_HOSTS = frozenset({'upos-hz-mirrorakam.akamaized.net'})

def video_url(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError('invalid Bilibili URL')
    p = urlsplit(url)
    match = re.fullmatch(r'/(?:zh-Hans/|zh-Hant/)?video/(BV[0-9A-Za-z]{10})/?', p.path)
    if (p.scheme != 'https' or p.hostname not in ('www.bilibili.com', 'bilibili.com')
            or p.username or p.password or p.port or not match):
        raise ValueError('invalid Bilibili URL')
    pages = parse_qs(p.query).get('p', ['1'])
    if len(pages) != 1 or not re.fullmatch(r'[1-9][0-9]{0,2}', pages[0]):
        raise ValueError('invalid Bilibili page')
    return 'https://www.bilibili.com/zh-Hans/video/' + match[1] + '/?p=' + pages[0]


async def download(url):
    import aiohttp
    url = video_url(url)
    identifier = urlsplit(url).path.split('/')[-2]
    page = int(parse_qs(urlsplit(url).query)['p'][0])
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': url}
    async def read(session, target, limit):
        async with session.get(target, allow_redirects=False) as response:
            if response.status != 200:
                raise VideoAttachmentError('video_download')
            if response.content_length is not None and response.content_length > limit:
                raise VideoAttachmentError('video_limit')
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise VideoAttachmentError('video_limit')
            return bytes(data)
    phase = 'page'
    try:
        async with asyncio.timeout(120):
            async with aiohttp.ClientSession(headers=headers, trust_env=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    timeout=aiohttp.ClientTimeout(total=25)) as session:
                html = (await read(session, url, 2 * 1024 * 1024)).decode('utf-8')
                state = json.JSONDecoder().raw_decode(html.split('window.__INITIAL_STATE__=', 1)[1])[0]
                video = state['videoData']
                if video['bvid'] != identifier:
                    raise ValueError()
                parts = video['pages']
                part = next(p for p in parts if p['page'] == page)
                if not 0 < part['duration'] <= MAX_DURATION:
                    raise VideoAttachmentError('video_limit')
                phase = 'signing'
                keys = state['defaultWbiKey']
                raw = keys['wbiImgKey'] + keys['wbiSubKey']
                order = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
                         27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13)
                signing = ''.join(raw[i] for i in order)
                params = {'bvid': identifier, 'cid': int(part['cid']), 'qn': 16, 'fnval': 1,
                          'platform': 'html5', 'high_quality': 0, 'wts': int(time.time())}
                query = urlencode(sorted(params.items()))
                query += '&w_rid=' + hashlib.md5((query + signing).encode()).hexdigest()
                api = 'https://api.bilibili.com/x/player/wbi/playurl?' + query
                phase = 'playurl'
                value = json.loads(await read(session, api, 256 * 1024))
                if value['code'] != 0:
                    raise ValueError()
                stream = value['data']
                phase = 'stream_metadata'
                if not 0 < stream['timelength'] <= MAX_DURATION * 1000 or len(stream['durl']) != 1:
                    raise VideoAttachmentError('video_limit')
                media = stream['durl'][0]
                if not 0 < media['size'] <= MAX_BYTES:
                    raise VideoAttachmentError('video_limit')
                target = urlsplit(media['url'])
                phase = 'media_url'
                if (target.scheme != 'https' or not ((target.hostname or '').endswith('.bilivideo.com')
                        or target.hostname in CDN_HOSTS)
                        or target.username or target.password or target.port):
                    raise ValueError()
                phase = 'download'
                data = await read(session, media['url'], MAX_BYTES)
                if len(data) != media['size']:
                    raise ValueError()
            return data
    except TimeoutError:
        raise VideoAttachmentError('video_timeout', phase=phase) from None
    except (aiohttp.ClientError, ValueError, KeyError, IndexError, TypeError, StopIteration):
        raise VideoAttachmentError('video_download', phase=phase) from None


async def receive(url):
    try:
        async with asyncio.timeout(120):
            return await prepare_video(await download(url))
    except TimeoutError:
        raise VideoAttachmentError('video_timeout', phase='prepare') from None
