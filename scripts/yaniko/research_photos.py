"""Turn-local photos from public source pages selected during Discord research."""
import asyncio
from html.parser import HTMLParser
from io import BytesIO
import ipaddress
import re
import unicodedata
from urllib.parse import urljoin

import aiohttp
from PIL import Image
from yarl import URL

from attach_image import ALLOWED_TYPES, AttachmentError, prepare_for_model, validate_image

PHOTO_GUIDANCE = (
    '제품 추천·비교, 장소·명소·공개 프로젝트 등 실제 대상을 조사해 설명할 때, 외형이 선택이나 이해에 도움이 되면 '
    '본문을 완성한 뒤 별도 마지막 줄에 `사진 자료 · [원문에 표시된 대상명](https://원문페이지) · [대상명](https://원문페이지)` '
    '형식으로 최대 3개 링크를 적는다. 제조사·장소·프로젝트 운영자가 공개한 대상별 페이지를 우선한다. '
    '한 대상의 공식 페이지에 사진이 있는지 불분명하면 대표 사진이 있는 다른 원문을 같은 대상명으로 함께 적어도 된다. '
    '링크 이름은 원문에 표시된 모델명이나 장소명만 쓰고 출처 이름을 괄호로 넣지 않는다. 사진이 확인된 원문을 우선한다. '
    '장소는 운영기관의 사진이 있거나 현장 사진을 싣는 관광기관·공개 백과 자료를 고른다. 로고·약도·안내 제목은 피한다. '
    '실제로 확인한 원문 페이지 URL만 쓰고 '
    '직접 이미지 주소, 검색 결과 페이지, 색인, 추정 URL은 쓰지 않는다. 사진 첨부 여부를 본문에서 미리 말하지 않는다. '
    '시세·일반 뉴스·정의처럼 사진이 설명에 도움이 되지 않거나 사용자가 텍스트만 요청하면 이 줄을 붙이지 않는다.'
)
NO_PHOTOS = re.compile(
    r'(?:텍스트|글|문자|링크)\s*(?:로)?\s*만|(?:사진|이미지|첨부)(?:은|는|을|를)?\s*'
    r'(?:빼|없이|말고|생략|제외|넣지\s*마|붙이지\s*마|첨부하지\s*마)|'
    r'\b(?:text[ -]?only|(?:no|without)\s+(?:photos?|images?|attachments?))\b', re.I)

SOURCE_LINE = re.compile(r'^\s*(?:[-*]\s+)?(?:\*\*)?사진 자료(?:\*\*)?\s*[·:：]\s*(?:\*\*)?\s*(.+)$')
SOURCE_LINK = re.compile(r'\[([^\[\]\x00-\x1f]{2,100})\]\(<?(https://[^\s<>()]{1,600})>?\)')
PUBLISHER_SUFFIX = re.compile(
    r'\s+(?:\([^()]*(?:공식|스토어|제조사|\bofficial\b|\bstore\b)[^()]*\)|공식|official)\s*$', re.I)
HOST = re.compile(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z][a-z0-9-]*\Z')
GENERIC_ASSET = re.compile(
    r'(?:^|[-_/.])(?:logo|favicon|placeholder|default|social[-_]?(?:share|card)|map|diagram)(?:[-_/.@]|$)'
    r'|(?:^|/)(?:sp|pc)?title[^/]*\.(?:png|jpe?g|webp)$', re.I)
GALLERY_SECTION = re.compile(r'/(?:gallery|photos|photo-gallery)(?:/|$)', re.I)
MAX_PHOTOS = 3
MAX_PAGE_BYTES = 512 * 1024
MAX_ASSET_BYTES = 5 * 1024 * 1024
MIN_PHOTO_EDGE = 160
TOTAL_TIMEOUT = 8
PHOTO_SLOTS = asyncio.Semaphore(2)


def source_line(answer):
    """Keep the answer body and project only the reserved final line."""
    body, sep, tail = str(answer).rstrip().rpartition('\n')
    line = SOURCE_LINE.fullmatch(tail) if sep and body.strip() else None
    if line is None:
        return str(answer), []
    links = []
    for part in line[1].split(' · '):
        if len(links) >= MAX_PHOTOS:
            break
        match = SOURCE_LINK.fullmatch(part.strip())
        if match is None:
            continue
        label, url = match.groups()
        label = PUBLISHER_SUFFIX.sub('', label).strip()
        if not any(url == source for _, source in links):
            links.append((label, url))
    return body.rstrip(), links


def public_https(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) <= 32 or c == '\\' for c in value):
        raise ValueError('invalid source URL')
    url = URL(value)
    host = url.raw_host or ''
    if (url.scheme != 'https' or url.raw_user is not None or url.raw_password is not None or url.port != 443
            or not HOST.fullmatch(host) or '..' in host
            or host.endswith(('.localhost', '.local', '.internal', '.netbird.cloud'))):
        raise ValueError('invalid source URL')
    return url.with_fragment(None)


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=0):
        # aiohttp connects to these numeric addresses with the original TLS hostname.
        answers = await super().resolve(host, port, family)
        for item in answers:
            ip = ipaddress.ip_address(item['host'])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved
                    or isinstance(ip, ipaddress.IPv6Address) and
                    (ip.scope_id is not None or ip in ipaddress.IPv6Network('64:ff9b::/96'))):
                raise OSError('non-public source address')
        if not answers:
            raise OSError('no source address')
        return answers


def words(text):
    return re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', text).casefold())


class SourcePage(HTMLParser):
    def __init__(self, label):
        super().__init__(convert_charrefs=True)
        self.name = ''.join(words(label))
        self.metadata = {}
        self.images = []
        self.gallery_images = []
        self.gallery_links = []
        self.title = []
        self.in_title = False

    def names_subject(self, text):
        if len(self.name) < 2:
            return False
        parts = words(text[:500])
        for index, word in enumerate(parts):
            joined = word
            for next_word in parts[index + 1:]:
                if len(joined) >= len(self.name):
                    break
                joined += next_word
            if joined == self.name:
                return True
        return False

    def handle_starttag(self, tag, attrs):
        if tag == 'title':
            self.in_title = True
        elif tag == 'meta':
            values = dict(attrs)
            key = (values.get('property') or values.get('name') or '').lower()
            if key in {'og:title', 'og:type', 'og:image', 'og:image:secure_url', 'og:image:alt', 'twitter:image'}:
                if content := values.get('content'):
                    self.metadata.setdefault(key, content.strip())
        elif tag == 'a' and len(self.gallery_links) < 4:
            href = dict(attrs).get('href') or ''
            if GALLERY_SECTION.search(href.partition('?')[0]) and href not in self.gallery_links:
                self.gallery_links.append(href)
        elif tag == 'img':
            values = dict(attrs)
            src = values.get('data-src') or values.get('src') or ''
            path = src.partition('?')[0]
            if src and not GENERIC_ASSET.search(path):
                if len(self.images) < 2 and self.names_subject(values.get('alt') or ''):
                    self.images.append(src)
                if len(self.gallery_images) < 2 and GALLERY_SECTION.search(path):
                    self.gallery_images.append(src)

    def handle_endtag(self, tag):
        if tag == 'title':
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)

    def titled(self):
        return self.names_subject(self.metadata.get('og:title') or ' '.join(self.title))

    def candidates(self, url):
        yield from self.images
        product_page = self.metadata.get('og:type') == 'product' and self.titled()
        named_preview = self.names_subject(self.metadata.get('og:image:alt', ''))
        for key in ('og:image:secure_url', 'og:image', 'twitter:image'):
            if asset := self.metadata.get(key):
                if product_page or named_preview or self.names_subject(URL(asset).name):
                    yield asset
        if GALLERY_SECTION.search(url.path) and self.titled():
            yield from self.gallery_images

    def linked_gallery(self, url):
        if not self.titled() or GALLERY_SECTION.search(url.path):
            return None
        prefix = url.path.rstrip('/') + '/'
        for link in self.gallery_links:
            try:
                candidate = public_https(urljoin(str(url), link))
            except ValueError:
                continue
            if candidate.origin() == url.origin() and candidate.path.startswith(prefix) and GALLERY_SECTION.search(candidate.path):
                return candidate
        return None


async def fetch(session, source, *, image=False):
    url = public_https(source)
    limit = MAX_ASSET_BYTES if image else MAX_PAGE_BYTES
    for hop in range(3):
        async with session.get(url, allow_redirects=False) as response:
            if response.status in (301, 302, 303, 307, 308) and hop < 2 and response.headers.get('Location'):
                url = public_https(urljoin(str(url), response.headers['Location']))
                continue
            wanted = ALLOWED_TYPES if image else ('text/html', 'application/xhtml+xml')
            if (response.status != 200 or response.content_type not in wanted
                    or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                    or image and response.content_length and response.content_length > limit):
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                remaining = limit - len(body)
                if len(chunk) > remaining and image:
                    return None
                body.extend(chunk[:remaining])
                if not image and len(body) >= limit:
                    break
            return url, response.content_type, bytes(body)
    return None


async def find_photo(session, label, source):
    try:
        gallery = None
        attempted = set()
        for _ in range(2):
            page = await fetch(session, str(gallery) if gallery is not None else source)
            if page is None:
                return None
            url, _, body = page
            if gallery is not None and (url.origin() != gallery.origin() or url.path != gallery.path):
                return None
            parser = SourcePage(label)
            parser.feed(body.decode('utf-8', errors='replace'))
            for candidate in parser.candidates(url):
                try:
                    asset = public_https(urljoin(str(url), candidate))
                    if (asset in attempted or asset.host in {'opengraph.githubassets.com', 'avatars.githubusercontent.com'}
                            or GENERIC_ASSET.search(asset.path)):
                        continue
                    if len(attempted) >= 3:
                        return None
                    attempted.add(asset)
                    response = await fetch(session, str(asset), image=True)
                    if response is None:
                        continue
                    _, mime, raw = response
                    data = validate_image(raw, mime)
                    with Image.open(BytesIO(data)) as image:
                        if min(image.size) < MIN_PHOTO_EDGE:
                            continue
                    return label, str(url), prepare_for_model(data)
                except (ValueError, OSError, aiohttp.ClientError, AttachmentError):
                    continue
            gallery = parser.linked_gallery(url)
            if gallery is None:
                return None
    except (ValueError, OSError, aiohttp.ClientError):
        return None
    return None


async def collect(links):
    if not links:
        return []
    tasks = []
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT), PHOTO_SLOTS:
            resolver = PublicResolver()
            try:
                connector = aiohttp.TCPConnector(resolver=resolver, limit=MAX_PHOTOS, force_close=True)
                async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=4),
                                                 auto_decompress=False, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                                 headers={'Accept-Encoding': 'identity', 'User-Agent': 'Mozilla/5.0',
                                                          'Connection': 'close'}) as session:
                    async with asyncio.TaskGroup() as group:
                        for label, url in links:
                            tasks.append(group.create_task(find_photo(session, label, url)))
            finally:
                await resolver.close()
    except TimeoutError:
        pass
    results = []
    names, images = set(), set()
    for task in tasks:
        if not task.cancelled() and (photo := task.result()) is not None:
            label, _, data = photo
            name = ''.join(words(label))
            if name not in names and data not in images:
                results.append(photo)
                names.add(name)
                images.add(data)
    return results
