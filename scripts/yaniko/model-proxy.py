#!/usr/bin/env python3
"""Fixed model API capabilities, reached only through a systemd Unix socket."""
import http.client
import io
import base64
import http.server
import ipaddress
import grp
import hashlib
import json
import uuid
import statistics
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
import socket
import socketserver
import re
import select
import ssl
import struct
import threading
import time
import sys
sys.path.insert(0, '/usr/local/libexec/yaniko-bot-discord')
import generated_video
import video_analysis
import voice_tts
import x_post
import web_broker
import data_chart
import map_visualization
import statistical_sources
import visualization
from image_profiles import IMAGE_PROFILES, selected_image_profile
IMAGE_PROFILE = selected_image_profile()
IMAGE_MODEL = IMAGE_PROFILE['model']
from generated_image import MAX_UPSTREAM as IMAGE_MAX_RESPONSE
from generated_image import validate_request as validate_image_request, provider_prompt, validate_image, MAX_SOURCE_B64 as MAX_B64, MAX_SOURCE_BYTES
from usage_ledger import read_ledger, valid_usage_record
from cpa_x_search import provider_request as x_research_request, project_result as x_research_result
from cpa_x_search import SEARCH_TIMEOUT as X_RESEARCH_TIMEOUT

from model_profiles import (CPA_HOST, IMAGE_TRANSLATION_PROFILES, LITELLM_CREDENTIAL, LITELLM_HOST,
                            PROFILES, selected_profile)
IMAGE_TEXT_MODELS = frozenset(PROFILES[name]['model'] for name in IMAGE_TRANSLATION_PROFILES)
PROFILE = selected_profile()
MODEL = PROFILE['model']
UPSTREAM_HOST = PROFILE['host']
UPSTREAM_PATH = PROFILE['path']
MAX_BODY = 2 * 1024 * 1024
MAX_OUTPUT = 16384
MAX_RESPONSE = 16 * 1024 * 1024
TIMEOUT = 180
MAX_REQUESTS_PER_HOUR = 1200
SEARCH_AUTHORITY = "mcp.exa.ai:443"
MAX_TUNNEL_BYTES = 8 * 1024 * 1024
TUNNEL_SECONDS = 120
TUNNEL_BUFFER = 65536
X_SOCKET = "/run/yaniko-bot-x-search/search.sock"
X_MAX_BODY = 4096
X_MAX_RESPONSE = 65536
USAGE_SNIFF_CAP = 512 * 1024
USAGE_MAX_TOKENS = 100_000_000
USAGE_LEDGER_GROUP = "yaniko-bot-socket"
USAGE_LEDGER_MODE = 0o664
USAGE_SOCKET_NAME = "usage.sock"
USAGE_PEER_UIDS = frozenset({0, 1003})
USAGE_MAX_LINES_BYTES = 4 * 1024 * 1024
IMAGE_MIMES = ("image/jpeg", "image/png")
MAX_IMAGES = 4
MAX_IMAGE_URL = 1100000
B64_PATTERN = re.compile(r"[A-Za-z0-9+/=]*\Z")
USAGE_TURN_PREFIX = b'HERMES-TURN '
USAGE_TURN_TTL = 300
MAX_USAGE_TURNS = 64
RESPONSES_TERMINAL = ('response.completed', 'response.incomplete', 'response.failed',
                      'response.cancelled', 'error')
RESPONSES_STATUS = ('completed', 'incomplete', 'failed', 'cancelled')
RESPONSES_INCOMPLETE_REASONS = ('max_output_tokens', 'length', 'content_filter')


class UsageStream:
    def __init__(self):
        self.pending = bytearray()
        self.usage = None
        self.failed = False
        self.mode = None
        self.messages_usage = {}
        self.responses_terminal = {}

    def accept(self, raw):
        raw = raw.strip()
        if raw.startswith(b'data:'):
            raw = raw[5:].strip()
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            return
        if isinstance(value, dict):
            if value.get('type') in ('message_start', 'message_delta'):
                message = value.get('message', value)
                usage = message.get('usage') if isinstance(message, dict) else None
                if isinstance(usage, dict):
                    self.messages_usage.update(usage)
                    value = {'usage': self.messages_usage}
            response = value.get('response', value)
            if isinstance(response, dict) and response.get('status') == 'failed':
                self.failed = True
            found = parse_usage(value)
            if found is not None:
                self.usage = found
            if isinstance(response, dict):
                self.accept_responses_terminal(value.get('type'), response, found)

    def accept_responses_terminal(self, event, response, usage):
        status = response.get('status')
        status = status.strip().lower() if isinstance(status, str) else None
        if event not in RESPONSES_TERMINAL and not (event is None and status in RESPONSES_STATUS):
            return
        details = response.get('incomplete_details')
        reason = details.get('reason') if isinstance(details, dict) else None
        self.responses_terminal = {
            'terminal_event': event or 'json',
            'terminal_status': status if status in RESPONSES_STATUS else 'unknown',
        }
        if reason is not None:
            reason = reason.strip().lower() if isinstance(reason, str) else None
            self.responses_terminal['incomplete_reason'] = (
                reason if reason in RESPONSES_INCOMPLETE_REASONS else 'other')
        cap = response.get('max_output_tokens')
        if type(cap) is int and 0 < cap <= USAGE_MAX_TOKENS:
            self.responses_terminal['reported_output_cap'] = cap
        if usage is not None:
            self.responses_terminal.update(input_tokens=usage['input'], output_tokens=usage['output'])
            reported = response.get('usage')
            detail = reported.get('output_tokens_details') if isinstance(reported, dict) else None
            count = detail.get('reasoning_tokens') if isinstance(detail, dict) else None
            if type(count) is int and 0 <= count <= usage['output']:
                self.responses_terminal['reasoning_tokens'] = count

    def feed(self, chunk):
        self.pending.extend(chunk)
        if self.mode is None and self.pending.strip():
            self.mode = 'json' if self.pending.lstrip().startswith(b'{') else 'sse'
        if self.mode == 'json':
            if len(self.pending) > MAX_RESPONSE:
                raise ValueError('usage body too large')
            return
        while b'\n' in self.pending:
            line, _, tail = self.pending.partition(b'\n')
            self.pending = bytearray(tail)
            self.accept(line)
        if len(self.pending) > MAX_RESPONSE:
            raise ValueError('usage event too large')

    def finish(self):
        self.accept(self.pending)
        self.pending.clear()


def log_responses_attempt(tracker, payload, primary, route, attempt, status, turn_id, problem):
    reasoning = payload.get('reasoning')
    effort = reasoning.get('effort') if isinstance(reasoning, dict) else None
    event = {
        'category': 'model_responses_attempt',
        'requested_profile': primary['name'],
        'attempt_profile': route['name'],
        'upstream_model': payload['model'],
        'attempt': attempt + 1,
        'upstream_status': status,
        'output_cap': payload['max_output_tokens'],
        'reasoning_effort': (effort if effort in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
                             else 'omitted' if reasoning is None else 'other'),
        'disposition': ('rejected' if attempt else 'fallback') if problem else 'returned',
        **(tracker.responses_terminal or {'terminal_event': 'missing'}),
    }
    if turn_id is not None:
        event['turn_tag'] = hashlib.sha256(turn_id.encode('ascii')).hexdigest()[:16]
    print(json.dumps(event, separators=(',', ':')), flush=True)


def finish_token_usage(server, tracker, call_id, origin, turn_id, status, *, model=None):
    usage = tracker.usage
    history_key = 'usage_history' if model is None or model == MODEL else 'usage_history_' + model
    history = getattr(server, history_key, deque(maxlen=20))
    setattr(server, history_key, history)
    evidence = 'reported' if usage is not None else 'unknown'
    if usage is not None:
        history.append(usage)
    elif status == 200 and not tracker.failed and history:
        usage = {k: int(statistics.median(row[k] for row in history)) for k in ('input', 'cached', 'output')}
        usage['cached'] = min(usage['input'], usage['cached'])
        evidence = 'estimated'
    else:
        usage = {'input': 0, 'cached': 0, 'output': 0}
    if not record_usage(server.ledger_dir, model or MODEL, usage, origin, call_id=call_id,
                        turn_id=turn_id, evidence=evidence):
        safe_diagnostic('usage_write_failed')


def ledger_group():
    try:
        return grp.getgrnam(USAGE_LEDGER_GROUP).gr_gid
    except KeyError:
        return None


def parse_usage(candidate):
    """Extract validated Responses, Chat or native Messages token counts."""
    if not isinstance(candidate, dict):
        return None
    usage = candidate.get("usage")
    if not isinstance(usage, dict) and isinstance(candidate.get("response"), dict):
        usage = candidate["response"].get("usage")
    if not isinstance(usage, dict):
        return None
    try:
        total_in = usage.get("input_tokens", usage.get("prompt_tokens"))
        total_out = usage.get("output_tokens", usage.get("completion_tokens"))
        native_cached = usage.get('cache_read_input_tokens', 0)
        native_created = usage.get('cache_creation_input_tokens', 0)
        if any(type(value) is not int or not 0 <= value <= USAGE_MAX_TOKENS
               for value in (native_cached, native_created)):
            return None
        if type(total_in) is int:
            total_in += native_cached + native_created
        if (isinstance(total_in, bool) or isinstance(total_out, bool)
                or not isinstance(total_in, int) or not isinstance(total_out, int)
                or not 0 <= total_in <= USAGE_MAX_TOKENS
                or not 0 <= total_out <= USAGE_MAX_TOKENS):
            return None
        details = usage.get("input_tokens_details", usage.get("prompt_tokens_details", {}))
        cached = details.get("cached_tokens", native_cached) if isinstance(details, dict) else native_cached
        if (isinstance(cached, bool) or not isinstance(cached, int)
                or not 0 <= cached <= total_in):
            return None
        return {"input": total_in, "cached": cached, "output": total_out}
    except (KeyError, TypeError):
        return None


def extract_usage(raw):
    """Last valid usage in an SSE stream or a single JSON body; never raises."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeError:
        return None
    found = None
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        try:
            candidate = json.loads(stripped[5:].strip())
        except ValueError:
            continue
        parsed = parse_usage(candidate)
        if parsed is not None:
            found = parsed
    if found is None:
        try:
            parsed = parse_usage(json.loads(text))
        except ValueError:
            return None
        return parsed
    return found


def stream_failed(raw):
    """Detect a terminal failed response; incomplete/cancelled stay untouched."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return False
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeError:
        return False
    candidates = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        try:
            candidates.append(json.loads(stripped[5:].strip()))
        except ValueError:
            continue
    if not candidates:
        try:
            candidates.append(json.loads(text))
        except ValueError:
            return False
    for candidate in candidates:
        if not isinstance(candidate, dict) or candidate.get("type") != "response.completed":
            continue
        response = candidate.get("response")
        if isinstance(response, dict) and response.get("status") == "failed":
            return True
    return False


def record_usage(directory, model, usage, origin="other", *, call_id=None, turn_id=None, evidence="reported"):
    """Append one usage record to the monthly ledger; never raises."""
    try:
        if not isinstance(usage, dict) or evidence not in ('reported', 'estimated', 'unknown'):
            return False
        call_id = call_id or uuid.uuid4().hex
        if not isinstance(call_id, str) or not re.fullmatch('[0-9a-f]{32}', call_id):
            return False
        if turn_id is not None and (not isinstance(turn_id, str) or not re.fullmatch('[0-9a-f]{32}', turn_id)):
            return False
        if origin not in ("discord", "other", "lab-image"):
            origin = "other"
        image = (model in {p['model'] for p in IMAGE_PROFILES.values()}
                 and usage.get('kind') == 'image_generation')
        fields = {'input', 'cached', 'output'}
        if model == generated_video.MODEL:
            fields |= {'kind', 'seconds', 'image_inputs', 'resolution'}
            if valid_usage_record({'ts': 0, 'model': model, **usage}) is None:
                return False
        if image:
            fields |= {'kind', 'images', 'quality', 'resolution'}
            if valid_usage_record({'ts': 0, 'model': model, **usage}) is None:
                return False
        if (not directory or not isinstance(model, str) or not model
                or not isinstance(usage, dict)
                or set(usage) != fields
                or any(isinstance(usage[key], bool) or not isinstance(usage[key], int)
                       or not 0 <= usage[key] <= USAGE_MAX_TOKENS for key in ('input', 'cached', 'output'))):
            return False
        if not os.path.isdir(directory):
            return False
        path = os.path.join(directory, "usage-" + time.strftime("%Y%m", time.gmtime()) + ".jsonl")
        record = json.dumps({"ts": int(time.time()), "model": model, "origin": origin,
                             "call_id": call_id, "turn_id": turn_id, "evidence": evidence,
                             **usage}, separators=(",", ":")).encode() + b"\n"
        with open(path, "ab") as stream:
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        # systemd may allocate a different DynamicUser UID after a restart.
        gid = ledger_group()
        if gid is not None:
            try:
                os.chown(path, -1, gid)
            except OSError:
                pass
        os.chmod(path, USAGE_LEDGER_MODE)
        return True
    except OSError:
        return False


STATISTICS_FAILURE_REASONS = frozenset({
    'invalid_arguments', 'unsupported_dataset', 'unsupported_country', 'no_data',
    'invalid_source', 'identity_mismatch', 'invalid_data', 'invalid_response',
    'rate_limited', 'response_too_large', 'upstream_timeout', 'upstream_unavailable',
})


MAP_FAILURE_REASONS = frozenset({
    'map_arguments_invalid', 'map_upstream_failed', 'map_upstream_limit',
    'map_upstream_unavailable', 'map_upstream_invalid', 'map_route_not_found',
    'map_tile_limit', 'map_tiles_unavailable', 'map_image_limit', 'map_render_failed', 'chart_busy',
})
MAP_SUCCESS = {'/v1/chart/geocode': 'map_geocode_ok', '/v1/chart/route': 'map_route_ok',
               '/v1/chart/map': 'map_render_ok'}


def safe_diagnostic(category, status=None, *, chart_observations=None, chart_span_days=None,
                    statistics_observations=None, statistics_cache_hit=None, statistics_error=None,
                    web_error=None, map_error=None, web_reason=None, web_count=None, web_ms=None):
    if category not in {'upstream_http', 'upstream_protocol', 'upstream_unavailable',
                        'request_rejected', 'request_rejected_unsupported_model',
                        'request_rejected_protocol_mismatch', 'request_rejected_remote_capability',
                        'request_rejected_function_tools', 'request_rejected_output_limit',
                        'request_rejected_stream_value', 'request_rejected_text_inputs',
                        'request_rejected_chat_request', 'request_rejected_chat_messages',
                        'request_rejected_chat_message', 'request_rejected_chat_content',
                        'request_rejected_chat_image', 'request_rejected_chat_metadata',
                        'request_rejected_chat_thinking', 'request_rejected_opencode_metadata',
                        'request_rejected_opencode_user_agent', 'request_rejected_image_text_tools',
                        'request_rejected_image_text_image',
                        'response_limit', 'response_timeout',
                        'image_upstream_http', 'image_usage_failed', 'usage_write_failed',
                        'image_request_framing_rejected', 'image_request_source_rejected',
                        'image_request_profile_rejected', 'image_request_prompt_rejected',
                        'x_research_upstream_http', 'x_research_timeout',
                        'x_research_upstream_unavailable', 'x_research_invalid_response',
                        'x_research_sources_unverified', 'x_research_completed',
                        'model_fallback', 'image_fallback',
                        'web_search_ok', 'web_search_failed', 'web_extract_ok', 'web_extract_failed',
                        'web_supplement_ok', 'web_supplement_failed',
                        'chart_history_ok', 'chart_render_ok', 'chart_tool_failed',
                        'pele_render_ok', 'table_render_ok', 'visualization_failed',
                        'map_geocode_ok', 'map_route_ok', 'map_render_ok', 'map_tool_failed',
                        'statistics_ok', 'statistics_failed'}:
        return
    result = {'category': category}
    if type(status) is int and 100 <= status <= 599:
        result['upstream_status'] = status
    if category in ('chart_history_ok', 'chart_render_ok'):
        if type(chart_observations) is int and 2 <= chart_observations <= 2000:
            result['chart_observations'] = chart_observations
        if type(chart_span_days) is int and 0 <= chart_span_days <= 1830:
            result['chart_span_days'] = chart_span_days
    if category == 'statistics_ok':
        if type(statistics_observations) is int and 1 <= statistics_observations <= 2000:
            result['statistics_observations'] = statistics_observations
        if type(statistics_cache_hit) is bool:
            result['cache_hit'] = statistics_cache_hit
    if (category == 'statistics_failed' and isinstance(statistics_error, str)
            and statistics_error in STATISTICS_FAILURE_REASONS):
        result['error_category'] = statistics_error
    if (category in ('web_search_failed', 'web_extract_failed', 'web_supplement_failed')
            and isinstance(web_error, str) and web_error in {
            'invalid_request', 'url_not_public', 'busy', 'hourly_limit', 'upstream_http',
            'upstream_timeout', 'upstream_unavailable', 'invalid_response', 'response_limit',
            'engines_unavailable', 'extract_failed', 'source_http', 'binary_content', 'unreadable_content',
            'empty_content', 'source_error_page', 'turn_limit'}):
        result['error_category'] = web_error
    if category in ('web_supplement_ok', 'web_supplement_failed'):
        if web_reason in web_broker.SUPPLEMENT_REASONS:
            result['reason'] = web_reason
        if type(web_count) is int and 0 <= web_count <= 5:
            result['result_count'] = web_count
        if type(web_ms) is int and web_ms >= 0:
            result['duration_ms'] = web_ms
    if category == 'map_tool_failed' and isinstance(map_error, str) and map_error in MAP_FAILURE_REASONS:
        result['error_category'] = map_error
    print(json.dumps(result), flush=True)


REJECT_REASONS = {
    'unsupported model': 'unsupported_model',
    'model protocol mismatch': 'protocol_mismatch',
    'unsupported remote capability': 'remote_capability',
    'only function tools are allowed': 'function_tools',
    'invalid output limit': 'output_limit',
    'invalid stream value': 'stream_value',
    'only text, function, and bounded image inputs are allowed': 'text_inputs',
    'unsupported chat request': 'chat_request',
    'messages required': 'chat_messages',
    'unsupported chat message': 'chat_message',
    'unsupported chat content': 'chat_content',
    'unsupported chat image': 'chat_image',
    'unsupported chat metadata': 'chat_metadata',
    'unsupported thinking configuration': 'chat_thinking',
    'required OpenCode metadata missing or invalid': 'opencode_metadata',
    'unsupported OpenCode client user agent': 'opencode_user_agent',
    'image text is tool-free': 'image_text_tools',
    'image text requires a bounded image': 'image_text_image',
}


def reject_reason(exc):
    """Branch slug for a validation ValueError; None keeps the generic log only."""
    if not isinstance(exc, ValueError):
        return None
    return REJECT_REASONS.get(str(exc))


class XSearchConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=60)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(X_SOCKET)


def validate_x_result(result):
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise ValueError("invalid X projection")
    if not result["ok"]:
        allowed = {"PolicyDenied", "SearchProtocolError", "TimeoutError", "Unauthorized", "Forbidden",
                   "TooManyRequests", "AccountLocked", "AccountSuspended", "NotFound", "BadRequest",
                   "ConnectError", "ReadTimeout", "upstream_protocol_error", "cookie_unavailable_or_invalid",
                   "dependency_unavailable", "initialization_failed", "upstream_unavailable", "busy", "hourly_limit", "invalid_request"}
        if (set(result) != {"ok", "error_category"} or not isinstance(result["error_category"], str)
                or result["error_category"] not in allowed):
            raise ValueError("invalid X error")
        return result
    if (set(result) != {"ok", "source", "source_complete", "page_limit", "posts", "result_count", "empty"}
            or result["source"] != "x_search" or result["source_complete"] is not False
            or type(result["page_limit"]) is not int or result["page_limit"] != 1
            or not isinstance(result["posts"], list) or len(result["posts"]) > 3
            or type(result["result_count"]) is not int or result["result_count"] != len(result["posts"])
            or result["empty"] is not (not result["posts"])):
        raise ValueError("invalid X projection fields")
    def validate_post(post):
        if not isinstance(post, dict) or set(post) != {"text", "date", "author", "url", "kst"}:
            raise ValueError("invalid X post")
        if (not isinstance(post["text"], str) or len(post["text"]) > 4000
                or not isinstance(post["date"], str) or len(post["date"]) > 80
                or not isinstance(post["author"], str) or not re.fullmatch(r"[A-Za-z0-9_]{1,50}", post["author"])
                or not isinstance(post["kst"], str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00", post["kst"])
                or not isinstance(post["url"], str) or not re.fullmatch(r"https://x\.com/" + re.escape(post["author"]) + r"/status/[0-9]{1,24}", post["url"])):
            raise ValueError("invalid X post fields")
    for post in result['posts']:
        if not isinstance(post, dict) or set(post) != {'text', 'date', 'author', 'url', 'kst', 'is_quote', 'quoted_post'}:
            raise ValueError('invalid X outer post')
        validate_post({key: post[key] for key in ('text', 'date', 'author', 'url', 'kst')})
        if type(post['is_quote']) is not bool or (not post['is_quote'] and post['quoted_post'] is not None):
            raise ValueError('invalid X quote state')
        if post['quoted_post'] is not None:
            validate_post(post['quoted_post'])
    return result


def connect_search():
    answers = socket.getaddrinfo("mcp.exa.ai", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers:
        raise OSError("search DNS unavailable")
    for family, _kind, _proto, _name, address in answers:
        ip = ipaddress.ip_address(address[0])
        if family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("non-public search address")
        if family == socket.AF_INET6 and address[3] != 0:
            raise ValueError("scoped search address")
    deadline = time.monotonic() + 10
    for family, kind, proto, _name, address in answers:
        if time.monotonic() >= deadline:
            break
        peer = socket.socket(family, kind, proto)
        try:
            peer.settimeout(min(5, max(0.1, deadline - time.monotonic())))
            peer.connect(address)
            return peer
        except OSError:
            peer.close()
    raise OSError("search connection unavailable")


def relay_tunnel(client, peer, byte_limit=MAX_TUNNEL_BYTES, seconds=TUNNEL_SECONDS):
    """Relay opaque TLS with fixed memory, aggregate byte and wall-time limits."""
    sockets = (client, peer)
    for sock in sockets:
        sock.setblocking(False)
    other = {client: peer, peer: client}
    pending = {client: bytearray(), peer: bytearray()}
    readable = set(sockets)
    half_close = set()
    total = 0
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for dest in tuple(half_close):
            if not pending[dest]:
                dest.shutdown(socket.SHUT_WR)
                half_close.remove(dest)
        reads = [s for s in readable if total < byte_limit and len(pending[other[s]]) < TUNNEL_BUFFER]
        writes = [s for s in sockets if pending[s]]
        if not reads and not writes:
            return
        ready_read, ready_write, _ = select.select(reads, writes, [], max(0, deadline - time.monotonic()))
        for src in ready_read:
            remaining = min(TUNNEL_BUFFER - len(pending[other[src]]), byte_limit - total)
            if remaining <= 0:
                continue
            try:
                chunk = src.recv(remaining)
            except BlockingIOError:
                continue
            if not chunk:
                readable.remove(src)
                half_close.add(other[src])
            else:
                total += len(chunk)
                pending[other[src]].extend(chunk)
        for dest in ready_write:
            try:
                written = dest.send(pending[dest])
            except BlockingIOError:
                continue
            if written == 0:
                return
            del pending[dest][:written]


def image_part_ok(value):
    """One Responses input_image part: data URL only, bounded, pinned MIME."""
    if not isinstance(value, dict) or value.get("type") != "input_image":
        return False
    url = value.get("image_url")
    if not isinstance(url, str) or len(url) > MAX_IMAGE_URL:
        return False
    for mime in IMAGE_MIMES:
        prefix = "data:" + mime + ";base64,"
        if url.startswith(prefix):
            body = url[len(prefix):]
            return bool(body) and B64_PATTERN.fullmatch(body) is not None
    return False


def text_inputs_only(value, budget):
    """Text and function inputs, plus at most budget[0] pinned image parts."""
    if isinstance(value, dict):
        if value.get("type") == "input_image":
            if budget[0] <= 0 or not image_part_ok(value):
                return False
            budget[0] -= 1
            return True
        if any(k in value for k in ("image_url", "file_url", "server_url")):
            return False
        if value.get("type") in ("input_file", "image_url", "computer_call", "web_search_call", "mcp_call"):
            return False
        return all(text_inputs_only(v, budget) for v in value.values())
    if isinstance(value, list):
        return all(text_inputs_only(v, budget) for v in value)
    return True


def prepare_payload(payload, *, expected_model=None):
    if not isinstance(payload, dict) or payload.get("model") != (expected_model or MODEL):
        raise ValueError("unsupported model")
    if any(k in payload for k in ("background", "web_search", "mcp_servers", "server_url")):
        raise ValueError("unsupported remote capability")
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(t, dict) or t.get("type") != "function" for t in tools
    ):
        raise ValueError("only function tools are allowed")
    limit = payload.get("max_output_tokens", MAX_OUTPUT)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("invalid output limit")
    if "stream" in payload and not isinstance(payload["stream"], bool):
        raise ValueError("invalid stream value")
    if not text_inputs_only(payload.get("input"), [MAX_IMAGES]):
        raise ValueError("only text, function, and bounded image inputs are allowed")
    wire_fields = {'model', 'input', 'instructions', 'tools', 'tool_choice', 'stream',
                   'max_output_tokens', 'reasoning', 'include', 'parallel_tool_calls',
                   'previous_response_id', 'temperature', 'top_p', 'truncation',
                   'prompt_cache_key', 'text'}
    payload = {key: value for key, value in payload.items() if key in wire_fields}
    payload["max_output_tokens"] = min(limit, MAX_OUTPUT)
    payload["store"] = False
    return payload


def prepare_chat_payload(payload, *, expected_model):
    """Fixed Chat Completions route; no remote media or provider tools."""
    allowed = {'model', 'messages', 'tools', 'tool_choice', 'parallel_tool_calls',
               'stream', 'stream_options', 'max_tokens', 'max_completion_tokens',
               'temperature', 'top_p', 'reasoning_effort', 'thinking', 'stop',
               'presence_penalty', 'frequency_penalty'}
    if not isinstance(payload, dict) or payload.get('model') != expected_model or not set(payload) <= allowed:
        raise ValueError('unsupported chat request')
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        raise ValueError('messages required')
    images = MAX_IMAGES
    for message in messages:
        if (not isinstance(message, dict) or message.get('role') not in ('system', 'developer', 'user', 'assistant', 'tool')
                or not set(message) <= {'role', 'content', 'name', 'tool_call_id', 'tool_calls', 'reasoning_content', 'refusal'}):
            raise ValueError('unsupported chat message')
        content = message.get('content')
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError('unsupported chat content')
                if part.get('type') == 'text' and isinstance(part.get('text'), str) and set(part) <= {'type', 'text', 'cache_control'}:
                    continue
                image = part.get('image_url')
                if (message['role'] != 'user' or part.get('type') != 'image_url'
                        or set(part) != {'type', 'image_url'} or not isinstance(image, dict)
                        or not set(image) <= {'url', 'detail'} or images <= 0
                        or not image_part_ok({'type': 'input_image', 'image_url': image.get('url')})):
                    raise ValueError('unsupported chat image')
                images -= 1
        elif content is not None and not isinstance(content, str):
            raise ValueError('unsupported chat content')
        if not text_inputs_only({k: v for k, v in message.items() if k != 'content'}, [0]):
            raise ValueError('unsupported chat metadata')
    tools = payload.get('tools', [])
    if (not isinstance(tools, list) or any(not isinstance(t, dict) or set(t) != {'type', 'function'}
            or t['type'] != 'function' or not isinstance(t['function'], dict)
            or not isinstance(t['function'].get('name'), str) for t in tools)):
        raise ValueError('only function tools are allowed')
    if 'thinking' in payload and (not isinstance(payload['thinking'], dict)
            or set(payload['thinking']) != {'type'} or payload['thinking']['type'] not in ('enabled', 'disabled')):
        raise ValueError('unsupported thinking configuration')
    if 'stream' in payload and type(payload['stream']) is not bool:
        raise ValueError('invalid stream value')
    result = dict(payload)
    for field in ('max_tokens', 'max_completion_tokens'):
        if field in result:
            if type(result[field]) is not int or result[field] < 1:
                raise ValueError('invalid output limit')
            result[field] = min(result[field], MAX_OUTPUT)
    if not {'max_tokens', 'max_completion_tokens'} & set(result):
        result['max_tokens'] = MAX_OUTPUT
    if result.get('stream'):
        result['stream_options'] = {'include_usage': True}
    else:
        result.pop('stream_options', None)
    return result


def multipart_image(fields, source):
    boundary = 'hermes-' + uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, value in fields.items()
    ]
    extension = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}[source['mime']]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="source.{extension}"\r\n'
        f'Content-Type: {source["mime"]}\r\n\r\n'.encode()
        + base64.b64decode(source['b64'], validate=True)
        + f'\r\n--{boundary}--\r\n'.encode()
    )
    return b''.join(parts), 'multipart/form-data; boundary=' + boundary


def upstream_headers(incoming, credential, profile=None):
    if (profile or PROFILE).get('api_mode') == 'anthropic_messages':
        return {'x-api-key': credential, 'anthropic-version': '2023-06-01',
                'Content-Type': 'application/json', 'User-Agent': 'yaniko-bot/2026.9.11'}
    if (profile or PROFILE).get('provider') == 'opencode-go':
        headers = {"Authorization": "Bearer " + credential, "Content-Type": "application/json"}
        for name in ("User-Agent", "x-opencode-session"):
            value = incoming.get(name)
            if not value or len(value) > 256 or not all(32 <= ord(c) < 127 for c in value):
                raise ValueError('required OpenCode metadata missing or invalid')
            if name == 'User-Agent' and not re.match(r'(?i)^(?:hermes(?:-?agent)?|yaniko-bot-verify)/', value):
                raise ValueError('unsupported OpenCode client user agent')
            headers[name] = value
        return headers
    return {"Authorization": "Bearer " + credential, "Content-Type": "application/json",
            "User-Agent": "yaniko-bot/2026.9.11"}


def prepare_messages_payload(payload, *, expected_model):
    """Native Haiku route: local function tools and bounded inline images only."""
    allowed = {'model', 'messages', 'system', 'tools', 'tool_choice', 'max_tokens',
               'stream', 'thinking', 'output_config', 'stop_sequences', 'metadata'}
    if (not isinstance(payload, dict) or payload.get('model') != expected_model
            or not set(payload) <= allowed):
        raise ValueError('unsupported messages request')
    budget = [MAX_IMAGES]

    def content(value, role, *, result=False, system=False):
        if isinstance(value, str):
            return
        if not isinstance(value, list) or not value:
            raise ValueError('unsupported messages content')
        for part in value:
            if not isinstance(part, dict):
                raise ValueError('unsupported messages content')
            kind = part.get('type')
            if (kind == 'text' and isinstance(part.get('text'), str)
                    and set(part) <= {'type', 'text', 'cache_control'}):
                continue
            if system:
                raise ValueError('unsupported messages system')
            if (kind == 'image' and role == 'user' and set(part) <= {'type', 'source', 'cache_control'}
                    and isinstance(part.get('source'), dict)):
                source = part['source']
                if (set(source) != {'type', 'media_type', 'data'} or source['type'] != 'base64'
                        or not isinstance(source['data'], str) or budget[0] <= 0
                        or not image_part_ok({'type': 'input_image',
                            'image_url': 'data:' + str(source['media_type']) + ';base64,' + source['data']})):
                    raise ValueError('unsupported messages image')
                budget[0] -= 1
                continue
            if result:
                raise ValueError('unsupported tool result')
            if (kind == 'tool_use' and role == 'assistant'
                    and set(part) <= {'type', 'id', 'name', 'input', 'cache_control'}
                    and all(isinstance(part.get(key), str) and part[key] for key in ('id', 'name'))
                    and isinstance(part.get('input'), dict)):
                continue
            if (kind == 'tool_result' and role == 'user'
                    and set(part) <= {'type', 'tool_use_id', 'content', 'is_error', 'cache_control'}
                    and isinstance(part.get('tool_use_id'), str)
                    and type(part.get('is_error', False)) is bool):
                content(part.get('content'), role, result=True)
                continue
            if role == 'assistant' and (
                    kind == 'thinking' and set(part) <= {'type', 'thinking', 'signature'}
                    and isinstance(part.get('thinking'), str) and isinstance(part.get('signature'), str)
                    or kind == 'redacted_thinking' and set(part) == {'type', 'data'}
                    and isinstance(part['data'], str)):
                continue
            raise ValueError('unsupported messages content')

    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        raise ValueError('messages required')
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                or message['role'] not in ('user', 'assistant')):
            raise ValueError('unsupported messages role')
        content(message['content'], message['role'])
    if 'system' in payload:
        content(payload['system'], 'system', system=True)
    tools = payload.get('tools', [])
    if (not isinstance(tools, list) or any(not isinstance(tool, dict)
            or not set(tool) <= {'name', 'description', 'input_schema', 'cache_control'}
            or not isinstance(tool.get('name'), str) or not tool['name']
            or not isinstance(tool.get('input_schema'), dict) for tool in tools)):
        raise ValueError('only function tools are allowed')
    choice = payload.get('tool_choice', {'type': 'auto'})
    if not isinstance(choice, dict) or set(choice) != {'type'} or choice['type'] != 'auto':
        raise ValueError('unsupported messages tool choice')
    if payload.get('thinking') != {'type': 'adaptive'}:
        raise ValueError('adaptive thinking required')
    effort = payload.get('output_config')
    if (not isinstance(effort, dict) or set(effort) != {'effort'}
            or effort['effort'] not in ('low', 'medium', 'high', 'xhigh', 'max')):
        raise ValueError('explicit effort required')
    if 'stream' in payload and type(payload['stream']) is not bool:
        raise ValueError('invalid stream value')
    limit = payload.get('max_tokens')
    if type(limit) is not int or limit < 1:
        raise ValueError('invalid output limit')
    return {**payload, 'max_tokens': min(limit, MAX_OUTPUT)}


TEXT_FALLBACK = {**PROFILES['luna'], 'name': 'luna-fallback'}
GPT_FALLBACK = {**PROFILES['ember'], 'name': 'ember'}
CHAT_FALLBACK = {**PROFILES['deepseek'], 'name': 'deepseek-fallback', 'path': '/v1/chat/completions'}
GPT_VOICE_REMINDER = (
    "야니코 말투 확인: 한국어로 직접 설명하는 문장은 문단의 마지막뿐 아니라 각 문장 끝까지 냐 말투를 유지한다. "
    "'올랐어. 줄었어. 혼조였어.' 대신 '올랐다냐. 줄었다냐. 혼조였다냐.'처럼 쓴다. "
    "평서문은 질문으로 바꾸지 않는다. 제목·이름·숫자·코드·URL·정확한 인용·기계용 데이터와 "
    "명시적으로 요청한 다른 언어는 원문/요청 형식을 보존한다. "
    "말투를 맞추려고 사실·수치·불확실성을 바꾸거나 내용을 생략하지 않는다."
)


def _is_dafeiyu_prompt(text):
    return isinstance(text, str) and ('다페이위' in text or '딥시크쨩' in text)


def attach_gpt_voice_reminder(payload, *, chat=False):
    """Ensure non-GPT -> GPT fallback requests still receive the GPT voice check."""
    if chat:
        messages = payload.get('messages')
        if not isinstance(messages, list):
            return payload
        updated = [dict(m) if isinstance(m, dict) else m for m in messages]
        for msg in updated:
            if isinstance(msg, dict) and msg.get('role') in ('system', 'developer') and isinstance(msg.get('content'), str):
                if _is_dafeiyu_prompt(msg['content']):
                    return payload
                if GPT_VOICE_REMINDER not in msg['content']:
                    msg['content'] = msg['content'] + '\n\n' + GPT_VOICE_REMINDER
                return {**payload, 'messages': updated}
        return payload
    instructions = payload.get('instructions')
    if isinstance(instructions, str):
        if _is_dafeiyu_prompt(instructions):
            return payload
        if GPT_VOICE_REMINDER not in instructions:
            return {**payload, 'instructions': instructions + '\n\n' + GPT_VOICE_REMINDER}
        return payload
    items = payload.get('input')
    if isinstance(items, list):
        updated = [dict(item) if isinstance(item, dict) else item for item in items]
        for item in updated:
            if isinstance(item, dict) and item.get('role') == 'system' and isinstance(item.get('content'), str):
                if _is_dafeiyu_prompt(item['content']):
                    return payload
                if GPT_VOICE_REMINDER not in item['content']:
                    item['content'] = item['content'] + '\n\n' + GPT_VOICE_REMINDER
                return {**payload, 'input': updated}
    return payload
RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504, 529})
RETRY_CODES = frozenset({'service_overload', 'overloaded_error', 'server_error',
                         'rate_limit_exceeded', 'service_unavailable', 'internal_error'})


class BufferedResponse:
    def __init__(self, status, content_type, raw):
        self.status, self.content_type, self.raw = status, content_type, raw
        self.stream = io.BytesIO(raw)
    def getheader(self, name, default=None):
        return self.content_type if name.lower() == 'content-type' else default
    def read(self, size=-1):
        return self.stream.read(size)
    read1 = read


def buffer_response(conn, response, limit, deadline):
    if 300 <= response.status < 400:
        return BufferedResponse(response.status, 'application/json', b'{}')
    raw = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError()
        if conn.sock: conn.sock.settimeout(remaining)
        chunk = response.read1(min(65536, limit + 1 - len(raw)))
        if not chunk: break
        if not isinstance(chunk, bytes): raise ValueError('invalid upstream body')
        raw.extend(chunk)
        if len(raw) > limit: raise ValueError('upstream body limit')
    return BufferedResponse(response.status, response.getheader('Content-Type', ''), bytes(raw))


def research_call(server, turn_id, payload, *, planner=False):
    """Meter both bounded helper calls independently of final answer generation."""
    if not server.reserve_call():
        return None
    timeout = web_broker.PLANNER_TIMEOUT if planner else web_broker.DECISION_TIMEOUT
    path = '/v1/responses' if planner else '/v1/systemone'
    deadline = time.monotonic() + timeout
    conn = http.client.HTTPSConnection(LITELLM_HOST, timeout=timeout)
    result = None
    try:
        conn.request('POST', path, json.dumps(payload).encode(),
                     {'Authorization': 'Bearer ' + server.litellm_credential, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status == 200:
            data = json.loads(buffer_response(conn, response, 32768, deadline).raw)
            if ((planner and isinstance(data, dict) and data.get('model') == payload['model'])
                    or (not planner and web_broker.matches_decision_model(data, payload['model']))):
                result = data
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    if server.ledger_dir is not None:
        origin, active = server.usage_context(turn_id)
        usage = parse_usage(result)
        model = PROFILES['deepseek']['usage_model'] if planner else payload['model']
        if not record_usage(server.ledger_dir, model,
                            usage or {'input': 0, 'cached': 0, 'output': 0}, origin,
                            turn_id=active, evidence='reported' if usage else 'unknown'):
            safe_diagnostic('usage_write_failed')
    return result


def prefetch_search(server, turn_id, request):
    seed = request['query']
    primary = {}

    def plan(query):
        data = research_call(server, turn_id, web_broker.planner_payload(query), planner=True)
        return web_broker.planned_queries(data, query)

    def lookup(query):
        args = {'query': query, 'limit': request['limit']}
        if query == seed:
            primary.update(web_broker.broker('search', args))
            return primary.get('data', {}).get('web', [])
        slot = server.web_slots['search']
        if not slot.acquire(blocking=False):
            return []
        try:
            if not server.reserve_web():
                return []
            return web_broker.broker('search', args).get('data', {}).get('web', [])
        finally:
            slot.release()

    rows, searches = web_broker.prefetch_candidates(seed, lookup, plan)
    if not rows and not primary.get('success'):
        return primary
    combined = {'success': True, 'data': {'web': rows}, 'metadata': {
        'backend': 'searxng', 'outcome': 'results' if rows else 'no_results'}}
    result = research_search(server, turn_id, request, combined)
    result['metadata']['searches'] = searches
    return result


def research_search(server, turn_id, request, primary):
    """Only the host can attach validated public search results to the fixed judge request."""
    query, limit = request['query'], request['limit']
    domains = tuple(domain.lower() for domain in web_broker.SITE_FILTER.findall(query))
    rows = primary.get('data', {}).get('web', [])
    candidates = []
    for row in rows:
        url = row['url']
        if ('?' in url or '#' in url or url in candidates
                or domains and not web_broker.matches_site(row, domains)):
            continue
        candidates.append(url)
        if len(candidates) == 2:
            break

    def read(url):
        slot = server.web_slots['extract']
        if not slot.acquire(blocking=False):
            return ''
        try:
            if not server.reserve_web():
                return ''
            result = web_broker.broker('extract', {'url': url, 'fast': True})
            return result.get('data', {}).get('content', '')
        finally:
            slot.release()

    if candidates:
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            jobs = {pool.submit(read, url): url for url in candidates}
            done, _ = wait(jobs, timeout=web_broker.EXTRACT_BATCH_BUDGET)
            excerpts = {jobs[job]: job.result() for job in done}
            for row in rows:
                content = excerpts.get(row['url'])
                if content and content.strip():
                    row['source_excerpt'] = web_broker.evidence_excerpt(query, content)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def decide(payload):
        return research_call(server, turn_id, payload)

    def supplement():
        if not server.reserve_web_once(turn_id) or not server.reserve_web():
            return []
        extra = search_deepseek({'query': query, 'limit': limit, 'timeout_ms': web_broker.SUPPLEMENT_TIMEOUT_MS},
                                server.litellm_credential, content=True)
        return [r for r in extra.get('data', {}).get('web', [])
                if not domains or web_broker.matches_site(r, domains)]

    initial = {row['url'] for row in rows if row.get('source_excerpt')}
    ranked, review = web_broker.review_sources(query, rows, decide, supplement, limit,
                                               cross_check=request.get('cross_check', False))
    if request.get('prefetch'):
        review['added_excerpt'] = any(row.get('source_excerpt') and row['url'] not in initial for row in ranked)
    if not ranked:
        return primary
    if not rows:
        primary = {'success': True, 'data': {}, 'metadata': {'backend': 'deepseek', 'outcome': 'results'}}
    primary['data']['web'] = ranked
    primary['metadata']['review'] = {**review, 'reads': len(candidates)}
    return primary


def search_deepseek(requested, credential, *, content=False):
    timeout = requested['timeout_ms'] / 1000
    deadline = time.monotonic() + timeout
    conn = http.client.HTTPSConnection(LITELLM_HOST, timeout=timeout)
    payload = {'query': requested['query'], 'max_results': requested['limit'], 'need_content': content}
    try:
        conn.request('POST', '/v1/search/deepseek-search', json.dumps(payload).encode(),
                     {'Authorization': 'Bearer ' + credential, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            return web_broker.failure('upstream_http', response.status)
        data = buffer_response(conn, response, web_broker.MAX_UPSTREAM, deadline)
        return web_broker.deepseek_results(json.loads(data.raw), requested['limit'],
                                           query=requested['query'] if content else None)
    except TimeoutError:
        return web_broker.failure('upstream_timeout')
    except (OSError, http.client.HTTPException):
        return web_broker.failure('upstream_unavailable')
    except (ValueError, UnicodeError):
        return web_broker.failure('invalid_response')
    finally:
        conn.close()


def chat_response_problem(response, model):
    try:
        if response.content_type.startswith('text/event-stream'):
            lines = [line[5:].strip() for line in response.raw.split(b'\n') if line.startswith(b'data:')]
            if not lines or lines[-1] != b'[DONE]':
                return True
            values = [json.loads(line) for line in lines[:-1]]
        elif response.content_type.startswith('application/json'):
            values = [json.loads(response.raw)]
        else:
            return True
        finished = False
        for value in values:
            if not isinstance(value, dict) or value.get('model') != model or value.get('error'):
                return True
            choices = value.get('choices')
            if not isinstance(choices, list):
                return True
            for choice in choices:
                reason = choice.get('finish_reason')
                if reason is not None:
                    if reason not in ('stop', 'tool_calls', 'content_filter'):
                        return True
                    finished = True
        return not finished
    except (ValueError, KeyError, TypeError, AttributeError):
        return True


def messages_response_problem(response, model):
    try:
        if response.content_type.startswith('application/json'):
            value = json.loads(response.raw)
            return (value.get('type') != 'message' or value.get('model') != model
                    or not isinstance(value.get('id'), str) or not value['id']
                    or value.get('stop_reason') not in ('end_turn', 'tool_use', 'refusal')
                    or parse_usage(value) is None)
        if not response.content_type.startswith('text/event-stream'):
            return True
        values = [json.loads(line[5:].strip()) for line in response.raw.split(b'\n')
                  if line.startswith(b'data:')]
        starts = [value['message'] for value in values if value.get('type') == 'message_start']
        deltas = [value.get('delta', {}) for value in values if value.get('type') == 'message_delta']
        tracker = UsageStream(); tracker.feed(response.raw); tracker.finish()
        return (len(starts) != 1 or starts[0].get('model') != model
                or not isinstance(starts[0].get('id'), str) or not starts[0]['id']
                or not deltas or deltas[-1].get('stop_reason') not in ('end_turn', 'tool_use', 'refusal')
                or values[-1].get('type') != 'message_stop' or tracker.usage is None
                or any(value.get('type') == 'error' for value in values))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return True


def response_problem(response, *, image=False, model=None, image_text=False, chat=False, messages=False):
    """Technical failures only; policy/refusal and bad requests never reroute."""
    if response.status in RETRY_STATUS: return True
    if response.status != 200:
        try:
            error = json.loads(response.raw).get('error', {})
            return isinstance(error, dict) and (error.get('code') in RETRY_CODES or error.get('type') in RETRY_CODES)
        except (ValueError, AttributeError): return False
    if chat:
        return chat_response_problem(response, model)
    if messages:
        return messages_response_problem(response, model)
    try:
        if response.content_type.startswith('text/event-stream'):
            values = [json.loads(line[5:].strip()) for line in response.raw.split(b'\n')
                      if line.startswith(b'data:') and line[5:].strip() != b'[DONE]']
            if not values or not any(v.get("type") in ("response.completed", "response.failed", "response.incomplete", "error") for v in values if isinstance(v,dict)): return True
        elif response.content_type.startswith('application/json'):
            values = [json.loads(response.raw)]
        else: return True
        for value in values:
            if not isinstance(value, dict): return True
            result = value.get('response', value)
            if not isinstance(result, dict): return True
            served = result.get('model')
            if model and served is not None and (not isinstance(served,str) or not (served == model or served.startswith(model+'-'))): return True
            error = result.get('error') or value.get('error')
            if error:
                code = error.get('code') or error.get('type') if isinstance(error, dict) else ''
                # A provider quota failure can arrive as HTTP 200 with a failed terminal event.
                if not (image or image_text) and result.get('status') == 'failed' and code == 'insufficient_quota':
                    return True
                return code in RETRY_CODES
            if result.get('status') in ('failed', 'incomplete') or value.get('type') in ('error', 'response.failed', 'response.incomplete'):
                return True
        if image_text:
            result = values[-1].get('response',values[-1])
            texts = [part['text'] for item in result.get('output',[]) for part in item.get('content',[]) if part.get('type')=='output_text']
            text = ''.join(texts).strip()
            if text.startswith('```json\n') and text.endswith('```'): text = text[8:-3].strip()
            if not isinstance(json.loads(text),dict): return True
        if image:
            value = values[-1]
            served = value.get('model', model)
            if not isinstance(served, str) or not (served == model or served.startswith(model + '-')): return True
            rows = value.get('data')
            if not isinstance(rows, list) or len(rows) != 1: return True
            raw = base64.b64decode(rows[0]['b64_json'], validate=True)
            if not (raw.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')) or raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'): return True
        return False
    except (ValueError, KeyError, TypeError, AttributeError): return True


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HermesModelProxy"
    sys_version = ""
    # HTTP CONNECT clients can send their first TLS bytes with the request.
    rbufsize = 0

    def setup(self):
        super().setup()
        self.connection.settimeout(TIMEOUT)

    def parse_request(self):
        self.usage_turn = None
        if self.raw_requestline.startswith(USAGE_TURN_PREFIX):
            token = self.raw_requestline[len(USAGE_TURN_PREFIX):]
            if re.fullmatch(rb'[0-9a-f]{32}\r\n', token) is None:
                self.close_connection = True
                return False
            self.usage_turn = token[:-2].decode('ascii')
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline or len(self.raw_requestline) > 65536:
                self.close_connection = True
                return False
        return super().parse_request()

    def log_message(self, *_args):
        pass

    def send_json(self, status, value, *, ensure_ascii=True):
        body = json.dumps(value, separators=(",", ":"), ensure_ascii=ensure_ascii).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.send_json(code, {"error": "request rejected"})

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ready"})
        elif self.path == "/v1/models":
            self.send_json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        else:
            self.send_json(404, {"error": "unsupported path"})

    def do_CONNECT(self):
        if self.path != SEARCH_AUTHORITY:
            self.send_json(403, {"error": "tunnel destination denied"})
            return
        if self.headers.get("Transfer-Encoding") is not None or self.headers.get("Content-Length") is not None:
            self.send_json(400, {"error": "tunnel request framing rejected"})
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_json(429, {"error": "proxy busy"})
            return
        peer = None
        connected = False
        try:
            if not self.server.reserve_call():
                self.send_json(429, {"error": "hourly request limit reached"})
                return
            peer = connect_search()
            self.send_response(200, "Connection Established")
            self.end_headers()
            self.wfile.flush()
            connected = True
            self.close_connection = True
            relay_tunnel(self.connection, peer)
        except ValueError:
            if not connected:
                self.send_json(403, {"error": "tunnel destination denied"})
        except OSError:
            if not connected:
                self.send_json(502, {"error": "search connection unavailable"})
        finally:
            if peer:
                peer.close()
            self.server.slots.release()

    def do_POST(self):
        if self.path in ('/v1/chart/history', '/v1/chart/render', '/v1/chart/statistics',
                         '/v1/chart/pele', '/v1/chart/table',
                         '/v1/chart/geocode', '/v1/chart/route', '/v1/chart/map'):
            self.do_chart()
            return
        if self.path in ('/v1/web/search', '/v1/web/extract', '/v1/web/search-supplement'):
            self.do_web()
            return
        if self.path == x_post.PATH:
            x_post.serve_post(self, X_SOCKET)
            return
        if self.path == '/v1/x/research':
            self.do_x_research()
            return
        if self.path in ('/v1/images/generations', '/v1/images/edits'):
            self.do_image_generation(editing=self.path == '/v1/images/edits')
            return
        if self.path == "/v1/x/search":
            self.do_x_search()
            return
        image_text = self.path == '/v1/image-text'
        chat = self.path == "/v1/chat/completions"
        messages = self.path == '/v1/messages'
        if self.path not in ("/v1/responses", "/v1/chat/completions", '/v1/messages', '/v1/image-text'):
            self.send_json(404, {"error": "unsupported path"})
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self.send_json(415, {"error": "application/json required"})
            return
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            self.send_json(400, {"error": "content length required"})
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BODY:
                raise ValueError()
        except ValueError:
            self.send_json(413, {"error": "request size rejected"})
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_json(429, {"error": "proxy busy"})
            return
        conn = None
        sent_headers = False
        try:
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(min(65536, length - len(body)))
                if not chunk:
                    raise ValueError()
                body.extend(chunk)
            requested = json.loads(body)
            if image_text and (not isinstance(requested,dict)
                    or not set(requested) <= {'model','input','tools','stream','store','reasoning','max_output_tokens'}
                    or requested.get('tools',[]) != []):
                raise ValueError('image text is tool-free')
            if image_text:
                image_budget = [MAX_IMAGES]
                if not text_inputs_only(requested.get('input'), image_budget) or image_budget[0] == MAX_IMAGES:
                    raise ValueError('image text requires a bounded image')
            route = next(({**p, 'name': name} for name, p in PROFILES.items()
                          if isinstance(requested, dict) and requested.get('model') == p['model']), None)
            if route is None:
                raise ValueError('unsupported model')
            if (chat != (route.get('api_mode') == 'chat_completions')
                    or messages != (route.get('api_mode') == 'anthropic_messages')):
                raise ValueError('model protocol mismatch')
            prepare = prepare_messages_payload if messages else prepare_chat_payload if chat else prepare_payload
            if image_text and route['model'] not in IMAGE_TEXT_MODELS:
                raise ValueError('unsupported image text model')
            payload = prepare(requested, expected_model=route['model'])
            if image_text:
                payload.update(tools=[],stream=False,reasoning={'effort':'low'})
            origin, turn_id = self.server.usage_context(self.usage_turn)
            headers = upstream_headers(self.headers, self.server.litellm_credential, route)
            if not self.server.reserve_call():
                self.send_json(429, {"error": "hourly request limit reached"})
                return
            receipt = (uuid.uuid4().hex, origin, turn_id)
            tracker = UsageStream()
            upstream_status = None
            primary = route
            fallback_deadline = time.monotonic() + TIMEOUT
            fallback = GPT_FALLBACK if primary['model'].startswith('gpt-') else TEXT_FALLBACK
            if chat:
                fallback = CHAT_FALLBACK
            for attempt, route in enumerate((primary,) if messages or image_text else (primary, fallback)):
                if attempt:
                    if not self.server.reserve_call():
                        self.send_json(429, {"error": "hourly request limit reached"})
                        return
                    payload = dict(payload, model=route['model'])
                    if chat:
                        payload.pop('thinking', None)
                        payload['reasoning_effort'] = 'low'
                    else:
                        payload['reasoning'] = {'effort':'low'}
                    if route['model'].startswith('gpt-') and not primary['model'].startswith('gpt-'):
                        payload = attach_gpt_voice_reminder(payload, chat=chat)
                    credential = self.server.litellm_credential
                    # Hermes custom clients do not emit OpenCode Go metadata.
                    incoming = ({'User-Agent': 'Hermes/2026.9.11',
                                 'x-opencode-session': 'hermes-fallback-' + uuid.uuid4().hex}
                                if route['provider'] == 'opencode-go' else self.headers)
                    headers = upstream_headers(incoming, credential, route)
                payload['model'] = route.get('api_model', route['model'])
                payload.pop('session_id', None)
                session = headers.pop('x-opencode-session', None)
                if session is not None:
                    payload['session_id'] = session
                payload.pop('service_tier', None)
                if route.get('service_tier'):
                    payload['service_tier'] = route['service_tier']
                if route.get('fixed_effort'):
                    payload['reasoning'] = {'effort': route['effort']}
                if route.get('omit_reasoning'):
                    payload.pop('reasoning', None)
                if payload['model'].startswith('google/'):
                    payload.pop('prompt_cache_key', None)
                receipt = (uuid.uuid4().hex, origin, turn_id)
                tracker = UsageStream()
                upstream_status = None
                attempt_deadline = min(fallback_deadline, time.monotonic() + TIMEOUT / 2)
                conn = http.client.HTTPSConnection(route['host'], timeout=max(0.1, attempt_deadline-time.monotonic()), context=ssl.create_default_context())
                try:
                    conn.request("POST", route['path'], json.dumps(payload).encode(), headers)
                    response = conn.getresponse()
                    upstream_status = response.status
                    response = buffer_response(conn, response, MAX_RESPONSE, attempt_deadline)
                    problem = response_problem(response, model=route.get('api_model', route['model']), image_text=image_text, chat=chat, messages=messages)
                except (OSError, ValueError, http.client.HTTPException):
                    problem = True
                    response = BufferedResponse(502, 'application/json', b'{"error":"upstream unavailable"}')
                tracker.feed(response.raw)
                tracker.finish()
                if not (chat or messages or image_text):
                    log_responses_attempt(tracker, payload, primary, route, attempt, upstream_status, turn_id, problem)
                if not problem or attempt or messages or image_text: break
                with self.server.usage_lock:
                    finish_token_usage(self.server, tracker, *receipt, upstream_status, model=route.get('usage_model', route['model']))
                receipt = None
                safe_diagnostic('model_fallback', upstream_status)
                conn.close()
            if problem:
                self.send_json(502, {"error":"upstream unavailable"})
                return
            upstream_status = response.status
            safe_diagnostic('upstream_http', response.status)
            if response.status != 200:
                self.send_json(response.status if 400 <= response.status <= 599 else 502,
                               {"error": "upstream request rejected"})
                return
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type not in ("application/json", "text/event-stream"):
                safe_diagnostic("upstream_protocol")
                self.send_json(502, {"error": "unexpected upstream response"})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            sent_headers = True
            deadline = time.monotonic() + TIMEOUT
            received = 0

            while time.monotonic() < deadline:
                if conn.sock:
                    conn.sock.settimeout(max(0.1, deadline - time.monotonic()))
                chunk = response.read1(65536)
                if not chunk:
                    if tracker.failed:
                        safe_diagnostic("upstream_protocol")
                        break
                    with self.server.usage_lock:
                        finish_token_usage(self.server, tracker, *receipt, upstream_status,
                                           model=route.get('usage_model', route['model']))
                    receipt = None
                    self.wfile.write(b"0\r\n\r\n")
                    break
                received += len(chunk)
                if received > MAX_RESPONSE:
                    safe_diagnostic("response_limit")
                    break
                self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
            self.close_connection = True
        except (ValueError, UnicodeError) as exc:
            safe_diagnostic("request_rejected")
            reason = reject_reason(exc)
            if reason is not None:
                safe_diagnostic("request_rejected_" + reason)
            if not sent_headers:
                self.send_json(400, {"error": "request payload rejected"})
        except (OSError, http.client.HTTPException):
            safe_diagnostic("upstream_unavailable")
            if not sent_headers:
                self.send_json(502, {"error": "upstream unavailable"})
        finally:
            if locals().get('receipt'):
                with self.server.usage_lock:
                    finish_token_usage(self.server, tracker, *receipt, upstream_status,
                                       model=route.get('usage_model', route['model']))
            if conn:
                conn.close()
            self.server.slots.release()

    def do_chart(self):
        if self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
            self.send_json(415, {'ok': False, 'error_category': 'chart_arguments_invalid'})
            return
        try:
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                raise ValueError()
            length = int(self.headers['Content-Length'])
            maximum = {'/v1/chart/statistics': 4096, '/v1/chart/pele': 64 * 1024,
                       '/v1/chart/table': 96 * 1024, '/v1/chart/geocode': 8192,
                       '/v1/chart/route': 32 * 1024, '/v1/chart/map': 256 * 1024}.get(self.path, 512 * 1024)
            if not 0 < length <= maximum:
                raise ValueError()
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    raise ValueError()
                body.extend(chunk)
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, UnicodeError, OSError, RecursionError):
            self.send_json(400, {'ok': False, 'error_category': 'chart_arguments_invalid'})
            return
        map_event = MAP_SUCCESS.get(self.path)
        slot = getattr(self.server, 'map_slots', self.server.slots) if map_event else self.server.slots
        if not slot.acquire(blocking=False):
            if map_event:
                safe_diagnostic('map_tool_failed', map_error='chart_busy')
            self.send_json(429, {'ok': False, 'error_category': 'chart_busy'})
            return
        try:
            if self.path == '/v1/chart/statistics':
                result = statistical_sources.fetch(payload)
            elif self.path == '/v1/chart/history':
                result = data_chart.history(payload)
            elif self.path == '/v1/chart/pele':
                result = visualization.render_pele(payload)
            elif self.path == '/v1/chart/table':
                result = visualization.render_table(payload)
            elif self.path == '/v1/chart/geocode':
                result = map_visualization.geocode(payload)
            elif self.path == '/v1/chart/route':
                result = map_visualization.route(payload)
            elif self.path == '/v1/chart/map':
                result = map_visualization.render_map(payload)
            else:
                result = data_chart.render(payload)
            span = None
            if result.get('ok') and self.path.endswith('/history'):
                from datetime import date
                span = (date.fromisoformat(result['last_date']) - date.fromisoformat(result['first_date'])).days
            if self.path == '/v1/chart/statistics':
                safe_diagnostic('statistics_ok' if result.get('ok') else 'statistics_failed',
                                statistics_observations=result.get('count'), statistics_cache_hit=result.get('cache_hit'),
                                statistics_error=result.get('error_category'))
            elif self.path in ('/v1/chart/pele', '/v1/chart/table'):
                success = 'pele_render_ok' if self.path.endswith('/pele') else 'table_render_ok'
                safe_diagnostic(success if result.get('ok') else 'visualization_failed')
            elif map_event:
                safe_diagnostic(map_event if result.get('ok') else 'map_tool_failed',
                                map_error=result.get('error_category'))
            else:
                safe_diagnostic('chart_history_ok' if result.get('ok') and self.path.endswith('/history')
                                else 'chart_render_ok' if result.get('ok') else 'chart_tool_failed',
                                chart_observations=result.get('count'), chart_span_days=span)
            self.send_json(200, result, ensure_ascii=False)
        finally:
            slot.release()

    def do_x_search(self):
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self.send_json(415, {"ok": False, "error_category": "invalid_request"})
            return
        if self.headers.get("Transfer-Encoding") is not None or len(self.headers.get_all("Content-Length", [])) != 1:
            self.send_json(400, {"ok": False, "error_category": "invalid_request"})
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= X_MAX_BODY:
                self.send_json(413, {"ok": False, "error_category": "invalid_request"})
                return
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    raise ValueError()
                body.extend(chunk)
            payload = json.loads(body)
            if (not isinstance(payload, dict) or set(payload) != {"query"}
                    or not isinstance(payload["query"], str) or not 1 <= len(payload["query"]) <= 280
                    or not payload["query"].strip() or any(ord(c) < 32 for c in payload["query"])):
                raise ValueError()
        except (ValueError, UnicodeError):
            self.send_json(400, {"ok": False, "error_category": "invalid_request"})
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_json(429, {"ok": False, "error_category": "busy"})
            return
        conn = None
        try:
            if not self.server.reserve_call():
                self.send_json(429, {"ok": False, "error_category": "hourly_limit"})
                return
            conn = XSearchConnection()
            conn.request("POST", "/v1/x/search", json.dumps(payload).encode(), {"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read(X_MAX_RESPONSE + 1)
            if (len(raw) > X_MAX_RESPONSE or response.status not in (200, 400, 413, 415, 429, 502)
                    or response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json"):
                raise ValueError()
            result = validate_x_result(json.loads(raw))
            if result["ok"] is not (response.status == 200):
                raise ValueError()
            self.send_json(response.status, result, ensure_ascii=False)
        except (OSError, ValueError, UnicodeError, http.client.HTTPException):
            self.send_json(502, {"ok": False, "error_category": "upstream_unavailable"})
        finally:
            if conn:
                conn.close()
            self.server.slots.release()


    def do_web(self):
        operation = self.path.rsplit('/', 1)[-1]
        supplement = operation == 'search-supplement'
        event = 'web_supplement' if supplement else 'web_' + operation
        try:
            if (self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1):
                raise web_broker.WebError('invalid_request')
            length = int(self.headers['Content-Length'])
            if not 0 < length <= web_broker.MAX_REQUEST:
                raise web_broker.WebError('invalid_request')
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    raise web_broker.WebError('invalid_request')
                body.extend(chunk)
            requested = web_broker.validate(operation, json.loads(body))
        except (ValueError, TypeError, UnicodeError):
            safe_diagnostic(event + '_failed', web_error='invalid_request')
            self.send_json(400, web_broker.failure('invalid_request'))
            return
        slot = self.server.web_slots['search' if supplement else operation]
        if not slot.acquire(blocking=False):
            safe_diagnostic(event + '_failed', web_error='busy')
            self.send_json(429, web_broker.failure('busy'))
            return
        try:
            if supplement and not self.server.reserve_web_once(self.usage_turn):
                safe_diagnostic(event + '_failed', web_error='turn_limit', web_reason=requested['reason'])
                self.send_json(429, web_broker.failure('turn_limit'))
                return
            if not self.server.reserve_web():
                safe_diagnostic(event + '_failed', web_error='hourly_limit')
                self.send_json(429, web_broker.failure('hourly_limit'))
                return
            started = time.monotonic()
            prefetch = operation == 'search' and requested.get('prefetch')
            reviewed = False
            if prefetch:
                if not self.server.reserve_web_once(self.usage_turn, 'review'):
                    self.send_json(429, web_broker.failure('turn_limit'))
                    return
                value = prefetch_search(self.server, self.usage_turn, requested)
                reviewed = True
            elif supplement:
                value = search_deepseek(requested, self.server.litellm_credential)
            else:
                value = web_broker.broker(operation, requested)
                if (operation == 'search' and requested.get('review') and value.get('success')
                        and len(requested['query']) <= web_broker.SUPPLEMENT_QUERY_LIMIT
                        and self.server.reserve_web_once(self.usage_turn, 'review')):
                    value = research_search(self.server, self.usage_turn, requested, value)
                    reviewed = True
            if reviewed:
                review = value.get('metadata', {}).get('review', {})
                print(json.dumps({'category': 'web_review', 'duration_ms': round((time.monotonic() - started) * 1000),
                                  'prefetch': bool(prefetch), 'searches': value.get('metadata', {}).get('searches', 1),
                                  **review}), flush=True)
            if len(json.dumps(value, ensure_ascii=False).encode('utf-8')) > web_broker.MAX_RESPONSE:
                value = web_broker.failure('response_limit')
            safe_diagnostic(event + ('_ok' if value.get('success') else '_failed'),
                            value.get('upstream_status'), web_error=value.get('error_category'),
                            web_reason=requested.get('reason') if supplement else None,
                            web_count=len(value.get('data', {}).get('web', [])) if supplement else None,
                            web_ms=round((time.monotonic() - started) * 1000) if supplement else None)
            self.send_json(200, value, ensure_ascii=False)
        finally:
            slot.release()

    def do_x_research(self):
        try:
            if (self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json'
                    or self.headers.get('Transfer-Encoding') is not None
                    or len(self.headers.get_all('Content-Length', [])) != 1):
                raise ValueError()
            length = int(self.headers['Content-Length'])
            if not 0 < length <= 4096:
                raise ValueError()
            request = json.loads(self.rfile.read(length))
            body = x_research_request(request)
        except (ValueError, TypeError, UnicodeError):
            self.send_json(400, {'ok': False, 'error_category': 'invalid_request'})
            return
        if not self.server.x_research_slot.acquire(blocking=False):
            self.send_json(429, {'ok': False, 'error_category': 'busy'})
            return
        conn = None
        failure = 'x_research_upstream_unavailable'
        try:
            if not self.server.reserve_x_research():
                self.send_json(429, {'ok': False, 'error_category': 'hourly_limit'})
                return
            origin, turn_id = self.server.usage_context(self.usage_turn)
            call_id = uuid.uuid4().hex
            conn = http.client.HTTPSConnection(CPA_HOST, timeout=X_RESEARCH_TIMEOUT, context=ssl.create_default_context())
            deadline = time.monotonic() + X_RESEARCH_TIMEOUT
            conn.request('POST', '/v1/responses', json.dumps(body).encode(),
                         {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.server.image_credential})
            response = conn.getresponse()
            safe_diagnostic('x_research_upstream_http', response.status)
            if response.status != 200 or response.getheader('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError()
            failure = 'x_research_invalid_response'
            raw = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                if conn.sock:
                    conn.sock.settimeout(remaining)
                chunk = response.read1(min(65536, MAX_RESPONSE + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE:
                    raise ValueError()
            value = json.loads(raw)
            usage = parse_usage(value)
            if not record_usage(self.server.ledger_dir, 'grok-4.7',
                                usage or {'input': 0, 'cached': 0, 'output': 0}, origin,
                                call_id=call_id, turn_id=turn_id,
                                evidence='reported' if usage is not None else 'unknown'):
                safe_diagnostic('x_research_usage_failed')
            failure = 'x_research_sources_unverified'
            def resolve_post(url):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                evidence = x_post.fetch_post({'url': url, 'include_replies': False},
                                             unix_socket=X_SOCKET, timeout=min(60, remaining), cookie_only=True)
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                return evidence['post']['url']

            result = x_research_result(value, request, resolve_post=resolve_post)
            safe_diagnostic('x_research_completed')
            self.send_json(200, result, ensure_ascii=False)
        except TimeoutError:
            safe_diagnostic('x_research_timeout')
            self.send_json(502, {'ok': False, 'error_category': 'x_research_timeout'})
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, http.client.HTTPException):
            safe_diagnostic(failure)
            self.send_json(502, {'ok': False, 'error_category': failure})
        finally:
            if conn:
                conn.close()
            self.server.x_research_slot.release()

    def do_video_analysis(self):
        backend = self.server.model_server
        try:
            payload = video_analysis.read_request(self)
        except video_analysis.AnalysisError as exc:
            self.send_json(400, {'error_category': exc.category})
            return
        if not backend.video_slot.acquire(blocking=False):
            self.send_json(429, {'error_category': 'busy'})
            return
        try:
            if not backend.reserve_video_call():
                self.send_json(429, {'error_category': 'hourly_limit'})
                return
            origin = ('discord' if peer_uid(self.connection) == 1003
                      and self.headers.get('X-Hermes-Operator') != '1' else 'other')
            call_id = uuid.uuid4().hex
            def completed(usage, evidence):
                if not record_usage(backend.ledger_dir, video_analysis.MODEL, usage,
                                    origin, call_id=call_id, evidence=evidence):
                    safe_diagnostic('usage_write_failed')
            self.send_json(200, video_analysis.analyze(backend.litellm_credential, payload, completed))
        except video_analysis.AnalysisError as exc:
            self.send_json(502, {'error_category': exc.category})
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            self.send_json(502, {'error_category': 'unavailable'})
        finally:
            backend.video_slot.release()

    def do_image_generation(self, *, editing=False):
        validation_stage = 'framing'
        try:
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError()
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                raise ValueError()
            length = int(self.headers['Content-Length'])
            if not 0 < length <= (MAX_B64 + 32768 if editing else 32768):
                raise ValueError()
            # An unbuffered socket read can return fewer bytes than requested.
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(min(65536, length - len(body)))
                if not chunk:
                    raise ValueError()
                body.extend(chunk)
            payload = json.loads(body)
            validation_stage = 'profile'
            if not isinstance(payload, dict):
                raise ValueError()
            alias = payload.pop('image_profile', IMAGE_PROFILE['name'])
            if not isinstance(alias, str) or alias not in IMAGE_PROFILES:
                raise ValueError()
            image_profile = IMAGE_PROFILES[alias]
            image_model = image_profile['model']
            if editing:
                validation_stage = 'source'
                source = payload.pop("image", None)
                if len(validate_image(source)) > MAX_SOURCE_BYTES:
                    raise ValueError()
            validation_stage = 'prompt'
            validate_image_request(payload)
        except (ValueError, TypeError, UnicodeError):
            safe_diagnostic('image_request_' + validation_stage + '_rejected')
            self.send_json(400, {'error_category': 'image_payload_rejected'})
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_json(429, {'error_category': 'image_proxy_busy'})
            return
        conn = None
        try:
            if not self.server.reserve_image_call():
                self.send_json(429, {'error_category': 'image_hourly_limit'})
                return
            origin, turn_id = self.server.usage_context(self.usage_turn)
            call_id = uuid.uuid4().hex
            image_recorded = False
            routes = {'flare': ('flare', 'sunburst'), 'sunburst': ('sunburst', 'flare')}.get(alias, (alias,))
            for attempt, alias in enumerate(routes):
                if attempt:
                    if not self.server.reserve_image_call():
                        self.send_json(429, {'error_category':'image_hourly_limit'})
                        return
                    call_id = uuid.uuid4().hex
                    image_recorded = False
                image_profile = IMAGE_PROFILES[alias]
                image_model = image_profile['model']
                attempt_deadline = time.monotonic()+60
                api_model = image_profile['api_model']
                conn = http.client.HTTPSConnection(image_profile['host'], timeout=60, context=ssl.create_default_context())
                body = {'model': api_model, 'prompt': provider_prompt(payload, editing=editing), 'n': 1}
                if image_profile.get('api_mode') == 'gemini':
                    image_config = {}
                    if not editing:
                        image_config['aspectRatio'] = '1:1'
                    if 'background' in payload:
                        image_config['background'] = payload['background'].upper()
                    if image_config:
                        body['imageConfig'] = json.dumps(image_config) if editing else image_config
                else:
                    body.update(quality=image_profile['quality'], size='auto' if editing else '1024x1024',
                                output_format='png')
                    if 'background' in payload:
                        body['background'] = payload['background']
                try:
                    if editing:
                        raw_body, content_type = multipart_image(body, source)
                    else:
                        raw_body, content_type = json.dumps(body).encode(), 'application/json'
                    path = '/v1/images/edits' if editing else image_profile['path']
                    conn.request('POST', path, raw_body,
                                 {'Content-Type': content_type, 'Authorization': 'Bearer ' + self.server.litellm_credential})
                    response = conn.getresponse()
                    response = buffer_response(conn, response, IMAGE_MAX_RESPONSE, attempt_deadline)
                    problem = response_problem(response, image=True, model=api_model)
                except (OSError, ValueError, http.client.HTTPException):
                    problem = True
                    response = BufferedResponse(502, 'application/json', b'{"error":"upstream unavailable"}')
                if not problem or attempt == len(routes) - 1:
                    break
                record_usage(getattr(self.server, 'ledger_dir', None), image_model,
                             {'input':0,'cached':0,'output':0,'kind':'image_generation','images':1,
                              'quality':image_profile['quality'],'resolution':image_profile['resolution']},
                             origin,call_id=call_id,turn_id=turn_id,evidence='unknown')
                image_recorded = True
                safe_diagnostic('image_fallback', response.status)
                conn.close()
            if problem and response.status == 200:
                self.send_json(502, {'error_category':'image_generation_failed'})
                return
            safe_diagnostic('image_upstream_http', response.status)
            if response.status in (400, 429):
                category = 'image_upstream_rate_limit' if response.status == 429 else 'image_request_rejected'
                if response.status == 400:
                    try:
                        raw_error = response.read(8193)
                        error = json.loads(raw_error).get('error', {}) if len(raw_error) <= 8192 else {}
                        if isinstance(error, dict):
                            code = error.get('code')
                            message = error.get('message', '')
                            if (code in ('content_policy_violation', 'content_moderation', 'moderation_blocked')
                                    or isinstance(message, str) and 'content moderation' in message.lower()
                                    and any(word in message.lower() for word in ('rejected', 'blocked', 'violation'))):
                                category = 'image_content_rejected'
                    except (ValueError, TypeError, AttributeError, OSError, http.client.HTTPException):
                        pass
                self.send_json(response.status, {'error_category': category})
                return
            if response.status != 200:
                self.send_json(502, {'error_category': 'image_generation_failed'})
                return
            if response.getheader('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError()
            raw = bytearray()
            deadline = time.monotonic() + 60
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError()
                if conn.sock:
                    conn.sock.settimeout(remaining)
                chunk = response.read1(min(65536, IMAGE_MAX_RESPONSE + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > IMAGE_MAX_RESPONSE:
                    raise ValueError()
            result = json.loads(raw)
            rows = result.get('data')
            served = result.get('model', api_model)
            if (not isinstance(served, str)
                    or not (served == api_model or served.startswith(api_model + '-'))
                    or not isinstance(rows, list)
                    or len(rows) != 1 or not isinstance(rows[0], dict)
                    or not isinstance(rows[0].get('b64_json'), str)):
                raise ValueError()
            pixels = base64.b64decode(rows[0]['b64_json'], validate=True)
            if not (pixels.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff'))
                    or pixels[:4] == b'RIFF' and pixels[8:12] == b'WEBP'):
                raise ValueError()
            if not record_usage(getattr(self.server, 'ledger_dir', None), image_model,
                                 {'input': 0, 'cached': 0, 'output': 0,
                                  'kind': 'image_generation', 'images': 1,
                                  'quality': image_profile['quality'],
                                  'resolution': image_profile['resolution']}, origin, call_id=call_id, turn_id=turn_id):
                safe_diagnostic('image_usage_failed')
            image_recorded = True
            self.send_json(200, {'data': [{'b64_json': rows[0]['b64_json']}]})
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            self.send_json(502, {'error': 'image upstream unavailable'})
        finally:
            if 'call_id' in locals() and not image_recorded:
                record_usage(getattr(self.server, 'ledger_dir', None), image_model,
                             {'input': 0, 'cached': 0, 'output': 0, 'kind': 'image_generation',
                              'images': 1, 'quality': image_profile['quality'],
                              'resolution': image_profile['resolution']}, origin,
                             call_id=call_id, turn_id=turn_id, evidence='unknown')
            if conn:
                conn.close()
            self.server.slots.release()


def peer_uid(connection):
    """Local peer UID of a Unix socket connection, if retrievable."""
    try:
        size = struct.calcsize("3i")
        _pid, uid, _gid = struct.unpack("3i", connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        return uid
    except OSError:
        return None


class UsageHandler(http.server.BaseHTTPRequestHandler):
    """UID-checked worker accounting and fixed media capabilities."""
    protocol_version = "HTTP/1.1"
    server_version = "HermesUsageLedger"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def send_json(self, status, result):
        Handler.send_json(self, status, result)

    def log_message(self, *_args):
        pass

    def send_text(self, status, body):
        data = body if isinstance(body, bytes) else str(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.send_text(code, "unsupported path")

    def do_POST(self):
        if self.path == voice_tts.STYLE_PATH:
            self.do_tts_style()
            return
        if self.path == video_analysis.PATH:
            if peer_uid(self.connection) not in USAGE_PEER_UIDS:
                self.send_error(403)
                return
            Handler.do_video_analysis(self)
            return
        if self.path == x_post.PATH:
            if peer_uid(self.connection) not in USAGE_PEER_UIDS:
                self.send_error(403)
                return
            x_post.serve_post(self, X_SOCKET)
            return
        self.change_context(register=True)

    def do_tts_style(self):
        if peer_uid(self.connection) not in USAGE_PEER_UIDS:
            self.send_error(403)
            return
        try:
            if (self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1
                    or self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json'):
                raise ValueError()
            size = int(self.headers['Content-Length'])
            if not 0 < size <= voice_tts.STYLE_MAX_BODY:
                raise ValueError()
            text, turn_id, summary = voice_tts.style_request(json.loads(self.rfile.read(size)))
        except (OSError, ValueError, voice_tts.TtsError):
            self.send_error(400)
            return

        backend = self.server.model_server
        if not backend.slots.acquire(blocking=False):
            self.send_error(429)
            return
        try:
            if not backend.reserve_call():
                self.send_error(429)
                return
            route = {**PROFILES['deepseek'], 'name': 'deepseek'}
            origin, turn_id = backend.usage_context(turn_id)
            messages = voice_tts.style_messages(text, summary)
            payload = {'model': route['api_model'], 'instructions': messages[0]['content'],
                       'input': messages[1]['content'], 'max_output_tokens': 768 if summary else 384,
                       'reasoning': {'effort': 'none'}, 'text': {'format': {'type': 'json_object'}},
                       'stream': False, 'store': False}
            tracker, status = UsageStream(), None
            deadline = time.monotonic() + 10
            conn = http.client.HTTPSConnection(route['host'], timeout=10, context=ssl.create_default_context())
            try:
                headers = upstream_headers({}, backend.litellm_credential, route)
                conn.request('POST', route['path'], json.dumps(payload).encode(), headers)
                response = conn.getresponse()
                status = response.status
                buffered = buffer_response(conn, response, 65536, deadline)
                raw = buffered.raw
                tracker.feed(raw)
                tracker.finish()
                if status != 200 or response_problem(buffered, model=route['api_model']):
                    raise voice_tts.TtsError()
                result = json.loads(raw)
                output = result.get('output')
                if (result.get('status') != 'completed' or not isinstance(output, list)
                        or any(isinstance(item, dict) and item.get('type') == 'reasoning' for item in output)):
                    raise voice_tts.TtsError()
                encoded = ''.join(part['text'] for item in output
                                  if isinstance(item, dict) and item.get('type') == 'message'
                                  for part in item.get('content', ())
                                  if isinstance(part, dict) and part.get('type') == 'output_text').strip()
                if not encoded or len(encoded.encode('utf-8')) > voice_tts.MAX_PLAN_BYTES:
                    raise voice_tts.TtsError()
                voice_tts.render_plan(text, encoded, summarize=summary)
            except (OSError, ValueError, KeyError, TypeError, IndexError, http.client.HTTPException, voice_tts.TtsError):
                encoded = None
            finally:
                conn.close()
                with backend.usage_lock:
                    finish_token_usage(backend, tracker, uuid.uuid4().hex, origin, turn_id, status,
                                       model=route['usage_model'])
            if encoded is None:
                self.send_error(502)
            else:
                self.send_text(200, encoded)
        finally:
            backend.slots.release()

    def do_DELETE(self):
        self.change_context(register=False)

    def change_context(self, *, register):
        if self.path != '/v1/context' or peer_uid(self.connection) not in (0, 1003):
            self.send_error(403)
            return
        try:
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                raise ValueError()
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 256:
                raise ValueError()
            value = json.loads(self.rfile.read(size))
            fields = {'origin', 'turn_id'} if register else {'turn_id'}
            if (not isinstance(value, dict) or set(value) != fields
                    or register and value['origin'] not in ('discord', 'other')
                    or not isinstance(value['turn_id'], str)
                    or not re.fullmatch('[0-9a-f]{32}', value['turn_id'])):
                raise ValueError()
            backend = self.server.model_server
            if register:
                if not backend.register_usage_turn(value['turn_id'], value['origin']):
                    self.send_error(409)
                    return
            else:
                backend.release_usage_turn(value['turn_id'])
            self.send_text(200, 'ok')
        except (ValueError, TypeError, OSError):
            self.send_error(400)

    def do_GET(self):
        if self.path == '/v1/totals':
            if peer_uid(self.connection) not in USAGE_PEER_UIDS:
                self.send_error(403)
                return
            try:
                result = read_ledger(self.server.ledger_dir)
                self.send_text(200, json.dumps(result))
            except (OSError, ValueError):
                self.send_text(503, 'ledger unavailable')
            return
        if self.path != "/v1/usage-lines":
            self.send_error(404)
            return
        if peer_uid(self.connection) not in USAGE_PEER_UIDS:
            self.send_text(403, "peer not allowed")
            return
        try:
            names = sorted(os.listdir(self.server.ledger_dir or ""))
        except OSError:
            names = []
        body = bytearray()
        for name in names:
            if not name.startswith("usage-") or not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(self.server.ledger_dir, name), "rb") as stream:
                    body += stream.read(USAGE_MAX_LINES_BYTES - len(body) + 1)
            except OSError:
                continue
            if len(body) > USAGE_MAX_LINES_BYTES:
                break
        self.send_text(200, bytes(body[:USAGE_MAX_LINES_BYTES + 1]))


class UsageServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 4

    def handle_error(self, request, client_address):
        pass


WEB_REQUESTS_PER_HOUR = 360


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.recent_calls = deque()
        self.rate_lock = threading.Lock()
        self.ledger_dir = None
        self.usage_lock = threading.Lock()
        self.usage_turn_lock = threading.Lock()
        self.usage_turns = {}
        self.video_slot = threading.BoundedSemaphore(1)
        self.video_calls = deque()
        self.x_research_slot = threading.BoundedSemaphore(1)
        self.x_research_calls = deque()
        self.web_slots = {operation: threading.BoundedSemaphore(8) for operation in ('search', 'extract')}
        self.web_calls = deque()
        self.map_slots = threading.BoundedSemaphore(8)

    def register_usage_turn(self, turn_id, origin):
        now = time.monotonic()
        with self.usage_turn_lock:
            self.usage_turns = {key: turn for key, turn in self.usage_turns.items() if turn[1] > now}
            if turn_id in self.usage_turns or len(self.usage_turns) >= MAX_USAGE_TURNS:
                return False
            self.usage_turns[turn_id] = (origin, now + USAGE_TURN_TTL, set())
            return True

    def release_usage_turn(self, turn_id):
        with self.usage_turn_lock:
            self.usage_turns.pop(turn_id, None)

    def usage_context(self, turn_id):
        with self.usage_turn_lock:
            turn = self.usage_turns.get(turn_id)
            if turn is not None and turn[1] > time.monotonic():
                return turn[0], turn_id
        return 'other', None

    def reserve_web_once(self, turn_id, purpose='supplement'):
        with self.usage_turn_lock:
            turn = self.usage_turns.get(turn_id)
            if turn is None or turn[1] <= time.monotonic() or purpose in turn[2]:
                return False
            turn[2].add(purpose)
            return True

    def reserve_web(self):
        now = time.monotonic()
        with self.rate_lock:
            while self.web_calls and self.web_calls[0] <= now - 3600:
                self.web_calls.popleft()
            if len(self.web_calls) >= WEB_REQUESTS_PER_HOUR:
                return False
            self.web_calls.append(now)
            return True

    def reserve_video_call(self):
        now = time.monotonic()
        with self.rate_lock:
            while self.video_calls and self.video_calls[0] <= now - 3600:
                self.video_calls.popleft()
            if len(self.video_calls) >= 20:
                return False
            self.video_calls.append(now)
            return True

    def reserve_x_research(self):
        now = time.monotonic()
        with self.rate_lock:
            while self.x_research_calls and self.x_research_calls[0] <= now - 3600:
                self.x_research_calls.popleft()
            if len(self.x_research_calls) >= 20:
                return False
            self.x_research_calls.append(now)
            return True

    def reserve_call(self):
        now = time.monotonic()
        with self.rate_lock:
            while self.recent_calls and self.recent_calls[0] <= now - 3600:
                self.recent_calls.popleft()
            if len(self.recent_calls) >= MAX_REQUESTS_PER_HOUR:
                return False
            self.recent_calls.append(now)
            return True

    def handle_error(self, request, client_address):
        pass

    def reserve_image_call(self):
        now = time.monotonic()
        with self.rate_lock:
            if not hasattr(self, 'image_calls'):
                self.image_calls = deque()
            while self.image_calls and self.image_calls[0] <= now - 3600:
                self.image_calls.popleft()
            if len(self.image_calls) >= 60:
                return False
            self.image_calls.append(now)
            return True


def main():
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        raise SystemExit("systemd socket activation required")
    server = Server("/run/yaniko-bot-model-proxy/proxy.sock", Handler, bind_and_activate=False)
    server.socket.close()
    server.socket = socket.socket(fileno=3)
    server.litellm_credential = (Path(os.environ['CREDENTIALS_DIRECTORY']) / LITELLM_CREDENTIAL).read_text().strip()
    if not server.litellm_credential or any(ord(c) < 33 or ord(c) > 126 for c in server.litellm_credential):
        raise SystemExit('invalid LiteLLM credential file')
    server.image_credential = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'cpa-key').read_text().strip()
    if not server.image_credential or any(ord(c) < 33 or ord(c) > 126 for c in server.image_credential):
        raise SystemExit('invalid image credential file')
    server.slots = threading.BoundedSemaphore(3)
    server.ledger_dir = os.environ.get("STATE_DIRECTORY") or None
    runtime = os.environ.get("RUNTIME_DIRECTORY") or ""
    if runtime and os.path.isdir(runtime.split(":")[0]):
        usage_path = os.path.join(runtime.split(":")[0], USAGE_SOCKET_NAME)
        try:
            os.unlink(usage_path)
        except FileNotFoundError:
            pass
        except OSError:
            usage_path = ""
        if usage_path:
            usage_server = UsageServer(usage_path, UsageHandler)
            usage_server.ledger_dir = server.ledger_dir
            usage_server.model_server = server
            os.chmod(usage_path, 0o666)
            thread = threading.Thread(target=usage_server.serve_forever, daemon=True)
            thread.start()
    server.serve_forever()


if __name__ == "__main__":
    main()
