"""Source-runtime native request assembly before/after tools and on the next turn.
Run with an optional reviewed candidate discord-turn.py path as argv[1]. Uses an
empty temp home, real YanikoAgent/tool registration and real API message builder.
No inference, external I/O or live private memory/history access.
"""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))

home = Path(tempfile.mkdtemp(prefix='persona-wire-'))
os.environ.update(
    HERMES_HOME=str(home), HOME=str(home / 'home'),
    XDG_CONFIG_HOME=str(home / 'home/.config'), XDG_CACHE_HOME=str(home / 'cache'),
    XDG_DATA_HOME=str(home / 'home/.local/share'),
)
for name in ('home', 'cron', 'sessions', 'logs', 'memories'):
    (home / name).mkdir(mode=0o700)
for name, target in (
    ('config.yaml', ROOT / 'config/yaniko/config.yaml'),
    ('SOUL.md', ROOT / 'config/yaniko/SOUL.md'),
):
    (home / name).symlink_to(target)
(home / '.env').touch(mode=0o600)

with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
    filename = str(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / 'scripts/yaniko/discord-turn.py')
    spec = importlib.util.spec_from_file_location('persona_runner', filename)
    runner = importlib.util.module_from_spec(spec)
    exec(compile(Path(filename).read_text(), filename, 'exec'), runner.__dict__)
    from yaniko_runtime.agent import _reset_per_turn_agent_state
    results = []
    speech = (home / 'SOUL.md').read_text().partition('## 대화 성격과 말투')[2].partition('\n## ')[0].strip()
    assert speech
    for profile in ('luna', 'sol', 'astra', 'astra-fast', 'ember', 'deepseek'):
        agent = runner.create_agent(profile)
        try:
            if profile == 'ember':
                assert agent.model == 'muse-ember-1.1'
                assert agent.provider == 'opencode-go'
                assert agent.api_mode == 'codex_responses'
            assert runner.memory_snapshot(agent) == ((), ())
            system = agent._build_system_prompt()
            expected = (runner.GPT_VOICE_REMINDER if profile in ('luna', 'sol', 'astra', 'astra-fast')
                        else runner.DEEPSEEK_VOICE_REMINDER if profile == 'deepseek' else None)
            assert agent.ephemeral_system_prompt == expected
            assert runner.GPT_VOICE_REMINDER not in system
            assert runner.DEEPSEEK_VOICE_REMINDER not in system
            messages = [{'role': 'user', 'content': agent._lab_capabilities + '현재 사용자 메시지(JSON): {"user":"오늘 미장 어떨거 같아?"}'}]
            for phase in ('initial', 'after_tool', 'next_turn'):
                if phase in ('initial', 'next_turn'):
                    _reset_per_turn_agent_state(agent)
                if phase == 'after_tool':
                    messages.extend([
                        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'call_synthetic', 'type': 'function', 'function': {'name': 'web_search', 'arguments': '{"query":"오늘 미장"}'}}]},
                        {'role': 'tool', 'tool_call_id': 'call_synthetic', 'content': '기술주가 강했어. 전망은 불확실해.'}])
                elif phase == 'next_turn':
                    messages.extend([
                        {'role': 'assistant', 'content': '전망은 불확실하다냐.'},
                        {'role': 'user', 'content': '그럼 어떻게 해석하면 돼?'}])
                wire, effective = agent.build_api_messages(messages, active_system_prompt=system)
                assert wire[0]['role'] == 'system' and wire[0]['content'] == effective
                assert effective.count(speech) == 1
                if expected:
                    assert effective.count(expected) == 1
                    assert effective.endswith(expected)
                assert all(runner.GPT_VOICE_REMINDER not in str(m) and runner.DEEPSEEK_VOICE_REMINDER not in str(m) for m in wire[1:])
                if not expected:
                    assert effective == system
                results.append({'profile': profile, 'phase': phase, 'system_rule': bool(expected), 'ok': True})
        finally:
            agent.close()
print(json.dumps(results))
