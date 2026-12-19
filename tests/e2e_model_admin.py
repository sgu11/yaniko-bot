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
from capabilities import FEATURES, MODEL_FEATURES
from model_profiles import PROFILES, SELECTABLE_PROFILES
from image_profiles import IMAGE_PROFILES
filename = Path('/usr/local/libexec/yaniko-bot-discord-relay') if live else root / 'discord-relay.py'
spec = importlib.util.spec_from_loader('model_admin_relay', SourceFileLoader('model_admin_relay', str(filename)))
relay = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = relay
spec.loader.exec_module(relay)

async def main():
    settings = relay.Settings('synthetic-token', 10000000000000001, 10000000000000002, 10000000000000003)
    selected = {'conversation': 'deepseek', 'image': 'flare'}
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
        before = len(sent)
        await app.handle(msg, 10000000000000004, send)
        assert len(sent) == before + 1
        return sent[-1]
    if not relay.MODEL_ADMIN_ID:
        relay.MODEL_ADMIN_ID = 10000000000000099
    other = 10000000000000009
    expected = {'deepseek': 'deepseek/deepseek-flash',
                'deepseek-fast': 'opencode-go/deepseek-v4.1-flash-fast',
                'astra': 'openai/gpt-6.3-astra',
                'ember': 'opencode-go/muse-ember-1.1', 'helium': 'google/gemini-4-helium'}
    assert tuple(expected) == SELECTABLE_PROFILES
    assert 'muse' not in PROFILES
    status = await command('/model', other)
    assert expected['deepseek'] in status
    for alias in (*expected, *IMAGE_PROFILES):
        label = 'deepseek fast' if alias == 'deepseek-fast' else alias
        assert f'`/model {label}`' in status
    for feature in (FEATURES['model_switch'], MODEL_FEATURES['model_switch']):
        assert '/model deepseek|deepseek fast|astra|ember|helium`' in feature and '유료' in feature
    calls.clear()
    for alias in (*expected, *IMAGE_PROFILES):
        label = 'deepseek fast' if alias == 'deepseek-fast' else alias
        assert '지정된 관리자' in await command('/model ' + label, other)
    assert not calls and selected == {'conversation': 'deepseek', 'image': 'flare'}
    for alias, api_model in expected.items():
        assert PROFILES[alias]['api_model'] == api_model
        label = 'deepseek fast' if alias == 'deepseek-fast' else alias
        reply = await command('/model ' + label, relay.MODEL_ADMIN_ID)
        assert f"`{PROFILES[alias]['model']}`" in reply
        assert selected == {'conversation': alias, 'image': 'flare'}
        assert f'`{api_model}`' in await command('/model', other)
    reply = await command('/model deepseek-fast', relay.MODEL_ADMIN_ID)
    assert f"`{PROFILES['deepseek-fast']['model']}`" in reply
    assert selected == {'conversation': 'deepseek-fast', 'image': 'flare'}
    reply = await command('/model helium', relay.MODEL_ADMIN_ID)
    assert f"`{PROFILES['helium']['model']}`" in reply
    for alias, image in IMAGE_PROFILES.items():
        assert image['model'] in await command('/model ' + alias, relay.MODEL_ADMIN_ID)
        assert selected == {'conversation': 'helium', 'image': alias}
    assert 'google/gemini-nano-banana-3' in await command('/model', other)
    calls.clear()
    blocked = (set(PROFILES) - set(expected)) | {
        'muse', 'astra fast', 'sol fast', 'sol ultrafast', 'astra 이번만', 'ember 질문',
        'deepseek fast 질문', 'deepseek 질문',
        'muse-spark-1.3-contributor', 'muse-ember-1.1-free', expected['ember'],
        'jev', 'gemini-decision-2', 'opencode-go/gemini-decision-2'}
    for alias in sorted(blocked):
        assert f'`/model {alias}`' not in status
        for user in (other, relay.MODEL_ADMIN_ID):
            assert await command('/model ' + alias, user) == relay.MODEL_HELP
    assert not calls and selected == {'conversation': 'helium', 'image': 'banana'}
    usage = {'input': 2_000_000, 'cached': 1_000_000, 'output': 1_000_000}
    assert round(relay.usage_cost('muse-ember-1.1', usage), 3) == 0.422
    assert round(relay.usage_cost('deepseek-v4.1-flash-fast', usage), 3) == 3.012
    assert round(relay.usage_cost('google/gemini-4-helium', usage), 3) == 9.075
    assert round(relay.usage_cost('gemini-4-helium', usage), 3) == 9.075
    assert round(relay.usage_cost('muse-spark-1.3-contributor', usage), 3) == 0.302
    assert relay.usage_cost('muse-ember-1.1-free', usage) is None
    assert relay.usage_cost('opencode-go/jev-1.14', usage) == 0.084
    assert relay.usage_cost('opencode-go/gemini-decision-2', usage) == 0.20
    print('relay model policy: read, admin changes, deny and one-shot rejection passed')

asyncio.run(main())
