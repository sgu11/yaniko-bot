"""Bounded jpg/png/static WebP receipt for the external Discord relay.

Only messages whose every attachment is a small JPEG/PNG/WebP pass the metadata
gate; anything else keeps the previous ignore behavior. Downloads pin the
Discord CDN host, follow at most two same-host redirects, and validate magic
bytes plus Pillow bounds. Bytes stay in memory for the turn only: they are
never persisted and never logged.
"""
import asyncio
import warnings
from io import BytesIO
from urllib.parse import urljoin, urlsplit

CDN_HOST = "cdn.discordapp.com"
ATTACHMENT_PREFIX = "/attachments/"
ALLOWED_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
MODEL_MIMES = frozenset({"image/jpeg", "image/png"})
MAGIC = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF"}
MAX_ATTACHMENTS = 2
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
REQUEST_TIMEOUT = 5
TOTAL_TIMEOUT = 15
DOWNLOAD_ATTEMPTS = 2
RETRY_DELAY = 0.25
MIN_DIMENSION = 16
MAX_DIMENSION = 4096
MAX_IMAGE_PIXELS = 8 * 1024 * 1024
MODEL_MAX_DIMENSION = 1280
TRANSLATION_MAX_DIMENSION = 2048
MODEL_JPEG_QUALITY = 75
MODEL_MAX_BYTES = 700 * 1024
MODEL_MAX_IMAGES = 4
MODEL_MAX_B64 = 1000000
MODEL_MAX_TOTAL_B64 = 1800000
B64ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


ERROR_TEXT = {
    'timeout': '그림을 가져오다 시간이 다 됐다냐. 잠깐 뒤에 다시 보내달라냐.',
    'download': '그림을 내려받다가 끊겼다냐. 잠깐 뒤에 다시 보내달라냐.',
    'source_unavailable': '그 그림 링크가 지금 안 열린다냐. 이미지를 다시 첨부해달라냐.',
    'too_large': '그림 파일이 너무 크다냐. 한 장은 5MB, 두 장 합쳐 8MB 안으로 줄여달라냐.',
    'dimensions': '그림 해상도가 너무 크다냐. 가로·세로 4096픽셀, 전체 800만 픽셀 안으로 줄여달라냐.',
    'too_small': '그림이 너무 작아서 읽기 어렵다냐. 가로·세로 16픽셀 이상으로 보내달라냐.',
    'format': '그 형식은 그림으로 읽기 어렵다냐. 움직이지 않는 JPG·PNG·WebP로 보내달라냐.',
    'corrupt': '그림 파일을 읽다가 막혔다냐. JPG·PNG·WebP로 다시 저장해서 보내달라냐.',
    'prepare': '그림은 받았는데 처리할 형태로 바꾸지 못했다냐. 조금 줄이거나 다시 저장해서 보내달라냐.',
    'unknown': '첨부 이미지를 받지 못했다냐. 잠깐 뒤에 다시 보내달라냐.',
}


class AttachmentError(Exception):
    def __init__(self, category='unknown'):
        self.category = category if category in ERROR_TEXT else 'unknown'
        super().__init__(self.category)


def error_category(exc):
    if isinstance(exc, AttachmentError):
        return exc.category
    if isinstance(exc, TimeoutError):
        return 'timeout'
    return 'unknown'



def receivable_attachments(message):
    """Metadata gate: [] when bare, None when the message must stay ignored."""
    files = getattr(message, "attachments", None) or []
    if not files:
        return []
    if not isinstance(files, list) or len(files) > MAX_ATTACHMENTS:
        return None
    total = 0
    for item in files:
        content_type = getattr(item, "content_type", None)
        size = getattr(item, "size", None)
        url = getattr(item, "url", None)
        if content_type not in ALLOWED_TYPES:
            return None
        if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_IMAGE_BYTES:
            return None
        if not isinstance(url, str) or not url:
            return None
        total += size
        if total > MAX_TOTAL_BYTES:
            return None
    return list(files)


def validate_target(url):
    # Signed Discord CDN URLs carry their signature in the query string.
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != CDN_HOST
            or not parsed.path.startswith(ATTACHMENT_PREFIX)
            or parsed.fragment or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443)):
        raise AttachmentError('source_unavailable')


def validate_image(data, content_type):
    if not isinstance(data, bytes) or not data:
        raise AttachmentError('corrupt')
    if len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError('too_large')
    if content_type not in MAGIC or not data.startswith(MAGIC[content_type]):
        raise AttachmentError('format')
    if content_type == 'image/webp' and data[8:12] != b'WEBP':
        raise AttachmentError('format')
    try:
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format != ALLOWED_TYPES[content_type] or getattr(image, 'n_frames', 1) != 1:
                    raise AttachmentError('format')
                if image.width < MIN_DIMENSION or image.height < MIN_DIMENSION:
                    raise AttachmentError('too_small')
                if (image.width > MAX_DIMENSION or image.height > MAX_DIMENSION
                        or image.width * image.height > MAX_IMAGE_PIXELS):
                    raise AttachmentError('dimensions')
                image.verify()
    except AttachmentError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AttachmentError('dimensions') from None
    except Exception:
        raise AttachmentError('corrupt') from None
    return data


async def fetch_one(session, item, budget):
    content_type = item.content_type
    url = item.url
    validate_target(url)
    hops = 0
    while True:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with session.get(url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308) and hops < 2:
                    location = response.headers.get("Location")
                    if not isinstance(location, str) or not location:
                        raise AttachmentError('source_unavailable')
                    nxt = urlsplit(urljoin(url, location))
                    if (nxt.scheme != "https" or nxt.netloc != CDN_HOST
                            or not nxt.path.startswith(ATTACHMENT_PREFIX)
                            or nxt.fragment or nxt.username is not None or nxt.password is not None
                            or nxt.port not in (None, 443)):
                        raise AttachmentError('source_unavailable')
                    url = nxt.geturl()
                    hops += 1
                    continue
                if response.status != 200:
                    raise AttachmentError('download' if response.status == 429 or response.status >= 500 else 'source_unavailable')
                # Discord can transcode an uploaded WebP to PNG.
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type not in ALLOWED_TYPES:
                    raise AttachmentError('format')
                if response.content_length is not None and response.content_length > budget:
                    raise AttachmentError('too_large')
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > budget:
                        raise AttachmentError('too_large')
        return validate_image(bytes(body), content_type)


async def fetch_with_retry(session, item, budget, *, fetcher=None):
    import aiohttp
    for attempt in range(DOWNLOAD_ATTEMPTS):
        try:
            return await (fetcher or fetch_one)(session, item, budget)
        except TimeoutError:
            failure = AttachmentError('timeout')
        except (OSError, aiohttp.ClientError):
            failure = AttachmentError('download')
        except AttachmentError as exc:
            if exc.category not in ('download', 'timeout'):
                raise
            failure = exc
        if attempt + 1 == DOWNLOAD_ATTEMPTS:
            raise failure from None
        await asyncio.sleep(RETRY_DELAY)


async def fetch_attachments(files):
    """Download and validate every file; dedicated keyless session per turn."""
    import aiohttp
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                                             cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                             headers={"User-Agent": "Mozilla/5.0",
                                                      "Accept": "image/png,image/jpeg,image/webp"}) as session:
                images, budget = [], MAX_TOTAL_BYTES
                for item in files:
                    data = await fetch_with_retry(session, item, min(MAX_IMAGE_BYTES, budget))
                    images.append(data)
                    budget -= len(data)
                return images
    except AttachmentError:
        raise
    except TimeoutError:
        raise AttachmentError('timeout') from None
    except (OSError, aiohttp.ClientError):
        raise AttachmentError('download') from None
    except Exception:
        raise AttachmentError() from None


def prepare_for_model(data, *, max_bytes=MODEL_MAX_BYTES, high_detail=False):
    """Downscale, drop metadata, and re-encode for model input; fail closed."""
    try:
        if type(max_bytes) is not int or not 0 < max_bytes <= MODEL_MAX_BYTES:
            raise AttachmentError('prepare')
        from PIL import Image, ImageOps
        with Image.open(BytesIO(data)) as source:
            if source.format not in ALLOWED_TYPES.values() or getattr(source, 'n_frames', 1) != 1:
                raise AttachmentError('prepare')
            image = ImageOps.exif_transpose(source)
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            background.alpha_composite(rgba)
            image = background.convert("RGB")
            max_edge = TRANSLATION_MAX_DIMENSION if high_detail else MODEL_MAX_DIMENSION
            scale = min(1.0, max_edge / max(image.width, image.height))
            if scale < 1.0:
                image = image.resize((max(1, round(image.width * scale)),
                                      max(1, round(image.height * scale))),
                                     Image.Resampling.LANCZOS)
            edges = (max_edge, 960, 768)
            if high_detail:
                edges = (max_edge, MODEL_MAX_DIMENSION, 960, 768)
            for edge in edges:
                image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                for quality in (MODEL_JPEG_QUALITY, 60, 45):
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=quality, optimize=True)
                    prepared = output.getvalue()
                    if 0 < len(prepared) <= max_bytes:
                        return prepared
            raise AttachmentError('prepare')
    except AttachmentError:
        raise
    except Exception:
        raise AttachmentError('prepare') from None


def valid_model_image(value):
    return (isinstance(value, dict) and set(value) == {"mime", "b64"}
            and value["mime"] in MODEL_MIMES
            and isinstance(value["b64"], str) and 0 < len(value["b64"]) <= MODEL_MAX_B64
            and set(value["b64"]) <= B64ALPHABET)
