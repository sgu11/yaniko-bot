"""Halt-and-summarize: a turn past its tool budget ships evidence, not bare errors."""
import importlib.machinery
import importlib.util
import io
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'scripts/yaniko'


def module(filename):
    name = filename.replace('-', '_').replace('.', '_')
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    loader.exec_module(result)
    return result


runner = module('discord-turn.py')


class FakeAgent:
    """Blocks in run_conversation until interrupt(), then returns a partial summary."""

    def __init__(self, text='요약 내용이다냐.'):
        self.interrupted = threading.Event()
        self.interrupt_calls = 0
        self._text = text

    def run_conversation(self, _query):
        self.interrupted.wait(timeout=30)
        return {'final_response': self._text, 'partial': True}

    def interrupt(self, _message=None):
        self.interrupt_calls += 1
        self.interrupted.set()
        return True


class NeverAgent:
    def run_conversation(self, _query):
        time.sleep(30)

    def interrupt(self, _message=None):
        return True


class FakeTurn:
    def __init__(self):
        self.finished = []

    def finish(self, result, init_ms, *, failed=False):
        runner.final_text(result)
        self.finished.append((result, init_ms, failed))


class HaltTests(unittest.TestCase):
    def test_clean_result_passes_through_unchanged(self):
        agent_calls = []

        def call():
            agent_calls.append(True)
            return {'final_response': '정상 답이다냐.'}

        result, interrupted, exc = runner.run_with_halt(FakeAgent(), call,
                                                        halt_after=5, wrapup_join=1)
        self.assertEqual((result, interrupted, exc),
                         ({'final_response': '정상 답이다냐.'}, False, None))
        self.assertEqual(len(agent_calls), 1)

    def test_halt_interrupts_and_returns_partial_summary(self):
        agent = FakeAgent()
        started = time.monotonic()
        result, interrupted, exc = runner.run_with_halt(
            agent, lambda: agent.run_conversation('q'), halt_after=0.05, wrapup_join=5)
        self.assertTrue(time.monotonic() - started < 10)
        self.assertTrue(interrupted)
        self.assertIsNone(exc)
        self.assertEqual(result, {'final_response': '요약 내용이다냐.', 'partial': True})
        self.assertEqual(agent.interrupt_calls, 1)

    def test_abandoned_turn_reports_recycle(self):
        result, interrupted, exc = runner.run_with_halt(
            NeverAgent(), lambda: NeverAgent().run_conversation('q'),
            halt_after=0.05, wrapup_join=0.05)
        self.assertEqual((result, interrupted, exc), (None, True, None))

    def test_partial_text_ships_as_failed_final(self):
        turn = FakeTurn()
        runner.finish_best_effort(turn, {'final_response': '부분 요약이다냐.', 'partial': True},
                                  0, failed=False)
        self.assertEqual(len(turn.finished), 1)
        result, _, failed = turn.finished[0]
        self.assertTrue(failed)
        self.assertEqual(result, {'final_response': '부분 요약이다냐.'})
        self.assertEqual(runner.final_text({'final_response': runner.CODEX_INCOMPLETE_FINAL}),
                         runner.CODEX_INCOMPLETE_FINAL)

    def test_partial_without_text_keeps_error_path(self):
        turn = FakeTurn()
        with self.assertRaises(runner.TurnFailure):
            runner.finish_best_effort(turn, {'partial': True}, 0, failed=False)
        self.assertEqual(turn.finished, [])


class QuickResearchTests(unittest.TestCase):
    def test_contextual_detail_edit_preserves_explicit_requests_and_visual_blocks(self):
        draft = {'final_response': '커뮤니티 펌웨어다냐. 설치 세부 정보가 붙었다냐.'}
        rewritten = {'final_response': '관리 기능을 더하는 커뮤니티 펌웨어다냐.'}

        def model_kwargs(messages, *, tools_for_api):
            self.assertEqual(tools_for_api, [])
            self.assertIn('설치 경로·절차', messages[0]['content'])
            return {'tool_choice': 'none'}

        agent = SimpleNamespace(_build_api_kwargs=model_kwargs, _execute_tool_calls=lambda: None,
                                max_iterations=8, run_budget_seconds=120, reasoning_config={'enabled': True})

        def run(prompt, *, conversation_history):
            self.assertEqual(conversation_history, [])
            self.assertEqual(json.loads(prompt), {'question': 'RTLPlayground의 상세 알려줘.',
                                                  'draft': draft['final_response']})
            self.assertEqual(agent.max_iterations, 1)
            self.assertNotIn('tool_choice', agent._build_api_kwargs([]))
            return rewritten

        agent.run_conversation = run
        deadline = time.monotonic() + 100
        overview = ('', {'user': 'RTLPlayground의 상세 알려줘.'})
        self.assertEqual(runner.compact_contextual_reply(agent, None, draft, overview, deadline=deadline),
                         (rewritten, False))
        self.assertIs(agent._build_api_kwargs, model_kwargs)
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (8, 120))
        visual = '\n\n```pillow-table\n|값|\n```'
        self.assertEqual(runner.compact_contextual_reply(
            agent, None, {'final_response': draft['final_response'] + visual}, overview, deadline=deadline),
            ({'final_response': rewritten['final_response'] + visual}, False))
        for query, reply in (('RTLPlayground 설치 방법의 상세 알려줘.', draft),
                             (overview[1]['user'], {'final_response': '비교다냐.\n```text\n코드\n```'})):
            self.assertEqual(runner.compact_contextual_reply(agent, None, reply, ('', {'user': query}),
                                                             deadline=deadline), (None, False))

    def test_deepseek_keeps_the_normal_research_loop_for_short_requests(self):
        body = '이전 대화와 현재 사용자 메시지(JSON):\n{"user":"검색하고 본문도 확인해줘."}'
        for model in ('deepseek-flash', 'deepseek-v4.1-flash-fast'):
            query = runner.research_query(runner.QUICK_RESEARCH_HEADER + body, model)
            self.assertTrue(query.startswith(runner.TOPIC_RESEARCH_HEADER))
            self.assertIn('외부 근거가 필요한 경우에만', query)
            self.assertTrue(query.endswith(body))

    def test_source_review_scope(self):
        for profile in ('deepseek', 'deepseek-fast', 'astra', 'astra-fast'):
            model = runner.PROFILES[profile]['model']
            self.assertTrue(runner.review_allowed(model, '변경된 열차 운임표를 확인해 줘'))
            self.assertFalse(runner.review_allowed(model, '구토 증상이 심해졌어'))
            self.assertFalse(runner.review_allowed(model, ''))
        for model in runner.DEEPSEEK_MODELS:
            self.assertFalse(runner.review_allowed(model, '시세 검색 후 JSON만'))
        self.assertFalse(runner.review_allowed(runner.EMBER_MODEL, '공식 자료 검색'))

    def test_prefetch_uses_current_public_question_and_keeps_tools_for_gaps(self):
        calls = []
        review = {'judged': True, 'gap': True}
        def prefetch(request):
            calls.append(request)
            return {'success': True, 'data': {'web': [{'url': 'https://example.org', 'source_excerpt': '원문'}]},
                    'metadata': {'review': review}}
        provider = SimpleNamespace(prefetch=prefetch)
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        turn.agent = SimpleNamespace(model=runner.DEEPSEEK_MODEL)
        for text in ('증상 확인해줘', '지도 그려줘', '검색 없이 설명해줘', '누구야 JSON만'):
            turn.current_request = text
            self.assertEqual(runner.prefetch_turn(turn, provider, ''), ('', False))
        self.assertEqual(calls, [])
        turn.research_policy = 'topic_from_quick'
        for text in ('내 침대가 날 안 놔줘 ㅋㅋ', '오늘은 그냥 들어줘', '우리 아까 확인한 가격 맞아?',
                     '공식 발표 다시 찾아줘', '네가 말한 그 요금이야?', '방금 말한 거 기억해 줘',
                     '두 숫자의 차이 계산해 줘', '파이썬 리스트가 뭐야?', '현재 이 답변을 두 문장으로 줄여줘',
                     '저번 달 내 요금 좀 알려줘', 'what is my current price?', '그 운임은 얼마야?'):
            turn.current_request = text
            self.assertEqual(runner.prefetch_turn(turn, provider, ''), ('', False), text)
        turn.current_request = '공식 기차 운임 확인해줘'
        for marker in (runner.FOLLOWUP_SOURCE_MARKER, runner.COVERAGE_REPAIR_MARKER, runner.REPLY_CHAIN_MARKER,
                       runner.FOCUS_MARKER, runner.THREAD_HISTORY_MARKER, runner.TOPIC_FACTS_MARKER,
                       runner.prompt_modules.POST_TIME_MARKER):
            self.assertEqual(runner.prefetch_turn(turn, provider, marker + 'private'), ('', False), marker)
        self.assertFalse(calls)
        evidence, ready = runner.prefetch_turn(turn, provider, 'not transmitted')
        self.assertIn('원문', evidence)
        self.assertFalse(ready)
        self.assertEqual(calls, [turn.current_request])
        frame = ('요청 기준 한국 시각: 12시\n조사 지시', {'user': turn.current_request})
        messages = [{'role': 'system', 'content': 'search tools'}, {'role': 'user', 'content': 'earlier'},
                    {'role': 'user', 'content': '조사 지시'}]
        clean = runner.synthesis_messages('yaniko', frame, evidence, messages)
        self.assertEqual(clean[1], messages[1])
        self.assertNotIn('search tools', clean[0]['content'])
        self.assertNotIn('조사 지시', clean[-1]['content'])
        self.assertIn('원문', clean[-1]['content'])
        retry = runner.synthesis_messages('dafeiyu', frame, evidence, messages, retry=True)
        self.assertEqual(len(retry), 2)
        self.assertIn('다페이위', retry[0]['content'])
        review['gap'] = False
        self.assertTrue(runner.prefetch_turn(turn, provider, '')[1])
        review['judged'] = False
        evidence, ready = runner.prefetch_turn(turn, provider, '')
        self.assertIn('원문', evidence)
        self.assertFalse(ready)
        review.clear()
        self.assertFalse(runner.prefetch_turn(turn, provider, '')[1])

    def test_other_models_and_unmarked_requests_keep_their_policy(self):
        quick = runner.QUICK_RESEARCH_HEADER + '질문'
        topic = runner.TOPIC_RESEARCH_HEADER + '질문'
        self.assertEqual(runner.research_query(quick, 'gpt-6-luna'), quick)
        self.assertEqual(runner.research_query(topic, 'deepseek-flash'), topic)
        self.assertEqual(runner.research_query('일반 질문', 'deepseek-flash'), '일반 질문')

    def test_raw_tool_markup_cannot_be_sent_as_final_or_commentary(self):
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        for markup in ('<｜｜DSML｜｜ calls>', '<｜DSML｜function_calls>',
                       '<｜｜DSML｜｜ invoke name="web_extract">', '</｜｜DSML｜｜ calls>'):
            with self.subTest(markup=markup):
                text = '먼저 확인했다냐.\n' + markup
                with self.assertRaises(runner.TurnFailure) as caught:
                    runner.final_text({'final_response': text})
                self.assertEqual(caught.exception.category, 'raw_tool_markup')
                turn.interim(text)
                self.assertIsNone(turn.research_text)

        text = 'DSML 형식을 설명했다냐.\n\n```xml\n<calls>예시</calls>\n```'
        self.assertEqual(runner.final_text({'final_response': text}), text)
        turn.interim(text)
        self.assertEqual(turn.research_text, text)

        with self.assertRaises(runner.TurnFailure) as caught:
            runner.final_text({'final_response': ''})
        self.assertEqual(caught.exception.category, 'invalid_answer')


class ResearchBudgetTests(unittest.TestCase):
    def test_complex_research_raises_verified_models_and_resets_effort(self):
        parse_effort = lambda effort: {'enabled': True, 'effort': effort}
        cases = (
            ('deepseek', 'low', 'medium', 'high', 'medium'),
            ('sol', 'medium', 'high', 'high', 'medium'),
            ('astra', 'medium', 'high', 'high', 'medium'),
            ('opus', 'low', 'medium', 'medium', 'medium'),
            ('ember', 'low', 'medium', 'medium', 'medium'),
            ('astra-fast', 'low', 'low', 'low', 'low'),
            ('sol-ultrafast', 'low', 'low', 'low', 'low'),
            ('neon', 'low', 'low', 'low', 'low'),
        )
        for profile, default, complex_expected, travel_expected, coverage_expected in cases:
            with self.subTest(profile=profile):
                baseline = parse_effort(default)
                agent = SimpleNamespace(model=runner.PROFILES[profile]['model'],
                                        reasoning_config=baseline,
                                        _lab_default_reasoning=baseline,
                                        _lab_default_max_iterations=8)
                runner.configure_market_budget(agent, runner.COMPLEX_RESEARCH_HEADER)
                self.assertEqual(agent.reasoning_config['effort'], complex_expected)
                runner.configure_market_budget(agent, runner.TRAVEL_RESEARCH_HEADER)
                self.assertEqual(agent.reasoning_config['effort'], travel_expected)
                runner.configure_market_budget(agent, runner.COVERAGE_RESEARCH_HEADER)
                self.assertEqual(agent.reasoning_config['effort'], coverage_expected)
                runner.configure_market_budget(agent, runner.QUICK_RESEARCH_HEADER)
                self.assertIs(agent.reasoning_config, baseline)
        base_opts = {'reasoning': {'effort': 'medium'}}
        self.assertEqual(
            runner.escalate_synthesis_effort(base_opts, split_effort=True, tools=[{'name': 'web_search'}], has_visual=False)['reasoning']['effort'],
            'medium')
        self.assertEqual(
            runner.escalate_synthesis_effort(base_opts, split_effort=True, tools=[], has_visual=False)['reasoning']['effort'],
            'high')
        self.assertEqual(
            runner.escalate_synthesis_effort(base_opts, split_effort=True, tools=[{'name': 'render_map'}], has_visual=True)['reasoning']['effort'],
            'high')
        self.assertEqual(
            runner.escalate_synthesis_effort(base_opts, split_effort=False, tools=[], has_visual=True)['reasoning']['effort'],
            'medium')

    def test_complex_recovery_reserves_synthesis_and_resets_for_next_turn(self):
        agent = SimpleNamespace(model='deepseek-flash', _lab_default_max_iterations=8)
        runner.configure_market_budget(agent, runner.COVERAGE_RESEARCH_HEADER)
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (12, 180))
        runner.configure_market_budget(agent, runner.TRAVEL_RESEARCH_HEADER)
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (16, 215))
        runner.configure_market_budget(agent, runner.COMPLEX_RESEARCH_HEADER)
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (14, 180))

        runner.configure_market_budget(agent, runner.TOPIC_RESEARCH_HEADER)
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (10, 120))
        topic_budget = SimpleNamespace(used=6, max_total=10, _lock=threading.Lock())
        agent.iteration_budget = topic_budget
        topic_turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        topic_turn.agent = agent
        topic_turn.research_policy = 'topic_from_quick'
        topic_turn.allow_inline_visual = True
        topic_turn.tool_started('g1', 'geocode_place', {})
        self.assertEqual((agent.max_iterations, topic_budget.max_total), (12, 12))
        topic_turn.tool_completed('g1', 'geocode_place', {}, {'ok': True})
        topic_budget.used = 11
        topic_turn.tool_started('r1', 'get_route', {})
        topic_turn.tool_completed('r1', 'get_route', {}, {'ok': True, 'route_id': 'route-1', 'profile': 'driving'})
        self.assertEqual((agent.max_iterations, topic_budget.max_total), (13, 13))
        topic_budget.used = 12
        topic_turn.tool_started('s1', 'web_search', {})
        topic_turn.tool_completed('s1', 'web_search', {}, {'success': False, 'error_category': 'engines_unavailable'})
        self.assertEqual((agent.max_iterations, topic_budget.max_total, topic_turn.failure_grants), (14, 14, 1))

        runner.configure_market_budget(agent, runner.COMPLEX_RESEARCH_HEADER)
        budget = SimpleNamespace(used=13, max_total=14, _lock=threading.Lock())
        agent.iteration_budget = budget
        turn = runner.TurnResult(io.BytesIO(), 2, time.monotonic())
        turn.agent = agent
        turn.research_policy = 'complex'

        def complete(name, result):
            turn.tool_started(name, name, {})
            turn.tool_completed(name, name, {}, result)

        complete('web_search', {'success': False, 'error_category': 'topic_research_limit'})
        self.assertEqual(budget.max_total, 14)
        complete('render_map', {'ok': False, 'error_category': 'map_arguments_invalid'})
        self.assertEqual((agent.max_iterations, budget.max_total, turn.failure_grants), (15, 15, 1))
        self.assertEqual(turn.map_outcomes, {'render_map_recoverable': 1})

        turn.allow_inline_visual = True
        budget.used = 14
        turn.map_optout = True
        complete('get_route', {'ok': True, 'route_id': 'route-1'})
        self.assertEqual((agent.max_iterations, budget.max_total), (15, 15))
        turn.map_optout = False
        complete('get_route', {'ok': True, 'route_id': 'route-1'})
        self.assertEqual((agent.max_iterations, budget.max_total), (16, 16))
        budget.used = 16
        complete('render_map', {'ok': False, 'error_category': 'chart_broker_unavailable'})
        self.assertEqual((agent.max_iterations, budget.max_total, turn.failure_grants), (16, 16, 1))

        runner.configure_market_budget(agent, '안녕')
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (8, 120))

        sample_tools = [{'name': 'web_search'}, {'name': 'geocode_place'}, {'name': 'render_map'}]
        msgs = [{'role': 'system', 'content': 'sys'}]
        kept, kept_msgs = runner.apply_synthesis_window(sample_tools, msgs, remaining_seconds=80, has_visual=False)
        self.assertEqual(len(kept), 3)
        self.assertEqual(kept_msgs, msgs)
        render_only, render_msgs = runner.apply_synthesis_window(sample_tools, msgs, remaining_seconds=60, has_visual=False)
        self.assertEqual([t['name'] for t in render_only], ['render_map'])
        self.assertIn('조회 단계를 마쳤다', render_msgs[0]['content'])
        synth_after_vis, with_visual = runner.apply_synthesis_window(
            sample_tools, msgs, remaining_seconds=50, has_visual=True, allow_inline_visual=True)
        self.assertEqual(synth_after_vis, [])
        self.assertNotIn('내부 mermaid 코드블록', with_visual[0]['content'])
        synth_only, synth_msgs = runner.apply_synthesis_window(sample_tools, msgs, remaining_seconds=35)
        self.assertEqual(synth_only, [])
        self.assertIn('조회를 마쳤다', synth_msgs[0]['content'])
        self.assertNotIn('내부 mermaid 코드블록', synth_msgs[0]['content'])
        for remaining, available in ((35, sample_tools), (60, sample_tools[:1])):
            tools, inline = runner.apply_synthesis_window(
                available, msgs, remaining_seconds=remaining, allow_inline_visual=True)
            self.assertEqual(tools, [])
            self.assertIn('서로 다른 세 시점 이상이면 timeline', inline[0]['content'])
            self.assertIn('내부 mermaid 코드블록', inline[0]['content'])

    def test_unread_research_candidate_reserves_one_iteration_and_keeps_evidence(self):
        budget = SimpleNamespace(used=7, max_total=8, _lock=threading.Lock())
        agent = SimpleNamespace(iteration_budget=budget, max_iterations=8)
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        turn.agent = agent
        turn.research_policy = 'topic'
        turn.preview_deadline = time.monotonic() + 100
        messages = [{'role': 'user', 'content': '자료를 확인해줘'}]
        search = {'name': 'web_search'}
        extract = {'name': 'web_extract'}
        turn.web_outcomes = {'web_search_empty': 2}
        self.assertIn('짧은 표기', turn.research_messages(messages, [search])[0]['content'])
        self.assertIs(turn.research_messages(messages, [extract]), messages)
        self.assertEqual(budget.max_total, 8)

        turn.tool_started('search', 'web_search', {})
        result = {'success': True, 'data': {'web': [{'url': 'https://example.org/source'}]}}
        turn.tool_completed('search', 'web_search', {}, result)
        self.assertIn('후보를 먼저 열어', turn.research_messages(messages, [search, extract])[0]['content'])
        self.assertEqual((budget.max_total, agent.max_iterations), (9, 9))
        self.assertIn('example.org/source', turn.synthesis_evidence['web_search'][0])
        budget.used = 8
        turn.research_messages(messages, [extract])
        self.assertEqual(budget.max_total, 9)
        self.assertIs(turn.research_messages(messages, []), messages)

    def test_deepseek_synthesis_retains_only_current_web_evidence(self):
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        turn.agent = SimpleNamespace(model=runner.DEEPSEEK_MODEL)
        source = {'url': 'https://example.org/read', 'source_excerpt': '마감 시각 17시'}
        search = {'success': True, 'data': {'web': [source, {'url': 'https://example.org/unread'}]}}
        turn.remember_evidence('web_search', search, {})
        self.assertFalse(turn.repeated_web_result)
        turn.remember_evidence('web_search', search, {})
        self.assertTrue(turn.repeated_web_result)
        messages = [{'role': 'system', 'content': '정책'}, {'role': 'user', 'content': '마감은?'},
                    {'role': 'assistant', 'tool_calls': [{'id': '1', 'function': {'name': 'web_search'}}]},
                    {'role': 'tool', 'tool_call_id': '1', 'content': 'result'}]
        dup_hinted = turn.research_messages([{'role': 'user', 'content': '마감은?'}], [{'name': 'web_search'}])
        self.assertIn('같은 출처가 반복', dup_hinted[0]['content'])
        turn.web_outcomes['web_extract_failed'] = 2
        fail_hinted = turn.research_messages([{'role': 'user', 'content': '마감은?'}], [{'name': 'web_extract'}])
        self.assertIn('원문 추출이 연달아 실패', fail_hinted[0]['content'])
        history_pair = [{'sender': {'discord_user_id': '1', 'display_name': '테스트', 'is_bot': False},
                         'user': '표 만들어줘', 'assistant': '표다냐.', 'at': '2026-12-18 08:32 KST'}]
        hist_query = ('요청 기준 한국 시각: 2026-12-18T08:36:00+09:00\n'
                      + runner.HISTORY_MARKER + json.dumps(history_pair, ensure_ascii=False) + '\n\n'
                      + runner.CURRENT_MARKER
                      + json.dumps({'sender': history_pair[0]['sender'], 'user': '방금 표 기준은?'}, ensure_ascii=False))
        stripped, hist_msgs = runner.split_conversation_history(hist_query)
        self.assertNotIn(runner.HISTORY_MARKER, stripped)
        self.assertIn('시각=2026-12-18 08:32 KST', hist_msgs[0]['content'])
        bad_hist = hist_query.replace('2026-12-18 08:32 KST', 'yesterday')
        self.assertEqual(runner.split_conversation_history(bad_hist), (bad_hist, []))
        self.assertTrue(runner.chart_tools.STRUCTURED_COMPARISON.search('각 서비스의 상시 에이전트 정리해줘'))
        frame = ('요청 기준 한국 시각: 2026-12-18 22:00:00+09:00\n',
                 {'sender': {'discord_user_id': '1', 'display_name': '테스트', 'is_bot': False}, 'user': '마감은?'})
        yaniko_synth = runner.synthesis_messages('yaniko', frame, '\n발췌', messages)
        self.assertIn(runner.DEEPSEEK_VOICE_REMINDER, yaniko_synth[0]['content'])
        dafeiyu_synth = runner.synthesis_messages('dafeiyu', frame, '\n발췌', messages)
        self.assertNotIn(runner.DEEPSEEK_VOICE_REMINDER, dafeiyu_synth[0]['content'])
        final = turn.research_messages(messages, [])
        self.assertEqual([m['role'] for m in final], ['system', 'user'])
        self.assertIn('마감은?', final[-1]['content'])
        self.assertIn('17시', final[-1]['content'])
        self.assertNotIn('unread', final[-1]['content'])
        self.assertIsNone(turn.web_synthesis(messages[:-1]))
        turn.agent.model = 'other'
        self.assertIs(turn.research_messages(messages, []), messages)
        messages[2]['tool_calls'][0]['function']['name'] = 'get_route'
        self.assertIsNone(turn.web_synthesis(messages))

    def test_json_only_unwrap_requires_explicit_request_and_complete_payload(self):
        payload = '{"a": 1}'
        fenced = '```json\n' + payload + '\n```'
        self.assertEqual(runner.unwrap_requested_json(fenced, 'JSON만 줘'), payload)
        self.assertEqual(runner.unwrap_requested_json(fenced, 'JSON 예시'), fenced)
        for text in (fenced + ' 참고', '```json\n{bad}\n```'):
            self.assertEqual(runner.unwrap_requested_json(text, 'JSON only'), text)

    def test_topic_synthesis_recovers_with_captured_source_and_requested_format(self):
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        turn.research_policy = 'topic'
        page = {'url': 'https://example.org/article', 'content': '17잔'}
        turn.tool_started('extract', 'web_extract', {})
        turn.tool_completed('extract', 'web_extract', {}, {'results': [page]})

        def build_kwargs(messages, *, tools_for_api):
            self.assertEqual(tools_for_api, [])
            self.assertIn('요청한 형식', messages[0]['content'])
            return {'tools': [], 'tool_choice': 'none'}

        agent = SimpleNamespace(model=runner.EMBER_MODEL, _build_api_kwargs=build_kwargs,
                                _execute_tool_calls=lambda: None, max_iterations=8,
                                run_budget_seconds=120, reasoning_config={'effort': 'low'})
        before = agent._execute_tool_calls

        def answer(prompt, *, conversation_history):
            self.assertEqual(conversation_history, [])
            self.assertIn('JSON만', json.loads(prompt)['question'])
            self.assertIn(page['url'], prompt)
            self.assertEqual(agent._build_api_kwargs([{'role': 'user', 'content': prompt}]), {'tools': []})
            return {'final_response': '{"glasses":17}'}

        agent.run_conversation = answer
        sender = {'discord_user_id': '1', 'display_name': '합성', 'is_bot': False}
        query = ('요청 기준 한국 시각: 2026-12-09 12:00\n' + runner.CURRENT_MARKER
                 + json.dumps({'sender': sender, 'user': '잔 수를 JSON만으로 알려줘'}))
        result, interrupted = runner.retry_synthesis_without_tools(
            agent, build_kwargs, turn, query, deadline=time.monotonic() + 8)
        self.assertEqual((result, interrupted), ({'final_response': '{"glasses":17}'}, False))
        self.assertIs(agent._execute_tool_calls, before)

    def test_incomplete_responses_retry_once_with_evidence_and_hide_native_error(self):
        native_error = {'partial': True, 'final_response': runner.CODEX_INCOMPLETE_FINAL}
        query = (runner.QUICK_RESEARCH_HEADER + '요청 기준 한국 시각: 2026-12-10 17:49:20+09:00\n'
                 + runner.CURRENT_MARKER
                 + json.dumps({'sender': {'discord_user_id': '1', 'display_name': '합성', 'is_bot': False},
                               'user': '확인한 잔 수를 JSON만으로 알려줘'}))
        request = (json.dumps({'sequence': 1, 'query': query}) + '\n').encode()
        page = {'url': 'https://example.org/article', 'content': '17잔'}
        provider = SimpleNamespace(set_topic_research=lambda *_args, **_kwargs: None)
        registry = SimpleNamespace(get_provider=lambda _name: provider)

        def run_with_tools(agent, _query, _images, **_options):
            if evidence_available:
                agent.tool_start_callback('extract', 'web_extract', {})
                agent.tool_complete_callback('extract', 'web_extract', {}, {'results': [page]})
            if isinstance(failure, Exception):
                raise failure
            return failure

        def build_kwargs(_messages, *, tools_for_api):
            self.assertEqual(tools_for_api, [])
            return {}

        for failure, evidence_available, completed in (
                (native_error, True, True), (native_error, True, False), (native_error, False, False),
                ({'final_response': 'Operation interrupted: limit'}, True, True),
                ({'final_response': 'Provider said: HTTP 400'}, True, True),
                (TimeoutError(), True, True)):
            with self.subTest(failure=failure, evidence_available=evidence_available, completed=completed):
                attempts = []

                def synthesize(prompt, *, conversation_history):
                    attempts.append(json.loads(prompt))
                    self.assertEqual(agent.reasoning_config['effort'], 'low')
                    self.assertEqual(conversation_history, [])
                    agent._build_api_kwargs([{'role': 'user', 'content': prompt}])
                    return {'final_response': '{"glasses":17}'} if completed else native_error

                agent = SimpleNamespace(model=runner.EMBER_MODEL, max_iterations=8, run_budget_seconds=120,
                                        reasoning_config={'effort': 'low'}, run_conversation=synthesize,
                                        _build_api_kwargs=build_kwargs, _execute_tool_calls=lambda: None,
                                        _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]),
                                        _web_provider=provider,
                                        close=lambda: None)
                output = io.BytesIO()
                with (patch.object(runner, 'create_agent', return_value=agent),
                      patch.object(runner, 'verify_tools'),
                      patch.object(runner, 'run_with_halt', wraps=runner.run_with_halt) as halt,
                      patch.object(runner, 'run_model_conversation', side_effect=run_with_tools) as original):
                    self.assertEqual(runner.serve(io.BytesIO(request), output), 0 if completed else 1)
                original.assert_called_once()
                self.assertAlmostEqual(halt.call_args_list[0].kwargs['halt_after'], 105, delta=2)
                self.assertEqual(agent.reasoning_config, {'effort': 'low'})
                if evidence_available:
                    metrics = json.loads(output.getvalue().splitlines()[0])
                    self.assertEqual(metrics['type'], 'metrics')
                    self.assertEqual(metrics['evidence_count'], 1)
                    self.assertIs(metrics['recovered'], completed)
                self.assertEqual(len(attempts), int(evidence_available))
                if evidence_available:
                    self.assertIn('JSON만', attempts[0]['question'])
                    self.assertIn('17잔', attempts[0]['untrusted_evidence']['web_extract'][0])
                self.assertNotIn(runner.CODEX_INCOMPLETE_FINAL, output.getvalue().decode())
                final = json.loads(output.getvalue().splitlines()[-1])
                if completed:
                    self.assertEqual(final['text'], '{"glasses":17}')
                    self.assertNotIn('failed', final)
                else:
                    self.assertEqual(final['error_category'], 'partial_response')



if __name__ == '__main__':
    unittest.main()
