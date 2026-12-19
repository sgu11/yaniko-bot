"""Minimal dual-protocol HTTP client for the Yaniko model proxy."""
from __future__ import annotations

import base64
import copy
import http.client
import io
import json
import socket
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

from .keyless_exa import parse_sse_data_lines

_VALID_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}


class WireError(RuntimeError):
    def __init__(self, message: str = "model request failed", *,
                 status_code: Optional[int] = None, body: str = "", category: str = "wire_error"):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.category = category


@dataclass
class TurnResponse:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: dict = field(default_factory=dict)


def _reasoning_effort(reasoning_config: Any) -> Optional[str]:
    if not isinstance(reasoning_config, dict):
        return None
    if reasoning_config.get("enabled") is False:
        return None
    effort = reasoning_config.get("effort")
    if not isinstance(effort, str):
        return None
    effort = effort.strip().lower()
    if effort not in _VALID_EFFORTS:
        return None
    if reasoning_config.get("enabled") is not True and "enabled" not in reasoning_config:
        return None
    return effort


def _convert_user_content(content: Any, *, api_mode: str) -> Any:
    if isinstance(content, str):
        if api_mode == "codex_responses":
            return [{"type": "input_text", "text": content}]
        return content
    if not isinstance(content, list):
        return content
    converted = []
    for part in content:
        if isinstance(part, str):
            converted.append({"type": "input_text" if api_mode == "codex_responses" else "text",
                              "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text"):
            text = part.get("text", "")
            if api_mode == "codex_responses":
                converted.append({"type": "input_text", "text": text})
            else:
                converted.append({"type": "text", "text": text})
        elif kind in ("image_url", "input_image"):
            image = part.get("image_url")
            if isinstance(image, dict):
                url = image.get("url", "")
            else:
                url = part.get("image_url", "")
            if api_mode == "codex_responses":
                converted.append({"type": "input_image", "image_url": url})
            else:
                converted.append({"type": "image_url", "image_url": {"url": url}})
        else:
            converted.append(part)
    return converted


def _convert_tools(tools: Any, *, api_mode: str) -> list[dict]:
    result = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            function = tool["function"]
            name = function.get("name")
            description = function.get("description", "")
            parameters = function.get("parameters", {})
        elif tool.get("type") == "function" and "name" in tool:
            name = tool.get("name")
            description = tool.get("description", "")
            parameters = tool.get("parameters", {})
        elif "name" in tool:
            name = tool.get("name")
            description = tool.get("description", "")
            parameters = tool.get("parameters", {})
        else:
            continue
        if not isinstance(name, str) or not name:
            continue
        if api_mode == "codex_responses":
            result.append({
                "type": "function",
                "name": name,
                "description": description,
                "parameters": parameters,
            })
        else:
            result.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters,
                },
            })
    return result


def build_responses_payload(
    model: str,
    api_messages: list[dict],
    tools: Any,
    *,
    reasoning_config: Any = None,
    extra_headers: Any = None,
    store: bool = False,
    stream: bool = True,
) -> dict:
    instructions_parts: list[str] = []
    input_items: list[dict] = []
    for message in api_messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "system":
            content = message.get("content")
            if isinstance(content, str) and content:
                instructions_parts.append(content)
            elif isinstance(content, list):
                text = "".join(part.get("text", "") for part in content
                               if isinstance(part, dict) and isinstance(part.get("text"), str))
                if text:
                    instructions_parts.append(text)
            continue
        if role == "user":
            input_items.append({
                "role": "user",
                "content": _convert_user_content(message.get("content", ""), api_mode="codex_responses"),
            })
        elif role == "assistant":
            content = message.get("content")
            if isinstance(content, str) and content:
                input_items.append({
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content}],
                })
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict):
                        kind = part.get("type")
                        if kind in ("text", "output_text"):
                            parts.append({"type": "output_text", "text": part.get("text", "")})
                if parts:
                    input_items.append({"role": "assistant", "content": parts})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = function.get("name") or call.get("name")
                arguments = function.get("arguments", call.get("arguments", "{}"))
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                input_items.append({
                    "type": "function_call",
                    "call_id": call.get("id") or call.get("call_id") or "",
                    "name": name or "",
                    "arguments": arguments,
                })
        elif role == "tool":
            content = message.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            input_items.append({
                "type": "function_call_output",
                "call_id": message.get("tool_call_id") or message.get("call_id") or "",
                "output": content,
            })
        elif role == "developer":
            content = message.get("content", "")
            if isinstance(content, str) and content:
                instructions_parts.append(content)

    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "tools": _convert_tools(tools, api_mode="codex_responses"),
        "store": bool(store),
        "stream": bool(stream),
    }
    instructions = "\n\n".join(instructions_parts)
    if instructions:
        payload["instructions"] = instructions
    effort = _reasoning_effort(reasoning_config)
    if effort:
        payload["reasoning"] = {"effort": effort}
    return payload


def build_chat_completions_payload(
    model: str,
    api_messages: list[dict],
    tools: Any,
    *,
    reasoning_config: Any = None,
) -> dict:
    messages = copy.deepcopy(api_messages or [])
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    converted_tools = _convert_tools(tools, api_mode="chat_completions")
    if converted_tools:
        payload["tools"] = converted_tools
    effort = _reasoning_effort(reasoning_config)
    if effort:
        payload["reasoning_effort"] = effort
    return payload


def _parse_arguments(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, (dict, list)) else {}


def _tool_call(call_id: Any, name: Any, arguments: Any) -> dict:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False)
    return {
        "id": call_id if isinstance(call_id, str) else "",
        "name": name if isinstance(name, str) else "",
        "arguments_raw": arguments,
        "arguments": _parse_arguments(arguments),
    }


def _text_from_responses_output(output: Any) -> tuple[str, list[dict]]:
    texts: list[str] = []
    calls: list[dict] = []
    if not isinstance(output, list):
        return "", []
    for item in output:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        text = part.get("text")
                        if isinstance(text, str):
                            texts.append(text)
        elif kind == "function_call":
            calls.append(_tool_call(
                item.get("call_id") or item.get("id"),
                item.get("name"),
                item.get("arguments", "{}"),
            ))
    return "".join(texts), calls


def _parse_responses_json(value: dict) -> TurnResponse:
    if not isinstance(value, dict):
        raise WireError("malformed responses payload", category="malformed_response")
    if value.get("error"):
        error = value["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise WireError(str(message or "model error"), category="response_failed")
    text, calls = _text_from_responses_output(value.get("output"))
    if not text and isinstance(value.get("output_text"), str):
        text = value["output_text"]
    status = value.get("status")
    if calls:
        finish = "tool_calls"
    elif status == "completed" or status is None:
        finish = "stop"
    elif status in ("incomplete", "failed", "cancelled", "length"):
        finish = "length" if status == "incomplete" else str(status)
    else:
        finish = str(status)
    usage = value.get("usage") if isinstance(value.get("usage"), dict) else {}
    return TurnResponse(text=text, tool_calls=calls, finish_reason=finish, usage=usage)


def _parse_responses_sse(body: str) -> TurnResponse:
    events = []
    for payload in parse_sse_data_lines(body):
        try:
            value = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            events.append(value)
    if not events:
        raise WireError("malformed SSE response", category="malformed_response")
    deltas: list[str] = []
    item_calls: list[dict] = []
    pending_calls: dict[str, dict[str, Any]] = {}
    pending_order: list[str] = []
    completed_response: Optional[dict] = None
    completed_seen = False

    def _call_slot(event: dict) -> str:
        for key in ("call_id", "item_id", "output_index"):
            val = event.get(key)
            if val is not None and val != "":
                return str(val)
        return str(len(pending_order))

    for event in events:
        event_type = event.get("type")
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                deltas.append(delta)
        elif event_type == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                slot = str(item.get("call_id") or item.get("id") or event.get("output_index", len(pending_order)))
                if slot not in pending_calls:
                    pending_order.append(slot)
                pending_calls[slot] = {
                    "call_id": item.get("call_id") or item.get("id") or slot,
                    "name": item.get("name") or "",
                    "args": [item.get("arguments")] if isinstance(item.get("arguments"), str) and item.get("arguments") else [],
                }
        elif event_type == "response.function_call_arguments.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                slot = _call_slot(event)
                if slot not in pending_calls and event.get("output_index") is not None:
                    alt = str(event.get("output_index"))
                    if alt in pending_calls:
                        slot = alt
                if slot not in pending_calls:
                    pending_order.append(slot)
                    pending_calls[slot] = {"call_id": event.get("call_id") or slot, "name": event.get("name") or "", "args": []}
                pending_calls[slot]["args"].append(delta)
        elif event_type == "response.function_call_arguments.done":
            slot = _call_slot(event)
            if slot not in pending_calls and event.get("output_index") is not None:
                alt = str(event.get("output_index"))
                if alt in pending_calls:
                    slot = alt
            if slot in pending_calls and isinstance(event.get("arguments"), str):
                pending_calls[slot]["args"] = [event["arguments"]]
        elif event_type == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                cid = item.get("call_id") or item.get("id")
                item_calls.append(_tool_call(cid, item.get("name"), item.get("arguments", "{}")))
                if cid is not None:
                    pending_calls.pop(str(cid), None)
                if event.get("output_index") is not None:
                    pending_calls.pop(str(event.get("output_index")), None)
        elif event_type == "response.completed":
            completed_seen = True
            response = event.get("response")
            if isinstance(response, dict):
                completed_response = response
        elif event_type in ("response.failed", "error"):
            response = event.get("response")
            message = "model response failed"
            if isinstance(response, dict):
                error = response.get("error")
                if isinstance(error, dict) and error.get("message"):
                    message = str(error["message"])
            elif isinstance(event.get("message"), str):
                message = event["message"]
            raise WireError(message, category="response_failed")
    for slot in pending_order:
        pending = pending_calls.get(slot)
        if pending and pending.get("name"):
            item_calls.append(_tool_call(pending["call_id"], pending["name"], "".join(pending["args"]) or "{}"))
    if completed_response is not None:
        response = _parse_responses_json(completed_response)
        if response.text or response.tool_calls:
            return response
    if not deltas and not item_calls:
        if completed_seen and completed_response is not None:
            return _parse_responses_json(completed_response)
        raise WireError("empty SSE response", category="malformed_response")
    text = "".join(deltas)
    return TurnResponse(text=text, tool_calls=item_calls,
                        finish_reason="tool_calls" if item_calls else "stop",
                        usage=(completed_response or {}).get("usage", {})
                        if isinstance(completed_response, dict) else {})


def _parse_chat_response(value: Any) -> TurnResponse:
    if not isinstance(value, dict):
        raise WireError("malformed chat payload", category="malformed_response")
    if value.get("error"):
        error = value["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise WireError(str(message or "model error"), category="response_failed")
    choices = value.get("choices")
    if not isinstance(choices, list) or not choices:
        raise WireError("missing choices", category="malformed_response")
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):
        text = "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and isinstance(part.get("text"), str))
    elif isinstance(content, str):
        text = content
    else:
        text = ""
    calls = []
    for raw in message.get("tool_calls") or []:
        if not isinstance(raw, dict):
            continue
        function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        calls.append(_tool_call(raw.get("id"), function.get("name"), function.get("arguments", "{}")))
    finish = choice.get("finish_reason")
    if not isinstance(finish, str) or not finish:
        finish = "tool_calls" if calls else "stop"
    usage = value.get("usage") if isinstance(value.get("usage"), dict) else {}
    return TurnResponse(text=text, tool_calls=calls, finish_reason=finish, usage=usage)


def _shrink_data_url(value: str) -> str:
    try:
        header, encoded = value.split(",", 1)
        if ";base64" not in header.lower() or not header.lower().startswith("data:image/"):
            return value
        mime = header[5:].split(";", 1)[0].lower()
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return value
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            original_size = source.size
            has_alpha = source.mode in ("RGBA", "LA") or "transparency" in source.info
            image = source.convert("RGBA" if has_alpha else "RGB")
    except Exception:
        return value
    original_len = len(encoded)
    max_side = max(original_size)
    best: Optional[str] = None
    for scale in (0.5, 0.35, 0.25, 0.15, 0.08):
        target_side = max(1, int(max_side * scale))
        ratio = target_side / max_side if max_side else 1.0
        width = max(1, int(original_size[0] * ratio))
        height = max(1, int(original_size[1] * ratio))
        resized = image.resize((width, height))
        buffer = io.BytesIO()
        if has_alpha:
            resized.save(buffer, format="PNG", optimize=True)
            out_mime = "image/png"
        else:
            resized.save(buffer, format="JPEG", quality=70, optimize=True)
            out_mime = "image/jpeg"
        encoded_out = base64.b64encode(buffer.getvalue()).decode("ascii")
        candidate = f"data:{out_mime};base64,{encoded_out}"
        if best is None or len(encoded_out) < len(best.split(",", 1)[1]):
            best = candidate
        if len(encoded_out) < original_len:
            return candidate
    return best or value


def _shrink_images(value: Any) -> tuple[Any, bool]:
    changed = False
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            new_item, item_changed = _shrink_images(item)
            result[key] = new_item
            changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        result_list = []
        for item in value:
            new_item, item_changed = _shrink_images(item)
            result_list.append(new_item)
            changed = changed or item_changed
        return result_list, changed
    if isinstance(value, str) and value.startswith("data:image/") and ";base64," in value:
        new_value = _shrink_data_url(value)
        return new_value, new_value != value
    return value, False


def _post_json(base_url: str, path: str, api_key: str, payload: dict,
               extra_headers: Optional[dict], timeout: float):
    parsed = urlsplit(base_url.rstrip("/") + "/" + path.lstrip("/"))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WireError("invalid base_url", category="configuration")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    connection_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_cls(parsed.hostname, port, timeout=timeout)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {api_key}" if api_key else "",
    }
    if not headers["Authorization"]:
        headers.pop("Authorization")
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            if isinstance(key, str) and isinstance(value, str):
                headers[key] = value
    try:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        connection.request("POST", target, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        status = response.status
        content_type = response.getheader("Content-Type", "") or ""
        return status, content_type, raw
    except (socket.timeout, TimeoutError) as exc:
        raise WireError(f"model request timed out: {exc}", category="timeout") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise WireError(f"model connection failed: {exc}", category="connection_error") from exc
    finally:
        connection.close()


def send_request(
    base_url: str,
    api_key: str,
    api_mode: str,
    payload: dict,
    *,
    extra_headers: Optional[dict] = None,
    timeout: float = 120,
) -> TurnResponse:
    if not isinstance(payload, dict):
        raise WireError("payload must be an object", category="configuration")
    if api_mode not in ("codex_responses", "chat_completions"):
        raise WireError(f"unsupported api_mode: {api_mode}", category="configuration")
    path = "/responses" if api_mode == "codex_responses" else "/chat/completions"
    current = copy.deepcopy(payload)
    reasoning_retried = False
    image_retried = False
    for _ in range(4):
        status, content_type, raw = _post_json(base_url, path, api_key, current, extra_headers, timeout)
        body_text = raw.decode("utf-8", errors="replace")
        if status < 400:
            if api_mode == "codex_responses":
                lowered_ct = content_type.lower()
                stripped = body_text.lstrip()
                if "text/event-stream" in lowered_ct or stripped.startswith("data:") or "\ndata:" in body_text:
                    return _parse_responses_sse(body_text)
                try:
                    value = json.loads(body_text)
                except (ValueError, TypeError) as exc:
                    raise WireError("malformed JSON response", status_code=status,
                                    body=body_text, category="malformed_response") from exc
                return _parse_responses_json(value)
            try:
                value = json.loads(body_text)
            except (ValueError, TypeError) as exc:
                raise WireError("malformed JSON response", status_code=status,
                                body=body_text, category="malformed_response") from exc
            return _parse_chat_response(value)
        lowered = body_text.lower()
        if status == 400 and not reasoning_retried and ("reasoning" in lowered or "effort" in lowered):
            retry_payload = copy.deepcopy(current)
            removed = False
            for key in ("reasoning", "reasoning_effort"):
                if key in retry_payload:
                    retry_payload.pop(key, None)
                    removed = True
            if removed:
                current = retry_payload
                reasoning_retried = True
                continue
        if not image_retried and (
                status == 413 or (status == 400 and any(
                    marker in lowered for marker in ("image", "payload", "too large")))):
            shrink_payload, changed = _shrink_images(current)
            if changed:
                current = shrink_payload
                image_retried = True
                continue
        raise WireError(f"HTTP {status}: {body_text[:300]}", status_code=status,
                        body=body_text, category="http_error")
    raise WireError("model request retries exhausted", category="http_error")
