"""Runner callback -> metrics wire -> worker validation, without private data/I/O."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'scripts/yaniko'))
import capabilities, generated_image, image_tasks, generated_video, model_profiles


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, root / 'scripts/yaniko' / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load('outcomes_runner', 'discord-turn.py')
worker = load('outcomes_worker', 'discord-worker.py')
output = io.BytesIO()
turn = runner.TurnResult(output, 1, time.monotonic())
fixtures = [
    ('web_search', {'success': True, 'data': {'web': [{'title': 'public fixture'}]}}, 'ok'),
    ('web_search', {'success': True, 'data': {'web': []}}, 'empty'),
    ('web_search', {'success': False, 'error': 'PRIVATE_ERROR_MUST_NOT_ESCAPE'}, 'failed'),
    ('web_search', 'not JSON PRIVATE_ERROR_MUST_NOT_ESCAPE', 'invalid_result'),
    ('web_extract', {'results': [{'content': 'public fixture'}]}, 'ok'),
    ('web_extract', {'results': [{'content': 'public fixture'}, {'error': 'PRIVATE_ERROR_MUST_NOT_ESCAPE'}]}, 'partial'),
    ('web_extract', {'results': [{'content': '', 'error': 'PRIVATE_ERROR_MUST_NOT_ESCAPE'}]}, 'failed'),
    ('web_extract', {'results': []}, 'invalid_result'),
]
for index, (tool, result, outcome) in enumerate(fixtures):
    call = str(index)
    args = {'query': 'PRIVATE_QUERY_MUST_NOT_ESCAPE'}
    turn.tool_started(call, tool, args)
    turn.tool_completed(call, tool, args, json.dumps(result) if isinstance(result, dict) else result)
    turn.tool_completed(call, tool, args, result)
    assert turn.web_outcomes[tool + '_' + outcome] == 1
turn.research_policy = 'topic_from_quick'
turn.finish({'final_response': 'public final'}, 0, prefer_image_error=False)
wire = output.getvalue()
assert b'PRIVATE_' not in wire
events = [worker.decode_event(line, 1) for line in wire.splitlines()]
metrics = events[0]
assert metrics['tool_calls_completed'] == 8 and sum(metrics['web_outcomes'].values()) == 8
assert events[1]['text'] == 'public final' and metrics['research_policy'] == 'topic_from_quick'
overlap = runner.TurnResult(io.BytesIO(), 1, 0)
with patch.object(runner.time, 'monotonic', side_effect=[1, 2, 4, 5, 7, 8, 9]):
    overlap.tool_started('a', 'web_search', {})
    overlap.tool_started('b', 'web_search', {})
    overlap.tool_completed('b', 'web_search', {}, fixtures[0][1])
    overlap.tool_completed('a', 'web_search', {}, fixtures[0][1])
    overlap.tool_started('c', 'web_extract', {})
    overlap.tool_completed('c', 'web_extract', {}, fixtures[4][1])
    overlap.emit_metrics(0)
timing = worker.decode_event(overlap.output.getvalue(), 1)
assert timing['tool_ms'] == 7000 and timing['tool_wall_ms'] == 5000 and timing['turn_ms'] == 9000
active = runner.TurnResult(io.BytesIO(), 1, 0)
with patch.object(runner.time, 'monotonic', side_effect=[1, 3]):
    active.tool_started('pending', 'web_extract', {})
    active.emit_metrics(0)
partial = worker.decode_event(active.output.getvalue(), 1)
assert partial['tool_wall_ms'] == 2000 and partial['tool_ms'] == 0 and partial['tool_calls_completed'] == 0
for bad in (True, -1, 9001, 'PRIVATE'):
    try:
        worker.decode_event(json.dumps({**timing, 'sequence': 1, 'tool_wall_ms': bad}).encode(), 1)
    except worker.TurnError:
        pass
    else:
        raise AssertionError('invalid wall time accepted')
output = io.BytesIO()
complex_turn = runner.TurnResult(output, 1, time.monotonic())
complex_turn.research_policy = 'complex'
for call, tool, result in (
        ('geo', 'geocode_place', {'ok': True, 'name': 'PRIVATE_LOCATION'}),
        ('route', 'get_route', {'ok': False, 'error_category': 'map_route_not_found'}),
        ('map', 'render_map', {'ok': False, 'error_category': 'map_arguments_invalid',
                               'hint': 'PRIVATE_ARGUMENT'})):
    complex_turn.tool_started(call, tool, {})
    complex_turn.tool_completed(call, tool, {}, json.dumps(result))
complex_turn.finish({'final_response': 'public text fallback'}, 0, prefer_image_error=False)
assert b'PRIVATE_' not in output.getvalue()
map_metrics, map_final = [worker.decode_event(line, 1) for line in output.getvalue().splitlines()]
assert map_metrics['research_policy'] == 'complex'
assert map_metrics['map_outcomes'] == {'geocode_place_ok': 1, 'get_route_failed': 1, 'render_map_recoverable': 1}
assert map_final['text'] == 'public text fallback'
for invalid in ({'map_outcomes': {'private_query': 1}}, {'web_outcomes': {'web_search_ok': 1}}):
    try:
        worker.decode_event(json.dumps({**map_metrics, 'sequence': 1, **invalid}).encode(), 1)
    except worker.TurnError:
        pass
    else:
        raise AssertionError('invalid map counters accepted')
assert not runner.chart_tools.inline_visual_allowed('Mermaid로 원문만 보여줘')
assert not runner.chart_tools.inline_visual_allowed('그림 없이 설명해줘')
assert runner.chart_tools.inline_visual_allowed('두 과정이 어디에서 갈라지는지 설명해줘')
assert runner.prompt_modules.diagram_recommended('요청이 성공하면 전송하고 실패하면 저장하는 절차를 요약해줘')
assert runner.prompt_modules.diagram_recommended('두 과정이 어디에서 갈라지는지 설명해줘')
assert not runner.prompt_modules.diagram_recommended('이 용어를 한 문장으로 설명해줘')
diagram = 'flowchart TD\nA --> B'
inline = '먼저 입력을 확인합니다.\n\n' + chr(96) * 3 + 'mermaid\n' + diagram + '\n' + chr(96) * 3
image = {'mime': 'image/png', 'b64': 'iVBORw0KGgo='}
for attachment in (image, None):
    runner.chart_tools.begin_turn()
    try:
        output = io.BytesIO()
        turn = runner.TurnResult(output, 1, time.monotonic())
        turn.allow_inline_visual = True
        with patch.object(runner.chart_tools, 'request', return_value=(
                {'ok': True, 'image': attachment} if attachment else {'ok': False})) as render:
            turn.finish({'final_response': inline}, 0, prefer_image_error=False)
            render.assert_called_once_with('pele', {'source': diagram}, timeout=3)
        events = [worker.decode_event(line, 1) for line in output.getvalue().splitlines()]
        assert events[0]['tool_calls_completed'] == 0
        assert events[1]['text'] == '먼저 입력을 확인합니다.' and 'failed' not in events[1]
        assert events[1].get('generated_chart') == attachment
    finally:
        runner.chart_tools.end_turn()
for attachment in (image, None):
    runner.chart_tools.begin_turn()
    try:
        output = io.BytesIO()
        turn = runner.TurnResult(output, 1, time.monotonic())
        turn.current_request = '현재 봇 파이프라인 설명해봐'
        turn.allow_inline_visual = True
        with patch.object(runner.chart_tools, 'request', return_value=(
                {'ok': True, 'image': attachment} if attachment else {'ok': False})) as render:
            turn.finish({'final_response': '대화와 검색 경로 설명'}, 0, prefer_image_error=False)
            render.assert_called_once_with('pele', {'source': runner.prompt_modules.PIPELINE_FLOW})
        final = worker.decode_event(output.getvalue().splitlines()[-1], 1)
        assert final.get('generated_chart') == attachment
        assert final['text'].startswith('대화와 검색 경로 설명') and 'failed' not in final
        assert ('첨부하지 못했다' in final['text']) == (attachment is None)
    finally:
        runner.chart_tools.end_turn()
assert runner.chart_tools.render_inline_visual(inline + '\n\n두 번째 설명입니다.', attach=True) == (
    '먼저 입력을 확인합니다.\n\n두 번째 설명입니다.')
assert runner.chart_tools.render_inline_visual(inline[:-3], attach=True) == '먼저 입력을 확인합니다.'
with patch.object(runner.chart_tools, 'request') as render:
    assert runner.chart_tools.render_inline_visual(inline, attach=False) == '먼저 입력을 확인합니다.'
    render.assert_not_called()
for bad in ({'private_query': 1}, {'web_search_ok': True}, {'web_search_ok': 257}, {'web_search_ok': 9}, []):
    try:
        worker.decode_event(json.dumps({**metrics, 'sequence': 1, 'web_outcomes': bad}).encode(), 1)
    except worker.TurnError:
        pass
    else:
        raise AssertionError('invalid metrics accepted')
legacy = {key: value for key, value in metrics.items() if key not in {'web_outcomes', 'research_policy', 'tool_wall_ms'}}
worker.decode_event(json.dumps({**legacy, 'sequence': 1}).encode(), 1)
quick = runner.TurnResult(io.BytesIO(), 2, time.monotonic())
tools = [{'name': 'web_search'}, {'name': 'web_extract'},
         {'type': 'function', 'function': {'name': 'web_extract'}}]
quick.agent = SimpleNamespace(tools=tools)
assert quick.quick_research_tools(None) == tools
assert quick.quick_research_tools(tools) == tools
quick.tool_started('search', 'web_search', {})
quick.tool_completed('search', 'web_search', {}, fixtures[0][1])
assert quick.quick_research_tools(tools) == tools[1:]
assert quick.quick_research_tools(None) == tools[1:]
assert quick.quick_research_tools([]) == []
assert quick.quick_research_tools(tools[:1]) == []
quick.tool_started('extract', 'web_extract', {})
quick.tool_completed('extract', 'web_extract', {}, fixtures[6][1])
assert quick.quick_research_tools(tools) == []
assert quick.quick_research_tools(None) == []
visuals = [{'name': 'render_table'}, {'type': 'function', 'function': {'name': 'render_pele'}}]
assert quick.quick_research_tools([*tools, *visuals]) == visuals
x_tools = [{'name': 'cpa_x_search'}, {'name': 'x_account_timeline'}, {'name': 'x_read_post'}]
assert runner.coverage_tools([*tools, *x_tools, *visuals], {'extract'}, x_search=False) == [
    *tools[1:], x_tools[-1], *visuals]
assert runner.coverage_tools([*tools, *x_tools, *visuals], set(), x_search=True) == [*x_tools, *visuals]
assert runner.coverage_tools([], set(), x_search=False) == []
map_tools = [{'name': 'get_route'}, {'name': 'render_map'}]
assert runner.MAP_OPTOUT.search('지도 없이 표로 비교해줘')
assert runner.coverage_tools([*map_tools, *visuals], set(), x_search=False, map_optout=True) == [
    map_tools[0], *visuals]
quick.map_optout = True
assert quick.quick_research_tools(map_tools) == map_tools[:1]
quick = runner.TurnResult(io.BytesIO(), 3, time.monotonic())
quick.tool_started('search', 'web_search', {})
quick.tool_completed('search', 'web_search', {}, {'success': True, 'data': {
    'web': [{'source_excerpt': 'public verified excerpt'}]}})
assert quick.quick_research_tools(tools) == tools[1:]
quick.tool_started('extract', 'web_extract', {})
quick.tool_completed('extract', 'web_extract', {}, fixtures[6][1])
assert quick.quick_research_tools(tools) == []
try:
    worker.decode_event(json.dumps({**metrics, 'sequence': 1, 'research_policy': 'unexpected'}).encode(), 1)
except worker.TurnError:
    pass
else:
    raise AssertionError('unrecognized effective policy accepted')
print(json.dumps({'passed': True, 'web_outcomes': 8, 'map_outcomes': 3, 'invalid_metrics_rejected': 7,
                  'legacy_wire': True, 'private_text_excluded': True}))
