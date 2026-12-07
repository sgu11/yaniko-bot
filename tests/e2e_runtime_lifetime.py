"""Oracle-only runtime lifetime check; no model calls or Discord sends.

Requires unified gateway admission drained. Runs the deployed prepare path, opens
and closes a real PAM session, reloads only the dedicated user manager and
waits past logind's stop delay. Does not restart or stop the daemon.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import time


def command(args, *, env=None):
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('operator_command_failed: ' + args[0])
    return result.stdout.strip()


def relay_state(control):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(control)
        client.sendall(b'status\n')
        with client.makefile('rb') as stream:
            return json.loads(stream.readline(1025))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args()
    if not args.live or os.geteuid() != 0:
        parser.error('Oracle root operator --live required')
    assert command(['hostname']) == os.environ['YANIKO_DEPLOY_HOST']
    assert command(['uname', '-m']) == 'aarch64'
    assert command(['id', '-u', 'yaniko-bot']) == '1003'
    state = relay_state('/run/yaniko-bot-discord/control.sock')
    assert state['ready'] and not any(state[key] for key in
        ('accepting', 'inflight', 'pending', 'fast_active', 'peer_collecting'))

    os.chdir('/tmp')
    command(['/usr/local/sbin/yaniko-bot', 'prepare'])
    assert command(['loginctl', 'show-user', 'yaniko-bot', '-p', 'Linger', '--value']) == 'yes'
    lab = ['sudo', '-n', '-u', 'yaniko-bot', 'env', '-i',
           'HOME=/home/yaniko-bot', 'PATH=/usr/local/bin:/usr/bin:/bin',
           'XDG_RUNTIME_DIR=/run/user/1003',
           'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1003/bus',
           'DOCKER_HOST=unix:///run/user/1003/docker.sock']
    state = subprocess.run(lab + ['systemctl', '--user', 'is-enabled', 'docker.service'],
                           capture_output=True, text=True, timeout=5)
    assert state.returncode == 1 and state.stdout.strip() == 'disabled'
    before = command(lab + ['systemctl', '--user', 'show', 'docker.service', '-p', 'MainPID', '--value'])
    assert int(before) > 0
    delay = command(['busctl', 'get-property', 'org.freedesktop.login1',
                     '/org/freedesktop/login1', 'org.freedesktop.login1.Manager', 'UserStopDelayUSec'])
    kind, micros = delay.split()
    wait_seconds = int(micros) / 1_000_000 + 3
    assert kind == 't' and 3 <= wait_seconds <= 45
    command(['systemd-run', '--quiet', '--wait', '--collect', '--uid=yaniko-bot',
             '--property=PAMName=login',
             '--property=Environment=XDG_SESSION_CLASS=background', '/usr/bin/true'])
    command(lab + ['systemctl', '--user', 'daemon-reload'])
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        assert Path('/run/user/1003/docker.sock').is_socket()
        time.sleep(1)
    assert command(['systemctl', 'is-active', 'user@1003.service']) == 'active'
    assert command(lab + ['systemctl', '--user', 'is-active', 'docker.service']) == 'active'
    after = command(lab + ['systemctl', '--user', 'show', 'docker.service', '-p', 'MainPID', '--value'])
    assert before == after
    command(lab + ['docker', 'info', '--format', '{{.ID}}'])
    command(['/usr/local/sbin/yaniko-bot', 'status'])
    print(json.dumps({'passed': True, 'daemon_pid_unchanged': True,
                      'pam_logout_and_user_reload': True, 'docker_boot_disabled': True,
                      'linger': True, 'wait_seconds': wait_seconds}))


if __name__ == '__main__':
    main()
