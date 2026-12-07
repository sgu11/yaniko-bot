"""Bounded socket service supervising one native Hermes voice resident."""
import asyncio
from collections import OrderedDict, deque
import contextlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import topic_routes

SOCKET = Path("/run/hermes-voice/worker.sock")
AGENT = Path(__file__).with_name("voice-agent.py")
WIRE_LIMIT = 16 * 1024
STARTUP_TIMEOUT = 12
TURN_TIMEOUT = 40
STAGE1_TIMEOUT = 22
STAGE2_TIMEOUT = 32
MAX_PROGRESSIVE_TIMEOUT = 56
ROUTE_CONTEXT_TTL = 900
ID = re.compile(r"[0-9a-f]{32}\Z")
STAGE2_TIMEOUT_CLOSURE = (
    "추가 확인이 지연돼서 여기까지 확인된 내용만 먼저 전해드렸어요. "
    "필요하시면 다시 물어봐 주세요."
)
OPAQUE_S1_TRIGGERS = frozenset({"model_handoff", "partial_escalation", "single"})
OPAQUE_S2_REASONS = frozenset({
    "ok", "recovered_dsml", "raw_tool_markup", "runtime_error_text",
    "empty_answer", "failed", "partial", "exception", "timeout", "invalid_segment",
})


def _opaque_enum(value, allowed, default="unknown"):
    return value if isinstance(value, str) and value in allowed else default


async def send(writer, event):
    writer.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")
    await writer.drain()


class Resident:
    def __init__(self, *, clock=time.monotonic):
        self.proc = None
        self.clock = clock
        self._active_stage1_text = None
        self._active_stage2_reason = None

    async def event(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise EOFError()
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("event")
        return value

    async def start(self):
        if self.proc is not None and self.proc.returncode is None:
            return
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", AGENT, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=WIRE_LIMIT,
        )
        event = await asyncio.wait_for(self.event(), STARTUP_TIMEOUT)
        if event.get("type") != "ready":
            print(f"voice_init={event.get('reason', 'invalid_ready')}", flush=True)
            raise RuntimeError("resident_init")
        print(f"voice_ready model={event['model']} tools={','.join(event['tools'])}", flush=True)

    async def run(self, payload, writer):
        await self.start()
        await send(self.proc.stdin, payload)
        reported = False
        stream_segments = bool(payload.get("stream_segments"))
        t0 = self.clock()
        deadline = t0 + (STAGE1_TIMEOUT if stream_segments else TURN_TIMEOUT)
        stage1_text = None
        stage1_ms = 0
        stage2_reason = None
        self._active_stage1_text = None
        self._active_stage2_reason = None
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                if stage1_text is not None:
                    return {
                        "type": "progressive_timeout",
                        "stage1_text": stage1_text,
                        "stage2_reason": stage2_reason,
                        "s1_ms": stage1_ms,
                        "s2_ms": max(0, int((self.clock() - t0) * 1000) - stage1_ms),
                    }
                raise TimeoutError()
            try:
                event = await asyncio.wait_for(self.event(), remaining)
            except (TimeoutError, EOFError, ValueError):
                if stage1_text is not None:
                    return {
                        "type": "progressive_timeout",
                        "stage1_text": stage1_text,
                        "stage2_reason": stage2_reason,
                        "s1_ms": stage1_ms,
                        "s2_ms": max(0, int((self.clock() - t0) * 1000) - stage1_ms),
                    }
                raise
            kind = event.get("type")
            if kind == "model_started":
                if payload.get("intro_events") and stage1_text is None:
                    await send(writer, {"type": "model_started"})
                continue
            if kind == "research_started":
                if not reported and stage1_text is None:
                    await send(writer, {"type": "research_started"})
                    reported = True
                continue
            if kind == "segment" and stream_segments:
                text = event.get("text")
                is_final = event.get("final") is True
                if not is_final:
                    if stage1_text is not None or not isinstance(text, str) or not 0 < len(text) <= 600:
                        continue
                    stage1_text = text
                    self._active_stage1_text = text
                    now = self.clock()
                    stage1_ms = max(0, int((now - t0) * 1000))
                    deadline = min(t0 + MAX_PROGRESSIVE_TIMEOUT, now + STAGE2_TIMEOUT)
                    out = {"type": "segment", "seq": 1, "text": text, "final": False}
                    if event.get("stage2_pending"):
                        out["stage2_pending"] = True
                    await send(writer, out)
                    continue
                if stage1_text is not None and isinstance(text, str) and len(text) <= 1200:
                    s2_ms = max(0, int((self.clock() - t0) * 1000) - stage1_ms)
                    return {
                        "type": "progressive_done",
                        "stage1_text": stage1_text,
                        "stage2_text": text,
                        "fallback": bool(event.get("fallback")),
                        "tools": event.get("tools", ()),
                        "reasoning": bool(event.get("reasoning")),
                        "s1_trigger": event.get("s1_trigger") or stage2_reason,
                        "s2_reason": event.get("s2_reason") or ("empty_answer" if event.get("fallback") else "ok"),
                        "s1_ms": stage1_ms,
                        "s2_ms": s2_ms,
                    }
                if stage1_text is not None:
                    return {
                        "type": "progressive_timeout",
                        "stage1_text": stage1_text,
                        "stage2_reason": stage2_reason,
                        "s1_ms": stage1_ms,
                        "s2_ms": max(0, int((self.clock() - t0) * 1000) - stage1_ms),
                    }
                return {"type": "error", "reason": "invalid_segment"}
            if kind == "stage2_started" and stream_segments and stage1_text is not None:
                stage2_reason = event.get("reason")
                self._active_stage2_reason = stage2_reason
                await send(writer, {"type": "stage2_started", "seq": 2})
                continue
            if stage1_text is not None:
                return {
                    "type": "progressive_timeout",
                    "stage1_text": stage1_text,
                    "stage2_reason": stage2_reason,
                    "s1_ms": stage1_ms,
                    "s2_ms": max(0, int((self.clock() - t0) * 1000) - stage1_ms),
                }
            return event

    async def close(self):
        self._active_stage1_text = None
        self._active_stage2_reason = None
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


class VoiceWorker:
    def __init__(self, *, clock=time.monotonic):
        self.resident = Resident(clock=clock)
        self.clock = clock
        self.history = OrderedDict()
        self.route_context = OrderedDict()
        self.active = None

    def _followup_context(self, device, text):
        entry = self.route_context.get(device)
        if entry is None:
            return ""
        if self.clock() - entry["ts"] >= ROUTE_CONTEXT_TTL:
            self.route_context.pop(device, None)
            return ""
        if topic_routes.classify(text):
            return ""
        if (topic_routes.is_retry_request(text)
                or topic_routes.is_route_followup(text)
                or (entry.get("failed") and len(text.strip()) <= 80)):
            return entry["text"]
        return ""

    def _remember_route(self, device, text, *, followup_context="", failed=False):
        stored = followup_context if (followup_context and topic_routes.is_retry_request(text)) else text
        self.route_context[device] = {"text": stored[:1200], "ts": self.clock(), "failed": bool(failed)}
        self.route_context.move_to_end(device)
        while len(self.route_context) > 32:
            self.route_context.popitem(last=False)

    def _store_history(self, device, user_text, assistant_text):
        turns = self.history.setdefault(device, deque(maxlen=3))
        turns.append({"user": user_text, "assistant": assistant_text[:1600]})
        self.history.move_to_end(device)
        if len(self.history) > 32:
            self.history.popitem(last=False)

    @staticmethod
    def valid(data):
        fields = {"turn_id", "device", "text"}
        if not isinstance(data, dict):
            return False
        keys = set(data)
        if not (fields <= keys <= (fields | {"intro_events", "stream_segments"})):
            return False
        if "intro_events" in data and data["intro_events"] is not True:
            return False
        if "stream_segments" in data and type(data["stream_segments"]) is not bool:
            return False
        return (all(isinstance(data[key], str) and ID.fullmatch(data[key]) for key in ("turn_id", "device"))
                and isinstance(data["text"], str) and 0 < len(data["text"].strip()) <= 1200
                and len(data["text"]) <= 1200
                and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in data["text"]))

    async def handle(self, reader, writer):
        admitted = False
        op = watch = None
        device = None
        request_text = ""
        followup_context = ""
        try:
            data = json.loads(await asyncio.wait_for(reader.readline(), 2))
            if data == {"type": "health"}:
                await send(writer, {"type": "ready"})
                return
            if not self.valid(data):
                await send(writer, {"type": "error", "reason": "invalid_request"})
                return
            if self.active is not None:
                await send(writer, {"type": "error", "reason": "busy"})
                return
            self.active = data["turn_id"]
            device = data["device"]
            request_text = data["text"]
            admitted = True
            await send(writer, {"type": "accepted"})
            history = self.history.get(device, ())
            payload = {"text": request_text, "history": list(history)}
            followup_context = self._followup_context(device, request_text)
            if followup_context:
                payload["followup_context"] = followup_context
            if data.get("intro_events"):
                payload["intro_events"] = True
            if data.get("stream_segments"):
                payload["stream_segments"] = True
            timeout = (MAX_PROGRESSIVE_TIMEOUT + 2) if payload.get("stream_segments") else TURN_TIMEOUT
            op = asyncio.create_task(self.resident.run(payload, writer))
            watch = asyncio.create_task(reader.read(1))
            done, _ = await asyncio.wait((op, watch), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                print(f"voice_cancelled turn={self.active}", flush=True)
                return
            if op not in done:
                self._remember_route(device, request_text, followup_context=followup_context, failed=True)
                if getattr(self.resident, "_active_stage1_text", None) is not None:
                    seg1 = self.resident._active_stage1_text
                    closure = (
                        STAGE2_TIMEOUT_CLOSURE
                        if getattr(self.resident, "_active_stage2_reason", None) == "model_handoff"
                        else ""
                    )
                    await send(writer, {"type": "segment", "seq": 2, "text": closure, "final": True, "fallback": True})
                    self._store_history(device, request_text, seg1)
                    print(
                        f"voice_final turn={self.active} mode=progressive s1_ms=0 s2_ms=0 "
                        f"tools=none route=model reasoning=0 fallback=1 "
                        f"s1_trigger={_opaque_enum(getattr(self.resident, '_active_stage2_reason', None), OPAQUE_S1_TRIGGERS)} "
                        f"s2_reason=timeout",
                        flush=True,
                    )
                else:
                    with contextlib.suppress(OSError):
                        await send(writer, {"type": "error", "reason": "timeout"})
                return
            result = op.result()
            rtype = result.get("type")
            if rtype == "progressive_done":
                seg1 = result["stage1_text"]
                seg2 = result["stage2_text"]
                fallback = bool(result.get("fallback"))
                out = {"type": "segment", "seq": 2, "text": seg2, "final": True}
                if fallback:
                    out["fallback"] = True
                await send(writer, out)
                combined = seg1 if fallback else f"{seg1} {seg2}".strip()
                self._store_history(device, request_text, combined)
                self._remember_route(device, request_text, followup_context=followup_context, failed=fallback)
                tools = ",".join(name for name in result.get("tools", ()) if name in {"search", "extract", "quote", "weather"})
                s1_trigger = _opaque_enum(result.get("s1_trigger"), OPAQUE_S1_TRIGGERS)
                s2_reason = _opaque_enum(result.get("s2_reason"), OPAQUE_S2_REASONS)
                print(
                    f"voice_final turn={self.active} mode=progressive s1_ms={result.get('s1_ms', 0)} "
                    f"s2_ms={result.get('s2_ms', 0)} tools={tools or 'none'} route=model "
                    f"reasoning={int(bool(result.get('reasoning')))} fallback={int(fallback)} "
                    f"s1_trigger={s1_trigger} s2_reason={s2_reason}",
                    flush=True,
                )
                admitted = False
                self.active = None
                return
            if rtype == "progressive_timeout":
                seg1 = result["stage1_text"]
                closure = STAGE2_TIMEOUT_CLOSURE if result.get("stage2_reason") == "model_handoff" else ""
                await send(writer, {"type": "segment", "seq": 2, "text": closure, "final": True, "fallback": True})
                self._store_history(device, request_text, seg1)
                self._remember_route(device, request_text, followup_context=followup_context, failed=True)
                s1_trigger = _opaque_enum(result.get("stage2_reason"), OPAQUE_S1_TRIGGERS)
                print(
                    f"voice_final turn={self.active} mode=progressive s1_ms={result.get('s1_ms', 0)} "
                    f"s2_ms={result.get('s2_ms', 0)} tools=none route=model reasoning=0 fallback=1 "
                    f"s1_trigger={s1_trigger} s2_reason=timeout",
                    flush=True,
                )
                return

            text = result.get("text")
            if rtype != "final" or not isinstance(text, str) or not 0 < len(text) <= 1600:
                self._remember_route(device, request_text, followup_context=followup_context, failed=True)
                if rtype == "error":
                    print(f"voice_failed reason={result.get('reason', 'model')}", flush=True)
                await send(writer, {"type": "error", "reason": "model_failed"})
                return
            await send(writer, {"type": "final", "text": text})
            self._remember_route(device, request_text, followup_context=followup_context, failed=False)
            self._store_history(device, request_text, text)
            tools = ",".join(name for name in result.get("tools", ()) if name in {"search", "extract", "quote", "weather"})
            route = result.get("route")
            if route not in ("finance_script", "weather_direct"):
                route = "model"
            print(f"voice_final turn={self.active} tools={tools or 'none'} route={route}", flush=True)
            admitted = False
            self.active = None
        except TimeoutError:
            if admitted:
                if device is not None:
                    self._remember_route(device, request_text, followup_context=followup_context, failed=True)
                with contextlib.suppress(OSError):
                    await send(writer, {"type": "error", "reason": "timeout"})
        except (OSError, ValueError, EOFError, RuntimeError) as error:
            if admitted:
                if device is not None:
                    self._remember_route(device, request_text, followup_context=followup_context, failed=True)
                print(f"voice_failed reason={type(error).__name__}", flush=True)
                with contextlib.suppress(OSError):
                    await send(writer, {"type": "error", "reason": "unavailable"})
        finally:
            pending = [task for task in (op, watch) if task is not None]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if admitted:
                try:
                    await self.resident.close()
                finally:
                    self.active = None
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def main():
    worker = VoiceWorker()
    try:
        await worker.resident.start()
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISSOCK(SOCKET.lstat().st_mode):
                raise RuntimeError("socket_path")
            SOCKET.unlink()
        server = await asyncio.start_unix_server(worker.handle, SOCKET, limit=WIRE_LIMIT)
        os.chmod(SOCKET, 0o660)
        async with server:
            await server.serve_forever()
    finally:
        await worker.resident.close()


if __name__ == "__main__":
    asyncio.run(main())
