#!/usr/bin/env python3
"""Root-only operator control of the relay admission/drain boundary."""
import json
import os
import socket
import sys
import time

SOCKET = os.environ.get('HERMES_DISCORD_CONTROL_SOCK', '/run/yaniko-bot-discord/control.sock')
BOOL_FIELDS = {'tts_ready', 'ready', 'inflight', 'accepting', 'peer_collecting'}
COUNT_FIELDS = {'pending', 'fast_active', 'completed'}


def request(command):
    if command not in {'status', 'quiesce', 'resume'}:
        raise ValueError()
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(SOCKET)
        client.sendall(command.encode() + b'\n')
        with client.makefile('rb') as stream:
            raw = stream.readline(1025)
        if len(raw) > 1024 or not raw.endswith(b'\n'):
            raise ValueError()
        result = json.loads(raw)
    if (not isinstance(result, dict) or set(result) != BOOL_FIELDS | COUNT_FIELDS
            or any(type(result[key]) is not bool for key in BOOL_FIELDS)
            or any(type(result[key]) is not int or result[key] < 0 for key in COUNT_FIELDS)):
        raise ValueError()
    return result


def drained(state):
    return not (state['accepting'] or state['inflight'] or state['pending']
                or state['fast_active'] or state['peer_collecting'])


def main():
    if os.getuid() != 0 or len(sys.argv) != 2 or sys.argv[1] not in {'status', 'quiesce', 'resume', 'drain'}:
        return 2
    try:
        command = sys.argv[1]
        state = request('quiesce' if command == 'drain' else command)
        if command == 'drain':
            deadline = time.monotonic() + 450
            while not drained(state):
                if time.monotonic() >= deadline:
                    print('{"error_category":"drain_timeout_admission_closed"}')
                    return 1
                time.sleep(1)
                state = request('status')
        print(json.dumps(state))
        return 0
    except Exception:
        print('{"error_category":"relay_control_unavailable"}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
