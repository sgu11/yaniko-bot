#!/usr/bin/env python3
"""Bounded HTTP ingress for plain-text Yaniko notifications."""
from collections import OrderedDict, deque
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv6Address, ip_address
import json
import math
import os
from pathlib import Path
import re
import socket
import sys
from threading import BoundedSemaphore, Condition
from time import monotonic
from uuid import uuid4

sys.path.append('/usr/local/libexec/yaniko-bot-discord')
from notify_protocol import (
    BODY_LIMIT, DEFAULT_SOCKET, SINK_ERRORS, WIRE_LIMIT, encode_line, load_targets, valid_text, valid_title,
)

DEFAULT_BIND = '127.0.0.1'
TIMEOUT = 10
DAY = 86400
SOURCE = re.compile(r'[A-Za-z0-9_.-]{0,32}')
IDEMPOTENCY_KEY = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


def bind_address(env):
    address = ip_address(env.get('YANIKO_NOTIFY_BIND') or env.get('HERMES_NOTIFY_BIND', DEFAULT_BIND))
    effective_address = (address.ipv4_mapped or address) if isinstance(address, IPv6Address) else address
    if effective_address.is_unspecified and env.get('HERMES_NOTIFY_ALLOW_WILDCARD') != '1':
        raise ValueError('wildcard notify bind requires opt-in')
    port = int(env.get('HERMES_NOTIFY_PORT', '8795'))
    if not 1 <= port <= 65535:
        raise ValueError('invalid notify port')
    return str(address), port


def read_token(path):
    token = path.read_text(encoding='utf-8').strip()
    if len(token) < 32 or not re.fullmatch(r'[!-~]+', token):
        raise ValueError('invalid notify token')
    return token.encode('ascii')


def validate_body(raw):
    body = json.loads(raw.decode('utf-8'))
    if not isinstance(body, dict) or body.keys() - {'target', 'text', 'source', 'severity', 'title'}:
        raise ValueError()
    target, text = body.get('target'), body.get('text')
    source, severity = body.get('source', ''), body.get('severity', 'info')
    if (not isinstance(target, str) or not isinstance(text, str) or '\0' in text
            or not valid_text(text.strip(), 1900) or not isinstance(source, str)
            or not SOURCE.fullmatch(source) or severity not in ('info', 'warn', 'error')):
        raise ValueError()
    prefix = f'[{severity}] ' + (f'{source}: ' if source else '')
    title = None
    if 'title' in body:
        if not valid_title(body['title']):
            raise ValueError()
        title = body['title'].strip()
    return target, prefix + text.strip(), title


class RateLimit:
    def __init__(self):
        self.recent = deque()

    def admit(self, now):
        while self.recent and self.recent[0] <= now - DAY:
            self.recent.popleft()
        minute = [timestamp for timestamp in self.recent if timestamp > now - 60]
        retry = max(minute[0] + 60 - now if len(minute) >= 10 else 0,
                    self.recent[0] + DAY - now if len(self.recent) >= 200 else 0)
        if retry:
            return math.ceil(retry)
        self.recent.append(now)
        return 0


class IdempotencyCache:
    def __init__(self):
        self.completed = OrderedDict()
        self.pending = {}

    def expire(self, now):
        while self.completed and next(iter(self.completed.values()))[0] <= now - DAY:
            self.completed.popitem(last=False)

    def remember(self, key, now, digest, result):
        self.completed[key] = (now, digest, result)
        if len(self.completed) > 4096:
            self.completed.popitem(last=False)


class NotifyIngress:
    def __init__(self, token, targets, forward, clock=monotonic):
        self.authorization = b'Bearer ' + token
        self.targets = targets
        self.forward = forward
        self.clock = clock
        self.rate = RateLimit()
        self.keys = IdempotencyCache()
        self.changed = Condition()

    def authenticated(self, header):
        return hmac.compare_digest(self.authorization, (header or '').encode('latin-1'))

    def submit(self, raw, key):
        if len(raw) > BODY_LIMIT:
            return 413, {}, {}
        try:
            target, text, title = validate_body(raw)
        except (ValueError, RecursionError):
            return 400, {}, {}
        if target not in self.targets:
            return 403, {}, {}
        if key is not None and not IDEMPOTENCY_KEY.fullmatch(key):
            return 400, {}, {}
        digest = sha256(raw).digest() if key is not None else None
        with self.changed:
            if key in self.keys.pending:
                if self.keys.pending[key] != digest:
                    return 400, {}, {}
                if not self.changed.wait_for(lambda: key not in self.keys.pending, TIMEOUT):
                    return 503, {}, {}
            now = self.clock()
            self.keys.expire(now)
            if key in self.keys.completed:
                _, previous_digest, result = self.keys.completed[key]
                return (202, result, {}) if previous_digest == digest else (400, {}, {})
            retry = self.rate.admit(now)
            if retry:
                return 429, {}, {'Retry-After': str(retry)}
            if key is not None:
                self.keys.pending[key] = digest

        result = {'id': str(uuid4())}
        payload = {'target': target, **self.targets[target], 'text': text, **result}
        if title is not None:
            payload['title'] = title
        outcome = False
        try:
            outcome = self.forward(payload)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            if key is not None:
                with self.changed:
                    if outcome is True:
                        self.keys.remember(key, self.clock(), digest, result)
                    del self.keys.pending[key]
                    self.changed.notify_all()
        if outcome == 'title_required':
            return 400, {}, {}
        return (202, result, {}) if outcome is True else (503, {}, {})


def forward_unix(path, payload):
    """Return True on delivery, 'title_required' for that rejection, else False."""
    wire = encode_line(payload)
    if len(wire) > WIRE_LIMIT:
        return False
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(TIMEOUT)
        client.connect(path)
        client.sendall(wire)
        with client.makefile('rb') as stream:
            raw = stream.readline(257)
    if len(raw) > 256 or not raw.endswith(b'\n'):
        return False
    reply = json.loads(raw)
    if not isinstance(reply, dict):
        return False
    if set(reply) == {'ok'}:
        return reply['ok'] is True
    if set(reply) == {'ok', 'error'} and reply['ok'] is False:
        error = reply['error']
        if isinstance(error, str) and error in SINK_ERRORS:
            return 'title_required' if error == 'title_required' else False
    return False


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(TIMEOUT)
        super().setup()

    def respond(self, status, body, headers=None):
        data = encode_line(body)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Connection', 'close')
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def log_message(self, *_args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(405 if code == 501 else code, {})

    def do_GET(self):
        if self.path == '/healthz':
            self.respond(200, {'ok': True})
        else:
            self.respond(405 if self.path == '/v1/notify' else 404, {})

    def do_POST(self):
        if self.path != '/v1/notify':
            self.respond(405 if self.path == '/healthz' else 404, {})
            return
        ingress = self.server.ingress
        auth = self.headers.get_all('Authorization', [])
        if len(auth) != 1 or not ingress.authenticated(auth[0]):
            self.respond(401, {})
            return
        lengths = self.headers.get_all('Content-Length', [])
        types = self.headers.get_all('Content-Type', [])
        keys = self.headers.get_all('Idempotency-Key', [])
        if (len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0])
                or self.headers.get('Transfer-Encoding') is not None or len(keys) > 1
                or len(types) != 1 or types[0].split(';', 1)[0].strip().lower() != 'application/json'):
            self.respond(400, {})
            return
        digits = lengths[0].lstrip('0') or '0'
        if len(digits) > 4 or int(digits) > BODY_LIMIT:
            self.respond(413, {})
            return
        length = int(digits)
        body = self.rfile.read(length)
        if len(body) != length:
            self.respond(400, {})
            return
        self.respond(*ingress.submit(body, keys[0] if keys else None))


class Server(ThreadingHTTPServer):
    def __init__(self, address, ingress):
        self.ingress = ingress
        self.slots = BoundedSemaphore(8)
        if ':' in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, *_args):
        pass


def main():
    try:
        if sys.argv[1:] == ['--check-targets'] and os.geteuid() == 0:
            targets = load_targets(Path('/etc/yaniko-bot/notify-targets.json'))
            if targets:
                read_token(Path('/etc/yaniko-bot/notify.token'))
            print('enabled' if targets else 'disabled')
            return 0
        if sys.argv[1:]:
            return 1
        credentials = Path(os.environ['CREDENTIALS_DIRECTORY'])
        token = read_token(credentials / 'notify.token')
        targets = load_targets(credentials / 'notify-targets.json')
        path = os.environ.get('HERMES_NOTIFY_SOCK', DEFAULT_SOCKET)
        with Server(bind_address(os.environ), NotifyIngress(token, targets, lambda value: forward_unix(path, value))) as server:
            server.serve_forever()
    except (OSError, ValueError, KeyError, RecursionError):
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
