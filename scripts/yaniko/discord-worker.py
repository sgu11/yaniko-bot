#!/usr/bin/env python3
"""Query-only, credential-free bridge from a Unix socket to dedicated rootless Docker."""
import contextlib
from collections import deque
import fcntl
import hashlib
import http.server
import http.client
import json
import os
import re
import selectors
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
import tempfile
sys.path.insert(0, '/usr/local/libexec/yaniko-bot-discord')
import video_analysis
import voice_tts
import x_post
from model_profiles import (DISCORD_PERSONAS, PROFILES, RETIRED_PROFILES, SELECTABLE_PROFILES,
                            STORED_REPLACEMENTS, selected_profile, market_analysis, analysis_profile)
from image_profiles import IMAGE_PROFILES, RETIRED_IMAGE_PROFILES, selected_image_profile
from generated_image import validate_image, MAX_WIRE_BYTES
from image_tasks import valid_translation_diagnostics
from usage_ledger import aggregate_records, valid_usage_record
from capabilities import EXTENDED_POLICIES, RESEARCH_HEADERS, legacy_policy
from prompt_modules import valid_post_times

SOCKET_PATH = '/run/yaniko-bot-discord-worker/worker.sock'
_STACK = os.environ.get('HERMES_DISCORD_STACK', '')
if _STACK and (not re.fullmatch(r'[1-9][0-9]?', _STACK) or int(_STACK) > 64):
    raise ValueError('unknown Discord stack')
_SUFFIX = '' if _STACK in ('', '1') else '-' + _STACK
LOCK_PATH = '/run/user/1003/yaniko-bot-turn' + _SUFFIX + '.lock'
OWNER_PATH = '/run/user/1003/yaniko-bot-discord-resident' + _SUFFIX + '.owner'
COMPOSE = '/srv/yaniko-bot/artifacts/compose.yaml'
CONTAINER = 'yaniko-bot-discord-turn' + _SUFFIX
MEMORY_NAME = 'discord-memory' + _SUFFIX
LABEL = 'yaniko.discord.request'
MAX_BODY = 2097152
MAX_QUERY = 16000
IMAGE_MIMES = frozenset({"image/jpeg", "image/png"})
MAX_IMAGES = 4
MAX_IMAGE_B64 = 1000000
MAX_TOTAL_B64 = 1800000
B64_PATTERN = re.compile(r"[A-Za-z0-9+/=]*\Z")
MAX_OUTPUT = MAX_WIRE_BYTES
MAX_WIRE = MAX_OUTPUT + 4096
MAX_EVENTS = 3
MAX_RESEARCH_TEXT = 600
TURN_TIMEOUT = 150
MAX_PER_HOUR = 200
ENV = {'HOME': '/home/yaniko-bot', 'PATH': '/usr/local/bin:/usr/bin:/bin',
       'XDG_RUNTIME_DIR': '/run/user/1003', 'DOCKER_HOST': 'unix:///run/user/1003/docker.sock'}
DOCKER = '/usr/bin/docker'
USAGE_SOCKET = '/run/yaniko-bot-model-proxy-usage/usage.sock'
USAGE_MAX_BYTES = 8 * 1024 * 1024
USAGE_MAX_COUNT = 10 ** 15


RUNNER_ERRORS = {'initialization_failed', 'conversation_failed', 'tools_invalid', 'model_failed', 'partial_response', 'invalid_answer', 'model_timeout', 'model_connection_failed', 'model_http_failed', 'output_limit', 'invalid_request'}
RUNNER_ERRORS.update({'image_turn_failed', 'raw_tool_markup'})
WEB_OUTCOMES = {'web_search_ok', 'web_search_empty', 'web_search_failed', 'web_search_invalid_result',
                'web_extract_ok', 'web_extract_partial', 'web_extract_failed', 'web_extract_invalid_result'}
MAP_OUTCOMES = {f'{tool}_{outcome}' for tool in ('geocode_place', 'get_route', 'render_map')
                for outcome in ('ok', 'recoverable', 'failed', 'invalid_result')}


class TurnError(Exception):
    def __init__(self, category, status=502, upstream_status=None):
        self.category, self.status = category, status
        self.upstream_status = upstream_status


def valid_images(value):
    if value is None:
        return True
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_IMAGES:
        return False
    total = 0
    for item in value:
        if (not isinstance(item, dict) or set(item) != {"mime", "b64"}
                or item["mime"] not in IMAGE_MIMES
                or not isinstance(item["b64"], str)
                or not 0 < len(item["b64"]) <= MAX_IMAGE_B64
                or B64_PATTERN.fullmatch(item["b64"]) is None):
            return False
        total += len(item["b64"])
    return total <= MAX_TOTAL_B64


def valid_query(payload):
    return (isinstance(payload, dict) and 'query' in payload
            and set(payload) <= {'query', 'images', 'origin', 'image_task', 'profile', 'persona', 'policy'}
            and ('policy' not in payload or isinstance(payload['policy'], str) and payload['policy'] in RESEARCH_HEADERS)
            and ('persona' not in payload or payload['persona'] in DISCORD_PERSONAS)
            and ('profile' not in payload or payload['profile'] in SELECTABLE_PROFILES)
            and ('image_task' not in payload or payload['image_task'] in ('translate', 'inpaint', 'variation'))
            and payload.get('origin', 'other') in ('discord', 'other')
            and isinstance(payload['query'], str) and 1 <= len(payload['query']) <= MAX_QUERY
            and bool(payload['query'].strip())
            and all((ord(c) >= 32 or c in '\n\r\t') and ord(c) != 127 for c in payload['query'])
            and not any(0xD800 <= ord(c) <= 0xDFFF for c in payload['query'])
            and valid_images(payload.get('images')))


def compact_response(text):
    """Keep paragraph breaks; leave fenced code spacing intact."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if '```' in text or '~~~' in text:
        return text.strip()
    return re.sub(r'\n[ \t]*\n+', '\n\n', text).strip()


def decode_output(raw):
    try:
        result = json.loads(raw)
        if isinstance(result, dict) and 'error_category' in result:
            if (set(result) <= {'error_category', 'upstream_status'}
                    and isinstance(result['error_category'], str)
                    and result['error_category'] in RUNNER_ERRORS
                    and ('upstream_status' not in result or
                         type(result['upstream_status']) is int and 100 <= result['upstream_status'] <= 599)):
                raise TurnError(result['error_category'], upstream_status=result.get('upstream_status'))
            raise ValueError()
        answer = result['text']
        if (set(result) != {'text'} or not isinstance(answer, str) or not answer.strip() or len(answer) > 32000
                or len(raw) > MAX_OUTPUT
                or any((ord(c) < 32 and c not in '\n\r\t') or ord(c) == 127 for c in answer)
                or any(0xD800 <= ord(c) <= 0xDFFF for c in answer)):
            raise ValueError()
        return {'ok': True, 'text': compact_response(answer)}
    except (ValueError, KeyError, TypeError):
        raise TurnError('invalid_worker_output') from None


def fetch_ledger_lines(path=USAGE_SOCKET):
    """Fixed GET over the usage socket; returns ledger text or '' on any failure."""
    try:
        deadline = time.monotonic() + 12
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(5)
            client.connect(path)
            client.sendall(b"GET /v1/usage-lines HTTP/1.1\r\nHost: localhost\r\n"
                           b"Connection: close\r\n\r\n")
            header = bytearray()
            while b"\r\n\r\n" not in header:
                if time.monotonic() >= deadline:
                    return ""
                part = client.recv(4096)
                if not part:
                    return ""
                header += part
                if len(header) > 8192:
                    return ""
            head, _, tail = bytes(header).partition(b"\r\n\r\n")
            lines = head.decode("ascii").split("\r\n")
            if lines[0] != "HTTP/1.1 200 OK":
                return ""
            length, seen_type = None, False
            for line in lines[1:]:
                key, separator, value = line.partition(":")
                if not separator:
                    continue
                if key.strip().lower() == "content-length":
                    length = int(value.strip())
                elif key.strip().lower() == "content-type":
                    seen_type = value.split(";", 1)[0].strip().lower() == "text/plain"
            if length is None or not seen_type or not 0 <= length <= USAGE_MAX_BYTES:
                return ""
            body = bytearray(tail)
            while len(body) < length:
                if time.monotonic() >= deadline:
                    return ""
                part = client.recv(min(65536, length - len(body)))
                if not part:
                    return ""
                body += part
            return bytes(body).decode("utf-8")
        finally:
            client.close()
    except (OSError, ValueError, UnicodeError):
        return ""


def aggregate_lines(text):
    return aggregate_records(text.split('\n'))['totals']


class UsageConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(USAGE_SOCKET)


def accounting_request(method, endpoint, payload=None):
    conn = UsageConnection('localhost', timeout=10)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request(method, endpoint, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        raw = response.read(65537)
        if response.status != 200 or len(raw) > 65536:
            raise ValueError('usage unavailable')
        return raw
    finally:
        conn.close()


@contextlib.contextmanager
def usage_context(origin):
    turn_id = uuid.uuid4().hex
    accounting_request('POST', '/v1/context', {'origin': origin, 'turn_id': turn_id})
    try:
        yield turn_id
    finally:
        with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
            accounting_request('DELETE', '/v1/context', {'turn_id': turn_id})


def accounting_origin(connection, requested):
    try:
        _, uid, _ = struct.unpack('3i', connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    except (AttributeError, OSError, struct.error):
        return 'other'
    return requested if uid != 0 else 'other'


def read_usage_totals():
    result = json.loads(accounting_request('GET', '/v1/totals'))
    if not isinstance(result, dict) or not isinstance(result.get('totals'), dict):
        raise ValueError('usage unavailable')
    return result['totals']


def launch_args(nonce):
    return [DOCKER, 'compose', '-f', COMPOSE, 'run', '--rm', '--no-deps', '--pull', 'never', '-T',
            '--name', CONTAINER, '--label', LABEL + '=' + nonce,
            '--env', 'HERMES_DISCORD_MEMORY_NAME=' + MEMORY_NAME,
            '--entrypoint', '/usr/local/bin/python',
            'hermes', '/opt/yaniko-bot/discord-turn.py', '--serve']


def small_command(args):
    result = subprocess.run([DOCKER, *args], env=ENV, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
    if len(result.stdout) > 4096:
        raise TurnError('runtime_unavailable')
    return result


def ensure_idle():
    for name in ('yaniko-bot', CONTAINER):
        result = small_command(['container', 'ls', '--all', '--filter', 'name=^/' + name + '$',
                                '--format', '{{.Names}}'])
        if result.returncode:
            raise TurnError('runtime_unavailable')
        if result.stdout.strip():
            raise TurnError('busy', 409)


def cleanup_owned(nonce):
    try:
        result = small_command(['inspect', '--format', '{{index .Config.Labels "' + LABEL + '"}}', CONTAINER])
        if result.returncode == 0 and result.stdout.decode('ascii').strip() == nonce:
            small_command(['rm', '--force', CONTAINER])
        remaining = small_command(['container', 'ls', '--all', '--filter', 'name=^/' + CONTAINER + '$',
                                   '--format', '{{.Names}}'])
        return remaining.returncode == 0 and not remaining.stdout.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired, TurnError):
        return False


@contextlib.contextmanager
def turn_lock():
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise TurnError('runtime_unavailable')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TurnError('busy', 409) from None
        yield
    finally:
        os.close(fd)


def read_owner():
    try:
        fd = os.open(OWNER_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='ascii') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != 32):
            raise TurnError('runtime_unavailable')
        nonce = stream.read(33)
    if len(nonce) != 32 or any(c not in '0123456789abcdef' for c in nonce):
        raise TurnError('runtime_unavailable')
    return nonce


def write_owner(nonce):
    fd = os.open(OWNER_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as stream:
        stream.write(nonce)


def clear_owner(nonce):
    if read_owner() == nonce:
        os.unlink(OWNER_PATH)


def cleanup_resident():
    """ExecStopPost/startup recovery; only the recorded random ownership nonce."""
    if read_owner() is None:
        return
    with turn_lock():
        nonce = read_owner()
        if nonce is None:
            return
        if not cleanup_owned(nonce):
            raise TurnError('runtime_unavailable')
        clear_owner(nonce)


def decode_event(raw, sequence):
    try:
        event = json.loads(raw)
        if (not isinstance(event, dict) or type(event.get('sequence')) is not int
                or event['sequence'] != sequence or len(raw) > MAX_OUTPUT):
            raise ValueError()
        event.pop('sequence')
        kind = event.get('type')
        if kind == 'final':
            base = {'type', 'ok', 'text'}
            artifacts = set(event) & {'generated_image', 'generated_chart', 'generated_charts'}
            if (not base <= set(event) <= base | {'generated_image', 'generated_chart', 'generated_charts', 'failed', 'post_times'}
                    or len(artifacts) > 1 or event['ok'] is not True
                    or 'failed' in event and event['failed'] is not True
                    or 'post_times' in event and not valid_post_times(event['post_times'])):
                raise ValueError()
            for name in artifacts:
                if name == 'generated_charts':
                    items = event[name]
                    if not isinstance(items, list) or not 2 <= len(items) <= 4:
                        raise ValueError()
                    for item in items:
                        validate_image(item)
                        if item['mime'] != 'image/png':
                            raise ValueError()
                else:
                    validate_image(event[name])
                    if name == 'generated_chart' and event[name]['mime'] != 'image/png':
                        raise ValueError()
            decode_output(json.dumps({'text': event['text']}, ensure_ascii=False).encode())
        elif kind == 'error':
            if not {'type', 'ok', 'error_category'} <= set(event) <= {'type', 'ok', 'error_category', 'upstream_status'} or event['ok'] is not False:
                raise ValueError()
            decode_output(json.dumps({key: value for key, value in event.items() if key not in {'type', 'ok'}}).encode())
        elif kind == 'metrics':
            fields = {'type', 'init_ms', 'turn_ms', 'tool_calls_started', 'tool_calls_completed', 'tool_ms'}
            if (not fields <= set(event) <= fields | {'translation_diagnostics', 'web_outcomes', 'map_outcomes', 'research_policy',
                                                     'recovered', 'evidence_count', 'duplicate_sources', 'tool_wall_ms'}
                    or 'recovered' in event and type(event['recovered']) is not bool
                    or any(type(event[k]) is not int or not 0 <= event[k] <= 4096
                           for k in ('evidence_count', 'duplicate_sources') if k in event)
                    or 'research_policy' in event and event['research_policy'] not in (
                        'standard', 'market', 'brief', 'quick', 'topic', 'topic_from_quick', 'coverage', 'complex', 'travel', 'comparison')
                    or 'translation_diagnostics' in event
                    and not valid_translation_diagnostics(event['translation_diagnostics'])):
                raise ValueError()
            counted = 0
            for key, allowed in (('web_outcomes', WEB_OUTCOMES), ('map_outcomes', MAP_OUTCOMES)):
                if key not in event:
                    continue
                outcomes = event[key]
                if (not isinstance(outcomes, dict) or not outcomes or not set(outcomes) <= allowed
                        or any(type(value) is not int or not 1 <= value <= 256 for value in outcomes.values())):
                    raise ValueError()
                counted += sum(outcomes.values())
            if counted > event['tool_calls_completed']:
                raise ValueError()
            for key in ('init_ms', 'turn_ms', 'tool_calls_started', 'tool_calls_completed', 'tool_ms'):
                value = event[key]
                if type(value) is not int or not 0 <= value <= (256 if key.startswith('tool_calls_') else 600000 if key == 'tool_ms' else 270000 if key == 'turn_ms' else 150000):
                    raise ValueError()
            wall = event.get('tool_wall_ms', 0)
            if type(wall) is not int or not 0 <= wall <= event['turn_ms']:
                raise ValueError()
        elif kind == 'research':
            if set(event) != {'type', 'text'} or not isinstance(event['text'], str) or not 1 <= len(event['text']) <= MAX_RESEARCH_TEXT:
                raise ValueError()
            decode_output(json.dumps({'text': event['text']}, ensure_ascii=False).encode())
        else:
            raise ValueError()
        return event
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise TurnError('invalid_worker_output') from None


def turn_tag(usage_turn):
    return hashlib.sha256(usage_turn.encode('ascii')).hexdigest()[:16]


def exchange(proc, query, images, sequence, cancel, *, image_edit=False, image_task=None, profile=None, image_profile=None, persona=None, research_callback=None, usage_turn=None, policy=None):
    """One bounded JSONL transaction, leaving the resident pipes open for the next."""
    profile_kind = analysis_profile(query)
    requested = policy or legacy_policy(query)
    coverage = requested in EXTENDED_POLICIES
    deadline = time.monotonic() + (270 if image_task == 'translate' else
                                  230 if requested == 'travel' else
                                  200 if profile_kind == 'market' or coverage else
                                  175 if profile_kind == 'stock' else TURN_TIMEOUT)
    output = bytearray()
    frame = {'query': query, 'sequence': sequence}
    if policy is not None:
        frame['policy'] = policy
    if usage_turn is not None:
        frame['usage_turn'] = usage_turn
    if profile is not None:
        frame['profile'] = profile
    if image_profile is not None:
        frame['image_profile'] = image_profile
    if persona is not None:
        frame['persona'] = persona
    if research_callback is not None:
        frame['research_updates'] = True
    if image_edit:
        frame['image_edit'] = True
        if image_task is not None:
            frame['image_task'] = image_task
    if images:
        frame['images'] = images
    pending = memoryview(json.dumps(frame, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
    if len(pending) > MAX_BODY:
        raise TurnError('invalid_request', 400)
    wire_bytes = events = 0
    metrics = None
    research_seen = False
    with selectors.DefaultSelector() as poll:
        for stream in (proc.stdin, proc.stdout):
            os.set_blocking(stream.fileno(), False)
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        poll.register(proc.stdout, selectors.EVENT_READ)
        while True:
            if cancel.is_set():
                raise TurnError('stopping', 503)
            if time.monotonic() >= deadline:
                raise TurnError('timeout', 504)
            for key, _ in poll.select(min(0.2, max(0, deadline - time.monotonic()))):
                if key.fileobj is proc.stdin:
                    try:
                        pending = pending[os.write(proc.stdin.fileno(), pending[:4096]):]
                    except BrokenPipeError:
                        raise TurnError('turn_failed') from None
                    if not pending:
                        poll.unregister(proc.stdin)
                else:
                    part = os.read(proc.stdout.fileno(), 4096)
                    if not part:
                        raise TurnError('turn_failed')
                    output.extend(part)
                    wire_bytes += len(part)
                    if wire_bytes > MAX_WIRE:
                        raise TurnError('output_limit')
                    while b'\n' in output:
                        line, _, tail = output.partition(b'\n')
                        output = bytearray(tail)
                        events += 1
                        if events > MAX_EVENTS:
                            raise TurnError('output_limit')
                        event = decode_event(line, sequence)
                        if event['type'] == 'research':
                            if research_callback is None or research_seen or metrics is not None:
                                raise TurnError('invalid_worker_output')
                            research_seen = True
                            research_callback(event['text'])
                        elif event['type'] == 'metrics':
                            if (metrics is not None or 'translation_diagnostics' in event
                                    and (not image_edit or image_task != 'translate')):
                                raise TurnError('invalid_worker_output')
                            metrics = event
                        else:
                            if output or pending:
                                raise TurnError('invalid_worker_output')
                            if metrics is not None:
                                print(json.dumps({'category': 'resident_turn',
                                                  'requested_policy': requested,
                                                  **({'turn_tag': turn_tag(usage_turn)} if usage_turn else {}),
                                                  'outcome': 'error' if event['type'] == 'error' else
                                                  'partial' if event.get('failed') else 'complete',
                                                  **{key: value for key, value in metrics.items() if key != 'type'}}), flush=True)
                            return {key: value for key, value in event.items() if key != 'type'}
                    if len(output) > MAX_OUTPUT:
                        raise TurnError('output_limit')


class Resident:
    def __init__(self):
        self.proc = None
        self.nonce = None
        self.lease = None
        self.sequence = 0
        self.slot = threading.Lock()

    def start(self):
        self.lease = turn_lock()
        try:
            self.lease.__enter__()
        except BaseException:
            self.lease = None
            raise
        try:
            ensure_idle()
            self.nonce = uuid.uuid4().hex
            write_owner(self.nonce)
            self.proc = subprocess.Popen(launch_args(self.nonce), env=ENV, shell=False,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
            self.sequence = 0
        except BaseException:
            self._close()
            raise

    def _close(self):
        try:
            if self.proc is not None:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self.proc.wait(timeout=2)
                if self.proc.stdout and not self.proc.stdout.closed:
                    self.proc.stdout.close()
            if self.nonce is not None and cleanup_owned(self.nonce):
                clear_owner(self.nonce)
        finally:
            self.proc = self.nonce = None
            if self.lease is not None:
                self.lease.__exit__(None, None, None)
                self.lease = None

    def close(self):
        with self.slot:
            self._close()

    def run(self, query, images, cancel, *, image_edit=False, image_task=None, profile=None, image_profile=None, persona=None, research_callback=None, usage_turn=None, policy=None):
        if not self.slot.acquire(blocking=False):
            raise TurnError('busy', 409)
        try:
            if cancel.is_set():
                raise TurnError('stopping', 503)
            if self.proc is not None and self.proc.poll() is not None:
                self._close()
            if self.proc is None:
                self.start()
            self.sequence += 1
            return exchange(self.proc, query, images, self.sequence, cancel, image_edit=image_edit, image_task=image_task,
                            **({'policy': policy} if policy else {}),
                            **({'profile': profile} if profile is not None else {}),
                            **({'image_profile': image_profile} if image_profile is not None else {}),
                            **({'usage_turn': usage_turn} if usage_turn is not None else {}),
                            **({'persona': persona} if persona is not None else {}),
                            **({'research_callback': research_callback} if research_callback is not None else {}))
        except BaseException:
            self._close()
            raise
        finally:
            self.slot.release()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'HermesDiscordWorker'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_args):
        pass

    def end_headers(self):
        if getattr(self, 'turn_tag', None):
            self.send_header('X-Turn-Tag', self.turn_tag)
        super().end_headers()

    def send_json(self, status, result):
        body = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.send_json(code, {'ok': False, 'error_category': 'invalid_request'})

    def start_research_response(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True

    def send_research_event(self, event):
        self.wfile.write(json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
        self.wfile.flush()

    def do_GET(self):
        if self.path in ('/v1/model', '/v1/image-model'):
            self.send_json(200, {'ok': True, 'profile': self.server.image_profile if self.path == '/v1/image-model' else self.server.profile})
            return
        if self.path == '/v1/usage':
            try:
                self.send_json(200, {'ok': True, 'totals': read_usage_totals()})
            except (OSError, ValueError, http.client.HTTPException):
                self.send_json(503, {'ok': False, 'error_category': 'usage_unavailable'})
            return
        if self.path != '/v1/status':
            self.send_error(404)
            return
        proc = self.server.resident.proc
        self.send_json(200, {'resident': proc is not None and proc.poll() is None,
                             'inflight': self.server.slot.locked(),
                             'stopping': self.server.cancel.is_set()})

    def do_video_analysis(self):
        try:
            payload = video_analysis.read_request(self)
        except video_analysis.AnalysisError as exc:
            self.send_json(400, {'error_category':exc.category})
            return
        if self.server.cancel.is_set() or not self.server.slot.acquire(blocking=False):
            self.send_json(429, {'error_category':'busy'})
            return
        try:
            if self.server.cancel.is_set():
                self.send_json(429, {'error_category': 'busy'})
                return
            if not self.server.reserve_query():
                self.send_json(429, {'error_category':'hourly_limit'})
                return
            self.send_json(200, video_analysis.request(video_analysis.PROXY_SOCKET, payload,
                operator=accounting_origin(self.connection, 'discord') == 'other'))
        except video_analysis.AnalysisError as exc:
            self.send_json(502, {'error_category':exc.category})
        except (OSError, ValueError, http.client.HTTPException):
            self.send_json(502, {'error_category':'unavailable'})
        finally:
            self.server.slot.release()

    def do_model(self):
        image = self.path == '/v1/image-model'
        profiles = IMAGE_PROFILES if image else SELECTABLE_PROFILES
        try:
            if (self.headers.get('Transfer-Encoding') is not None
                    or len(self.headers.get_all('Content-Length', [])) != 1
                    or self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json'):
                raise ValueError()
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 128:
                raise ValueError()
            value = json.loads(self.rfile.read(size))
            if (not isinstance(value, dict) or set(value) != {'profile'}
                    or not isinstance(value['profile'], str) or value['profile'] not in profiles):
                raise ValueError()
        except (ValueError, TypeError, OSError):
            self.send_error(400)
            return
        if not self.server.slot.acquire(blocking=False):
            self.send_json(429, {'ok': False, 'error_category': 'busy'})
            return
        try:
            if self.server.cancel.is_set():
                raise TurnError('stopping', 503)
            self.server.select_model(value['profile'], image=image)
            self.send_json(200, {'ok': True, 'profile': self.server.image_profile if self.path == '/v1/image-model' else self.server.profile})
        except (OSError, ValueError, TurnError):
            self.send_json(503, {'ok': False, 'error_category': 'runtime_unavailable'})
        finally:
            self.server.slot.release()

    def do_POST(self):
        if self.path == x_post.PATH:
            if self.server.cancel.is_set() or not self.server.slot.acquire(blocking=False):
                self.send_json(429, {'ok': False, 'error_category': 'busy'})
                return
            try:
                if self.server.cancel.is_set():
                    self.send_json(429, {'ok': False, 'error_category': 'busy'})
                else:
                    x_post.serve_post(self, USAGE_SOCKET)
            finally:
                self.server.slot.release()
            return
        if self.path in ('/v1/model', '/v1/image-model'):
            self.do_model()
            return
        if self.path == video_analysis.PATH:
            self.do_video_analysis()
            return
        tts_style = self.path == voice_tts.STYLE_PATH
        if self.path not in ('/v1/chat', '/v1/image-edit', voice_tts.STYLE_PATH):
            self.send_error(404)
            return
        if (self.headers.get('Transfer-Encoding') is not None
                or len(self.headers.get_all('Content-Length', [])) != 1):
            self.send_error(400)
            return
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            self.send_error(415)
            return
        try:
            size = int(self.headers['Content-Length'])
            limit = voice_tts.STYLE_MAX_BODY if tts_style else MAX_BODY
            if not 0 < size <= limit:
                self.send_error(413)
                return
            payload = json.loads(self.rfile.read(size))
            if tts_style and isinstance(payload, dict):
                summary = payload.pop('summary', False)
                if type(summary) is not bool:
                    raise ValueError()
            if not valid_query(payload):
                raise ValueError()
            if (self.path == '/v1/chat' and 'image_task' in payload
                    or self.path == '/v1/image-edit' and ('persona' in payload or 'policy' in payload)):
                raise ValueError()
            if self.path == '/v1/image-edit' and (len(payload.get('images') or []) != 1 or len(payload['query']) > 4000):
                raise ValueError()
            if tts_style and (set(payload) - {'query', 'origin'}
                    or len(payload['query']) > voice_tts.MAX_SOURCE_TEXT):
                raise ValueError()
        except (ValueError, UnicodeError, OSError):
            self.send_error(400)
            return
        if not self.server.slot.acquire(blocking=False):
            self.send_json(429, {'ok': False, 'error_category': 'busy'})
            return
        research_response = False
        turn_scope = contextlib.ExitStack()
        try:
            if self.server.cancel.is_set():
                raise TurnError('stopping', 503)
            if not self.server.reserve_query():
                raise TurnError('hourly_limit', 429)
            accounting = {}
            if self.server.accounting_context:
                origin = accounting_origin(self.connection, payload.get('origin', 'other'))
                accounting['usage_turn'] = turn_scope.enter_context(self.server.accounting_context(origin))
                self.turn_tag = turn_tag(accounting['usage_turn'])
            if tts_style:
                try:
                    result = {'ok': True, 'text': voice_tts.infer_styles(payload['query'], summary=summary, **accounting)}
                except voice_tts.TtsError:
                    raise TurnError('tts_style_unavailable') from None
            elif self.path == '/v1/image-edit':
                kwargs = {'image_edit': True, 'image_profile': self.server.image_profile}
                if 'image_task' in payload:
                    kwargs['image_task'] = payload['image_task']
                result = self.server.resident.run(payload['query'], payload['images'], self.server.cancel, **kwargs, **accounting)
            else:
                research_response = self.headers.get('Accept') == 'application/x-ndjson'
                if research_response:
                    self.start_research_response()
                result = self.server.run_turn(payload['query'], payload.get('images'), self.server.cancel,
                                              profile=payload.get('profile', self.server.profile),
                                              image_profile=self.server.image_profile,
                                              **({'policy': payload['policy']} if 'policy' in payload else {}),
                                              **({'persona': payload['persona']} if 'persona' in payload else {}),
                                              **accounting,
                                              **({'research_callback': lambda text: self.send_research_event({'type': 'research', 'text': text})}
                                                 if research_response else {}))
            if research_response:
                self.send_research_event({'type': 'final' if result.get('ok') else 'error', **result})
            else:
                self.send_json(200, result)
        except TurnError as exc:
            result = {'ok': False, 'error_category': exc.category}
            if exc.upstream_status is not None:
                result['upstream_status'] = exc.upstream_status
            print(json.dumps({**result, 'turn_tag': getattr(self, 'turn_tag', None)}), flush=True)
            if research_response:
                with contextlib.suppress(OSError):
                    self.send_research_event({'type': 'error', **result})
            else:
                self.send_json(exc.status, result)
        except Exception:
            print(json.dumps({'error_category': 'runtime_unavailable'}), flush=True)
            result = {'ok': False, 'error_category': 'runtime_unavailable'}
            if research_response:
                with contextlib.suppress(OSError):
                    self.send_research_event({'type': 'error', **result})
            else:
                self.send_json(502, result)
        finally:
            try:
                turn_scope.close()
            finally:
                self.server.slot.release()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.slot = threading.Lock()
        self.cancel = threading.Event()
        self.recent = deque()
        self.resident = Resident()
        self.run_turn = self.resident.run
        self.accounting_context = None
        directory = os.environ.get('STATE_DIRECTORY')
        for image in (False, True):
            profiles = IMAGE_PROFILES if image else SELECTABLE_PROFILES
            stored_profiles = (IMAGE_PROFILES.keys() | RETIRED_IMAGE_PROFILES if image
                               else PROFILES.keys() | RETIRED_PROFILES)
            default = (selected_image_profile() if image else selected_profile())['name']
            prefix = 'image_' if image else ''
            filename = Path(directory) / ('image-model.json' if image else 'model.json') if directory else None
            selected = default
            if filename is not None and (filename.exists() or filename.is_symlink()):
                fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd) as stream:
                    info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                            or info.st_mode & 0o077 or info.st_size > 128):
                        raise ValueError('invalid model state')
                    value = json.load(stream)
                if (not isinstance(value, dict) or set(value) != {'profile', 'default'}
                        or not isinstance(value['profile'], str) or value['profile'] not in stored_profiles
                        or not isinstance(value['default'], str) or value['default'] not in stored_profiles):
                    raise ValueError('invalid model state')
                # Preserve the original state on disk for rollback and honor default changes.
                saved = value['profile']
                if not image:
                    saved = STORED_REPLACEMENTS.get(saved, saved)
                if value['default'] == default and saved in profiles:
                    selected = saved
            setattr(self, prefix + 'default_profile', default)
            setattr(self, prefix + 'profile', selected)
            setattr(self, prefix + 'profile_path', filename)

    def select_model(self, profile, *, image=False):
        profiles = IMAGE_PROFILES if image else SELECTABLE_PROFILES
        if not isinstance(profile, str) or profile not in profiles:
            raise ValueError('invalid model alias')
        prefix = 'image_' if image else ''
        filename = getattr(self, prefix + 'profile_path')
        default = getattr(self, prefix + 'default_profile')
        if filename is not None:
            fd, name = tempfile.mkstemp(prefix='.model-', dir=filename.parent)
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump({'profile': profile, 'default': default}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, filename)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
        setattr(self, prefix + 'profile', profile)

    def reserve_query(self):
        now = time.monotonic()
        while self.recent and self.recent[0] <= now - 3600:
            self.recent.popleft()
        if len(self.recent) >= MAX_PER_HOUR:
            return False
        self.recent.append(now)
        return True

    def wait_idle(self, timeout):
        if not self.slot.acquire(timeout=timeout):
            return False
        self.slot.release()
        return True

    def handle_error(self, *_args):
        pass


def main():
    if sys.argv[1:] == ['--cleanup']:
        if os.geteuid() != 1003:
            return 1
        try:
            cleanup_resident()
            return 0
        except (OSError, ValueError, TurnError):
            return 1
    if (os.geteuid() != 1003 or os.environ.get('LISTEN_FDS') != '1'
            or os.environ.get('LISTEN_PID') != str(os.getpid())):
        raise SystemExit('dedicated account and socket activation required')
    cleanup_resident()
    server = Server(SOCKET_PATH, Handler, bind_and_activate=False)
    server.socket.close()
    server.socket = socket.socket(fileno=3)
    server.accounting_context = usage_context
    def stop(_sig, _frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.cancel.set()
        server.server_close()
        if server.wait_idle(25):
            server.resident.close()


if __name__ == '__main__':
    sys.exit(main())
