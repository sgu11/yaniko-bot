#!/usr/bin/env python3
"""One Discord gateway with per-server admission and per-channel context."""
import asyncio
from dataclasses import replace
from functools import partial
import importlib.util
import json
import logging
import os
from pathlib import Path
import socket
import stat
import struct
import sys

source = Path(__file__).with_name('discord-relay.py')
if not source.exists():
    source = Path('/usr/local/libexec/yaniko-bot-discord-relay')
spec = importlib.util.spec_from_file_location('hermes_gateway_relay', source)
if spec is None:
    from importlib.machinery import SourceFileLoader
    spec = importlib.util.spec_from_loader('hermes_gateway_relay', SourceFileLoader('hermes_gateway_relay', str(source)))
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)

from discord_notify import configured_sink, start_server as start_notify_server
from discord_history import DiscordHistory, STATE_DIRECTORY as HISTORY_STATE_DIRECTORY
from discord_features import DiscordFeatures, STATE_DIRECTORY as FEATURES_STATE_DIRECTORY

MAX_ROUTE_CHANNELS = 128
MAX_THREAD_CONTEXTS = 1024
STT_STATE_DIRECTORY = 'yaniko-bot-discord2-stt'


def managed_state_directory(name):
    directory = '/var/lib/' + name
    if directory not in os.environ['STATE_DIRECTORY'].split(':'):
        raise ValueError('missing managed state directory: ' + name)
    return directory


def worker_path(stack):
    if type(stack) is not int or not 1 <= stack <= 64:
        raise ValueError('invalid stack')
    if stack == 1:
        return '/run/yaniko-bot-discord-worker/worker.sock'
    if stack == 2:
        return '/run/yaniko-bot-discord-worker2/worker.sock'
    return f'/run/yaniko-bot-discord-worker-{stack}/worker.sock'


def read_config(name, max_size, *, managed):
    directory = os.environ.get('CREDENTIALS_DIRECTORY') if managed else '/etc/yaniko-bot'
    if managed and directory != '/run/credentials/yaniko-bot-discord.service':
        raise ValueError('invalid credential directory')
    fd = os.open(directory + '/' + name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        info = os.fstat(stream.fileno())
        mode = stat.S_IMODE(info.st_mode)
        protected = info.st_uid == 0 and mode == 0o600 and not managed
        if managed:
            protected = info.st_uid == os.geteuid() and mode == 0o400
            protected |= (info.st_uid == info.st_gid == 0 and mode == 0o440
                          and bool(os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY))
        if not stat.S_ISREG(info.st_mode) or not protected or not 0 < info.st_size <= max_size:
            raise ValueError('invalid gateway configuration file')
        return stream.read(max_size + 1)


def read_routes(*, managed=True):
    value = json.loads(read_config('discord-routes.json', 32768, managed=managed))
    if not isinstance(value, dict) or set(value) - {'routes', 'dm_routes'} or not isinstance(value.get('routes'), list):
        raise ValueError('invalid routes')
    if len(value['routes']) > MAX_ROUTE_CHANNELS:
        raise ValueError('too many routes')
    dm_routes = value.get('dm_routes', [])
    if not isinstance(dm_routes, list) or len(dm_routes) > 62:
        raise ValueError('invalid DM routes')
    return value['routes'], dm_routes


def history_scope(*, managed):
    value = json.loads(read_config('discord-history.json', 128, managed=managed))
    if (not isinstance(value, dict) or set(value) != {'channel_id', 'capture_from'}
            or type(value['capture_from']) is not int or value['capture_from'] <= 0):
        raise ValueError('invalid history scope')
    return r.parse_discord_id(value['channel_id']), value['capture_from']


class Gateway:
    def __init__(self, primary, secondary, routes, dm_routes=(), *, relay_factory=r.Relay, enable_stt=True, features=None):
        if primary.token != secondary.token or primary.guild_id == secondary.guild_id:
            raise ValueError('existing server credentials do not match')
        self.token = primary.token
        self.groups = {}
        self.routes = {}
        self.forum_routes = set()
        self.dm_routes = {}
        self.dm_ready = False
        self.started_at = r.datetime.now(r.timezone.utc)
        self.contexts = {}
        self.context_roots = {}
        self.active = {}
        self.recovering = set()
        self.fetch_channel = None
        self.retry_deferred = False
        self.saving = set()
        self.evicted_completed = 0
        self.relay_factory = relay_factory
        self.features = features
        self.stt = None
        self.enable_stt = enable_stt
        self.stt_configured = False
        peer1 = r.read_peer_id('/etc/yaniko-bot/discord-peer.id')
        peer2 = r.read_peer_id('/etc/yaniko-bot/discord-peer2.id')
        self.add_route(replace(primary, peer_bot_id=peer1), 1)
        self.add_route(replace(secondary, peer_bot_id=peer2), 2)
        for entry in routes:
            if not isinstance(entry, dict) or set(entry) != {'guild_id', 'channel_id', 'stack'}:
                raise ValueError('invalid route')
            guild = r.parse_discord_id(entry['guild_id'])
            channel = r.parse_discord_id(entry['channel_id'])
            stack = entry['stack']
            worker_path(stack)
            settings = replace(primary, guild_id=guild, channel_id=channel, peer_bot_id=None)
            self.add_route(settings, stack)

        for entry in dm_routes:
            if not isinstance(entry, dict) or set(entry) != {'user_id', 'stack'}:
                raise ValueError('invalid DM route')
            user = r.parse_discord_id(entry['user_id'])
            stack = entry['stack']
            worker_path(stack)
            if stack < 3 or user in self.dm_routes or any(existing == stack for _, existing in self.groups):
                raise ValueError('DM users require distinct worker stacks')
            self.dm_routes[user] = (stack, replace(primary, guild_id=None, user_id=user, peer_bot_id=None))
            self.groups[None, stack] = r.ServerAdmission()

    def dm_context(self, message, channel):
        if (not self.dm_ready or message.author.bot or message.webhook_id is not None
                or getattr(getattr(channel, 'type', None), 'name', None) != 'private'):
            return None
        route = self.dm_routes.get(message.author.id)
        if route is None:
            return None
        stack, settings = route
        key = (None, message.author.id)
        relay = self.contexts.get(key)
        if relay is None:
            relay = self.relay_factory(replace(settings, channel_id=channel.id),
                                       admission=self.groups[None, stack])
            relay.started_at = self.started_at
            relay.ready = True
            self.contexts[key] = relay
        return stack, relay

    def set_history(self, channel, store):
        matches = [relay for (_, channel_id), (_, relay) in self.routes.items() if channel_id == channel]
        if len(matches) != 1:
            raise ValueError('history requires exactly one registered channel')
        matches[0].history = store

    def add_route(self, settings, stack):
        key = (settings.guild_id, settings.channel_id)
        if key in self.routes:
            raise ValueError('duplicate route')
        for guild, existing_stack in self.groups:
            if (guild == settings.guild_id) != (existing_stack == stack):
                raise ValueError('server and stack must correspond one-to-one')
        group_key = (settings.guild_id, stack)
        group = self.groups.setdefault(group_key, r.ServerAdmission())
        worker_path(stack)
        stt = None
        if r.STT_CHANNEL_ID and settings.channel_id == r.STT_CHANNEL_ID:
            if self.stt_configured:
                raise ValueError('duplicate STT channel')
            self.stt_configured = True
            if self.enable_stt:
                self.stt = stt = r.SonioxStt(directory=managed_state_directory(STT_STATE_DIRECTORY))
                stt.key_reader()
                stt.config_reader()
        relay = self.relay_factory(settings, admission=group, stt=stt)
        if self.features is not None:
            relay.bind_features(self.features, key)
        self.routes[key] = (stack, relay)
        self.contexts[key] = relay
        self.context_roots[key] = key

    def context(self, message):
        guild_id = getattr(getattr(message, 'guild', None), 'id', None)
        channel = getattr(message, 'channel', None)
        channel_id = getattr(channel, 'id', None)
        if guild_id is None:
            return self.dm_context(message, channel)
        parent_id = getattr(channel, 'parent_id', None)
        root = (guild_id, parent_id or channel_id)
        match = self.routes.get(root)
        if match is None:
            return None
        stack, original = match
        if channel_id == root[1]:
            return stack, original
        key = (guild_id, channel_id)
        existing = self.contexts.get(key)
        if existing is None:
            if len(self.contexts) >= MAX_THREAD_CONTEXTS:
                victim = next((old_key for old_key, item in self.contexts.items()
                               if old_key in self.context_roots and old_key not in self.routes and not self.active.get(item, 0)
                               and not item.peer_processing and item.active_peer() is None), None)
                if victim is None:
                    return None
                self.evicted_completed += self.contexts.pop(victim).completed
                del self.context_roots[victim]
            existing = self.relay_factory(original.settings, admission=original.admission)
            if self.features is not None:
                existing.bind_features(self.features, key)
            existing.started_at = original.started_at
            existing.ready = original.ready
            self.contexts[key] = existing
            self.context_roots[key] = root
        return stack, existing

    async def refresh(self, user, get_channel, channel_type, forum_type=None):
        self.forum_routes.clear()
        for key, (_, relay) in self.routes.items():
            _, channel_id = key
            channel = get_channel(channel_id)
            forum = forum_type is not None and isinstance(channel, forum_type)
            if forum:
                self.forum_routes.add(key)
            relay.ready = (user.id != relay.settings.peer_bot_id
                           and (forum or isinstance(channel, channel_type))
                           and r.channel_ready(channel, relay.settings, forum=forum))
            if not relay.ready:
                r.safe_log('configuration_unavailable')
                continue
            permissions = channel.permissions_for(channel.guild.me)
            if not (permissions.attach_files and permissions.add_reactions and permissions.read_message_history):
                r.safe_log('stock_permissions_missing')
        self.dm_ready = True
        for key, relay in self.contexts.items():
            if key[0] is None:
                relay.ready = True
            elif key not in self.routes:
                relay.ready = self.routes[self.context_roots[key]][1].ready
        await self.recover(user, get_channel, channel_type)

    async def replay_deferred(self, stack, questions, user, get_channel, admission):
        for channel_id, message_id in questions:
            if not admission.accepting or message_id in self.saving:
                return False
            try:
                channel = get_channel(channel_id)
                if channel is None and self.fetch_channel is not None:
                    channel = await self.fetch_channel(channel_id)
                if channel is None:
                    return False
                message = await channel.fetch_message(message_id)
            except Exception as exc:
                if getattr(exc, 'status', None) not in (403, 404):
                    r.safe_log('event_failed')
                    return False
                message = None
            if not admission.accepting:
                return False
            if message is not None:
                route = self.context(message)
                if route and route[0] == stack and message.id == message_id and message.channel.id == channel_id:
                    relay = route[1]
                    if not relay.ready:
                        return False
                    completed = any(getattr(reaction, 'me', False) and str(reaction.emoji) in
                                    (r.SUCCESS_REACTION, r.FAILURE_REACTION)
                                    for reaction in getattr(message, 'reactions', ()))
                    if completed or message.author.bot or getattr(message, 'edited_at', None):
                        relay.seen.append(message_id)
                    elif message_id not in relay.seen:
                        await self.handle(message, user.id, user, deferred=True)
                        if not admission.accepting and message_id not in relay.seen:
                            return False
            await asyncio.to_thread(self.features.finish_question, message_id)
        return True

    async def recover(self, user, get_channel, channel_type):
        pending = {}
        deferred = {}
        if self.features is not None:
            self.retry_deferred = False
            try:
                rows = await asyncio.to_thread(self.features.deferred_questions)
            except Exception:
                self.retry_deferred = True
                r.safe_log('event_failed')
                return
            for stack, channel_id, message_id in rows:
                deferred.setdefault(stack, []).append((channel_id, message_id))
                pending.setdefault(stack, [])
        for (_, channel_id), (stack, relay) in self.routes.items():
            if relay.ready and relay.accepting and not relay.catchup_done:
                channel = get_channel(channel_id)
                if isinstance(channel, channel_type):
                    pending.setdefault(stack, []).append((channel, relay))

        async def replay(stack, routes):
            if stack in self.recovering:
                if stack in deferred:
                    self.retry_deferred = True
                return
            self.recovering.add(stack)
            admission = next((pool for (_, number), pool in self.groups.items() if number == stack), None)
            if admission is None or not admission.accepting:
                self.recovering.remove(stack)
                return
            admission.fast_active += 1
            token = r._worker_socket.set(worker_path(stack))
            try:
                try:
                    if not await self.replay_deferred(stack, deferred.get(stack, ()), user, get_channel, admission):
                        self.retry_deferred = True
                        return
                except Exception:
                    self.retry_deferred = True
                    r.safe_log('event_failed')
                    return
                for channel, relay in routes:
                    if relay.ready and relay.accepting and not relay.catchup_done:
                        try:
                            relay.catchup_done = await relay.replay_missed(channel, user.id, user)
                        except Exception:
                            r.safe_log('event_failed')
            finally:
                r._worker_socket.reset(token)
                admission.fast_active -= 1
                self.recovering.remove(stack)

        await asyncio.gather(*(replay(stack, routes) for stack, routes in pending.items()))

    def health(self):
        pools = list(self.groups.values())
        contexts = list(self.contexts.values())
        return {'tts_ready': bool(self.routes) and all(getattr(x, 'tts', None) is not None for _, x in self.routes.values()),
                'ready': bool(self.routes) and all(x.ready for _, x in self.routes.values()),
                'inflight': any(x.inflight for x in pools),
                'completed': self.evicted_completed + sum(x.completed for x in contexts),
                'accepting': all(x.accepting for x in pools),
                'pending': sum(len(x.pending) for x in pools),
                'fast_active': sum(x.fast_active + x.prefetch_active for x in pools),
                'peer_collecting': any(x.peer_processing for x in contexts)}

    async def control(self, reader, writer, resume_recovery=None):
        resumed = False
        try:
            peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack('3i', peer)[1] != 0:
                return
            command = await asyncio.wait_for(reader.readline(), 2)
            if command in (b'quiesce\n', b'resume\n'):
                resumed = command == b'resume\n' and any(not pool.accepting for pool in self.groups.values())
                for pool in self.groups.values():
                    pool.accepting = command == b'resume\n'
            elif command != b'status\n':
                return
            writer.write(json.dumps(self.health()).encode() + b'\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            if resumed and resume_recovery is not None:
                await resume_recovery()

    async def handle(self, message, bot, user, *, deferred=False):
        if message.id in self.saving:
            return
        selected = self.context(message)
        if selected is None:
            return
        stack, relay = selected
        if getattr(message.author, 'bot', False):
            for (guild_id, _), candidate in self.contexts.items():
                if guild_id == getattr(getattr(message, 'guild', None), 'id', None) and candidate.peer_thread_allowed(message.channel):
                    relay = candidate
                    break
        if not relay.ready:
            return
        token = r._worker_socket.set(worker_path(stack))
        self.active[relay] = self.active.get(relay, 0) + 1
        saving = not relay.accepting and self.features is not None and not deferred
        if saving:
            self.saving.add(message.id)
        try:
            send, send_file, activity, signal = relay.sender(user, message)
            forum = (relay.settings.guild_id, relay.settings.channel_id) in self.forum_routes
            if deferred and signal:
                await signal('dequeued')
            if deferred and not relay.accepting:
                return
            await relay.handle(message, bot, send, send_file=send_file, activity=activity,
                               signal=signal, require_thread_invocation=forum,
                               catchup_from=message.created_at if deferred else None,
                               defer_question=partial(self.features.defer_question, stack) if self.features else None)
        finally:
            if saving:
                self.saving.discard(message.id)
                if relay.accepting:
                    self.retry_deferred = True
            self.active[relay] -= 1
            if not self.active[relay]:
                del self.active[relay]
            r._worker_socket.reset(token)


def main():
    logging.disable(logging.CRITICAL)
    try:
        if sys.argv[1:] == ['--validate-routes'] and os.geteuid() == 0:
            gateway = Gateway(r.read_credentials(), r.read_credentials('discord2.key'), *read_routes(managed=False), enable_stt=False)
            channel, _ = history_scope(managed=False)
            gateway.set_history(channel, None)
            print('{"routes_valid":true}')
            return 0
        if sys.argv[1:]:
            raise ValueError('invalid gateway arguments')
        import discord
        r.check_relay_modules()
        features = DiscordFeatures(managed_state_directory(FEATURES_STATE_DIRECTORY))
        tts = None
        try:
            tts = r.voice_tts.FishAudio.from_json(read_config(r.voice_tts.CREDENTIAL, 2048, managed=True))
        except (OSError, ValueError, r.voice_tts.TtsError):
            r.safe_log('tts_config_failed')
        gateway = Gateway(r.read_credentials(), r.read_credentials('discord2.key'), *read_routes(),
                          relay_factory=partial(r.Relay, tts=tts), features=features)
        channel, capture_from = history_scope(managed=True)
        directory = managed_state_directory(HISTORY_STATE_DIRECTORY)
        gateway.set_history(channel, DiscordHistory(directory, channel, capture_from))
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = intents.message_content = True
        intents.dm_messages = bool(gateway.dm_routes)

        class Client(discord.Client):
            async def setup_hook(self):
                try:
                    self.notify_sink = configured_sink(self, discord.AllowedMentions.none)
                except (OSError, ValueError):
                    self.notify_sink = None
                    print('{"category":"notify_disabled"}', flush=True)
                self.notify_server = None
                self.notify_start_lock = asyncio.Lock()

                async def recover():
                    if self.user is not None:
                        await gateway.recover(self.user, self.get_channel, discord.TextChannel)

                gateway.fetch_channel = self.fetch_channel

                async def retry_deferred():
                    while True:
                        await asyncio.sleep(30)
                        if gateway.retry_deferred and self.is_ready():
                            await recover()

                self.maintenance_task = asyncio.create_task(retry_deferred())

                async def control(reader, writer):
                    await gateway.control(reader, writer, recover)

                self.control_server = await asyncio.start_unix_server(control, path=r.RELAY_CONTROL_SOCKET, limit=128)
                os.chmod(r.RELAY_CONTROL_SOCKET, 0o600)
                if gateway.stt is not None:
                    self.stt_cleanup = asyncio.create_task(gateway.stt.cleanup_loop())

            async def close(self):
                if task := getattr(self, 'maintenance_task', None):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                task = getattr(self, 'stt_cleanup', None)
                if task is not None:
                    task.cancel()
                    from contextlib import suppress
                    with suppress(asyncio.CancelledError):
                        await task
                notify_server = getattr(self, 'notify_server', None)
                if notify_server is not None:
                    notify_server.close()
                    await notify_server.wait_closed()
                server = getattr(self, 'control_server', None)
                if server is not None:
                    server.close()
                    await server.wait_closed()
                await super().close()

            async def on_ready(self):
                if self.user is None or not self.user.bot:
                    await self.close()
                    return
                if self.notify_sink is not None:
                    async with self.notify_start_lock:
                        if self.notify_server is None:
                            try:
                                self.notify_server = await start_notify_server(self.notify_sink)
                            except OSError:
                                print('{"category":"notify_socket_unavailable"}', flush=True)
                await gateway.refresh(self.user, self.get_channel, discord.TextChannel, discord.ForumChannel)
                r.safe_log('ready')

            async def on_resumed(self):
                await self.on_ready()

            async def on_guild_join(self, guild):
                if any(key[0] == guild.id for key in gateway.routes):
                    await self.on_ready()

            async def on_guild_available(self, guild):
                await self.on_guild_join(guild)

            async def on_guild_remove(self, guild):
                await self.on_guild_join(guild)

            async def on_guild_channel_create(self, channel):
                if (channel.guild.id, channel.id) in gateway.routes:
                    await self.on_ready()

            async def on_guild_channel_update(self, before, after):
                await self.on_guild_channel_create(after)

            async def on_guild_channel_delete(self, channel):
                await self.on_guild_channel_create(channel)

            async def on_disconnect(self):
                gateway.dm_ready = False
                for relay in gateway.contexts.values():
                    relay.ready = False
                r.safe_log('disconnected')

            async def on_error(self, *_args, **_kwargs):
                r.safe_log('event_failed')

            async def on_thread_create(self, thread):
                for relay in gateway.contexts.values():
                    if relay.ready and relay.peer_thread_allowed(thread):
                        try:
                            await thread.join()
                        except Exception:
                            r.safe_log('event_failed')
                        break

            async def on_message(self, message):
                if self.user is not None:
                    await gateway.handle(message, self.user.id, self.user)

        client = Client(intents=intents, max_messages=None, chunk_guilds_at_startup=False,
                        member_cache_flags=discord.MemberCacheFlags.none(),
                        allowed_mentions=discord.AllowedMentions.none(), heartbeat_timeout=60)
        client.run(gateway.token, reconnect=True, log_handler=None)
        return 0
    except Exception:
        r.safe_log('startup_failed')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
