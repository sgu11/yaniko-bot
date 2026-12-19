"""Source runtime initialization -> API kwargs, with a temporary empty home.

--source loads the mounted checkout (kept for operator compatibility);
otherwise source paths are still used because the runtime is in-tree.
No inference, private memory or Discord I/O.
"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
helpers = ROOT / 'scripts/yaniko'
sys.path.insert(0, str(helpers))
import model_profiles

defaults = {'deepseek': 'low', 'deepseek-fast': 'low', 'astra': 'medium', 'ember': 'low', 'helium': 'low'}
assert tuple(defaults) == model_profiles.SELECTABLE_PROFILES

with tempfile.TemporaryDirectory(prefix='hermes-reasoning-') as directory:
    home = Path(directory)
    os.environ['HERMES_HOME'] = str(home)
    os.environ['HOME'] = str(home)
    for leaf in ('cron', 'sessions', 'logs', 'memories'):
        (home / leaf).mkdir()
    config_source = ROOT / 'config/yaniko/config.yaml'
    text = config_source.read_text()
    selection = home / 'model-profile.json'
    model_profiles.selection_path = lambda: selection
    spec = importlib.util.spec_from_file_location('reasoning_runner', helpers / 'discord-turn.py')
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    def select(alias):
        value = yaml.safe_load(text)
        value['model'] = model_profiles.model_config(model_profiles.PROFILES[alias])
        value['agent']['reasoning_effort'] = 'low'
        (home / 'config.yaml').write_text(yaml.safe_dump(value))
        selection.write_text(json.dumps({'profile': alias}))
        assert yaml.safe_load((home / 'config.yaml').read_text())['model'] == value['model']

    def wire_effort(agent, expected):
        assert agent.reasoning_config == {'enabled': True, 'effort': expected}
        kwargs = agent._build_api_kwargs([{'role': 'user', 'content': '17+25?'}], [])
        assert kwargs['reasoning']['effort'] == expected
        assert kwargs['model'] == agent.model

    market = '합성 시장 질문\n' + model_profiles.REFERENCE_MARKER + json.dumps({
        'analysis_profile': 'market', 'reasoning_effort': 'high', 'quote_only': False}) + '\n' + runner.CURRENT_MARKER + '"17+25?"'
    for alias, default in defaults.items():
        select(alias)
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
    for alias, default in defaults.items():
        agent = runner.create_agent(alias)
        try:
            assert agent.model == model_profiles.PROFILES[alias]['model']
            wire_effort(agent, default)
            assert model_profiles.selected_profile()['name'] == 'deepseek'
            print(json.dumps({'alias': alias, 'oneshot_default': default,
                              'selection_preserved': True, 'native_wire': True}), flush=True)
        finally:
            agent.close()
