"""Shared validation for the Yaniko notify credential and Unix protocol."""
import json
import re
from unicodedata import category

DEFAULT_SOCKET = '/run/yaniko-bot-discord-notify/notify.sock'
SOCKET_GROUP = 'yaniko-bot-notify-socket'
BODY_LIMIT = 8192
WIRE_LIMIT = BODY_LIMIT + 512
TARGET_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
DISCORD_ID = re.compile(r'[0-9]{17,20}')
SINK_ERRORS = frozenset({'bad_request', 'target_denied', 'channel_unavailable', 'send_failed', 'title_required'})


def load_targets(path):
    config = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(config, dict) or set(config) != {'targets'}:
        raise ValueError('invalid notify targets credential')
    targets = config['targets']
    if not isinstance(targets, dict) or len(targets) > 32:
        raise ValueError('invalid notify targets credential')
    for name, entry in targets.items():
        if (not TARGET_NAME.fullmatch(name) or not isinstance(entry, dict)
                or set(entry) != {'guild_id', 'channel_id'}
                or any(not isinstance(value, str) or not DISCORD_ID.fullmatch(value)
                       for value in entry.values())):
            raise ValueError('invalid notify targets credential')
    return targets


def valid_text(value, limit):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or '\0' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def valid_title(value):
    return (isinstance(value, str) and valid_text(value.strip(), 100)
            and not any(category(char) in ('Cc', 'Zl', 'Zp') for char in value))


def encode_line(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
