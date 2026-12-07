"""Discord audio to Soniox text; no Hermes calls or persistent audio/transcripts."""
import asyncio
import json
import math
import os
import re
from pathlib import Path
import stat
import time
import uuid
from urllib.parse import urlencode

from attach_image import validate_target

ENDPOINT = 'https://api.soniox.com/v1'
MODEL = 'stt-async-v5'
MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 300
MAX_TEXT = 12000
TIMEOUT = 180
GLOSSARY = Path('/etc/yaniko-bot/stt-glossary.json')
AUDIO_TYPES = {'audio/ogg', 'audio/mpeg', 'audio/mp3', 'audio/wav', 'audio/x-wav',
               'audio/mp4', 'audio/x-m4a', 'audio/webm', 'audio/flac', 'audio/aac'}


class SttError(Exception):
    """Intentionally contains no provider body, URL, key, or transcript."""


def audio_attachment(message):
    files = getattr(message, 'attachments', None) or []
    if len(files) != 1:
        return None
    item = files[0]
    kind = (getattr(item, 'content_type', None) or '').split(';', 1)[0].lower()
    size = getattr(item, 'size', None)
    duration = getattr(item, 'duration', None)
    if kind not in AUDIO_TYPES or type(size) is not int or not 0 < size <= MAX_BYTES:
        return None
    if duration is not None and (type(duration) not in (int, float)
                                or not math.isfinite(duration) or not 0 < duration <= MAX_SECONDS):
        return None
    try:
        validate_target(item.url)
    except Exception:
        return None
    return item


def read_key():
    directory = os.environ.get('CREDENTIALS_DIRECTORY')
    if not directory:
        raise SttError()
    filename = Path(directory) / 'soniox-key'
    descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, 'r') as stream:
        info = os.fstat(stream.fileno())
        mode = stat.S_IMODE(info.st_mode)
        protected = info.st_uid == os.geteuid() and mode == 0o400
        protected |= (info.st_uid == info.st_gid == 0 and mode == 0o440
                      and bool(os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY))
        if not stat.S_ISREG(info.st_mode) or not protected or not 16 <= info.st_size <= 1024:
            raise SttError()
        key = stream.read(1025).strip()
    if not key or any(c.isspace() for c in key) or key.startswith('SONIOX_API_KEY=') or not key.isascii():
        raise SttError()
    return key


def transcription_config(filename=GLOSSARY):
    with Path(filename).open() as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 32768:
            raise SttError()
        glossary = json.load(stream)
    if (not isinstance(glossary, dict) or set(glossary) != {'terms'}
            or not isinstance(glossary['terms'], list) or len(glossary['terms']) > 100
            or any(not isinstance(term, str) or not 1 <= len(term) <= 100
                   or any(ord(c) < 32 for c in term) for term in glossary['terms'])):
        raise SttError()
    config = {'model': MODEL, 'language_hints': ['ko'], 'language_hints_strict': True}
    if glossary['terms']:
        config['context'] = {'terms': glossary['terms']}
    return config


def audio_header(data):
    return (data.startswith((b'OggS', b'RIFF', b'fLaC', b'ID3', b'\x1aE\xdf\xa3'))
            or data[4:8] == b'ftyp'
            or len(data) >= 2 and data[0] == 255 and data[1] & 0xe0 == 0xe0)


async def download_audio(session, item):
    validate_target(item.url)
    async with session.get(item.url, allow_redirects=False) as response:
        kind = response.headers.get('Content-Type', '').split(';', 1)[0].lower()
        if response.status != 200 or kind not in AUDIO_TYPES:
            raise SttError()
        if response.content_length is not None and response.content_length > item.size:
            raise SttError()
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > min(item.size, MAX_BYTES):
                raise SttError()
    if not data or not audio_header(data):
        raise SttError()
    return bytes(data)


def transcript_chunks(text):
    """Preserve the transcript; only split for Discord's UTF-16 message limit."""
    chunk, width = [], 0
    for char in text:
        size = 2 if ord(char) > 0xffff else 1
        if width + size > 1900:
            yield ''.join(chunk)
            chunk, width = [], 0
        chunk.append(char)
        width += size
    if chunk:
        yield ''.join(chunk)


def format_transcript(author, text):
    name = getattr(author, 'display_name', None) or getattr(author, 'name', None) or '사용자'
    name = ''.join(c for c in str(name) if ord(c) >= 32 and ord(c) != 127)[:80]
    def escape(value):
        return re.sub(r'([\\`*_~|>\[\]])', r'\\\1', value)
    return '🎙️ **' + escape(name) + ':** ' + escape(text)


class SonioxStt:
    def __init__(self, directory=None, key_reader=read_key, config_reader=transcription_config):
        self.directory = Path(directory or os.environ['STATE_DIRECTORY'])
        self.key_reader = key_reader
        self.config_reader = config_reader
        self.active = set()
        self.wakeup = asyncio.Event()

    def save(self, filename, record):
        temp = filename.with_suffix('.tmp')
        with temp.open('w') as stream:
            os.chmod(temp, 0o600)
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(filename)
        descriptor = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    async def request(self, method, route, **kwargs):
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                         trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                         headers={'Authorization': 'Bearer ' + self.key_reader()}) as session:
            async with session.request(method, ENDPOINT + route, allow_redirects=False, **kwargs) as response:
                if method == 'DELETE' and response.status in (200, 204, 404):
                    return {}
                if response.status not in (200, 201):
                    raise SttError()
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > 2 * 1024 * 1024:
                        raise SttError()
                return json.loads(data)

    @staticmethod
    def identifier(value):
        return str(uuid.UUID(value))

    async def transcribe_audio(self, data):
        import aiohttp
        config = self.config_reader()
        reference = 'discord-stt-' + uuid.uuid4().hex
        filename = self.directory / (reference + '.json')
        record = {'reference': reference, 'created': time.time(), 'file': None,
                  'transcription': None, 'upload_started': False, 'create_started': False}
        self.active.add(filename.name)
        try:
            self.save(filename, record)
            async with asyncio.timeout(TIMEOUT):
                form = aiohttp.FormData()
                form.add_field('client_reference_id', reference)
                form.add_field('file', data, filename=reference + '.audio',
                               content_type='application/octet-stream')
                record['upload_started'] = True
                self.save(filename, record)
                uploaded = await self.request('POST', '/files', data=form)
                record['file'] = self.identifier(uploaded['id'])
                self.save(filename, record)
                record['create_started'] = True
                self.save(filename, record)
                job = await self.request('POST', '/transcriptions', json={
                    **config, 'file_id': record['file'],
                    'client_reference_id': reference})
                record['transcription'] = self.identifier(job['id'])
                self.save(filename, record)
                route = '/transcriptions/' + record['transcription']
                while True:
                    job = await self.request('GET', route)
                    if job.get('status') == 'error':
                        raise SttError()
                    if job.get('status') == 'completed':
                        if job.get('audio_duration_ms', 0) > MAX_SECONDS * 1000:
                            raise SttError()
                        transcript = await self.request('GET', route + '/transcript')
                        text = transcript.get('text')
                        if not isinstance(text, str) or len(text) > MAX_TEXT:
                            raise SttError()
                        return text.strip()
                    if job.get('status') not in ('queued', 'processing'):
                        raise SttError()
                    await asyncio.sleep(1)
        finally:
            self.active.discard(filename.name)
            self.wakeup.set()

    async def __call__(self, item):
        import aiohttp
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                             trust_env=False, cookie_jar=aiohttp.DummyCookieJar()) as session:
                data = await download_audio(session, item)
            return await self.transcribe_audio(data)
        except Exception:
            raise SttError() from None

    async def discover(self, collection, record):
        """Resolve uncertain POST receipts by the exact random operation reference."""
        cursor, found = None, []
        for _ in range(20):
            params = {'limit': 1000}
            if cursor:
                params['cursor'] = cursor
            page = await self.request('GET', '/' + collection + '?' + urlencode(params))
            for item in page[collection]:
                if (item.get('client_reference_id') == record['reference']
                        or collection == 'files' and item.get('filename') == record['reference'] + '.audio'):
                    found.append(self.identifier(item['id']))
            cursor = page.get('next_page_cursor')
            if not cursor:
                return found
        raise SttError()

    async def cleanup_once(self):
        pending = 0
        for filename in sorted(self.directory.glob('discord-stt-*.json')):
            if filename.name in self.active:
                continue
            try:
                record = json.loads(filename.read_text())
                if filename.stem != record['reference']:
                    raise SttError()
                uncertain = ((record['upload_started'] and not record['file'])
                             or (record['create_started'] and not record['transcription']))
                if uncertain and time.time() - record['created'] < 60:
                    pending += 1
                    continue
                jobs = ([self.identifier(record['transcription'])] if record['transcription'] else
                        await self.discover('transcriptions', record) if record['create_started'] else [])
                files = ([self.identifier(record['file'])] if record['file'] else
                         await self.discover('files', record) if record['upload_started'] else [])
                for identifier in jobs:
                    await self.request('DELETE', '/transcriptions/' + identifier)
                for identifier in files:
                    await self.request('DELETE', '/files/' + identifier)
                if uncertain and time.time() - record['created'] < 3600:
                    pending += 1
                else:
                    filename.unlink()
            except Exception:
                pending += 1
        return pending

    async def cleanup_loop(self):
        while True:
            self.wakeup.clear()
            try:
                pending = await self.cleanup_once()
                if pending:
                    print(json.dumps({'category': 'stt_cleanup_pending', 'count': pending}), flush=True)
            except Exception:
                print('{"category":"stt_cleanup_failed"}', flush=True)
            try:
                await asyncio.wait_for(self.wakeup.wait(), 30)
            except TimeoutError:
                pass
