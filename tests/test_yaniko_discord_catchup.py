"""Missed-message catch-up: replay only unanswered window messages, oldest first."""
import asyncio
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

SOURCE = Path(__file__).resolve().parents[1] / 'scripts/yaniko/discord-relay.py'
SPEC = importlib.util.spec_from_file_location('hermes_discord_relay_catchup', SOURCE)
relay = importlib.util.module_from_spec(SPEC)
sys.path.insert(0, str(SOURCE.parent))
import generated_image
import image_tasks
_NAV_SPEC = importlib.util.spec_from_file_location('naver_stock', SOURCE.parent / 'naver_stock.py')
_NAV = importlib.util.module_from_spec(_NAV_SPEC)
sys.modules['naver_stock'] = _NAV
_NAV_SPEC.loader.exec_module(_NAV)
sys.modules[SPEC.name] = relay
SPEC.loader.exec_module(relay)

USER, CHANNEL, GUILD, BOT = (20000000000000000 + n for n in range(1, 5))
SETTINGS = relay.Settings('synthetic-token-' * 5, USER, CHANNEL, GUILD)


def message(text, mid, minutes_ago, **changes):
    values = dict(id=mid, guild=NS(id=GUILD), channel=NS(id=CHANNEL),
                  author=NS(id=USER, bot=False), webhook_id=None,
                  created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
                  mentions=[], content=text, attachments=[], reference=None)
    values.update(changes)
    return NS(**values)


def bot_reply(mid, ref_id):
    return NS(id=mid, author=NS(id=BOT, bot=True),
              reference=NS(message_id=ref_id, channel_id=CHANNEL))


def cutoff():
    return datetime.now(timezone.utc) - timedelta(seconds=relay.CATCHUP_LOOKBACK_SECONDS)


class CatchupTests(unittest.TestCase):
    def test_unanswered_ticker_selected_and_chatter_skipped(self):
        missed = message('$삼성전자', 11, 1)
        chatter = message('안녕', 12, 1)
        out = relay.missed_requests([missed, chatter], BOT, SETTINGS, cutoff())
        self.assertEqual([item.id for item in out], [11])

    def test_replied_message_is_skipped(self):
        missed = message('$삼성전자', 21, 1)
        reply = bot_reply(22, 21)
        out = relay.missed_requests([missed, reply], BOT, SETTINGS, cutoff())
        self.assertEqual(out, [])
        reply.author.id = BOT + 1
        self.assertEqual(relay.missed_requests([missed, reply], BOT, SETTINGS, cutoff()), [missed])

    def test_predowntime_message_is_skipped(self):
        old = message('$삼성전자', 31, 60)
        out = relay.missed_requests([old], BOT, SETTINGS, cutoff())
        self.assertEqual(out, [])

    def test_replay_cap_takes_oldest_five(self):
        batch = [message(f'$T{n}', n, 2.5 - n * 0.2) for n in range(1, 8)]
        out = relay.missed_requests(batch, BOT, SETTINGS, cutoff())
        self.assertEqual([item.id for item in out], [1, 2, 3, 4, 5])

    def test_execution_evidence_and_seen_ids_are_filtered_before_replay_limit(self):
        def request(mid, emoji, *, mine=True):
            reactions = [NS(emoji=emoji, me=mine)] if emoji else []
            return message('$삼성전자', mid, 1, reactions=reactions)

        batch = [request(1, relay.PROCESSING_REACTION), request(2, relay.SUCCESS_REACTION),
                 request(3, relay.FAILURE_REACTION), request(4, None),
                 request(5, relay.QUEUED_REACTION), request(6, relay.PROCESSING_REACTION, mine=False),
                 request(7, None)]
        replay = relay.missed_requests(batch, BOT, SETTINGS, cutoff(), seen={4}, limit=2)
        self.assertEqual([item.id for item in replay], [5, 6])

    def test_activity_replaces_processing_reaction_only_after_terminal_ack(self):
        async def run():
            app = relay.Relay(SETTINGS)
            user = NS(id=BOT)
            events = []
            release = asyncio.Event()

            async def add(emoji):
                events.append(emoji)
                if emoji == relay.PROCESSING_REACTION:
                    await asyncio.wait_for(release.wait(), 2)
                    events.append('active_ack')
                if fail and emoji == relay.SUCCESS_REACTION:
                    raise OSError('synthetic terminal update failure')

            async def remove(emoji, _user):
                events.append('remove')

            for fail in (True, False):
                events.clear()
                release.clear()
                channel = NS(typing=lambda: NS(__aenter__=AsyncMock(), __aexit__=AsyncMock()))
                item = message('$삼성전자', 8, 1, channel=channel,
                               add_reaction=add, remove_reaction=remove)
                _, _, activity, _ = app.sender(user, item)
                async with activity({'success': True}):
                    events.append('work')
                    release.set()
                expected = [relay.PROCESSING_REACTION, 'work', 'active_ack', relay.SUCCESS_REACTION]
                self.assertEqual(events, expected if fail else expected + ['remove'])

        asyncio.run(run())

    def test_handle_accepts_catchup_override_for_predowntime_message(self):
        async def run():
            app = relay.Relay(SETTINGS, stocks=AsyncMock(
                return_value={'ok': True, 'png': None, 'text': '시세다냐.'}))
            send = AsyncMock(return_value=NS(id=99))
            old = message('$삼성전자', 41, 20, mentions=[])
            await app.handle(old, BOT, send,
                             catchup_from=datetime.now(timezone.utc) - timedelta(minutes=30))
            send.assert_called_once()
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
