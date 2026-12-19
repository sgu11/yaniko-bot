"""Minimal keyless Exa MCP client for the Yaniko runtime.

Uses only the Python standard library (http.client) so worker containers do not
need httpx/requests or the Hermes plugin tree.
"""
from __future__ import annotations

import http.client
import json
import re
from typing import Any, Optional
import urllib.error
import urllib.request
from urllib.parse import urlsplit

EXA_MCP_URL = "https://mcp.exa.ai/mcp"
_TIMEOUT_SECONDS = 30

_RATE_LIMIT_MARKERS = (
    "rate limit", "rate-limit", "ratelimit", "too many requests", "429",
    "quota exceeded", "slow down",
)

_TITLE_PREFIXES = ("Title:")


class KeylessMCPError(RuntimeError):
    """A keyless MCP call failed (transport, quota, or tool error)."""


def parse_sse_data_lines(body: str) -> list[str]:
    """Return SSE ``data`` payloads using wire line endings only.

    Splits strictly on CRLF, CR or LF (never ``str.splitlines()``, which also
    splits on U+0085/U+2028/U+2029 inside JSON). Accepts ``data: ...``,
    compact ``data:...``, bare ``data`` and multi-line data events separated
    by blank lines.
    """
    events: list[str] = []
    event_data: list[str] = []
    for line in re.split(r"\r\n|\r|\n", body or ""):
        if not line:
            if event_data:
                events.append("\n".join(event_data))
                event_data = []
            continue
        if line == "data":
            event_data.append("")
        elif line.startswith("data:"):
            event_data.append(line[len("data:"):].removeprefix(" "))
    if event_data:
        events.append("\n".join(event_data))
    return events


def is_rate_limitish(message: str) -> bool:
    """Heuristic: does an error message look like vendor free-tier throttling?"""
    text = (message or "")
    lowered = text.lower()
    if "from origin" in lowered or re.search(r"crawl_http_\d{3}", lowered):
        # A target site's own 429 is the page's answer, not Exa throttling us.
        return False
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


_is_rate_limitish = is_rate_limitish


def _parse_mcp_body(body: str, *, sse_only: bool = False) -> str:
    def _from_payload(payload: str) -> Optional[str]:
        payload = payload.strip()
        if not payload.startswith("{"):
            return None
        data = json.loads(payload)
        if not isinstance(data, dict):
            return None
        err = data.get("error")
        if err:
            if isinstance(err, dict):
                raise KeylessMCPError(str(err.get("message") or err))
            raise KeylessMCPError(str(err))
        result = data.get("result") or {}
        if not isinstance(result, dict):
            raise KeylessMCPError("MCP response contained invalid result")
        texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
        if result.get("isError"):
            raise KeylessMCPError(" ".join(t for t in texts if t) or "MCP tool call failed")
        return next((str(t) for t in texts if t), "")

    stripped = (body or "").strip()
    candidates: list[str] = []
    if not sse_only and stripped.startswith("{"):
        candidates.append(stripped)
    candidates += parse_sse_data_lines(body or "")
    if sse_only and not candidates and stripped.startswith("{"):
        candidates.append(stripped)
    envelope_seen = False
    for candidate in candidates:
        try:
            text = _from_payload(candidate)
        except json.JSONDecodeError:
            continue
        if text:
            return text
        envelope_seen = envelope_seen or text == ""
    raise KeylessMCPError("MCP response contained no text content" if envelope_seen
                          else "Unrecognized MCP response shape")


def _decode_body(raw: bytes, content_type: str) -> str:
    match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", content_type or "", re.I)
    charset = match[1] if match else "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def mcp_call(url: str, tool: str, arguments: dict[str, Any], timeout: float = _TIMEOUT_SECONDS) -> str:
    """POST a JSON-RPC ``tools/call`` and return the first text payload.

    Uses ``urllib.request`` so HTTPS_PROXY/HTTP_PROXY/NO_PROXY (including the
    host model-proxy HTTP CONNECT tunnel inside network_mode:none containers)
    are honored automatically while loopback tests connect directly.
    """
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise KeylessMCPError(f"invalid MCP url: {url!r}")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "yaniko-runtime",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            content_type = response.headers.get("Content-Type", "") or ""
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        text_body = _decode_body(raw, content_type)
        raise KeylessMCPError(f"HTTP {status}: {text_body[:300]}") from exc
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        raise KeylessMCPError(f"request failed: {exc}") from exc
    text_body = _decode_body(raw, content_type)
    if status >= 400:
        raise KeylessMCPError(f"HTTP {status}: {text_body[:300]}")
    text = _parse_mcp_body(text_body, sse_only="text/event-stream" in content_type.lower())
    if url == EXA_MCP_URL and "exa's free mcp rate limit" in text[:500].lower():
        raise KeylessMCPError("Exa free MCP rate limit")
    return text


def _row(url: str, title: str, description: str, position: int) -> dict[str, Any]:
    return {"url": url, "title": title, "description": description, "position": position}


def _search_fail(message: str) -> dict[str, Any]:
    return {"success": False, "error": message}


def _page(url: str, title: str, content: str) -> dict[str, Any]:
    return {"url": url, "title": title, "content": content,
            "metadata": {"sourceURL": url}}


def _page_error(url: str, message: str) -> dict[str, Any]:
    return {"url": url, "error": message, "metadata": {"sourceURL": url}}


def _after(line: str, prefix: str) -> str:
    return line[len(prefix):].strip()


def _parse_exa_search_text(text: str, limit: int) -> list[dict[str, Any]]:
    labels = ("Title:", "URL:", "Highlights:", "Published:", "Author:")
    results: list[dict[str, Any]] = []
    for block in text.split("\n---\n"):
        title = url = ""
        highlights: list[str] = []
        in_highlights = False
        for stripped in map(str.strip, block.splitlines()):
            if stripped.startswith("Title:"):
                title = _after(stripped, "Title:")
            elif stripped.startswith("URL:"):
                url = _after(stripped, "URL:")
            elif in_highlights and stripped and not stripped.startswith(labels):
                highlights.append(stripped)
            if stripped.startswith(labels):
                in_highlights = stripped.startswith("Highlights:")
        if url:
            results.append(_row(url, title, " ".join(highlights), len(results) + 1))
        if limit and len(results) >= limit:
            break
    return results


def exa_search_keyless(query: str, limit: int = 5, *, timeout: float = _TIMEOUT_SECONDS) -> dict[str, Any]:
    try:
        text = mcp_call(
            EXA_MCP_URL, "web_search_exa",
            {"query": query, "numResults": max(1, int(limit))}, timeout,
        )
        rows = _parse_exa_search_text(text, limit)
        return {"success": True, "data": {"web": rows}}
    except KeylessMCPError as exc:
        return _search_fail(f"Keyless Exa search failed: {exc}")
    except (ValueError, TypeError) as exc:
        return _search_fail(f"Keyless Exa search returned an unexpected payload: {exc}")


_CRAWL_STATUS_RE = re.compile(r"CRAWL_HTTP_(\d{3})", re.I)
_HTTP_STATUS_RE = re.compile(r"HTTP(?:[_ ]?status)?\s*[:=]?\s*(\d{3})", re.I)


def _origin_http_error(message: str) -> Optional[str]:
    text = message or ""
    match = _CRAWL_STATUS_RE.search(text)
    if match:
        return f"HTTP {match.group(1)} from origin"
    match = _HTTP_STATUS_RE.search(text)
    if match and "origin" in text.lower():
        return f"HTTP {match.group(1)} from origin"
    return None


def exa_extract_keyless(urls: list[str], *, timeout: float = _TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for url in urls:
        try:
            text = mcp_call(EXA_MCP_URL, "web_fetch_exa", {"urls": [url]}, timeout)
        except KeylessMCPError as exc:
            message = str(exc)
            # ``...: CRAWL_HTTP_429`` is the origin page's answer, not Exa quota.
            origin = _origin_http_error(message)
            if origin:
                results.append(_page_error(url, origin))
            else:
                results.append(_page_error(url, f"Keyless Exa extract failed: {message}"))
            continue
        except (ValueError, TypeError) as exc:
            results.append(_page_error(url, f"Keyless Exa extract failed: {exc}"))
            continue
        titles = (
            _after(stripped, "# " if stripped.startswith("# ") else "Title:")
            for stripped in map(str.strip, text.splitlines())
            if stripped.startswith(("# ", "Title:"))
        )
        results.append(_page(url, next(titles, ""), text))
    return results
