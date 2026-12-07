"""Read-only public X search through the operator's fixed loopback gateway.

No cookies, environment credentials, subprocesses, filesystem reads, arbitrary
URLs, or alternate destinations are used by this plugin.
"""
import http.client
import json
import re

MAX_RESPONSE = 128 * 1024
KST_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00"
SCHEMA = {
    "name": "x_cookie_search",
    "description": "X 공개 게시물을 최대 3개 검색합니다. 특정 작성자의 글은 확인된 계정에 from:계정을 써서 찾고 계정을 추측하지 않습니다. 바깥 글과 quoted_post의 작성자·시각을 구분하세요. is_quote=true이고 quoted_post=null이면 인용 원문을 확인하지 못한 것이며 원문이 없다는 뜻이 아닙니다. 전체 검색을 보장하지 않습니다.",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 280, "description": "검색어(최대 280자)"}},
        "required": ["query"],
        "additionalProperties": False,
    },
}


def _error(category):
    return json.dumps({"ok": False, "error_category": category})


def public_fields(post):
    if not isinstance(post, dict) or set(post) != {'text', 'date', 'url', 'author', 'kst'}:
        raise ValueError()
    if any(not isinstance(item, str) for item in post.values()):
        raise ValueError()
    if (len(post['text']) > 4000 or len(post['date']) > 80
            or not re.fullmatch(r'[A-Za-z0-9_]{1,50}', post['author'])
            or not re.fullmatch(KST_PATTERN, post['kst'])
            or not re.fullmatch(r'https://x\.com/' + re.escape(post['author']) + r'/status/[0-9]{1,30}', post['url'])):
        raise ValueError()
    return post


def _fetch(payload):
    connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=60)
    try:
        connection.request("POST", "/v1/x/search", body=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json", "Accept": "application/json", "Connection": "close"})
        response = connection.getresponse()
        if response.status != 200 or response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return _error("x_search_unavailable")
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            return _error("invalid_response")
        value = json.loads(body)
        if not isinstance(value, dict) or value.get("ok") is not True:
            return _error("x_search_unavailable")
        posts = value.get("posts")
        if not isinstance(posts, list) or len(posts) > 3:
            return _error("invalid_response")
        public_posts = []
        for post in posts:
            if not isinstance(post, dict) or set(post) != {'text', 'date', 'url', 'author', 'kst', 'is_quote', 'quoted_post'}:
                return _error("invalid_response")
            try:
                fields = public_fields({key: post[key] for key in ('text', 'date', 'url', 'author', 'kst')})
                if type(post['is_quote']) is not bool or (not post['is_quote'] and post['quoted_post'] is not None):
                    raise ValueError()
                fields.update(is_quote=post['is_quote'], quoted_post=(
                    public_fields(post['quoted_post']) if post['quoted_post'] is not None else None))
            except ValueError:
                return _error("invalid_response")
            public_posts.append(fields)
        return json.dumps({"ok": True, "posts": public_posts, "result_count": len(public_posts), "empty": not public_posts, "source_complete": False, "source": "x_search", "page_limit": 1}, ensure_ascii=False)
    except (OSError, ValueError, http.client.HTTPException):
        return _error("x_search_unavailable")
    finally:
        connection.close()


def handle_search(args, **_kwargs):
    if not isinstance(args, dict) or set(args) != {"query"}:
        return _error("invalid_query")
    query = args["query"]
    if not isinstance(query, str) or not query.strip() or len(query) > 280:
        return _error("invalid_query")
    return _fetch({"query": query})


def register(ctx):
    ctx.register_tool(name="x_cookie_search", toolset="x_cookie_search", schema=SCHEMA, handler=handle_search, requires_env=[], description=SCHEMA["description"])
