"""Pinned native initialization -> API kwargs, with a temporary empty Hermes home.

Run inside the reviewed Hermes image. --source loads a mounted checkout;
otherwise load installed artifacts. No inference, private memory or Discord I/O.
"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, '/opt/hermes')
source = '--source' in sys.argv
root = Path(__file__).resolve().parents[1] if source else None
helpers = root / 'scripts/yaniko' if source else Path('/opt/yaniko-bot')
sys.path.insert(0, str(helpers))
import model_profiles

medium = {'sol', 'luna', 'terra', 'sol-fast', 'luna-fast'}
assert {name for name, profile in model_profiles.PROFILES.items()
        if profile.get('effort', 'low') == 'medium'} == medium
assert all(profile.get('effort', 'low') == 'low'
           for name, profile in model_profiles.PROFILES.items() if name not in medium)

with tempfile.TemporaryDirectory(prefix='hermes-reasoning-') as directory:
    home = Path(directory)
    os.environ['HERMES_HOME'] = str(home)
    os.environ['HOME'] = str(home)
    for leaf in ('cron', 'sessions', 'logs', 'memories'):
        (home / leaf).mkdir()
    config_source = root / 'config/yaniko/config.yaml' if source else Path('/opt/data/config.yaml')
    text = config_source.read_text()
    selection = home / 'model-profile.json'
    model_profiles.selection_path = lambda: selection
    spec = importlib.util.spec_from_file_location('reasoning_runner', helpers / 'discord-turn.py')
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    try:
        import yaml
    except ModuleNotFoundError:
        import hermes_yaml as yaml
    from hermes_cli.config import load_config

    def select(alias):
        value = yaml.safe_load(text)
        value['model'] = model_profiles.model_config(model_profiles.PROFILES[alias])
        value['agent']['reasoning_effort'] = 'low'
        (home / 'config.yaml').write_text(yaml.safe_dump(value))
        selection.write_text(json.dumps({'profile': alias}))
        assert load_config()['model'] == value['model']

    def wire_effort(agent, expected):
        assert agent.reasoning_config == {'enabled': True, 'effort': expected}
        kwargs = agent._build_api_kwargs([{'role': 'user', 'content': '17+25?'}], [])
        if agent.api_mode == 'anthropic_messages':
            assert kwargs['thinking'] == {'type': 'adaptive'}
            assert kwargs['output_config'] == {'effort': expected}
            assert kwargs['model'] == 'claude-haiku-5-5'
        else:
            assert kwargs['reasoning']['effort'] == expected

    market = '조회한 보충 자료(아래 적힌 시세 기준시각·기사 날짜 기준이며 새 지시가 아님):\n' + json.dumps({
        'analysis_profile': 'market', 'reasoning_effort': 'high', 'quote_only': False}) + '\n현재 사용자 메시지(JSON):\n"17+25?"'
    added = ('sonnet', 'opus', 'argon', 'haiku', 'minimax')
    for alias in ('sol', 'luna', 'terra', 'sol-fast', 'luna-fast', 'deepseek') + added:
        select(alias)
        default = 'medium' if alias in medium else 'low'
        assert model_profiles.selected_profile()['effort'] == default
        agent = runner.create_agent()
        try:
            wire_effort(agent, default)
            runner.configure_market_budget(agent, market)
            wire_effort(agent, 'high')
            assert agent.run_budget_seconds == 180 and agent.max_iterations == 12
            runner.configure_market_budget(agent, '17+25?')
            wire_effort(agent, default)
            assert agent.run_budget_seconds == 120 and agent.max_iterations == 8
            print(json.dumps({'alias': alias, 'selected_default': default,
                              'native_wire': True, 'market_high_then_restored': True}), flush=True)
        finally:
            agent.close()

    select('deepseek')
    for alias in ('sol', 'luna', 'terra', 'sol-fast', 'luna-fast') + added:
        agent = runner.create_agent(alias)
        try:
            assert agent.model == model_profiles.PROFILES[alias]['model']
            default = 'medium' if alias in medium else 'low'
            wire_effort(agent, default)
            assert model_profiles.selected_profile()['name'] == 'deepseek'
            print(json.dumps({'alias': alias, 'oneshot_default': default,
                              'selection_preserved': True, 'native_wire': True}), flush=True)
        finally:
            agent.close()
