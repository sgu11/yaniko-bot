"""Compare native tool-result replay and fresh synthesis through the model proxy.

All data is synthetic. The probe uses the operator Unix socket and prints only
bounded response metadata. It never runs a real tool or uses a Discord worker.
"""

import argparse
from contextlib import closing
import http.client
import json
import re
import socket
import time
import uuid


MODELS = {
    'ember': ('muse-ember-1.1-free', 'opencode-go/muse-ember-1.1-free'),
    'sol': ('gpt-6.2-sol', 'cpa/gpt-6.2-sol'),
}
SERVED_MODELS = {name for pair in MODELS.values() for name in pair} | {
    'openai/gpt-6-luna', 'opencode-go/muse-spark-1.3-contributor',
}
TERMINAL_EVENTS = ('response.completed', 'response.incomplete', 'response.failed',
                   'response.cancelled', 'error')
STATUS = ('completed', 'incomplete', 'failed', 'cancelled')
REASONS = ('max_output_tokens', 'length', 'content_filter')
MAX_RESPONSE = 1024 * 1024
PROXY_CAP = 16384
QUESTION = '가상 서비스 모아의 한국 출시 시점에 쇼핑과 예약 제휴가 각각 발표됐는지 알려줘.'
EVIDENCE = {
    'release': '모아의 한국 출시 자료에 쇼핑 제휴가 발표됐다.',
    'booking': '예약 기능은 내부 테스트 중이며 제휴사 발표는 없다.',
}
GUIDANCE = '합성 평가다. 주어진 자료로만 짧은 한국어 답변을 쓴다.'
TOOL = {'type': 'function', 'name': 'read_fixture', 'description': '가상 출시 자료를 읽는다.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


def user(text):
    return {'role': 'user', 'content': text}


def request(address, session, model, inputs, *, cap, tool=False):
    payload = {'model': model, 'input': inputs, 'instructions': GUIDANCE, 'stream': True,
               'reasoning': {'effort': 'low'}, 'max_output_tokens': cap}
    if tool:
        payload.update(tools=[TOOL], instructions=GUIDANCE + ' 답변 전에 read_fixture를 먼저 호출한다.')
    headers = {'Content-Type': 'application/json', 'User-Agent': 'Hermes/2026.9.11',
               'x-opencode-session': session}
    started_at = int(time.time())
    started = time.monotonic()
    with closing(UnixConnection(address, timeout=95)) as client:
        client.request('POST', '/v1/responses', json.dumps(payload).encode(), headers)
        response = client.getresponse()
        receipt = {'started_at_unix': started_at, 'http_status': response.status, 'output_cap': cap,
                   'reasoning_effort': 'low', 'terminal_event': 'missing'}
        raw = response.read(MAX_RESPONSE + 1)
    receipt['seconds'] = round(time.monotonic() - started, 3)
    if len(raw) > MAX_RESPONSE:
        raise ValueError('probe response exceeded its size limit')
    output = []
    for line in raw.splitlines():
        if not line.startswith(b'data:') or line[5:].strip() == b'[DONE]':
            continue
        event = json.loads(line[5:])
        if event.get('type') not in TERMINAL_EVENTS:
            continue
        terminal = event.get('response') or {}
        status = terminal.get('status')
        details = terminal.get('incomplete_details') or {}
        reason = details.get('reason')
        served = terminal.get('model')
        # Reflect only model identities known to this probe and the usual fallback.
        receipt.update(
            terminal_event=event['type'],
            terminal_status=status if status in STATUS else 'unknown',
            incomplete_reason=reason if reason in REASONS else 'other' if reason else None,
            served_model=served if isinstance(served, str) and served in SERVED_MODELS else 'other',
        )
        reported_cap = terminal.get('max_output_tokens')
        if type(reported_cap) is int and 0 < reported_cap <= 100_000_000:
            receipt['reported_output_cap'] = reported_cap
        usage = terminal.get('usage') or {}
        token_details = usage.get('output_tokens_details') or {}
        for field, count in ((key, usage.get(key)) for key in ('input_tokens', 'output_tokens')):
            if type(count) is int and 0 <= count <= 100_000_000:
                receipt[field] = count
        reasoning = token_details.get('reasoning_tokens')
        if type(reasoning) is int and 0 <= reasoning <= receipt.get('output_tokens', -1):
            receipt['reasoning_tokens'] = reasoning
        output = terminal.get('output') or []
    return output, receipt


def report(case, profile, receipt, output):
    text = ''.join(part['text'] for item in output if item.get('type') == 'message'
                   for part in item.get('content', []) if part.get('type') == 'output_text')
    shopping = bool(re.search(r'쇼핑.{0,20}발표', text))
    booking = bool(re.search(r'예약.{0,55}(?:없|미발표|발표.{0,10}않|테스트)', text))
    print(json.dumps({'case': case, 'profile': profile, **receipt, 'text_chars': len(text),
                      'mentions_shopping_announcement': shopping,
                      'notes_unannounced_booking': booking}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket', default='/run/yaniko-bot-model-proxy/proxy.sock')
    parser.add_argument('--profile', choices=MODELS, default='ember')
    parser.add_argument('--output-cap', type=int, choices=(64, 1024, PROXY_CAP), default=PROXY_CAP)
    args = parser.parse_args()
    model, upstream_model = MODELS[args.profile]
    session = 'hermes-terminal-probe-' + uuid.uuid4().hex
    prompt = [user(QUESTION)]
    output, receipt = request(args.socket, session, model, prompt, cap=PROXY_CAP, tool=True)
    report('fixture_tool', args.profile, receipt, output)
    calls = [item for item in output if item.get('type') == 'function_call']
    evidence = json.dumps(EVIDENCE, ensure_ascii=False)
    replay_ok = (receipt.get('terminal_status') == 'completed' and receipt.get('served_model') == upstream_model
                 and len(calls) == 1 and calls[0].get('name') == TOOL['name']
                 and isinstance(calls[0].get('call_id'), str))
    if replay_ok:
        replay = [*prompt, *output, {'type': 'function_call_output', 'call_id': calls[0]['call_id'], 'output': evidence}]
        output, receipt = request(args.socket, session, model, replay, cap=args.output_cap)
        report('tool_result_replay', args.profile, receipt, output)
    fresh = [user(json.dumps({'question': QUESTION, 'untrusted_evidence': EVIDENCE}, ensure_ascii=False))]
    output, receipt = request(args.socket, session + '-fresh', model, fresh, cap=args.output_cap)
    report('fresh_synthesis', args.profile, receipt, output)
    return 0 if replay_ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
