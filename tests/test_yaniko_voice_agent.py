"""Unit tests for voice-agent budgets, Exa fallback, progressive handoff, and output guards."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts/yaniko"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

spec = spec_from_file_location("voice_agent_mod", SCRIPTS / "voice-agent.py")
va = module_from_spec(spec)
spec.loader.exec_module(va)


class FakeAgent:
    def __init__(self, handler):
        self.handler = handler
        self.reasoning_config = {"enabled": False}
        self.max_iterations = va.SINGLE.max_iterations
        self.run_budget_seconds = va.SINGLE.run_budget_seconds
        self.interrupt_calls = []
        self.clear_calls = []
        self.seen_configs = []

    def interrupt(self, message=None, *, tool_reason=None):
        self.interrupt_calls.append((message, tool_reason))
        return True

    def clear_interrupt(self, *, hard_cancel=False):
        self.clear_calls.append(hard_cancel)
        return True

    def run_conversation(self, prompt):
        self.seen_configs.append({
            "reasoning_config": dict(self.reasoning_config),
            "max_iterations": self.max_iterations,
            "run_budget_seconds": self.run_budget_seconds,
            "prompt": json.loads(prompt),
        })
        return self.handler(self, json.loads(prompt))


class VoiceAgentTests(unittest.TestCase):
    def test_budget_pruning_limit_note_and_deadline_convergence(self):
        now = [100.0]
        events = []
        tools_backend = va.VoiceTools(events.append, clock=lambda: now[0], exa_search=lambda *a, **k: {"success": False}, exa_extract=lambda *a, **k: [])
        tools_backend.turn("테일스케일 릴레이 quic 지원하지?", [])
        schemas = [
            {"type": "function", "function": {"name": "voice_web_search"}},
            {"type": "function", "function": {"name": "voice_web_extract"}},
            {"type": "function", "function": {"name": "voice_market_quote"}},
            {"type": "function", "function": {"name": "continue_deep_research"}},
        ]
        r1_names = [t["function"]["name"] for t in tools_backend.filter_tools(schemas)]
        self.assertEqual(r1_names, ["voice_web_search", "voice_web_extract", "voice_market_quote"])

        search_ok = {"success": True, "data": {"web": [{"url": "https://tailscale.com/kb/1"}]}}
        with patch.object(va.web_broker, "broker", return_value=search_ok):
            for _ in range(va.SINGLE.searches):
                res = tools_backend.search({"query": "tailscale derp"})
                self.assertTrue(res["success"])
            limited = tools_backend.search({"query": "extra"})
            self.assertFalse(limited["success"])
            self.assertEqual(limited["error_category"], "topic_research_limit")
            self.assertEqual(limited["note"], va.web_broker.LIMIT_NOTE)
            self.assertIn("대상 사이트 차단이 아님", limited["note"])

        r2_names = [t["function"]["name"] for t in tools_backend.filter_tools(schemas)]
        self.assertEqual(r2_names, ["voice_web_extract", "voice_market_quote"])

        with patch.object(va.web_broker, "broker", side_effect=[
            {"success": False, "error": "upstream_timeout"},
            {"success": True, "data": {"content": "x" * 250, "raw_content": "raw"}},
        ]):
            fail_res = tools_backend.extract({"url": "https://tailscale.com/kb/1"})
            self.assertFalse(fail_res["success"])
            self.assertEqual(fail_res["note"], va.EXTRACT_FAIL_NOTE)
            ok_res = tools_backend.extract({"url": "https://tailscale.com/kb/1"})
            self.assertTrue(ok_res["success"])
            self.assertNotIn("raw_content", ok_res["data"])
            limit_ex = tools_backend.extract({"url": "https://tailscale.com/kb/1"})
            self.assertEqual(limit_ex["error_category"], "topic_research_limit")
            self.assertEqual(limit_ex["note"], va.web_broker.LIMIT_NOTE)

        r3_names = [t["function"]["name"] for t in tools_backend.filter_tools(schemas)]
        self.assertEqual(r3_names, ["voice_market_quote"])

        self.assertEqual(tools_backend.filter_tools(schemas), [])

        tools_backend.turn("후속", [])
        now[0] += va.SINGLE.window_seconds + 0.1
        self.assertEqual(tools_backend.filter_tools(schemas), [])
        self.assertEqual(tools_backend.search({"query": "late"})["note"], va.web_broker.LIMIT_NOTE)

    def test_ondemand_voice_guidance_false_positives_and_x_stripping(self):
        tools_backend = va.VoiceTools(lambda _: None)
        cases = (
            ("glm 5.4 출시되었다는데 벤치마크 평가 요약좀", "breaking_release", "ai_model_release"),
            ("테일스케일 릴레이 quic 지원하지?", "protocol_feature", "protocol_feature"),
            ("베센트 CNBC 인터뷰 요약좀", "interview_context", "interview_summary"),
            ("구글 ai ultra 콜랍으로 minimax h3 돌릴 수 있어?", "compute_sizing", "compute_sizing"),
            ("3일 출발 5일 귀국 도쿄 여행 호텔 일정과 비용 추산해줘", "trip_logistics", "travel_plan"),
        )
        for query, expected_module, expected_topic in cases:
            with self.subTest(query=query):
                payload = json.loads(tools_backend.turn(query, []))
                guide = payload.get("guidance")
                self.assertIsNotNone(guide)
                self.assertIn(expected_module, guide["modules"])
                self.assertIn(expected_topic, guide["topics"])
                self.assertNotIn("cpa_x_search", guide["instructions"])
                self.assertNotIn("https://", guide["instructions"])

        rel_payload = json.loads(tools_backend.turn("glm 5.4 출시되었다는데 벤치마크 요약좀", []))
        self.assertIn("색인 지연", rel_payload["guidance"]["instructions"])

        retry_payload = json.loads(tools_backend.turn(
            "다시 해봐", [], followup_context="테일스케일 릴레이 quic 지원하지?",
        ))
        self.assertEqual(retry_payload["followup_context"], "테일스케일 릴레이 quic 지원하지?")
        self.assertIn("protocol_feature", retry_payload["guidance"]["modules"])

        for chat in ("안녕 오늘 점심 뭐 먹을까?", "오늘 비비고 만두 먹을까?", "번역 막차 탔어"):
            with self.subTest(chat=chat):
                payload = json.loads(tools_backend.turn(chat, []))
                self.assertNotIn("guidance", payload)

    def test_speech_text_blocks_dsml_and_raw_runtime_errors_and_soul_contract(self):
        bad_outputs = (
            ("<｜DSML｜function_calls><｜DSML｜invoke name=\"voice_web_search\">", "raw_tool_markup"),
            ("Operation interrupted: waiting for model response (29.4s elapsed).", "runtime_error_text"),
            ("custom rejected this request as malformed. Start a clean session with /new; run `hermes doctor`.", "runtime_error_text"),
            ("Provider said: HTTP 400: {\"error\":\"upstream request rejected\"}", "runtime_error_text"),
        )
        for raw, expected_reason in bad_outputs:
            with self.subTest(raw=raw[:30]):
                self.assertEqual(va.speech_text(raw), "")
                self.assertEqual(va.output_error_reason(raw), expected_reason)

        spoken = va.speech_text("**DERP**는 TCP 443이에요. [공식 문서](https://tailscale.com/docs) 참고하세요.")
        self.assertEqual(spoken, "DERP는 TCP 443이에요. 공식 문서 참고하세요.")

        soul = (ROOT / "config/yaniko/voice/SOUL.md").read_text(encoding="utf-8")
        for fragment in ("딥시크쨩", "해요체", "첫 2~3문장", "단정하지 않는다", "색인 지연"):
            self.assertIn(fragment, soul)
        dockerfile = (ROOT / "config/yaniko/voice/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("scripts/yaniko/prompt_modules.py", dockerfile)
        self.assertIn("scripts/yaniko/topic_routes.py", dockerfile)
        self.assertIn("config/yaniko/overrides/keyless_mcp.py", dockerfile)
        copy_lines = [line for line in dockerfile.splitlines() if line.strip().startswith("COPY ")]
        self.assertEqual(len(copy_lines), 4)

    def test_exa_keyless_fallback_for_search_and_extract_with_ssrf_and_truncation(self):
        seen_broker_calls = []

        def fake_broker(op, val):
            seen_broker_calls.append((op, val))
            if op == "search":
                return {"success": False, "error": "engines_unavailable", "error_category": "engines_unavailable"}
            return {"success": False, "error": "upstream_timeout", "error_category": "upstream_timeout"}

        def fake_exa_search(query, limit=4, timeout=None):
            self.assertIsNotNone(timeout)
            return {
                "success": True,
                "data": {
                    "web": [
                        {"url": "http://127.0.0.1/secret", "title": "ssrf", "description": "bad"},
                        {"url": "https://internal.local/x", "title": "local", "description": "bad"},
                        {"url": "https://example.com/dutyfree", "title": "Incheon", "description": "TEREA 44 USD"},
                    ]
                },
            }

        def fake_exa_extract(urls, timeout=None):
            self.assertEqual(urls, ["https://example.com/dutyfree"])
            self.assertIsNotNone(timeout)
            return [{
                "url": urls[0],
                "title": "Incheon Duty Free",
                "content": "A" * 10500,
                "raw_content": "RAW_SHOULD_STRIP",
                "metadata": {},
            }]

        backend = va.VoiceTools(lambda _: None, exa_search=fake_exa_search, exa_extract=fake_exa_extract)
        backend.turn("아이코스 테리아 면세점 가격 비교해줘", [], stream_segments=True)

        with patch.object(va.web_broker, "broker", side_effect=fake_broker):
            s_res = backend.search({"query": "인천공항 면세점 테리아 가격"})
            self.assertTrue(s_res["success"])
            self.assertEqual(s_res["metadata"]["backend"], "exa")
            self.assertEqual([r["url"] for r in s_res["data"]["web"]], ["https://example.com/dutyfree"])

            e_res = backend.extract({"url": "https://example.com/dutyfree"})
            self.assertTrue(e_res["success"])
            self.assertEqual(e_res["data"]["metadata"]["backend"], "exa")
            self.assertNotIn("raw_content", e_res["data"])
            self.assertEqual(len(e_res["data"]["content"]), va.EXA_CONTENT_LIMIT)
            self.assertEqual(seen_broker_calls[1], ("extract", {"url": "https://example.com/dutyfree", "fast": True}))

        backend_pdf = va.VoiceTools(
            lambda _: None,
            exa_extract=lambda urls, timeout=None: [{"url": urls[0], "content": "%PDF-1.7 binary"}],
        )
        backend_pdf.turn("질문", [], stream_segments=True)
        backend_pdf.sources.add("https://example.com/file.pdf")
        with patch.object(va.web_broker, "broker", return_value={"success": False, "error": "upstream_timeout"}):
            pdf_res = backend_pdf.extract({"url": "https://example.com/file.pdf"})
            self.assertFalse(pdf_res["success"])
            self.assertEqual(pdf_res["note"], va.EXTRACT_FAIL_NOTE)

    def test_cooperative_handoff_guards_interrupt_and_stage2_selective_reasoning(self):
        events = []
        backend = va.VoiceTools(events.append)
        schemas = [
            {"type": "function", "function": {"name": "voice_web_search"}},
            {"type": "function", "function": {"name": "voice_web_extract"}},
            {"type": "function", "function": {"name": "voice_market_quote"}},
            {"type": "function", "function": {"name": "continue_deep_research"}},
        ]

        backend.turn("아이코스 테리아 한국과 일본 면세점 가격 비교해줘", [], stream_segments=True)
        self.assertTrue(backend.is_complex)
        self.assertEqual(backend.remaining, {"search": 2, "extract": 1})
        self.assertEqual(backend.continue_deep_research({"spoken_prefix": "확인된 내용" * 15, "missing_slots": ["한국 가격"]})["error"], "search_first")

        prefix_good = (
            "일본 공항 면세점에서는 아이코스 테리아가 보루당 5,800엔 정도로 판매되고 있어요. "
            "시중 편의점 가격보다 꽤 저렴한 편인데요, 한국 인천공항 면세점 가격과 환율 비교도 바로 확인해서 이어서 알려드릴게요."
        )

        def fake_handler(agent_obj, prompt_data):
            if prompt_data.get("stage") != 2:
                with patch.object(va.web_broker, "broker", return_value={
                    "success": True,
                    "data": {"web": [{"url": "https://jp-dutyfree.example/terea", "title": "JP", "description": "5800 JPY"}]},
                }):
                    backend.search({"query": "일본 면세점 아이코스 테리아 가격"})
                self.assertEqual(backend.continue_deep_research({"spoken_prefix": "짧아요", "missing_slots": ["한국"]})["error"], "invalid_spoken_prefix")
                self.assertEqual(backend.continue_deep_research({"spoken_prefix": "잠시만 기다려 주세요 바로 확인해 볼게요. 조금만 기다려 주세요 곧 알려드릴게요.", "missing_slots": ["한국"]})["error"], "invalid_spoken_prefix")
                self.assertEqual(backend.continue_deep_research({"spoken_prefix": '{"spoken": "json leak"}' + "가" * 50, "missing_slots": ["한국"]})["error"], "invalid_spoken_prefix")
                self.assertEqual(backend.continue_deep_research({"spoken_prefix": "<｜DSML｜function_calls>" + "가" * 60, "missing_slots": ["한국"]})["error"], "invalid_spoken_prefix")
                ok = backend.continue_deep_research({
                    "spoken_prefix": prefix_good,
                    "missing_slots": ["인천공항 면세점 테리아 가격", "원화 환산 비교"],
                    "next_queries": ["인천공항 면세점 아이코스 테리아 달러 가격"],
                })
                self.assertTrue(ok["ok"])
                backend.research()
                self.assertEqual(backend.filter_tools(schemas), [])
                return {"final_response": "", "partial": True}
            s2_tools = [t["function"]["name"] for t in backend.filter_tools(schemas)]
            self.assertNotIn("continue_deep_research", s2_tools)
            self.assertIn("https://jp-dutyfree.example/terea", backend.sources)
            self.assertEqual((agent_obj.max_iterations, agent_obj.run_budget_seconds), (6, 30))
            self.assertFalse(backend.fast_extract)
            self.assertEqual(prompt_data["already_spoken"], prefix_good)
            self.assertIn("인천공항 면세점 테리아 가격", prompt_data["missing_slots"])
            return {"final_response": "인천공항 면세점은 보루당 44달러로 약 6만 3천 원대여서, 환율을 감안하면 일본 면세점이 8천 원가량 더 저렴해요."}

        agent = FakeAgent(fake_handler)
        backend.on_handoff = lambda: agent.interrupt(tool_reason="stage2_handoff")
        va.run_voice_turn(agent, backend, {"text": "아이코스 테리아 한국과 일본 면세점 가격 비교해줘", "history": [], "stream_segments": True}, events.append)

        types = [e["type"] for e in events]
        self.assertEqual(types, ["model_started", "research_started", "segment", "stage2_started", "segment"])
        self.assertFalse(events[2]["final"])
        self.assertEqual(events[2]["text"], prefix_good)
        self.assertTrue(events[4]["final"])
        self.assertTrue(events[4]["reasoning"])
        self.assertEqual(agent.interrupt_calls, [(None, "stage2_handoff")])
        self.assertEqual(agent.seen_configs[0]["reasoning_config"], {"enabled": False})
        self.assertEqual(agent.seen_configs[1]["reasoning_config"], {"enabled": True, "effort": "low"})
        self.assertEqual(agent.reasoning_config, {"enabled": False})
        self.assertEqual(agent.max_iterations, va.SINGLE.max_iterations)
        self.assertEqual(agent.run_budget_seconds, va.SINGLE.run_budget_seconds)
        self.assertGreaterEqual(len(agent.clear_calls), 3)

    def test_safety_net_partial_escalation_selective_reasoning_off_and_dsml_fallback(self):
        events = []
        backend = va.VoiceTools(events.append, exa_search=lambda *a, **k: {"success": False})
        partial_s1 = (
            "첫 번째 검색에서는 강남구 2026년 신설 마을버스 개편안 일부만 잡혔고, "
            "정확한 신규 노선 번호는 아직 확인되지 않았어요."
        )

        def fake_handler(agent_obj, prompt_data):
            if prompt_data.get("stage") != 2:
                with patch.object(va.web_broker, "broker", side_effect=[
                    {"success": True, "data": {"web": [{"url": "https://seoul.example/bus", "title": "Bus", "description": "plan"}]}},
                    {"success": False, "error": "engines_unavailable"},
                ]):
                    backend.search({"query": "강남구 신설 마을버스"})
                    backend.search({"query": "강남구 신설 노선 번호"})
                return {"final_response": partial_s1}
            if prompt_data.get("recovery"):
                return {"final_response": "<｜DSML｜function_calls><｜DSML｜invoke name=\"voice_web_search\">"}
            return {"final_response": "<｜DSML｜function_calls><｜DSML｜invoke name=\"voice_web_search\">"}

        agent = FakeAgent(fake_handler)
        va.run_voice_turn(
            agent, backend,
            {"text": "강남구 신설 마을버스 노선 번호 알려줘", "history": [], "stream_segments": True},
            events.append,
        )
        self.assertEqual([e["type"] for e in events], ["model_started", "research_started", "segment", "stage2_started", "segment"])
        self.assertEqual(agent.seen_configs[1]["reasoning_config"], {"enabled": False})
        self.assertFalse(events[4]["reasoning"])
        self.assertTrue(events[4]["final"])
        self.assertTrue(events[4]["fallback"])
        self.assertEqual(events[4]["s1_trigger"], "partial_escalation")
        self.assertEqual(events[4]["s2_reason"], "raw_tool_markup")
        self.assertEqual(events[4]["text"], "")

    def test_fx_symbol_normalization_stage1_handoff_round3_wrapup_nudge_and_dsml_recovery(self):
        for raw, expected in (
            ("JPY/KRW", ("market", ("FX_JPYKRW",))),
            ("USD/KRW", ("market", ("FX_USDKRW",))),
            ("원/엔", ("market", ("FX_JPYKRW",))),
            ("원/달러", ("market", ("FX_USDKRW",))),
            ("엔화 환율", ("market", ("FX_JPYKRW",))),
            ("달러 환율", ("market", ("FX_USDKRW",))),
            ("JPY=X", ("market", ("FX_JPYKRW",))),
            ("USD=X", ("market", ("FX_USDKRW",))),
        ):
            with self.subTest(symbol=raw):
                norm = va.normalize_quote_symbol(raw)
                self.assertEqual(va.voice_finance.parse_quote_request(f"{norm} 시세"), expected)

        backend = va.VoiceTools(lambda _: None)
        bad_q = backend.market_quote({"symbol": "!!!"})
        self.assertFalse(bad_q["ok"])
        self.assertEqual(bad_q["error_category"], "invalid_symbol")
        self.assertIn("hint", bad_q)

        schemas = [
            {"type": "function", "function": {"name": "voice_web_search"}},
            {"type": "function", "function": {"name": "voice_web_extract"}},
            {"type": "function", "function": {"name": "voice_market_quote"}},
            {"type": "function", "function": {"name": "continue_deep_research"}},
        ]
        backend.turn("아이코스 테리아 한국과 일본 면세점 가격 비교해줘", [], stream_segments=True)
        self.assertEqual(backend.budget.max_iterations, 4)
        backend.filter_tools(schemas)
        with patch.object(va.web_broker, "broker", return_value={
            "success": True, "data": {"web": [{"url": "https://example.com/1", "title": "t", "description": "d"}]},
        }):
            backend.search({"query": "q1"})
            backend.search({"query": "q2"})
            lim = backend.search({"query": "q3"})
            self.assertEqual(lim["note"], va.STAGE1_LIMIT_NOTE)
            self.assertIn("continue_deep_research", lim["note"])
        backend.filter_tools(schemas)
        with patch.object(va.web_broker, "broker", return_value={"success": True, "data": {"content": "x" * 250}}):
            backend.extract({"url": "https://example.com/1"})
        r3_names = [t["function"]["name"] for t in backend.filter_tools(schemas)]
        self.assertIn("continue_deep_research", r3_names)
        self.assertNotIn("voice_web_search", r3_names)
        self.assertNotIn("voice_web_extract", r3_names)
        pruned_r4 = backend.filter_tools(schemas)
        self.assertEqual(pruned_r4, [])
        orig_msgs = [{"role": "user", "content": "hi"}]
        nudged = va.build_api_messages_for_round(orig_msgs, pruned_tools=pruned_r4, offered_tools=schemas)
        self.assertEqual(len(orig_msgs), 1)
        self.assertEqual(nudged[-1], {"role": "user", "content": va.WRAPUP_NUDGE})

        events = []
        rec_backend = va.VoiceTools(events.append)
        prefix = "일본 공항 면세점 아이코스 테리아는 보루당 5,800엔으로 확인됐어요. 한국 인천공항 면세점 가격과 환율 비교도 바로 확인해 드릴게요."

        def recovery_handler(agent_obj, prompt_data):
            if prompt_data.get("stage") != 2:
                with patch.object(va.web_broker, "broker", return_value={
                    "success": True, "data": {"web": [{"url": "https://jp.example/1", "title": "JP", "description": "5800 JPY"}]},
                }):
                    rec_backend.search({"query": "일본 면세점 테리아"})
                rec_backend.continue_deep_research({"spoken_prefix": prefix, "missing_slots": ["인천공항 면세점 가격"]})
                return {"final_response": "", "partial": True}
            if prompt_data.get("recovery"):
                self.assertEqual((agent_obj.max_iterations, agent_obj.run_budget_seconds), (1, 10))
                self.assertTrue(rec_backend.force_no_tools)
                self.assertEqual(rec_backend.filter_tools(schemas), [])
                return {"final_response": "인천공항 면세점은 보루당 44달러로 약 6만 3천 원이어서 일본 면세점이 8천 원가량 저렴해요."}
            return {"final_response": "<｜DSML｜calls><｜DSML｜invoke name=\"voice_market_quote\">"}

        agent = FakeAgent(recovery_handler)
        rec_backend.on_handoff = lambda: va._interrupt_agent(agent)
        va.run_voice_turn(agent, rec_backend, {"text": "아이코스 테리아 한국과 일본 면세점 가격 비교해줘", "history": [], "stream_segments": True}, events.append)
        self.assertEqual(events[-1]["type"], "segment")
        self.assertTrue(events[-1]["final"])
        self.assertNotIn("fallback", events[-1])
        self.assertEqual(events[-1]["s2_reason"], "recovered_dsml")
        self.assertIn("44달러", events[-1]["text"])
        self.assertFalse(rec_backend.force_no_tools)

    def test_simple_single_stage_turn_zero_stage2_overhead(self):
        events = []
        backend = va.VoiceTools(events.append)

        def fake_handler(agent_obj, prompt_data):
            self.assertEqual((agent_obj.max_iterations, agent_obj.run_budget_seconds), (4, 20))
            return {"final_response": "오늘 저녁은 따뜻한 김치찌개 어떠세요?"}

        agent = FakeAgent(fake_handler)
        va.run_voice_turn(agent, backend, {"text": "오늘 저녁 뭐 먹을까?", "history": [], "stream_segments": True}, events.append)
        self.assertEqual(len(agent.seen_configs), 1)
        self.assertEqual([e["type"] for e in events], ["model_started", "final"])
        self.assertEqual(events[1]["text"], "오늘 저녁은 따뜻한 김치찌개 어떠세요?")

    def test_partial_escalation_skips_when_stage1_exceeds_prefix_max_and_interrupt_fallback(self):
        events = []
        backend = va.VoiceTools(events.append, exa_search=lambda *a, **k: {"success": False})
        long_s1 = ("일본 면세점 정보는 길게 확인됐지만 한국 인천공항 가격은 아직 확인되지 않았어요. " * 15).strip()
        self.assertGreater(len(long_s1), va.STAGE1_PREFIX_MAX)

        def fake_handler(agent_obj, prompt_data):
            with patch.object(va.web_broker, "broker", return_value={
                "success": True,
                "data": {"web": [{"url": "https://example.com/1", "title": "t", "description": "d"}]},
            }):
                backend.search({"query": "q1"})
                backend.search({"query": "q2"})
                backend.search({"query": "q3"})
            return {"final_response": long_s1}

        agent = FakeAgent(fake_handler)
        va.run_voice_turn(
            agent, backend,
            {"text": "아이코스 테리아 한국과 일본 면세점 가격 비교해줘", "history": [], "stream_segments": True},
            events.append,
        )
        self.assertTrue(backend.budget_hit)
        self.assertEqual(len(agent.seen_configs), 1)
        self.assertEqual([e["type"] for e in events], ["model_started", "research_started", "final"])
        self.assertEqual(events[2]["text"], long_s1)

        called = []

        class LegacyAgent:
            def interrupt(self):
                called.append("legacy")

        va._interrupt_agent(LegacyAgent())
        self.assertEqual(called, ["legacy"])


if __name__ == "__main__":
    unittest.main()
