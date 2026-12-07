#!/usr/bin/env python3
"""Separate, cookie-owning Unix service for bounded X reads."""
import asyncio
from collections import deque
import contextlib
import datetime
import http.server
import importlib.machinery
import importlib.util
import json
import os
import re
import socket
import socketserver
import threading
import time
import sys
sys.path.insert(0, "/usr/local/libexec/yaniko-bot-discord")
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import x_post
import x_status_page

ADAPTER_PATH = "/usr/local/libexec/yaniko-bot-x-search"
SOCKET_PATH = "/run/yaniko-bot-x-search/search.sock"
MAX_BODY = 4096
MAX_RESPONSE = 65536
MAX_QUERIES_PER_HOUR = 20
PUBLIC_POST_TIMEOUT = 8
PUBLIC_POST_MAX_BYTES = 256 * 1024
PUBLIC_PAGE_MAX_BYTES = 1024 * 1024
ENRICHMENT_TIMEOUT = 10
SYNDICATION_URL = "https://cdn.syndication.twimg.com/tweet-result"
ERROR_CATEGORIES = frozenset({
    "PolicyDenied", "SearchProtocolError", "TimeoutError", "Unauthorized", "Forbidden",
    "TooManyRequests", "AccountLocked", "AccountSuspended", "NotFound", "BadRequest",
    "ConnectError", "ReadTimeout", "upstream_protocol_error", "cookie_unavailable_or_invalid",
    "dependency_unavailable", "initialization_failed", "upstream_unavailable",
})
KST = datetime.timezone(datetime.timedelta(hours=9))


def project_syndication(payload, request):
    target = x_post.post_id(request["url"])
    if not isinstance(payload, dict) or payload.get("id_str") != target:
        raise ValueError("wrong_post")
    user = payload.get("user")
    text = payload.get("text")
    if (not isinstance(user, dict) or user.get("protected") is True
            or not isinstance(text, str) or not isinstance(user.get("screen_name"), str)):
        raise ValueError("invalid_public_post")
    author = user["screen_name"]
    media = payload.get("mediaDetails")
    photos = []
    if isinstance(media, list):
        photos = [item.get("media_url_https") for item in media
                  if isinstance(item, dict) and item.get("type") == "photo"][:4]
    if not all(x_post.media_url(url) for url in photos):
        photos = []
    date = payload.get("created_at")
    parent = payload.get("in_reply_to_status_id_str")
    if not isinstance(parent, str) or not re.fullmatch(r"[0-9]{1,24}", parent):
        parent = None
    article = payload.get("article")
    article_fields = x_post.article_metadata(article)
    if article_fields and isinstance(article.get("preview_text"), str):
        text = article["preview_text"] or text
    post = {"id": target, "url": f"https://x.com/{author}/status/{target}", "author": author,
            "text": text[:x_post.MAX_POST_TEXT],
            "text_truncated": bool(payload.get("note_tweet") or article or payload.get("truncated")
                                   or len(text) > x_post.MAX_POST_TEXT),
            "date": date[:80] if isinstance(date, str) else "", "media_urls": photos,
            "reply_to": parent, **article_fields}
    result = {
        "ok": True, "source": "x_public_post", "post": post, "quoted_posts": [],
        "parent_posts": [], "replies": [], "source_complete": False, "page_limit": 1,
        "replies_requested": request.get("include_replies", False),
        "limitations": "익명 조회는 요청한 포스트 본문과 확인된 원본 사진만 제공한다. 댓글·인용·상위 글·영상은 확인하지 않았다."
    }
    if request.get("include_thread"):
        result["thread"] = x_post.project_thread(post, [], partial=True)
    return x_post.validate_result(result, request)


async def read_public_response(client, url, mime, limit, *, params=None):
    import httpx

    client.cookies.clear()
    try:
        async with client.stream("GET", url, params=params,
                                 headers={"Accept": mime, "Accept-Encoding": "identity",
                                          "User-Agent": "Mozilla/5.0"}) as response:
            if (response.status_code != 200
                    or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != mime
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError("invalid_public_response")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > limit:
                    raise ValueError("public_response_too_large")
                body.extend(chunk)
    except httpx.HTTPError:
        raise ValueError("public_fetch_failed") from None
    return body


async def read_syndication(client, request):
    target = x_post.post_id(request["url"])
    body = await read_public_response(client, SYNDICATION_URL, "application/json", PUBLIC_POST_MAX_BYTES,
                                      params={"id": target, "lang": "en", "token": "0"})
    return project_syndication(json.loads(body), request)


async def read_public_post(request):
    import httpx

    async with asyncio.timeout(PUBLIC_POST_TIMEOUT):
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            return await read_syndication(client, request)


async def enrich_post(result, request, deadline):
    import httpx

    focal = result["post"]
    deadline = min(deadline, asyncio.get_running_loop().time() + ENRICHMENT_TIMEOUT)
    pages = {}
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=3) as client:
        async def page_data(post):
            ident = post["id"]
            if ident not in pages:
                payload = await read_public_response(client, post["url"], "text/html", PUBLIC_PAGE_MAX_BYTES)
                html = payload.decode("utf-8")
                pages[ident] = html, x_status_page.status_data(html, ident)
            return pages[ident]

        if article_id := focal.get("article_id"):
            try:
                async with asyncio.timeout_at(deadline):
                    html, documents = await page_data(focal)
                    article = x_status_page.article_body(documents, article_id)
            except (ValueError, TimeoutError, TypeError, AttributeError):
                article = None
            if article:
                text, partial = article
                focal["text"] = text[:x_post.MAX_ARTICLE_TEXT]
                external_code = re.search(r'class=(?:"|\\")x-article-code\b', html)
                focal["text_truncated"] = partial or len(text) > x_post.MAX_ARTICLE_TEXT or bool(external_code)

        if request.get("include_thread"):
            async def read_candidates(post):
                _, documents = await page_data(post)
                return x_status_page.author_candidates(documents, focal["author"])

            async def read_member(ident):
                evidence = await read_syndication(client, {"url": f"https://x.com/i/status/{ident}"})
                return evidence["post"]

            result["thread"] = await x_status_page.extend_thread(result, read_candidates, read_member, deadline)
    x_post.limit_evidence(result, x_post.MAX_RESPONSE, utf8=True)
    return x_post.validate_result(result, request)


async def read_post_with_fallback(request, read_cookie_post, *, cookie_only=False):
    deadline = asyncio.get_running_loop().time() + 54
    result = await read_cookie_post(request)
    if result.get("ok") is True:
        result = x_post.validate_result(result, request)
    else:
        if cookie_only or result.get("error_category") == "protected_post":
            raise ValueError("post_unavailable")
        result = await read_public_post(request)
    if not cookie_only and (result["post"].get("article_id") or request.get("include_thread")):
        result = await enrich_post(result, request, deadline)
    return result


def snowflake_kst(url):
    """Authoritative KST timestamp from the post snowflake; never model prose."""
    match = re.fullmatch(r'https://x\.com/[A-Za-z0-9_]{1,50}/status/([0-9]{1,24})', url) if isinstance(url, str) else None
    if match is None:
        raise ValueError('invalid post url')
    try:
        moment = datetime.datetime.fromtimestamp(((int(match[1]) >> 22) + 1288834974657) / 1000,
                                                 datetime.timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ValueError('invalid post snowflake')
    return moment.astimezone(KST).isoformat(timespec='seconds')


def valid_query(payload):
    return (isinstance(payload, dict) and set(payload) == {"query"}
            and isinstance(payload["query"], str) and 1 <= len(payload["query"]) <= 280
            and bool(payload["query"].strip()) and all(ord(c) >= 32 for c in payload["query"]))


def public_result(result):
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise ValueError("invalid adapter result")
    if not result["ok"]:
        category = result.get("error_category")
        return {"ok": False, "error_category": category if isinstance(category, str) and category in ERROR_CATEGORIES else "upstream_unavailable"}
    posts = result.get("posts")
    if not isinstance(posts, list) or len(posts) > 3:
        raise ValueError("invalid public posts")
    projected = []
    def fields(post):
        if not isinstance(post, dict):
            raise ValueError("invalid public post")
        text, date, author, url = (post.get(k) for k in ("text", "date", "author", "url"))
        if (not isinstance(text, str) or len(text) > 4000
                or not isinstance(date, str) or len(date) > 80
                or not isinstance(author, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,50}", author)
                or not isinstance(url, str) or not re.fullmatch(r"https://x\.com/" + re.escape(author) + r"/status/[0-9]{1,24}", url)):
            raise ValueError("invalid public post fields")
        return {"text": text, "date": date, "author": author, "url": url, "kst": snowflake_kst(url)}
    for post in posts:
        outer = fields(post)
        is_quote = post.get('is_quote')
        quoted = post.get('quoted_post')
        if type(is_quote) is not bool or (not is_quote and quoted is not None):
            raise ValueError('invalid quote fields')
        outer.update(is_quote=is_quote, quoted_post=fields(quoted) if quoted is not None else None)
        projected.append(outer)
    return {"ok": True, "source": "x_search", "source_complete": False, "page_limit": 1,
            "posts": projected, "result_count": len(projected), "empty": not projected}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HermesXSearch"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_args):
        pass

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > MAX_RESPONSE:
            status, body = 502, b'{"ok":false,"error_category":"upstream_unavailable"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.send_json(code, {"ok": False, "error_category": "invalid_request"})

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ready"})
        else:
            self.send_error(404)

    def do_POST(self):
        post_request = self.path in (x_post.PATH, x_post.COOKIE_POST_PATH)
        if not post_request and self.path != "/v1/x/search":
            self.send_error(404)
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self.send_error(415)
            return
        if self.headers.get("Transfer-Encoding") is not None or len(self.headers.get_all("Content-Length", [])) != 1:
            self.send_error(400)
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BODY:
                self.send_error(413)
                return
            payload = json.loads(self.rfile.read(length))
            if post_request:
                x_post.validate_request(payload)
            elif not valid_query(payload):
                raise ValueError()
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        if not self.server.slot.acquire(blocking=False):
            self.send_json(429, {"ok": False, "error_category": "busy"})
            return
        try:
            if not self.server.reserve_query():
                self.send_json(429, {"ok": False, "error_category": "hourly_limit"})
                return
            with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                if post_request:
                    result = asyncio.run(asyncio.wait_for(
                        read_post_with_fallback(payload, self.server.read_post, cookie_only=self.path == x_post.COOKIE_POST_PATH),
                        timeout=55))
                else:
                    result = asyncio.run(asyncio.wait_for(self.server.search(payload["query"]), timeout=55))
                    result = public_result(result)
            self.send_json(200 if result["ok"] else 502, result)
        except Exception:
            self.send_json(502, {"ok": False, "error_category": "upstream_unavailable"})
        finally:
            self.server.slot.release()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.slot = threading.BoundedSemaphore(1)
        self.recent = deque()

    def reserve_query(self):
        now = time.monotonic()
        while self.recent and self.recent[0] <= now - 3600:
            self.recent.popleft()
        if len(self.recent) >= MAX_QUERIES_PER_HOUR:
            return False
        self.recent.append(now)
        return True

    def handle_error(self, request, client_address):
        pass


def main():
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        raise SystemExit("systemd socket activation required")
    if not os.environ.get("CREDENTIALS_DIRECTORY"):
        raise SystemExit("systemd credential required")
    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            loader = importlib.machinery.SourceFileLoader("hermes_x_adapter", ADAPTER_PATH)
            spec = importlib.util.spec_from_loader(loader.name, loader)
            adapter = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(adapter)
            cookies = adapter.read_cookie_file()
    except Exception:
        raise SystemExit("X adapter initialization failed") from None
    server = Server(SOCKET_PATH, Handler, bind_and_activate=False)
    server.socket.close()
    server.socket = socket.socket(fileno=3)

    async def search(query):
        return await adapter.search(query, cookies)

    async def read_cookie_post(request):
        return await adapter.search(None, cookies, post_request=request)

    server.read_post = read_cookie_post
    server.search = search
    server.serve_forever()


if __name__ == "__main__":
    main()
