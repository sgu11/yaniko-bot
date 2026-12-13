"""Exercise Discord model commands through relay admission without network I/O."""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
import sys
from types import SimpleNamespace as NS

live = '--live' in sys.argv
root = Path('/usr/local/libexec/yaniko-bot-discord') if live else Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(root))
from model_profiles import PROFILES
filename = Path('/usr/local/libexec/yaniko-bot-discord-relay') if live else root / 'discord-relay.py'
spec = importlib.util.spec_from_loader('model_admin_relay', SourceFileLoader('model_admin_relay', str(filename)))
relay = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = relay
spec.loader.exec_module(relay)

async def main():
    settings = relay.Settings('synthetic-token', 10000000000000001, 10000000000000002, 10000000000000003)
    selected = {'conversation': 'luna', 'image': 'flare'}
    calls = []
    async def model(alias=None):
        calls.append(('model', alias))
        if alias:
            selected['conversation'] = alias
        return selected['conversation']
    async def image(alias=None):
        calls.append(('image', alias))
        if alias:
            selected['image'] = alias
        return selected['image']
    async def broker(*args, **kwargs):
        raise AssertionError('model command reached inference')
    app = relay.Relay(settings, broker=broker, model_control=model, image_model_control=image)
    sent = []
    async def send(channel, text, **kwargs):
        sent.append(str(text))
        return NS(id=len(sent))
    async def command(text, user):
        msg = NS(id=100 + len(sent), guild=NS(id=settings.guild_id), channel=NS(id=settings.channel_id),
                 author=NS(id=user, bot=False), webhook_id=None, created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
                 mentions=[], content=text, attachments=[])
        await app.handle(msg, 10000000000000004, send)
        assert sent
        return sent[-1]
    if not relay.MODEL_ADMIN_ID:
        relay.MODEL_ADMIN_ID = 10000000000000099
    other = 10000000000000009
    assert '`/model ember`' in await command('/model', other)
    calls.clear()
    assert '관리자' in await command('/model sol', other)
    assert '관리자' in await command('/model sunburst', other)
    assert '관리자' in await command('/model banana', other)
    assert '관리자' in await command('/model ember', other)
    assert not calls and selected == {'conversation': 'luna', 'image': 'flare'}
    assert 'gpt-6.2-sol' in await command('/model sol', relay.MODEL_ADMIN_ID)
    assert 'sunburst' in (await command('/model sunburst', relay.MODEL_ADMIN_ID)).lower()
    assert 'gemini-nano-banana-3' in await command('/model banana', relay.MODEL_ADMIN_ID)
    before = list(calls)
    for user in (other, relay.MODEL_ADMIN_ID):
        assert '일회성' in await command('/model opus 질문', user)
        assert '일회성' in await command('/model sol fast 질문', user)
    assert calls == before and selected == {'conversation': 'sol', 'image': 'banana'}
    assert 'priority' in (await command('/model sol fast', relay.MODEL_ADMIN_ID)).lower() or selected['conversation'] == 'sol-fast'
    assert selected['conversation'] == 'sol-fast'
    assert '관리자' in await command('/model astra fast', other)
    for command_text in ('/model astra fast', '/model astra-fast'):
        assert 'gpt-6.3-astra-fast' in await command(command_text, relay.MODEL_ADMIN_ID)
        assert selected['conversation'] == 'astra-fast'
        assert 'openai/gpt-6.3-astra (Fast)' in await command('/model', other)
    assert '관리자' in await command('/model sol ultrafast', other)
    await command('/model sol ultrafast', relay.MODEL_ADMIN_ID)
    assert selected['conversation'] == 'sol-ultrafast'
    status = await command('/model', other)
    assert PROFILES['sol-ultrafast']['api_model'] in status
    assert 'google/gemini-nano-banana-3' in status
    for invalid in ('/model sol ultrafast 이번만', '/model luna ultrafast'):
        assert await command(invalid, relay.MODEL_ADMIN_ID) == relay.MODEL_HELP
    for alias in ('neon', 'argon', 'hydrogen'):
        expected = 'google/gemini-4-' + alias
        assert PROFILES[alias]['model'] == expected
        before = list(calls)
        assert '관리자' in await command('/model ' + alias, other)
        assert calls == before
        assert expected in await command('/model ' + alias, relay.MODEL_ADMIN_ID)
        assert selected['conversation'] == alias and selected['image'] == 'banana'
    assert 'muse-ember-1.1-free' in await command('/model ember', relay.MODEL_ADMIN_ID)
    assert selected['conversation'] == 'ember' and selected['image'] == 'banana'
    assert 'opencode-go/muse-ember-1.1-free' in await command('/model', other)
    print('relay model policy: read, admin changes, deny and one-shot rejection passed')

asyncio.run(main())
