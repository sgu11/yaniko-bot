"""Store approved Discord turns in private, expiring files on the relay host."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


STATE_DIRECTORY = 'yaniko-bot-discord-history'
RETENTION_SECONDS = 48 * 60 * 60
RECORD_NAME = re.compile(r'(\d{10,})-[0-9a-f]{32}\.json(?:\.[a-z0-9_]+\.tmp)?')


class DiscordHistory:
    def __init__(self, directory, channel, capture_from):
        self.directory = Path(directory)
        self.channel = channel
        self.capture_from = capture_from
        info = self.directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('unprotected Discord history directory')

    def begin(self, message):
        if message.channel.id != self.channel:
            return None
        received_at = int(message.created_at.timestamp())
        expires_at = received_at + RETENTION_SECONDS
        if received_at < self.capture_from or time.time() >= expires_at:
            return None
        key = hashlib.sha256(f'{self.channel}/{message.id}'.encode('ascii')).hexdigest()[:32]
        filename = self.directory / f'{expires_at}-{key}.json'
        record = {'received_at': received_at, 'expires_at': expires_at,
                  'input': message.content, 'outputs': []}
        self._write(filename, record, replace=False)
        return filename, record

    def finish(self, turn, outputs, attachments=(), *, turn_tags=(), completed=None):
        filename, record = turn
        result = {**record, 'outputs': list(outputs)}
        if turn_tags:
            result['turn_tags'] = [tag for tag in turn_tags if re.fullmatch('[0-9a-f]{16}', tag)][:8]
        if type(completed) is bool:
            result['completed'] = completed
        if attachments:
            result['output_attachments'] = sorted(set(attachments))
        self._write(filename, result, replace=True)

    def _write(self, filename, record, *, replace):
        if time.time() >= record['expires_at']:
            return
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=filename.name + '.',
                                         suffix='.tmp', mode='w', encoding='utf-8', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(record, stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
                if time.time() >= record['expires_at']:
                    return
                if replace:
                    temporary.replace(filename)
                else:
                    try:
                        os.link(temporary, filename)
                    except FileExistsError:
                        return
                directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)


def prune(directory):
    now = time.time()
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(descriptor) as entries:
            for entry in entries:
                expiry = RECORD_NAME.fullmatch(entry.name)
                if expiry and int(expiry[1]) <= now and entry.is_file(follow_symlinks=False):
                    try:
                        os.unlink(entry.name, dir_fd=descriptor)
                    except FileNotFoundError:
                        continue
    finally:
        os.close(descriptor)


if __name__ == '__main__':
    prune(Path('/var/lib/private') / STATE_DIRECTORY)
