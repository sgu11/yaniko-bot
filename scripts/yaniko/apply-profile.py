#!/usr/bin/env python3
"""Receive a committed, value-free profile selection on the documented Oracle host."""
import base64
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import subprocess
import tempfile
import time

TARGETS = {
    'model': {'config/yaniko/config.yaml': '/etc/yaniko-bot/config.yaml',
              'config/yaniko/model-profile.json': '/etc/yaniko-bot/model-profile.json'},
    'image': {'config/yaniko/image-profile.json': '/etc/yaniko-bot/image-profile.json'},
}
PROFILES = {'model': ('deepseek', 'deepseek-fast', 'astra', 'ember', 'helium'),
            'image': ('flare', 'sunburst', 'banana')}
RECEIPT_ROOT = Path('/root')
RUNTIME = Path('/run/user/1003')
PENDING_NAME = '.yaniko-bot-profile-switch-pending'
RECEIPT_PREFIX = 'yaniko-bot-profile-switch-'
ADMIN = ['python3', '/usr/local/libexec/yaniko-bot-discord-admin']
PROXY = 'yaniko-bot-model-proxy.service'
DOCKER = ['sudo', '-u', 'yaniko-bot', 'env', 'XDG_RUNTIME_DIR=/run/user/1003',
          'DOCKER_HOST=unix:///run/user/1003/docker.sock', 'docker']
CONTROL = '/usr/local/sbin/yaniko-bot'


def digest(filename):
    return hashlib.sha256(Path(filename).read_bytes()).hexdigest()


def run(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


class Worker(http.client.HTTPConnection):
    def __init__(self, stack, *, timeout):
        super().__init__('localhost', timeout=timeout)
        suffix = '' if stack == 1 else '2' if stack == 2 else f'-{stack}'
        self.address = f'/run/yaniko-bot-discord-worker{suffix}/worker.sock'

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.address)


def wait_worker_idle(stack):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        client = Worker(stack, timeout=5)
        try:
            client.request('GET', '/v1/status')
            response = client.getresponse()
            value = json.loads(response.read(4097))
            if response.status == 200 and value.get('inflight') is False and value.get('stopping') is False:
                return
        finally:
            client.close()
        time.sleep(0.2)
    raise ValueError('worker did not become idle')


def canary(stack):
    wait_worker_idle(stack)
    client = Worker(stack, timeout=150)
    started = time.monotonic()
    try:
        client.request('POST', '/v1/chat', json.dumps({'query': '운영자 합성 연결 점검이다. 2 더하기 3의 답만 숫자로 말해줘.', 'origin': 'other'}), {'Content-Type': 'application/json'})
        response = client.getresponse()
        value = json.loads(response.read(65537))
        if response.status != 200 or not value.get('ok') or '5' not in value.get('text', ''):
            raise ValueError('model canary failed')
        seconds = round(time.monotonic() - started, 2)
    finally:
        client.close()
    wait_worker_idle(stack)
    return seconds


def image_canary(stack):
    wait_worker_idle(stack)
    client = Worker(stack, timeout=175)
    started = time.monotonic()
    try:
        client.request('POST', '/v1/chat', json.dumps({'query': '운영자 합성 이미지 점검이다. 파란 원 한 장 그려줘. 렌더 스타일은 지정하지 않는다.', 'origin': 'other'}), {'Content-Type': 'application/json'})
        response = client.getresponse()
        value = json.loads(response.read(2097152))
        if response.status != 200 or not value.get('ok') or 'generated_image' not in value:
            raise ValueError('image canary failed')
        seconds = round(time.monotonic() - started, 2)
    finally:
        client.close()
    wait_worker_idle(stack)
    return seconds


def wait_ready():
    # systemctl start returns before the relay creates its control socket.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = subprocess.run([*ADMIN, 'status'], capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            try:
                if json.loads(result.stdout).get('ready') is True:
                    return
            except ValueError:
                pass
        time.sleep(1)
    raise ValueError('relay did not become ready')


def protected_file(path):
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or info.st_mode & 0o022:
        raise ValueError('operator file protection changed')
    return info


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=Path(path).parent, prefix='.hermes-profile-', delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        except BaseException:
            staged.unlink()
            raise
    return staged


def write_atomic(path, data, mode):
    staged = stage(path, data, mode)
    try:
        os.replace(staged, path)
        sync_directory(Path(path).parent)
    finally:
        staged.unlink(missing_ok=True)


def verify_host(expected_host):
    if not expected_host or os.geteuid() != 0 or socket.gethostname() != expected_host or os.uname().machine != 'aarch64':
        raise ValueError('wrong operator host')
    if run('id', '-u', 'yaniko-bot') != '1003' or run('id', '-G', 'yaniko-bot') != '1003':
        raise ValueError('lab identity changed')
    if 'name=rootless' not in run(*DOCKER, 'info', '--format', '{{json .SecurityOptions}}'):
        raise ValueError('wrong Docker daemon')
    mount = run('findmnt', '-n', '-o', 'SOURCE', '/srv/yaniko-bot/data')
    options = run('findmnt', '-n', '-o', 'OPTIONS', '/srv/yaniko-bot/data').split(',')
    if (run('losetup', '-n', '-O', 'BACK-FILE', mount) != '/var/lib/yaniko-bot/runtime.ext4'
            or not {'nodev', 'nosuid'} <= set(options)
            or Path('/var/lib/yaniko-bot/runtime.ext4').stat().st_size != 5368709120):
        raise ValueError('bounded data mount changed')


def worker_stacks():
    stacks = tuple(map(int, run(CONTROL, 'worker-stacks').split()))
    if stacks[:2] != (1, 2) or stacks != tuple(sorted(set(stacks))) or stacks[-1] > 64:
        raise ValueError('invalid stack list')
    return stacks


def control(*command):
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=510)


def stop(stacks):
    control(CONTROL, 'discord-stop')
    if run(*DOCKER, 'ps', '-aq'):
        raise ValueError('resident cleanup incomplete')
    for stack in stacks:
        suffix = '' if stack == 1 else '-' + str(stack)
        owner = RUNTIME / f'yaniko-bot-discord-resident{suffix}.owner'
        if owner.exists() or owner.is_symlink():
            raise ValueError('resident receipt remains')


@contextmanager
def turn_locks(stacks):
    with ExitStack() as locks:
        for stack in stacks:
            suffix = '' if stack == 1 else '-' + str(stack)
            path = RUNTIME / f'yaniko-bot-turn{suffix}.lock'
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
            try:
                fd = os.open(path, flags)
            except FileNotFoundError:
                control('sudo', '-n', '-u', 'yaniko-bot', 'python3', '-c',
                        'import os, sys; os.close(os.open(sys.argv[1], '
                        'os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600))', str(path))
                fd = os.open(path, flags)
            locks.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 1003 or info.st_mode & 0o077:
                raise ValueError('invalid turn lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def inspect_selection(payload, targets):
    manifest = payload['manifest']
    files = payload['files']
    if set(files) != set(targets) or not targets.keys() <= manifest.keys():
        raise ValueError('invalid targets')
    blobs = {}
    versions = set()
    for source, target in targets.items():
        entry = files[source]
        if manifest[source]['targets'] != [target] or manifest[source]['sha256'] != entry['new_sha256']:
            raise ValueError('target mapping mismatch')
        blobs[source] = base64.b64decode(entry['content'], validate=True)
        if hashlib.sha256(blobs[source]).hexdigest() != entry['new_sha256']:
            raise ValueError('source hash mismatch')
    for source, entry in manifest.items():
        for target in entry['targets']:
            protected_file(target)
            installed = digest(target)
            if source in targets and files[source]['old_sha256'] != entry['sha256']:
                previous = files[source]['old_sha256']
                if installed == previous:
                    versions.add('previous')
                    continue
                versions.add('new')
            if installed != entry['sha256']:
                return {}, {'ok': False, 'error': 'installed_source_drift', 'source': source}
    if versions == {'previous', 'new'}:
        return {}, {'ok': False, 'error': 'mixed_profile_requires_inspection'}
    return blobs, {'ok': True, 'would_change': 'previous' in versions,
                   'verified_targets': sum(len(e['targets']) for e in manifest.values())}


def verify_manifest(manifest):
    for entry in manifest.values():
        for target in entry['targets']:
            protected_file(target)
            if digest(target) != entry['sha256']:
                raise ValueError('post-switch source drift')


def boot(stacks, receipt, *, image=False, verify):
    verify()
    control('systemctl', 'restart', PROXY)
    control('env', 'HERMES_PROFILE_SWITCH_RECEIPT=' + receipt.name, CONTROL, 'discord-start')
    wait_ready()
    control(*ADMIN, 'drain')
    seconds = max(canary(stack) for stack in stacks)
    result = {'seconds': seconds}
    if image:
        result = {'text_seconds': seconds, 'image_seconds': image_canary(stacks[0])}
    verify()
    control(*ADMIN, 'resume')
    return result


def prepare(payload, targets):
    receipt = Path(tempfile.mkdtemp(prefix=RECEIPT_PREFIX, dir=RECEIPT_ROOT))
    entries = {}
    for source, target in targets.items():
        mode = stat.S_IMODE(protected_file(target).st_mode)
        data = Path(target).read_bytes()
        entry = payload['files'][source]
        if hashlib.sha256(data).hexdigest() != entry['old_sha256']:
            raise ValueError('selection changed after preflight')
        write_atomic(receipt / Path(target).name, data, 0o600)
        entries[source] = {'old_sha256': entry['old_sha256'], 'new_sha256': entry['new_sha256'], 'mode': mode}
    record = {'kind': payload['kind'], 'commit': payload['commit'],
              'previous_commit': payload['previous_commit'], 'profile': payload['profile'], 'files': entries}
    write_atomic(receipt / 'receipt.json', json.dumps(record).encode(), 0o600)
    write_atomic(RECEIPT_ROOT / PENDING_NAME, receipt.name.encode(), 0o600)
    return receipt, record


def restore(receipt, record, stacks):
    targets = TARGETS[record['kind']]
    files = record['files']
    if files.keys() != targets.keys():
        raise ValueError('invalid receipt targets')
    backups = {}
    for source, target in targets.items():
        old = receipt / Path(target).name
        protected_file(old)
        data = old.read_bytes()
        entry = files[source]
        if hashlib.sha256(data).hexdigest() != entry['old_sha256']:
            raise ValueError('backup hash mismatch')
        if (stat.S_IMODE(protected_file(target).st_mode) != entry['mode']
                or digest(target) not in (entry['old_sha256'], entry['new_sha256'])):
            raise ValueError('target changed independently')
        backups[target] = (data, entry)
    stop(stacks)
    with turn_locks(stacks):
        for target, (data, entry) in backups.items():
            mode = stat.S_IMODE(protected_file(target).st_mode)
            installed = digest(target)
            if mode != entry['mode'] or installed not in (entry['old_sha256'], entry['new_sha256']):
                raise ValueError('target changed independently')
            if installed != entry['old_sha256']:
                write_atomic(target, data, entry['mode'])

    def verify():
        for target, (_, entry) in backups.items():
            if digest(target) != entry['old_sha256']:
                raise ValueError('restored hash mismatch')
    boot(stacks, receipt, verify=verify)


def clear_pending():
    (RECEIPT_ROOT / PENDING_NAME).unlink()
    sync_directory(RECEIPT_ROOT)


def incomplete(receipt):
    return {'ok': False, 'error': 'recovery_required', 'receipt': str(receipt)}


def pending_receipt():
    marker = RECEIPT_ROOT / PENDING_NAME
    try:
        protected_file(marker)
    except FileNotFoundError:
        return None
    name = marker.read_text()
    if not re.fullmatch(re.escape(RECEIPT_PREFIX) + r'[a-z0-9_]+', name):
        raise ValueError('invalid pending receipt')
    result = RECEIPT_ROOT / name
    info = result.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('unprotected pending receipt')
    return result


def apply(payload):
    verify_host(payload.get('deploy_host'))
    fd = os.open(RECEIPT_ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'ok': False, 'error': 'profile_switch_busy'}
        return apply_locked(payload)
    finally:
        os.close(fd)


def apply_locked(payload):
    receipt = pending_receipt()
    if receipt:
        if not payload.get('recover'):
            return incomplete(receipt)
        try:
            record_file = receipt / 'receipt.json'
            protected_file(record_file)
            record = json.loads(record_file.read_bytes())
            restore(receipt, record, worker_stacks())
            clear_pending()
        except Exception:
            return incomplete(receipt)
        return {'ok': True, 'rolled_back': True, 'receipt': str(receipt),
                'commit': record['commit'], 'previous_commit': record['previous_commit']}
    if payload.get('recover'):
        return {'ok': True, 'rolled_back': False}
    kind = payload['kind']
    targets = TARGETS[kind]
    if payload['profile'] not in PROFILES[kind]:
        raise ValueError('unknown profile')
    image = payload['image']
    if '@' in image:
        identity = run(*DOCKER, 'image', 'inspect', image, '--format', '{{.Id}} {{.Architecture}} {{.Os}}')
        if identity != image.split('@', 1)[1] + ' arm64 linux':
            raise ValueError('image identity changed')
    elif image.startswith('local/yaniko-bot-runtime:'):
        identity = run(*DOCKER, 'image', 'inspect', image, '--format',
                       '{{.Id}} {{.Architecture}} {{.Os}} {{index .Config.Labels "yaniko.runtime"}}')
        parts = identity.split()
        if (len(parts) != 4 or not parts[0].startswith('sha256:') or len(parts[0]) != 71
                or parts[1:] != ['arm64', 'linux', 'yaniko-python-lightweight']):
            raise ValueError('image identity changed')
    else:
        raise ValueError('unsupported runtime image')
    blobs, result = inspect_selection(payload, targets)
    if not result['ok'] or payload.get('check'):
        return {**result, **({'preflight': True} if result['ok'] else {})}
    if not result['would_change']:
        wait_ready()
        return {'ok': True, 'changed': False, 'profile': payload['profile']}

    stacks = worker_stacks()
    with ExitStack() as staging:
        staged = {}
        for source, target in targets.items():
            if payload['files'][source]['old_sha256'] != payload['files'][source]['new_sha256']:
                staged[source] = stage(target, blobs[source], stat.S_IMODE(protected_file(target).st_mode))
                staging.callback(staged[source].unlink, missing_ok=True)
        receipt, record = prepare(payload, targets)
        try:
            stop(stacks)
        except Exception:
            return incomplete(receipt)
        try:
            with turn_locks(stacks):
                for source, target in targets.items():
                    entry = record['files'][source]
                    if (stat.S_IMODE(protected_file(target).st_mode) != entry['mode']
                            or digest(target) != entry['old_sha256']):
                        raise ValueError('selection changed after drain')
                for source, path in staged.items():
                    os.replace(path, targets[source])
                    sync_directory(Path(targets[source]).parent)
            timing = boot(stacks, receipt, image=kind == 'image',
                          verify=lambda: verify_manifest(payload['manifest']))
        except Exception:
            try:
                restore(receipt, record, stacks)
                clear_pending()
            except Exception:
                return incomplete(receipt)
            return {'ok': False, 'rolled_back': True, 'receipt': str(receipt), 'error': 'switch_failed_rolled_back'}
        clear_pending()
    return {'ok': True, 'changed': True, 'profile': payload['profile'], **timing,
            'receipt': str(receipt), 'verified_targets': result['verified_targets']}


if __name__ == '__main__':
    try:
        print(json.dumps(apply(json.load(sys.stdin))))
    except Exception:
        print(json.dumps({'ok': False, 'error': 'switch_failed_inspect_operator_state'}))
        raise SystemExit(1)
