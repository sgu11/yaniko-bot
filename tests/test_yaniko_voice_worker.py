"""Voice socket lifecycle, progressive streaming, barge-in, and privacy checks."""
import asyncio
import contextlib
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

source = Path(__file__).resolve().parents[1] / "scripts/yaniko/voice-worker.py"
spec = spec_from_file_location("voice_worker", source)
voice = module_from_spec(spec)
spec.loader.exec_module(voice)


class FakeStreamWriter:
    def __init__(self):
        self.lines = []

    def write(self, data):
        self.lines.append(data)

    async def drain(self):
        pass


class FakeResidentProc:
    def __init__(self, events):
        self.returncode = None
        self.stdin = FakeStreamWriter()
        self._events = asyncio.Queue()
        for ev in events:
            self._events.put_nowait(ev)
        self.stdout = self
        self.killed = False

    async def readline(self):
        item = await self._events.get()
        if isinstance(item, float):
            await asyncio.sleep(item)
            return await self.readline()
        if item is None:
            return b""
        return (json.dumps(item, ensure_ascii=False) + "\n").encode()

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        return self.returncode


class VoiceSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "worker.sock")
        self.worker = voice.VoiceWorker()
        self.worker.resident.close = AsyncMock()
        self.server = await asyncio.start_unix_server(self.worker.handle, self.path)
        self.addAsyncCleanup(self.stop_server)

    async def stop_server(self):
        self.server.close()
        await self.server.wait_closed()

    async def request(self, device, text="질문", *, turn_id="3" * 32, extra=None):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        payload = {"turn_id": turn_id, "device": device, "text": text}
        if extra:
            payload.update(extra)
        await voice.send(writer, payload)
        return reader, writer

    async def test_valid_accepts_stream_segments_bool_and_rejects_invalid(self):
        base = {"turn_id": "1" * 32, "device": "a" * 32, "text": "안녕"}
        self.assertTrue(voice.VoiceWorker.valid(base))
        self.assertTrue(voice.VoiceWorker.valid({**base, "intro_events": True}))
        self.assertTrue(voice.VoiceWorker.valid({**base, "stream_segments": True}))
        self.assertTrue(voice.VoiceWorker.valid({**base, "stream_segments": False, "intro_events": True}))
        self.assertFalse(voice.VoiceWorker.valid({**base, "stream_segments": "true"}))
        self.assertFalse(voice.VoiceWorker.valid({**base, "stream_segments": 1}))
        self.assertFalse(voice.VoiceWorker.valid({**base, "unknown": True}))

    async def test_disconnect_releases_the_slot_without_storing_the_turn(self):
        started = asyncio.Event()

        async def run(*_):
            started.set()
            await asyncio.Future()

        self.worker.resident.run = run
        stream, writer = await self.request("a" * 32)
        self.assertEqual(json.loads(await stream.readline()), {"type": "accepted"})
        await asyncio.wait_for(started.wait(), 1)
        writer.close()
        await writer.wait_closed()
        async with asyncio.timeout(1):
            while self.worker.active:
                await asyncio.sleep(0.01)
        self.worker.resident.close.assert_awaited_once()
        self.assertEqual(self.worker.history, {})
        self.assertEqual(self.worker.route_context, {})

    async def test_history_is_bounded_to_the_requesting_device(self):
        self.worker.resident.run = AsyncMock(return_value={"type": "final", "text": "딥시크쨩이에요."})
        for device in ("a", "b", "a"):
            stream, _ = await self.request(device * 32)
            self.assertEqual(json.loads(await stream.readline())["type"], "accepted")
            self.assertEqual(json.loads(await stream.readline())["type"], "final")
        first, second, followup = [call.args[0]["history"] for call in self.worker.resident.run.call_args_list]
        self.assertEqual(first, [])
        self.assertEqual(second, [])
        self.assertEqual(followup, [{"user": "질문", "assistant": "딥시크쨩이에요."}])

    async def test_failed_and_completed_turns_inherit_followup_context(self):
        now = [100.0]
        self.worker.clock = lambda: now[0]
        orig = "3일 출발 6일 귀국 도쿄 여행 일정과 비용 추산해줘"
        responses = iter([
            {"type": "error", "reason": "empty_answer"},
            {"type": "final", "text": "일정을 정리해 봤어요."},
            {"type": "final", "text": "렌터카 일정이에요."},
            {"type": "final", "text": "다른 기기예요."},
            {"type": "final", "text": "만료 뒤 새 요청이에요."},
        ])
        self.worker.resident.run = AsyncMock(side_effect=lambda *_: next(responses))

        s1, _ = await self.request("a" * 32, orig, turn_id="1" * 32)
        self.assertEqual(json.loads(await s1.readline())["type"], "accepted")
        self.assertEqual(json.loads(await s1.readline()), {"type": "error", "reason": "model_failed"})
        self.assertEqual(self.worker.history, {})

        now[0] += 30
        s2, _ = await self.request("a" * 32, "다시 해봐", turn_id="2" * 32)
        self.assertEqual(json.loads(await s2.readline())["type"], "accepted")
        self.assertEqual(json.loads(await s2.readline())["type"], "final")
        retry_payload = self.worker.resident.run.call_args_list[1].args[0]
        self.assertEqual(retry_payload.get("followup_context"), orig)
        self.assertEqual(retry_payload["history"], [])

        now[0] += 30
        s3, _ = await self.request("a" * 32, "5일 귀국으로 2박 3일에 렌터카 사용하는 경우는?", turn_id="4" * 32)
        self.assertEqual(json.loads(await s3.readline())["type"], "accepted")
        self.assertEqual(json.loads(await s3.readline())["type"], "final")
        var_payload = self.worker.resident.run.call_args_list[2].args[0]
        self.assertEqual(var_payload.get("followup_context"), orig)

        s4, _ = await self.request("b" * 32, "다시 해봐", turn_id="5" * 32)
        self.assertEqual(json.loads(await s4.readline())["type"], "accepted")
        self.assertEqual(json.loads(await s4.readline())["type"], "final")
        other_payload = self.worker.resident.run.call_args_list[3].args[0]
        self.assertNotIn("followup_context", other_payload)

        now[0] += voice.ROUTE_CONTEXT_TTL + 1
        s5, _ = await self.request("a" * 32, "다시 해봐", turn_id="6" * 32)
        self.assertEqual(json.loads(await s5.readline())["type"], "accepted")
        self.assertEqual(json.loads(await s5.readline())["type"], "final")
        expired_payload = self.worker.resident.run.call_args_list[4].args[0]
        self.assertNotIn("followup_context", expired_payload)

    async def test_progressive_streaming_protocol_history_merge_and_opaque_logs(self):
        seg1 = "일본 면세점 테리아는 5,800엔이에요. 한국 인천공항 가격도 마저 확인해 볼게요."
        seg2 = "인천공항 면세점은 44달러로 일본이 약 8천 원 저렴해요."
        proc = FakeResidentProc([
            {"type": "model_started"},
            {"type": "research_started"},
            {"type": "segment", "seq": 1, "text": seg1, "final": False, "stage2_pending": True},
            {"type": "stage2_started", "seq": 2, "reason": "model_handoff"},
            {"type": "research_started"},
            {"type": "model_started"},
            {"type": "segment", "seq": 2, "text": seg2, "final": True, "tools": ["search", "quote"], "reasoning": True, "s1_trigger": "model_handoff", "s2_reason": "ok"},
        ])
        self.worker.resident.proc = proc

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            stream, _ = await self.request(
                "c" * 32,
                "아이코스 테리아 한국과 일본 면세점 가격 비교해줘",
                turn_id="9" * 32,
                extra={"intro_events": True, "stream_segments": True},
            )
            received = []
            while True:
                line = await asyncio.wait_for(stream.readline(), 2)
                if not line:
                    break
                received.append(json.loads(line))

        self.assertEqual(received, [
            {"type": "accepted"},
            {"type": "model_started"},
            {"type": "research_started"},
            {"type": "segment", "seq": 1, "text": seg1, "final": False, "stage2_pending": True},
            {"type": "stage2_started", "seq": 2},
            {"type": "segment", "seq": 2, "text": seg2, "final": True},
        ])
        self.assertEqual(list(self.worker.history["c" * 32]), [{
            "user": "아이코스 테리아 한국과 일본 면세점 가격 비교해줘",
            "assistant": f"{seg1} {seg2}",
        }])
        self.assertFalse(self.worker.route_context["c" * 32]["failed"])
        self.assertIsNone(self.worker.active)
        logs = buf.getvalue()
        self.assertIn("mode=progressive", logs)
        self.assertIn("reasoning=1", logs)
        self.assertIn("fallback=0", logs)
        self.assertIn("s1_trigger=model_handoff", logs)
        self.assertIn("s2_reason=ok", logs)
        self.assertNotIn("아이코스", logs)
        self.assertNotIn("5,800엔", logs)
        self.assertNotIn("44달러", logs)
        self.assertEqual(voice._opaque_enum("https://leak.example", voice.OPAQUE_S2_REASONS), "unknown")

    async def test_progressive_stage2_timeout_sends_terminal_fallback_and_reaps(self):
        seg1 = "일본 면세점 테리아는 5,800엔이에요. 인천공항 가격도 마저 찾아볼게요."
        proc = FakeResidentProc([
            {"type": "segment", "seq": 1, "text": seg1, "final": False, "stage2_pending": True},
            {"type": "stage2_started", "seq": 2, "reason": "model_handoff"},
            5.0,
        ])
        self.worker.resident.proc = proc
        orig_s2_timeout = voice.STAGE2_TIMEOUT
        voice.STAGE2_TIMEOUT = 0.08
        self.addCleanup(setattr, voice, "STAGE2_TIMEOUT", orig_s2_timeout)

        stream, _ = await self.request("d" * 32, "면세점 가격 비교", turn_id="8" * 32, extra={"stream_segments": True})
        received = []
        while True:
            line = await asyncio.wait_for(stream.readline(), 2)
            if not line:
                break
            received.append(json.loads(line))

        self.assertEqual([m["type"] for m in received], ["accepted", "segment", "stage2_started", "segment"])
        self.assertTrue(received[-1]["final"])
        self.assertTrue(received[-1]["fallback"])
        self.assertEqual(received[-1]["text"], voice.STAGE2_TIMEOUT_CLOSURE)
        self.assertEqual(list(self.worker.history["d" * 32]), [{"user": "면세점 가격 비교", "assistant": seg1}])
        self.assertTrue(self.worker.route_context["d" * 32]["failed"])
        self.worker.resident.close.assert_awaited_once()
        self.assertIsNone(self.worker.active)

    async def test_progressive_barge_in_mid_stage2_reaps_without_history_pollution(self):
        seg1 = "일본 면세점 테리아는 5,800엔이에요. 한국 가격도 확인해 볼게요."
        proc = FakeResidentProc([
            {"type": "segment", "seq": 1, "text": seg1, "final": False, "stage2_pending": True},
            {"type": "stage2_started", "seq": 2, "reason": "model_handoff"},
            5.0,
        ])
        self.worker.resident.proc = proc

        stream, writer = await self.request("e" * 32, "면세점 가격 비교", turn_id="7" * 32, extra={"stream_segments": True})
        self.assertEqual(json.loads(await stream.readline()), {"type": "accepted"})
        self.assertEqual(json.loads(await stream.readline())["type"], "segment")
        self.assertEqual(json.loads(await stream.readline()), {"type": "stage2_started", "seq": 2})

        writer.close()
        await writer.wait_closed()
        async with asyncio.timeout(1):
            while self.worker.active:
                await asyncio.sleep(0.01)

        self.worker.resident.close.assert_awaited_once()
        self.assertEqual(self.worker.history, {})
        self.assertEqual(self.worker.route_context, {})


if __name__ == "__main__":
    unittest.main()
