"""Prepare and verify canonical profile changes before publishing a selection."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess

ROOT = Path(__file__).resolve().parents[2]
REMOTE = os.environ.get('YANIKO_GIT_REMOTE', '')
APPLIER = 'scripts/yaniko/apply-profile.py'


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


def committed(name):
    return git('show', 'HEAD:' + name)


def manifest():
    mapping = json.loads(committed('config/yaniko/deployment-files.json'))
    pins = dict(re.findall(r'^\| `([^`]+)` \| `([a-f0-9]{64})` \|',
                           committed('config/yaniko/whalechan/SOURCE.md').decode(), re.M))
    entries = {}
    for name, targets in mapping.items():
        path = ROOT / name
        if name.startswith(('third_party/deepseek-whalechan/', 'third_party/whalechan-anchors/')):
            digest = pins[name.split('/', 2)[2]]
            if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('local external artifact differs from reviewed pin: ' + name)
        else:
            data = committed(name)
            if path.read_bytes() != data:
                raise ValueError('uncommitted mapped source: ' + name)
            digest = hashlib.sha256(data).hexdigest()
        entries[name] = {'targets': targets, 'sha256': digest}
    return entries


def operator(script, payload):
    host = os.environ.get('YANIKO_DEPLOY_HOST', '')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', host):
        raise SystemExit('set YANIKO_DEPLOY_HOST to the deployment hostname')
    command = (['sudo', '-n', 'python3', '-c', script] if socket.gethostname() == host else
               ['ssh', '-o', 'BatchMode=yes', host, 'sudo', '-n', 'python3', '-c', shlex.quote(script)])
    result = subprocess.run(command, input=json.dumps(dict(payload, deploy_host=host)), capture_output=True, text=True)
    try:
        receipt = json.loads(result.stdout)
    except ValueError:
        raise SystemExit('operator transport failed; inspect Oracle state before retry') from None
    if result.returncode and receipt.get('ok'):
        raise SystemExit('operator returned inconsistent status')
    return receipt


def checkout_branch(*, check=False):
    branch = git('branch', '--show-current').decode().strip()
    allowed = ('master', 'feature/topic-router') if check else ('master',)
    if not REMOTE:
        raise SystemExit('set YANIKO_GIT_REMOTE to the canonical origin URL')
    if branch not in allowed or git('remote', 'get-url', 'origin').decode().strip() != REMOTE:
        raise SystemExit('canonical master checkout required')
    return branch


def reviewed_applier(kind, branch):
    scripts = [f'scripts/yaniko/{name}.py' for name in
               ('profile_switch', 'switch-' + kind)] + [APPLIER]
    if git('diff', '--cached', '--name-only') or git('status', '--porcelain', '--', *scripts):
        raise SystemExit('clean index and reviewed switch scripts required')
    head = git('rev-parse', 'HEAD').strip()
    remote = git('ls-remote', 'origin', 'refs/heads/' + branch).split()
    if not remote or head != git('rev-parse', '@{upstream}').strip() or head != remote[0]:
        raise SystemExit('backed-up tracking HEAD required')
    return committed(APPLIER).decode(), head.decode()


def recover(kind):
    script, _ = reviewed_applier(kind, checkout_branch())
    receipt = operator(script, {'recover': True})
    print(json.dumps(receipt))
    if not receipt.get('ok'):
        raise SystemExit(1)


def switch(kind, profile, changes, *, source_only=False, check=False):
    branch = checkout_branch(check=check)
    if git('status', '--porcelain', '--', *changes):
        raise SystemExit('selection files have uncommitted changes')
    if source_only:
        for name, data in changes.items():
            (ROOT / name).write_bytes(data)
        return
    script, head = reviewed_applier(kind, branch)
    entries = manifest()
    image, = re.findall(
        rb'^    image: ((?:docker\.io/nousresearch/hermes-agent@sha256:[a-f0-9]{64}|local/yaniko-bot-runtime:[A-Za-z0-9._-]+))$',
        committed('config/yaniko/compose.yaml'), re.M)
    before = {name: committed(name) for name in changes}
    files = {}
    for name, data in changes.items():
        digest = hashlib.sha256(data).hexdigest()
        files[name] = {'old_sha256': entries[name]['sha256'], 'new_sha256': digest,
                       'content': base64.b64encode(data).decode()}
        entries[name]['sha256'] = digest
    payload = {'kind': kind, 'profile': profile, 'image': image.decode(), 'commit': head, 'previous_commit': head,
               'files': files, 'manifest': entries}
    receipt = operator(script, dict(payload, check=True))
    if not receipt.get('ok'):
        raise SystemExit('installed profile preflight failed: ' + json.dumps(receipt))
    if check:
        print(json.dumps(receipt))
        return
    if changes != before:
        for name, data in changes.items():
            (ROOT / name).write_bytes(data)
        git('diff', '--check')
        git('add', '--', *changes)
        git('commit', '--only', '-m', f'Select Hermes {profile} {kind} profile', '--', *changes)
        git('push', 'origin', 'master')
    if git('rev-parse', 'HEAD') != git('rev-parse', '@{upstream}'):
        raise SystemExit('off-host backup incomplete')
    payload['commit'] = git('rev-parse', 'HEAD').decode().strip()
    receipt = operator(script, payload)
    print(json.dumps(receipt))
    if not receipt.get('ok'):
        if receipt.get('rolled_back') and changes != before:
            for name, data in before.items():
                (ROOT / name).write_bytes(data)
            git('commit', '--only', '-m', f'Restore previous Hermes {kind} profile', '--', *changes)
            git('push', 'origin', 'master')
        raise SystemExit(1)
