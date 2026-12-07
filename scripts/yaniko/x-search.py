#!/usr/bin/env python3
"""Host-only, one-page X search adapter; never expose the cookie to Hermes.

Twikit 2.3.3 supplies request parameters. An independent transport policy permits
one fixed read-only SearchTimeline POST or TweetDetail GET. There is no login,
cookie persistence, account unlock, write endpoint, or automatic retry path.
"""

import argparse
import asyncio
import contextlib
import json
import os
import re
import stat
import sys
from urllib.parse import parse_qs, urlsplit, urlencode
sys.path.insert(0, "/usr/local/libexec/yaniko-bot-discord")
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import x_post

COOKIE_PATH = "/etc/yaniko-bot/x.cookie"
SEARCH_PATH = "/i/api/graphql/Yw6L66Pw54NHKuq4Dp7b4Q/SearchTimeline"
COOKIE_KEYS = frozenset({"auth_token", "ct0"})
COOKIE_VALUE = re.compile(r"[A-Za-z0-9%_.~-]{16,1024}\Z")
CDN_PATH = re.compile(r"/responsive-web/client-web/ondemand\.s\.[A-Za-z0-9_-]{1,128}\.js\Z")


class PolicyDenied(Exception):
    pass


class CookieFormatError(Exception):
    pass


class SearchProtocolError(Exception):
    def __init__(self, codes=()):
        self.codes = list(codes)
        super().__init__()


def validate_search_response(payload):
    """Fail closed: Twikit otherwise turns unknown HTTP 200 bodies into []."""
    try:
        if not isinstance(payload, dict):
            raise SearchProtocolError()
        if payload.get("errors"):
            known_codes = {32, 34, 37, 64, 88, 89, 135, 215, 239, 326, 353}
            errors = payload["errors"]
            codes = sorted({item.get("code") for item in errors[:8]
                            if isinstance(item, dict) and type(item.get("code")) is int
                            and item["code"] in known_codes}) if isinstance(errors, list) else []
            raise SearchProtocolError(codes)
        instructions = payload["data"]["search_by_raw_query"]["search_timeline"]["timeline"]["instructions"]
        if not isinstance(instructions, list):
            raise SearchProtocolError()
        entries = [entry for instruction in instructions if isinstance(instruction, dict)
                   for entry in instruction.get("entries", []) if isinstance(entry, dict)]
        return sum(1 for entry in entries if str(entry.get("entryId", "")).startswith(("tweet-", "search-grid-")))
    except (KeyError, TypeError):
        raise SearchProtocolError() from None


def parse_cookie_text(text):
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"(auth_token|ct0)\s*:\s*(.*?)\s*", line)
        if not match or match[1] in result:
            raise CookieFormatError("invalid cookie file format")
        value = match[2]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not COOKIE_VALUE.fullmatch(value):
            raise CookieFormatError("invalid cookie file format")
        result[match[1]] = value
    if result.keys() != COOKIE_KEYS:
        raise CookieFormatError("invalid cookie file format")
    return result


def cookie_file_is_protected(metadata, credential, readonly=False):
    if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= 16384:
        return False
    mode = stat.S_IMODE(metadata.st_mode)
    if not credential:
        return metadata.st_uid == 0 and mode == 0o600
    # systemd can expose root:root 0440 credentials on a read-only DynamicUser mount.
    return readonly and ((metadata.st_uid == os.geteuid() and mode == 0o400)
                         or (metadata.st_uid == 0 and metadata.st_gid == 0 and mode == 0o440))


def read_cookie_file(path=COOKIE_PATH):
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    credential = False
    if credential_dir and path == COOKIE_PATH:
        if not re.fullmatch(r"/run/credentials/[A-Za-z0-9_.@-]+", credential_dir):
            raise CookieFormatError("invalid credential directory")
        path = credential_dir + "/x.cookie"
        credential = True
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        metadata = os.fstat(stream.fileno())
        readonly = bool(os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY) if credential else False
        if not cookie_file_is_protected(metadata, credential, readonly):
            raise CookieFormatError("cookie file protection is invalid")
        return parse_cookie_text(stream.read(16385))


def project_public_posts(payload):
    """Project only public tweet fields; never return embedded account objects."""
    instructions = payload["data"]["search_by_raw_query"]["search_timeline"]["timeline"]["instructions"]
    posts = []
    seen = set()

    def project(result):
        if not isinstance(result, dict):
            return None
        if result.get('__typename') == 'TweetWithVisibilityResults':
            result = result.get('tweet') or {}
        legacy = result.get('legacy') or {}
        user = (result.get('core') or {}).get('user_results', {}).get('result', {})
        if any(container.get('protected') is True for container in (
                user, user.get('privacy') or {}, user.get('legacy') or {}) if isinstance(container, dict)):
            return None
        author = (user.get('core') or {}).get('screen_name') or (user.get('legacy') or {}).get('screen_name')
        tweet_id = result.get('rest_id') or legacy.get('id_str')
        note = (result.get('note_tweet') or {}).get('note_tweet_results', {}).get('result', {})
        text = note.get('text') or legacy.get('full_text')
        if (not isinstance(tweet_id, str) or not re.fullmatch(r'[0-9]{1,24}', tweet_id)
                or not isinstance(author, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,50}', author)
                or not isinstance(text, str)):
            return None
        return {'text': ''.join(c for c in text[:4000] if c in '\n\t' or ord(c) >= 32),
                'date': str(legacy.get('created_at') or '')[:80],
                'url': f'https://x.com/{author}/status/{tweet_id}', 'author': author}

    def walk(value):
        if isinstance(value, dict):
            result = value.get("tweet_results", {}).get("result") if isinstance(value.get("tweet_results"), dict) else None
            if isinstance(result, dict):
                if result.get("__typename") == "TweetWithVisibilityResults":
                    result = result.get("tweet", {})
                legacy = result.get("legacy") or {}
                tweet_id = result.get("rest_id") or legacy.get("id_str")
                text = legacy.get("full_text")
                note = (result.get("note_tweet") or {}).get("note_tweet_results", {}).get("result", {})
                text = note.get("text") or text
                user = (result.get("core") or {}).get("user_results", {}).get("result", {})
                if any(container.get("protected") is True for container in (
                        user, user.get("privacy") or {}, user.get("legacy") or {})
                        if isinstance(container, dict)):
                    return
                author = (user.get("core") or {}).get("screen_name") or (user.get("legacy") or {}).get("screen_name")
                if (isinstance(tweet_id, str) and re.fullmatch(r"[0-9]{1,24}", tweet_id)
                        and isinstance(text, str) and isinstance(author, str)
                        and re.fullmatch(r"[A-Za-z0-9_]{1,50}", author) and tweet_id not in seen):
                    seen.add(tweet_id)
                    post = project(result)
                    if post is not None:
                        quoted = result.get('quoted_status_result') or {}
                        is_quote = bool(legacy.get('is_quote_status') or legacy.get('quoted_status_id_str') or quoted)
                        post.update(is_quote=is_quote, quoted_post=project(quoted.get('result')) if is_quote else None)
                        posts.append(post)
                return
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(instructions)
    posts = posts[:3]
    while len(json.dumps(posts, ensure_ascii=False).encode('utf-8')) > 55000:
        texts = [post for outer in posts for post in (outer, outer['quoted_post']) if post]
        longest = max(texts, key=lambda item: len(item['text'].encode('utf-8')))
        longest['text'] = longest['text'][:-128]
    return posts


class SearchOnlyPolicy:
    def __init__(self, cookies):
        self.cookies = cookies
        self.total_requests = 0
        self.search_requests = 0
        self.last_status = None
        self.last_route = None
        self.timeline_tweet_entry_count = None
        self.posts = []

    def prepare_search_post(self, url, headers, body):
        if url != 'https://x.com' + SEARCH_PATH or not 0 < len(body) <= 32768:
            raise PolicyDenied('request rejected')
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict) or set(payload) != {'variables', 'features'}:
                raise ValueError()
            features = payload['features']
            if (not isinstance(features, dict) or len(features) > 128
                    or any(not isinstance(k, str) or len(k) > 128 or type(v) is not bool
                           for k, v in features.items())):
                raise ValueError()
            checked_url = url + '?' + urlencode({'variables': json.dumps(payload['variables'])})
            return self.prepare('GET', checked_url, headers)
        except (ValueError, TypeError, KeyError):
            raise PolicyDenied('request rejected') from None

    def prepare(self, method, url, headers):
        self.total_requests += 1
        if self.total_requests > 8 or method != "GET" or len(url) > 32768:
            raise PolicyDenied("request rejected")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment):
            raise PolicyDenied("request rejected")
        is_search = parsed.hostname == "x.com" and parsed.path == SEARCH_PATH
        is_home = parsed.hostname == "x.com" and parsed.path in ("", "/", "/home") and not parsed.query
        is_script = (parsed.hostname == "abs.twimg.com"
                     and CDN_PATH.fullmatch(parsed.path) and not parsed.query)
        if not (is_search or is_home or is_script):
            raise PolicyDenied("request rejected")
        cleaned = {key: value for key, value in headers.items()
                   if key.lower() not in {"cookie", "authorization", "x-csrf-token"}}
        if is_search:
            if self.search_requests:
                raise PolicyDenied("additional search rejected")
            query = parse_qs(parsed.query, strict_parsing=True)
            if set(query) - {"variables", "features", "fieldToggles"}:
                raise PolicyDenied("request rejected")
            if any(len(values) != 1 for values in query.values()):
                raise PolicyDenied("request rejected")
            variables = json.loads(query["variables"][0])
            if (set(variables) != {"rawQuery", "count", "querySource", "product"}
                    or not isinstance(variables["rawQuery"], str)
                    or not 1 <= len(variables["rawQuery"]) <= 280
                    or type(variables["count"]) is not int
                    or not 1 <= variables["count"] <= 3
                    or variables["product"] != "Latest"
                    or variables["querySource"] != "typed_query"):
                raise PolicyDenied("request rejected")
            authorization = next((value for key, value in headers.items()
                                  if key.lower() == "authorization"), None)
            if not authorization or not authorization.startswith("Bearer "):
                raise PolicyDenied("missing protocol authorization")
            self.search_requests += 1
            cleaned["authorization"] = authorization
            cleaned["cookie"] = "; ".join(f"{key}={self.cookies[key]}"
                                           for key in sorted(COOKIE_KEYS))
            cleaned["x-csrf-token"] = self.cookies["ct0"]
        self.last_route = "search" if is_search else "public_bootstrap"
        return cleaned


DETAIL_PATH = '/i/api/graphql/U0HTv-bAWTBYylwEMT7x5A/TweetDetail'


class PostOnlyPolicy(SearchOnlyPolicy):
    def __init__(self, cookies, target):
        super().__init__(cookies)
        self.target = target

    def prepare(self, method, url, headers):
        parsed = urlsplit(url)
        if parsed.hostname == 'x.com' and parsed.path == DETAIL_PATH:
            if parsed.scheme != 'https' or parsed.netloc != 'x.com' or parsed.fragment:
                raise PolicyDenied('request rejected')
            query = parse_qs(parsed.query, strict_parsing=True)
            if set(query) - {'variables', 'features', 'fieldToggles'} or any(len(v) != 1 for v in query.values()):
                raise PolicyDenied('request rejected')
            variables = json.loads(query['variables'][0])
            expected = {'focalTweetId': self.target, 'with_rux_injections': False,
                        'includePromotedContent': True, 'withCommunity': True,
                        'withQuickPromoteEligibilityTweetFields': True,
                        'withBirdwatchNotes': True, 'withVoice': True, 'withV2Timeline': True}
            if variables != expected:
                raise PolicyDenied('request rejected')
            url = 'https://x.com' + SEARCH_PATH + '?' + urlencode({'variables': json.dumps(
                {'rawQuery': self.target, 'count': 1, 'querySource': 'typed_query', 'product': 'Latest'})})
        elif parsed.hostname == 'x.com' and parsed.path == SEARCH_PATH:
            raise PolicyDenied('request rejected')
        return super().prepare(method, url, headers)


async def search(query, cookies, *, post_request=None):
    import httpx
    from twikit import Client
    from twikit.client.gql import FEATURES
    from twikit.errors import Unauthorized, Forbidden, NotFound, BadRequest, TooManyRequests

    policy = PostOnlyPolicy(cookies, x_post.post_id(post_request["url"])) if post_request else SearchOnlyPolicy(cookies)

    class GuardedTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.upstream = httpx.AsyncHTTPTransport(retries=0)

        async def handle_async_request(self, request):
            if post_request is None and request.method == 'POST':
                headers = policy.prepare_search_post(str(request.url), request.headers, request.content)
            else:
                headers = policy.prepare(request.method, str(request.url), request.headers)
            request.headers.clear()
            request.headers.update(headers)
            response = await self.upstream.handle_async_request(request)
            if policy.last_route == 'search':
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    raw.extend(chunk)
                    if len(raw) > 4 * 1024 * 1024:
                        await response.aclose()
                        raise PolicyDenied('response too large')
                await response.aclose()
                response = httpx.Response(response.status_code, headers=response.headers,
                                          content=bytes(raw), request=request)
            policy.last_status = response.status_code
            if post_request is None and policy.last_route == "search" and response.status_code == 200:
                try:
                    await response.aread()
                    payload = response.json()
                    policy.timeline_tweet_entry_count = validate_search_response(payload)
                    policy.posts = project_public_posts(payload)
                    if policy.timeline_tweet_entry_count and not policy.posts:
                        raise SearchProtocolError()
                except (ValueError, UnicodeError):
                    raise SearchProtocolError() from None
            return response

        async def aclose(self):
            await self.upstream.aclose()

    class ReadOnlyClient(Client):
        async def request(self, method, url, **kwargs):
            response = await self.http.request(method, url, **kwargs)
            errors = {400: BadRequest, 401: Unauthorized, 403: Forbidden,
                      404: NotFound, 429: TooManyRequests}
            if response.status_code in errors:
                raise errors[response.status_code]('X read rejected')
            if response.status_code != 200:
                raise SearchProtocolError()
            payload = response.json()
            if not isinstance(payload, dict):
                raise SearchProtocolError()
            if payload.get('errors'):
                validate_search_response(payload)
            return payload, response

    transport = GuardedTransport()
    client = ReadOnlyClient(language="en-US", captcha_solver=None)
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=transport, timeout=15,
                                    follow_redirects=False, trust_env=False)
    # Twikit reads ct0 while constructing request headers.
    client.set_cookies(cookies)
    try:
        if post_request is not None:
            payload, response = await asyncio.wait_for(client.gql.tweet_detail(x_post.post_id(post_request['url']), None), 45)
            return x_post.project_detail(payload, post_request)
        await asyncio.wait_for(client.request('POST', 'https://x.com' + SEARCH_PATH,
            headers=client._base_headers, json={'variables': {
                'rawQuery': query, 'count': 3, 'querySource': 'typed_query', 'product': 'Latest'},
                'features': FEATURES}), 45)
        return {"ok": True, "result_count": len(policy.posts), "posts": policy.posts,
                "empty": not policy.posts, "source_complete": False,
                "source": "x_search", "page_limit": 1,
                "timeline_tweet_entry_count": policy.timeline_tweet_entry_count,
                "search_requests": policy.search_requests,
                "http_status": policy.last_status}
    except x_post.ProtectedPost:
        return {"ok": False, "error_category": "protected_post"}
    except Exception as exc:
        # Twikit exceptions can include account response bodies.
        allowed = {"PolicyDenied", "SearchProtocolError", "TimeoutError", "Unauthorized", "Forbidden",
                   "TooManyRequests", "AccountLocked", "AccountSuspended",
                   "NotFound", "BadRequest", "ConnectError", "ReadTimeout",
                   "KeyError", "IndexError", "AttributeError"}
        kind = type(exc).__name__
        return {"ok": False, "error_category": kind if kind in allowed else "upstream_protocol_error",
                "http_status": policy.last_status, "last_route": policy.last_route,
                "search_requests": policy.search_requests,
                "known_error_codes": exc.codes if isinstance(exc, SearchProtocolError) else []}
    finally:
        await client.http.aclose()


def main():
    parser = argparse.ArgumentParser(description="Read-only, host-only X search probe")
    parser.add_argument("--probe", action="store_true", help="print counts only")
    args = parser.parse_args()
    try:
        payload = json.loads(sys.stdin.read(4097))
        query = payload["query"]
        if set(payload) != {"query"} or not isinstance(query, str) or not 1 <= len(query) <= 280:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        print(json.dumps({"ok": False, "error_category": "invalid_request"}))
        return 1
    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            result = asyncio.run(search(query, read_cookie_file()))
    except (OSError, UnicodeError, CookieFormatError):
        result = {"ok": False, "error_category": "cookie_unavailable_or_invalid"}
    except ImportError:
        result = {"ok": False, "error_category": "dependency_unavailable"}
    except Exception:
        result = {"ok": False, "error_category": "initialization_failed"}
    if args.probe:
        result.pop("posts", None)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
