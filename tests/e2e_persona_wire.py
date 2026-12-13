"""Pinned-image native request assembly before/after tools and on the next turn.
Run via stdin with an optional reviewed candidate path as argv[1]. Uses an empty
managed home, real AIAgent/tool registration and real API message builder. No
inference, external I/O or live private memory/history access.
"""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
home=Path(tempfile.mkdtemp(prefix='persona-wire-'))
os.environ.update(HERMES_HOME=str(home),HOME=str(home/'home'),XDG_CONFIG_HOME=str(home/'home/.config'),XDG_CACHE_HOME=str(home/'cache'),XDG_DATA_HOME=str(home/'home/.local/share'))
for name in ('home','cron','sessions','logs','memories'):(home/name).mkdir(mode=0o700)
for name in ('config.yaml','SOUL.md'):(home/name).symlink_to('/opt/data/'+name)
(home/'.env').touch(mode=0o600)
sys.path.insert(0,'/opt/hermes')
with open(os.devnull,'w') as sink,contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):
    filename='/opt/yaniko-bot/discord-turn.py'
    spec=importlib.util.spec_from_file_location('persona_runner',filename)
    runner=importlib.util.module_from_spec(spec)
    exec(compile(Path(sys.argv[1] if len(sys.argv)>1 else filename).read_text(),filename,'exec'),runner.__dict__)
    from agent.turn_context import build_api_messages, _reset_per_turn_agent_state
    results=[]
    for profile in ('luna','sol','astra','ember','deepseek','muse'):
        agent=runner.create_agent(profile)
        try:
            assert runner.memory_snapshot(agent)==((),())
            system=agent._build_system_prompt()
            expected=runner.GPT_VOICE_REMINDER if profile in ('luna','sol','astra') else None
            assert agent.ephemeral_system_prompt==expected
            assert runner.GPT_VOICE_REMINDER not in system
            messages=[{'role':'user','content':agent._lab_capabilities+'현재 사용자 메시지(JSON): {"user":"오늘 미장 어떨거 같아?"}'}]
            for phase in ('initial','after_tool','next_turn'):
                if phase in ('initial','next_turn'):
                    _reset_per_turn_agent_state(agent)
                if phase=='after_tool':messages.extend([
                    {'role':'assistant','content':'','tool_calls':[{'id':'call_synthetic','type':'function','function':{'name':'web_search','arguments':'{"query":"오늘 미장"}'}}]},
                    {'role':'tool','tool_call_id':'call_synthetic','content':'기술주가 강했어. 전망은 불확실해.'}])
                elif phase=='next_turn':messages.extend([
                    {'role':'assistant','content':'전망은 불확실하다냐.'},
                    {'role':'user','content':'그럼 어떻게 해석하면 돼?'}])
                wire,effective=build_api_messages(agent,messages,current_turn_user_idx=len(messages)-1 if phase=='next_turn' else 0,ext_prefetch_cache=None,plugin_user_context=None,moa_config=None,active_system_prompt=system)
                assert wire[0]['role']=='system' and wire[0]['content']==effective
                assert effective.count(runner.GPT_VOICE_REMINDER)==(1 if expected else 0)
                if expected:assert effective.endswith(runner.GPT_VOICE_REMINDER)
                assert all(runner.GPT_VOICE_REMINDER not in str(m) for m in wire[1:])
                if not expected:assert effective==system
                results.append({'profile':profile,'phase':phase,'system_rule':bool(expected),'ok':True})
        finally:agent.close()
print(json.dumps(results))
