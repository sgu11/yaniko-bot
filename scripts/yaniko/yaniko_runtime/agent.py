"""Yaniko-specific agent loop tailored to the Discord and voice runners."""
from __future__ import annotations

import concurrent.futures
import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .tools import ToolLoopGuardrail, ToolRegistry
from .wire import (
    build_chat_completions_payload,
    build_responses_payload,
    send_request,
)

_VALID_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
_SERIAL_ONLY_TOOLS = frozenset({
    "memory", "generate_image", "continue_deep_research",
    "render_chart", "render_pele", "render_table", "render_map",
})


class IterationBudget:
    def __init__(self, max_total: int = 8) -> None:
        self.max_total = int(max_total)
        self.used = 0
        self._lock = threading.Lock()

    def consume(self) -> bool:
        with self._lock:
            if self.used >= self.max_total:
                return False
            self.used += 1
            return True

    def extend(self, minimum: int) -> bool:
        with self._lock:
            if minimum > self.max_total:
                self.max_total = int(minimum)
                return True
            return False

    def reserve(self, remaining: int) -> bool:
        with self._lock:
            cap = self.used + int(remaining)
            if cap > self.max_total:
                self.max_total = cap
                return True
            return False


def _normalize_reasoning_config(value: Any) -> dict:
    if not isinstance(value, dict):
        return {"enabled": False}
    if value.get("enabled") is False:
        return {"enabled": False}
    effort = value.get("effort")
    if isinstance(effort, str) and effort.strip().lower() in _VALID_EFFORTS:
        return {"enabled": True, "effort": effort.strip().lower()}
    return {"enabled": False}


def _find_soul_path() -> Optional[Path]:
    candidates = []
    home = os.environ.get("HERMES_HOME")
    if home:
        candidates.append(Path(home) / "SOUL.md")
    candidates.append(Path("/opt/data/SOUL.md"))
    candidates.append(Path(__file__).resolve().parents[3] / "config/yaniko/SOUL.md")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


class YanikoAgent:
    def __init__(
        self,
        *,
        model: str,
        provider: str = "custom",
        api_mode: str = "codex_responses",
        base_url: str = "http://127.0.0.1:18080/v1",
        api_key: str = "yaniko-bot-proxy",
        reasoning_config: Any = None,
        registry: Optional[ToolRegistry] = None,
        enabled_toolsets: Optional[list[str]] = None,
        max_iterations: int = 8,
        run_budget_seconds: int = 120,
        ephemeral_system_prompt: Optional[str] = None,
        load_soul_identity: bool = False,
        memory_store: Any = None,
        memory_enabled: Optional[bool] = None,
        user_profile_enabled: Optional[bool] = None,
        extra_headers: Optional[dict] = None,
        show_commentary: bool = False,
        suppress_status_output: bool = True,
        interim_assistant_callback=None,
        tool_start_callback=None,
        tool_complete_callback=None,
        stream_delta_callback=None,
        tool_gen_callback=None,
        **kwargs: Any,
    ) -> None:
        self.model = model
        self.provider = provider
        self.api_mode = api_mode
        self.base_url = base_url
        self.api_key = api_key
        self.registry = registry if registry is not None else ToolRegistry()
        if enabled_toolsets is None:
            enabled_toolsets = sorted({
                entry.get("toolset") for entry in self.registry._tools.values()  # noqa: SLF001
                if entry.get("toolset")
            })
        self.enabled_toolsets = list(enabled_toolsets)
        self.tools = self.registry.definitions(self.enabled_toolsets)
        self.valid_tool_names = self.registry.valid_names(self.enabled_toolsets)
        self.reasoning_config = _normalize_reasoning_config(reasoning_config)
        self.max_iterations = int(max_iterations)
        self.run_budget_seconds = int(run_budget_seconds)
        self.iteration_budget = IterationBudget(self.max_iterations)
        self.ephemeral_system_prompt = ephemeral_system_prompt
        self.load_soul_identity = bool(load_soul_identity)
        self._memory_store = memory_store
        self._memory_enabled = (
            bool(memory_store.memory_enabled) if memory_store is not None else False
        ) if memory_enabled is None else bool(memory_enabled)
        self._user_profile_enabled = (
            bool(memory_store.user_profile_enabled) if memory_store is not None else False
        ) if user_profile_enabled is None else bool(user_profile_enabled)
        self._extra_headers = dict(extra_headers or {})
        self.interim_assistant_callback = interim_assistant_callback
        self.tool_start_callback = tool_start_callback
        self.tool_complete_callback = tool_complete_callback
        self.stream_delta_callback = stream_delta_callback
        self.tool_gen_callback = tool_gen_callback
        self.show_commentary = bool(show_commentary)
        self.suppress_status_output = bool(suppress_status_output)
        self._system_prompt_cache: Optional[str] = None
        self._guardrail = ToolLoopGuardrail()
        self._interrupt_event = threading.Event()
        self._interrupt_message: Optional[str] = None
        self._closed = False

    # --- prompt handling ---------------------------------------------------
    def _build_system_prompt(self) -> str:
        if self._system_prompt_cache is not None:
            return self._system_prompt_cache
        parts: list[str] = []
        if self.load_soul_identity:
            soul_path = _find_soul_path()
            if soul_path is not None:
                try:
                    soul = soul_path.read_text(encoding="utf-8")
                except OSError:
                    soul = ""
                if soul:
                    parts.append(soul)
        if self._memory_store is not None and (self._memory_enabled or self._user_profile_enabled):
            try:
                section = self._memory_store.render_prompt_section()
            except Exception:
                section = ""
            if section:
                parts.append(section)
        self._system_prompt_cache = "\n\n".join(parts)
        return self._system_prompt_cache

    def _invalidate_system_prompt(self) -> None:
        self._system_prompt_cache = None

    def build_api_messages(self, messages, *, active_system_prompt=None):
        base = active_system_prompt if active_system_prompt is not None else self._build_system_prompt()
        effective = base if isinstance(base, str) else ""
        ephemeral = self.ephemeral_system_prompt
        if isinstance(ephemeral, str) and ephemeral:
            effective = f"{effective}\n\n{ephemeral}" if effective else ephemeral
        wire = [{"role": "system", "content": effective}]
        for message in messages or []:
            if isinstance(message, dict) and message.get("role") != "system":
                wire.append(message)
        return wire, effective

    def _build_api_kwargs(self, api_messages, tools_for_api=None) -> dict:
        tools = list(self.tools) if tools_for_api is None else list(tools_for_api)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": list(api_messages or []),
            "tools": tools,
            "store": False,
            "stream": self.api_mode == "codex_responses",
        }
        reasoning = self.reasoning_config
        if isinstance(reasoning, dict) and reasoning.get("enabled") is not False:
            effort = reasoning.get("effort")
            if isinstance(effort, str) and effort in _VALID_EFFORTS:
                kwargs["reasoning"] = {"effort": effort}
        if self._extra_headers:
            kwargs["extra_headers"] = dict(self._extra_headers)
        return kwargs

    # --- tool handling -----------------------------------------------------
    @staticmethod
    def _normalize_call(call: dict) -> tuple[str, str, str, Any]:
        call_id = call.get("id") or call.get("call_id") or ""
        if isinstance(call.get("function"), dict):
            function = call["function"]
            name = function.get("name") or call.get("name") or ""
            raw = function.get("arguments", call.get("arguments", "{}"))
        else:
            name = call.get("name") or ""
            raw = call.get("arguments_raw", call.get("arguments", "{}"))
        if isinstance(raw, str):
            arguments_raw = raw
            try:
                parsed = json.loads(raw) if raw else {}
            except (ValueError, TypeError):
                parsed = raw
        else:
            parsed = raw
            arguments_raw = json.dumps(raw if raw is not None else {}, ensure_ascii=False)
        return call_id if isinstance(call_id, str) else "", str(name), arguments_raw, parsed

    def _run_one_tool_call(self, call: dict) -> Optional[dict]:
        if self._interrupt_event.is_set() or not isinstance(call, dict):
            return None
        call_id, name, _arguments_raw, parsed = self._normalize_call(call)
        args_for_callback = parsed if isinstance(parsed, dict) else {}
        if callable(self.tool_start_callback):
            try:
                self.tool_start_callback(call_id, name, args_for_callback)
            except TypeError:
                try:
                    self.tool_start_callback(call_id, name, args_for_callback, started_at=time.monotonic())
                except Exception:
                    pass
            except Exception:
                pass
        steer = self._guardrail.check(name, parsed)
        if steer:
            result = steer
        elif name not in self.valid_tool_names:
            result = json.dumps({"ok": False, "error": "unknown_tool"}, ensure_ascii=False)
        else:
            result = self.registry.execute(name, parsed)
        if not isinstance(result, str):
            try:
                result = json.dumps(result, ensure_ascii=False)
            except (TypeError, ValueError):
                result = str(result)
        if callable(self.tool_complete_callback):
            try:
                self.tool_complete_callback(call_id, name, args_for_callback, result)
            except TypeError:
                try:
                    self.tool_complete_callback(call_id, name, args_for_callback, result,
                                                started_at=time.monotonic())
                except Exception:
                    pass
            except Exception:
                pass
        return {"role": "tool", "tool_call_id": call_id, "content": result}

    def _execute_tool_calls(self, tool_calls) -> list[dict]:
        calls = [call for call in (tool_calls or []) if isinstance(call, dict)]
        if not calls:
            return []
        can_parallel = (
            len(calls) > 1
            and not self._interrupt_event.is_set()
            and all(self._normalize_call(c)[1] not in _SERIAL_ONLY_TOOLS for c in calls)
        )
        if can_parallel:
            max_workers = min(4, len(calls))
            ordered: list[Optional[dict]] = [None] * len(calls)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(self._run_one_tool_call, call): idx for idx, call in enumerate(calls)}
                for future in concurrent.futures.as_completed(futures):
                    idx = futures[future]
                    ordered[idx] = future.result()
            return [item for item in ordered if item is not None]
        results: list[dict] = []
        for call in calls:
            if self._interrupt_event.is_set():
                break
            item = self._run_one_tool_call(call)
            if item is not None:
                results.append(item)
        return results

    # --- conversation loop -------------------------------------------------
    def run_conversation(self, user_message, *, conversation_history=None) -> dict:
        self.clear_interrupt()
        self.iteration_budget = IterationBudget(self.max_iterations)
        self._guardrail = ToolLoopGuardrail()
        started = time.monotonic()
        messages: list[dict] = []
        if conversation_history:
            for item in conversation_history:
                if isinstance(item, dict):
                    messages.append(copy.deepcopy(item))
        if isinstance(user_message, dict):
            messages.append(dict(user_message))
        elif isinstance(user_message, list):
            messages.append({"role": "user", "content": copy.deepcopy(user_message)})
        else:
            messages.append({"role": "user", "content": str(user_message)})

        final_text = ""
        completed = False
        interrupted = False
        while True:
            if self._interrupt_event.is_set():
                interrupted = True
                break
            remaining = self.run_budget_seconds - (time.monotonic() - started)
            if remaining <= 0:
                break
            if not self.iteration_budget.consume():
                break
            api_messages, _effective = self.build_api_messages(messages)
            options = self._build_api_kwargs(api_messages, tools_for_api=None)
            if not isinstance(options, dict):
                options = {}
            wire_messages = options.get("messages", api_messages)
            tools = options.get("tools", self.tools)
            reasoning_option = options.get("reasoning")
            if isinstance(reasoning_option, dict) and reasoning_option.get("effort") in _VALID_EFFORTS:
                reasoning_config = {"enabled": True, "effort": reasoning_option["effort"]}
            elif reasoning_option is None and "reasoning" not in options:
                reasoning_config = {"enabled": False}
            elif isinstance(reasoning_option, dict) and "effort" in reasoning_option:
                reasoning_config = {"enabled": True, "effort": reasoning_option["effort"]}
            else:
                reasoning_config = {"enabled": False}
            extra_headers = options.get("extra_headers", self._extra_headers)
            if self.api_mode == "chat_completions":
                payload = build_chat_completions_payload(
                    options.get("model", self.model), wire_messages, tools,
                    reasoning_config=reasoning_config,
                )
            else:
                payload = build_responses_payload(
                    options.get("model", self.model), wire_messages, tools,
                    reasoning_config=reasoning_config,
                    extra_headers=extra_headers,
                    store=False,
                )
            timeout = max(1.0, min(120.0, remaining))
            response = send_request(
                self.base_url, self.api_key, self.api_mode, payload,
                extra_headers=extra_headers, timeout=timeout,
            )
            if not response.tool_calls:
                final_text = response.text or ""
                messages.append({"role": "assistant", "content": final_text})
                completed = response.finish_reason not in (
                    "length", "incomplete", "failed", "cancelled", "error",
                )
                break
            commentary = response.text or ""
            if commentary and self.show_commentary and callable(self.interim_assistant_callback):
                try:
                    self.interim_assistant_callback(commentary)
                except TypeError:
                    try:
                        self.interim_assistant_callback(commentary, message=commentary)
                    except Exception:
                        pass
                except Exception:
                    pass
            messages.append({
                "role": "assistant",
                "content": commentary,
                "tool_calls": [
                    {
                        "id": call.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": call.get("name", ""),
                            "arguments": call.get("arguments_raw", "{}"),
                        },
                    }
                    for call in response.tool_calls
                ],
            })
            tool_results = self._execute_tool_calls(response.tool_calls)
            messages.extend(tool_results)
            if self._interrupt_event.is_set():
                interrupted = True
                if not final_text:
                    final_text = commentary or (self._interrupt_message or "")
                break
        if interrupted and not final_text:
            final_text = self._interrupt_message or ""
        return {
            "final_response": final_text,
            "messages": messages,
            "completed": bool(completed and not interrupted),
            "interrupted": bool(interrupted),
        }

    # --- control -----------------------------------------------------------
    def interrupt(self, message=None, *, tool_reason=None, **_kwargs) -> bool:
        self._interrupt_message = message if message is not None else tool_reason
        self._interrupt_event.set()
        return True

    def clear_interrupt(self, *, hard_cancel=False) -> bool:
        self._interrupt_message = None
        self._interrupt_event.clear()
        return True

    def _reset_per_turn_state(self) -> None:
        self.clear_interrupt()

    def close(self) -> None:
        self._closed = True
        self.clear_interrupt()


def reset_per_turn_agent_state(agent) -> None:
    reset = getattr(agent, "_reset_per_turn_state", None)
    if callable(reset):
        reset()
        return
    clear = getattr(agent, "clear_interrupt", None)
    if callable(clear):
        clear()


_reset_per_turn_agent_state = reset_per_turn_agent_state
