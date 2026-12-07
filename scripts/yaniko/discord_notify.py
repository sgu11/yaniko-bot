"""Peer-checked Unix socket for direct Yaniko notifications."""
import asyncio
import grp
import json
import os
from pathlib import Path
import socket
import struct
from uuid import UUID

from notify_protocol import DEFAULT_SOCKET, SOCKET_GROUP, WIRE_LIMIT, encode_line, load_targets, valid_text, valid_title

PEER_CREDENTIALS = struct.Struct('3i')
REQUIRED_KEYS = {'target', 'guild_id', 'channel_id', 'text', 'id'}


class NotifySink:
    def __init__(self, client, targets, gid, no_mentions):
        self.client = client
        self.targets = targets
        self.gid = gid
        self.no_mentions = no_mentions
        self.send_lock = asyncio.Lock()
        self.active = 0

    async def deliver(self, raw):
        try:
            entry = json.loads(raw.decode('utf-8'))
            if (not isinstance(entry, dict)
                    or set(entry) - {'title'} != REQUIRED_KEYS
                    or ('title' in entry and not valid_title(entry['title']))
                    or not isinstance(entry['target'], str)
                    or not valid_text(entry['text'], 2000)
                    or not isinstance(entry['id'], str)
                    or str(UUID(entry['id'], version=4)) != entry['id']):
                return 'bad_request'
        except (ValueError, RecursionError):
            return 'bad_request'

        target = self.targets.get(entry['target'])
        if target is None or any(entry[key] != value for key, value in target.items()):
            return 'target_denied'

        try:
            async with asyncio.timeout(6):
                async with self.send_lock:
                    if not self.client.is_ready():
                        return 'channel_unavailable'
                    channel_id = int(target['channel_id'])
                    try:
                        channel = self.client.get_channel(channel_id)
                        if channel is None:
                            channel = await self.client.fetch_channel(channel_id)
                    except Exception:
                        return 'channel_unavailable'
                    if (getattr(channel, 'id', None) != channel_id
                            or getattr(getattr(channel, 'guild', None), 'id', None) != int(target['guild_id'])):
                        return 'channel_unavailable'
                    if callable(getattr(channel, 'send', None)):
                        await channel.send(entry['text'], allowed_mentions=self.no_mentions(), suppress_embeds=True)
                    elif (getattr(getattr(channel, 'type', None), 'value', None) == 15
                          and callable(getattr(channel, 'create_thread', None))):
                        if 'title' not in entry:
                            return 'title_required'
                        await channel.create_thread(name=entry['title'].strip(), content=entry['text'],
                                                    allowed_mentions=self.no_mentions(), suppress_embeds=True)
                    else:
                        return 'channel_unavailable'
        except Exception:
            return 'send_failed'
        return None

    async def handle(self, reader, writer):
        try:
            peer = writer.get_extra_info('socket')
            _, uid, gid = PEER_CREDENTIALS.unpack(peer.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, PEER_CREDENTIALS.size))
            if (uid != 0 and gid != self.gid) or self.active >= 8:
                return
            self.active += 1
            try:
                try:
                    raw = await asyncio.wait_for(reader.readline(), timeout=3)
                except ValueError:
                    raw = b''
                error = 'bad_request'
                if len(raw) <= WIRE_LIMIT and raw.endswith(b'\n'):
                    error = await self.deliver(raw)
                writer.write(encode_line({'ok': False, 'error': error} if error else {'ok': True}))
                await asyncio.wait_for(writer.drain(), timeout=1)
            finally:
                self.active -= 1
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()


def configured_sink(client, no_mentions):
    directory = os.environ.get('CREDENTIALS_DIRECTORY')
    if not directory:
        return None
    try:
        gid = grp.getgrnam(SOCKET_GROUP).gr_gid
        targets = load_targets(Path(directory) / 'notify-targets.json')
    except (KeyError, FileNotFoundError):
        return None
    except (OSError, ValueError, RecursionError):
        print('{"category":"notify_targets_invalid"}', flush=True)
        return None
    return NotifySink(client, targets, gid, no_mentions) if targets else None


async def start_server(sink):
    path = Path(os.environ.get('HERMES_DISCORD_NOTIFY_SOCK', DEFAULT_SOCKET))
    os.chown(path.parent, -1, sink.gid)
    server = await asyncio.start_unix_server(sink.handle, path=path, limit=WIRE_LIMIT, start_serving=False)
    try:
        os.chown(path, -1, sink.gid)
        os.chmod(path, 0o660)
        await server.start_serving()
        os.chmod(path.parent, 0o750)
    except BaseException:
        server.close()
        await server.wait_closed()
        raise
    return server
