"""Static Code-as-Config tool registry, schema validation, and loop guardrail."""
from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .memory import MEMORY_SCHEMA

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []

    def register(
        self,
        *,
        name: str,
        toolset: str,
        schema: dict,
        handler: Callable,
        description: str = "",
    ) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError("tool name is required")
        parameters = schema.get("parameters") if isinstance(schema, dict) else None
        if not isinstance(parameters, dict):
            parameters = {"type": "object", "properties": {}, "additionalProperties": False}
        tool_description = description or (schema.get("description", "") if isinstance(schema, dict) else "")
        entry = {
            "name": name,
            "toolset": toolset,
            "schema": schema,
            "parameters": parameters,
            "description": tool_description,
            "handler": handler,
            "definition": {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool_description,
                    "parameters": parameters,
                },
            },
        }
        if name not in self._tools:
            self._order.append(name)
        self._tools[name] = entry

    def definitions(self, enabled_toolsets: Iterable[str]) -> list[dict]:
        enabled = set(enabled_toolsets or ())
        return [
            json.loads(json.dumps(self._tools[name]["definition"], ensure_ascii=False))
            for name in self._order
            if self._tools[name]["toolset"] in enabled
        ]

    def valid_names(self, enabled_toolsets: Iterable[str]) -> set[str]:
        enabled = set(enabled_toolsets or ())
        return {name for name in self._order if self._tools[name]["toolset"] in enabled}

    def has(self, name: str) -> bool:
        return name in self._tools

    def validate_args(self, name: str, args: Any) -> Optional[str]:
        entry = self._tools.get(name)
        if entry is None:
            return f"unknown tool: {name}"
        if not isinstance(args, dict):
            return "arguments must be a JSON object"
        if "arguments" in args and "arguments" not in (entry["parameters"].get("properties") or {}):
            return "arguments must be a JSON object, not a wrapped arguments field"
        return _validate_value(args, entry["parameters"], "arguments")

    def execute(self, name: str, args: Any, **kwargs) -> str:
        error = self.validate_args(name, args)
        if error:
            return json.dumps({"ok": False, "error": "invalid_arguments", "detail": error},
                              ensure_ascii=False)
        handler = self._tools[name]["handler"]
        try:
            result = handler(args, **kwargs)
        except Exception:
            return json.dumps({"ok": False, "error": "tool_execution_failed"}, ensure_ascii=False)
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return json.dumps({"ok": False, "error": "invalid_tool_result"}, ensure_ascii=False)


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return type(value) is int
    if expected == "number":
        return type(value) in (int, float) and not (isinstance(value, float) and math.isnan(value))
    if expected == "boolean":
        return type(value) is bool
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _validate_value(value: Any, schema: dict, path: str) -> Optional[str]:
    if not isinstance(schema, dict):
        return None
    if "enum" in schema:
        if not any(type(value) is type(option) and value == option for option in schema["enum"]):
            return f"{path}: value is not one of the allowed enum values"
    expected = schema.get("type")
    if isinstance(expected, str):
        if not _type_matches(value, expected):
            return f"{path}: expected {expected}"
    elif isinstance(expected, list):
        if not any(_type_matches(value, item) for item in expected):
            return f"{path}: expected {' or '.join(str(item) for item in expected)}"
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return f"{path}: string is shorter than minLength"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"{path}: string is longer than maxLength"
        if isinstance(schema.get("pattern"), str) and not re.search(schema["pattern"], value):
            return f"{path}: string does not match pattern"
    if type(value) in (int, float):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path}: value is below minimum {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path}: value is above maximum {schema['maximum']}"
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return f"{path}: array has fewer than minItems"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"{path}: array has more than maxItems"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                error = _validate_value(item, item_schema, f"{path}[{index}]")
                if error:
                    return error
    if isinstance(value, dict):
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        for key in required:
            if key not in value:
                return f"{path}.{key}: required field is missing"
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in properties:
                    return f"{path}.{key}: undeclared property"
        for key, item in value.items():
            if key in properties:
                error = _validate_value(item, properties[key], f"{path}.{key}")
                if error:
                    return error
    return None


class ToolLoopGuardrail:
    def __init__(self, repeat_threshold: int = 2) -> None:
        self.repeat_threshold = repeat_threshold
        self._counts: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()

    @staticmethod
    def _canonical(args: Any) -> str:
        try:
            return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            return repr(args)

    def check(self, name: str, args: Any) -> Optional[str]:
        key = (name, self._canonical(args))
        with self._lock:
            count = self._counts.get(key, 0) + 1
            self._counts[key] = count
        if count > self.repeat_threshold:
            return (
                f"Steer: the exact call to {name} with the same arguments already ran "
                f"{count - 1} times. Do not repeat it; use the results already collected "
                "or change the query/arguments."
            )
        return None


def _load_bundled_plugin(plugin_name: str):
    candidates = [
        Path("/opt/yaniko-bot/bundled-plugins") / plugin_name / "__init__.py",
        Path(__file__).resolve().parents[3] / "config" / "yaniko" / "bundled-plugins" / plugin_name / "__init__.py",
        _SCRIPTS_DIR.parents[1] / "config" / "yaniko" / "bundled-plugins" / plugin_name / "__init__.py",
    ]
    path = next((p for p in candidates if p.is_file()), candidates[-1])
    name = "yaniko_bundled_" + plugin_name.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MAX_EXTRACT_CHARS = 40000
WEB_TRUNCATION_NOTICE = (
    "\n\n[Source text truncated at 40,000 characters; the remainder was not included.]"
)


def trim_web_extract_results(rows):
    """Project oversized web extract text once without double-appending the notice."""
    if not isinstance(rows, list):
        return rows
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("content", "raw_content"):
            text = row.get(key)
            if not isinstance(text, str) or len(text) <= MAX_EXTRACT_CHARS:
                continue
            if text.endswith(WEB_TRUNCATION_NOTICE):
                continue
            row[key] = text[:MAX_EXTRACT_CHARS] + WEB_TRUNCATION_NOTICE
    return rows


def _make_web_provider():
    try:
        import web_broker
    except ModuleNotFoundError:
        web_broker = _load_bundled_plugin("web-broker")

    class _Context:
        provider = None

        def register_web_search_provider(self, provider):
            self.provider = provider

    context = _Context()
    web_broker.register(context)
    if context.provider is None:
        raise RuntimeError("web_broker provider registration failed")
    return context.provider


def build_discord_registry(*, memory_store, brief_match: bool = False):
    """Register Discord tools statically and return (registry, web_provider)."""
    registry = ToolRegistry()
    provider = _make_web_provider()

    registry.register(
        name="memory", toolset="memory", schema=MEMORY_SCHEMA,
        handler=lambda args, **_kw: memory_store.handle_tool(args),
        description=MEMORY_SCHEMA["description"],
    )
    if brief_match:
        return registry, provider

    def web_search(args, **_kw):
        result = provider.search(args["query"], limit=args.get("limit", 5))
        return json.dumps(result, ensure_ascii=False)

    def web_extract(args, **_kw):
        urls = args.get("urls")
        if urls is None:
            urls = [args["url"]] if args.get("url") else []
        pages = trim_web_extract_results(provider.extract(list(urls)))
        return json.dumps({"success": True, "results": pages}, ensure_ascii=False)

    registry.register(
        name="web_search", toolset="web",
        schema={
            "name": "web_search",
            "description": "최신 공개 정보를 검색한다. 검색 요약은 본문 확인이 아니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        handler=web_search,
        description="Search public web pages through the host web broker.",
    )
    registry.register(
        name="web_extract", toolset="web",
        schema={
            "name": "web_extract",
            "description": "이번 턴에 찾은 원문 URL의 공개 본문을 읽는다. 여러 URL은 urls 배열로 한 번에 요청한다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": False,
            },
        },
        handler=web_extract,
        description="Extract public page text through the host web broker.",
    )

    try:
        import cpa_x_search
    except ModuleNotFoundError:
        cpa_x_search = _load_bundled_plugin("cpa-x-search")
    import x_post

    for schema, handler in (
        (cpa_x_search.SCHEMA, cpa_x_search.handle_search),
        (x_post.SCHEMA, x_post.handle_post),
        (cpa_x_search.TIMELINE_SCHEMA, cpa_x_search.handle_timeline),
    ):
        registry.register(
            name=schema["name"], toolset="cpa_x_search", schema=schema,
            handler=lambda args, _handler=handler, **_kw: _handler(args),
            description=schema.get("description", ""),
        )

    convert_plugin = _load_bundled_plugin("convert-time")
    registry.register(
        name="convert_time", toolset="convert_time", schema=convert_plugin.SCHEMA,
        handler=convert_plugin.handle_time,
        description=convert_plugin.SCHEMA.get("description", ""),
    )

    image_plugin = _load_bundled_plugin("cpa-image")
    registry.register(
        name="generate_image", toolset="cpa_image", schema=image_plugin.SCHEMA,
        handler=image_plugin.handle_image,
        description=image_plugin.SCHEMA.get("description", ""),
    )

    import chart_tools

    chart_tools_specs = (
        (chart_tools.HISTORY_SCHEMA, chart_tools.handle_history),
        (chart_tools.STATS_SCHEMA, chart_tools.handle_statistics),
        (chart_tools.CHART_SCHEMA, chart_tools.handle_chart),
        (chart_tools.PELE_SCHEMA, chart_tools.handle_pele),
        (chart_tools.TABLE_SCHEMA, chart_tools.handle_table),
        (chart_tools.GEOCODE_SCHEMA, chart_tools.handle_geocode),
        (chart_tools.ROUTE_SCHEMA, chart_tools.handle_route),
        (chart_tools.MAP_SCHEMA, chart_tools.handle_map),
    )
    for schema, handler in chart_tools_specs:
        registry.register(
            name=schema["name"], toolset="data_chart", schema=schema,
            handler=lambda args, _handler=handler, **_kw: json.dumps(
                _handler(args), ensure_ascii=False),
            description=schema.get("description", ""),
        )
    return registry, provider
