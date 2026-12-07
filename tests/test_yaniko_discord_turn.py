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
        query = runner.research_query(runner.QUICK_RESEARCH_HEADER + body, 'deepseek-flash')
        self.assertTrue(query.startswith(runner.TOPIC_RESEARCH_HEADER))
        self.assertIn('외부 근거가 필요한 경우에만', query)
        self.assertTrue(query.endswith(body))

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
        parser = SimpleNamespace(parse_reasoning_effort=lambda effort: {'enabled': True, 'effort': effort})
        with patch.dict(sys.modules, hermes_constants=parser):
            cases = (
                ('deepseek', 'low', 'medium', 'high', 'medium'),
                ('sol', 'medium', 'high', 'high', 'medium'),
                ('opus', 'low', 'medium', 'medium', 'medium'),
                ('muse', 'low', 'medium', 'medium', 'medium'),
                ('sol-ultrafast', 'low', 'low', 'low', 'low'),
                ('neon', 'low', 'low', 'low', 'low'),
            )
            for profile, default, complex_expected, travel_expected, coverage_expected in cases:
                with self.subTest(profile=profile):
                    baseline = parser.parse_reasoning_effort(default)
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
        self.assertEqual((agent.max_iterations, agent.run_budget_seconds), (8, 120))
        topic_budget = SimpleNamespace(used=6, max_total=8, _lock=threading.Lock())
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


if __name__ == '__main__':
    unittest.main()
