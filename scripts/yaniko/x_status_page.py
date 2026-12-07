"""Read structured Article and conversation evidence from a public X status page."""
import asyncio
import json
import re

import x_post

MAX_THREAD_PAGES = 4
MAX_THREAD_PROBES = 12
_ENVELOPE = re.compile(r'"{\\"data\\":')


def status_data(html, post_id):
    """Decode embedded JSON for this focal post without evaluating page scripts."""
    decoder = json.JSONDecoder()
    matched = []
    for index, marker in enumerate(_ENVELOPE.finditer(html)):
        if index == 24:
            break
        try:
            embedded, _ = decoder.raw_decode(html, marker.start())
            data = json.loads(embedded)['data']
            record = data['tweet_result_by_rest_id']
            post = record.get('result')
            if (record['rest_id'] == post_id and isinstance(post, dict)
                    and post.get('rest_id', post_id) == post_id):
                matched.append(data)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    return matched


def article_body(documents, article_id):
    for data in documents:
        post = data['tweet_result_by_rest_id']['result']
        article = (post.get('article') or {}).get('article_results', {}).get('result') or {}
        if article.get('id') != article_id:
            continue
        blocks = (article.get('content_state') or {}).get('blocks')
        if not isinstance(blocks, list):
            continue
        paragraphs = []
        unknown = False
        for block in blocks:
            if not isinstance(block, dict) or not isinstance(block.get('text'), str):
                unknown = True
                continue
            text = block['text']
            kind = block.get('type')
            if not text.strip() or kind == 'atomic':
                continue
            if kind == 'code-block':
                longest = max((len(match.group()) for match in re.finditer(r'`+', text)), default=2)
                fence = '`' * max(3, longest + 1)
                paragraphs.append(f'{fence}\n{text}\n{fence}')
            elif kind == 'blockquote':
                paragraphs.append('\n'.join('> ' + line for line in text.splitlines()))
            else:
                prefix = {'header-one': '# ', 'header-two': '## ', 'header-three': '### ',
                          'unordered-list-item': '- ', 'ordered-list-item': '1. '}.get(kind, '')
                paragraphs.append(prefix + text)
        if paragraphs:
            return '\n\n'.join(paragraphs), unknown
    return None


def author_candidates(documents, author):
    pending = [data['threaded_conversation_with_injections_v2'] for data in documents
               if isinstance(data.get('threaded_conversation_with_injections_v2'), dict)]
    if not pending:
        return None
    identifiers = set()
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if node.get('__typename') == 'Tweet':
                user = (node.get('core') or {}).get('user_results', {}).get('result') or {}
                handle = (user.get('core') or {}).get('screen_name') or (user.get('legacy') or {}).get('screen_name')
                ident = node.get('rest_id')
                if (isinstance(handle, str) and handle.casefold() == author.casefold()
                        and isinstance(ident, str) and re.fullmatch(r'[0-9]{1,24}', ident)):
                    identifiers.add(ident)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return identifiers


async def extend_thread(result, read_page, read_post, deadline):
    focal = result['post']
    known = {post['id']: post for post in result['thread']['posts'] + result['parent_posts'] + result['replies']}
    known[focal['id']] = focal
    probed = set()
    scanned = set()
    partial = False

    async def probe(ident):
        probed.add(ident)
        try:
            post = await read_post(ident)
        except ValueError:
            return
        if post['id'] == ident:
            known[ident] = post

    try:
        async with asyncio.timeout_at(deadline):
            while len(probed) < MAX_THREAD_PROBES:
                path, missing = x_post.thread_path(focal, known)
                parent = path[0]['reply_to']
                if not missing or parent in known or parent in probed:
                    break
                await probe(parent)

            for _ in range(MAX_THREAD_PAGES):
                thread = x_post.project_thread(focal, known.values())
                head, tail = thread['posts'][0], thread['posts'][-1]
                page = next((post for post in (head, tail) if post['id'] not in scanned), None)
                if page is None:
                    break
                scanned.add(page['id'])
                try:
                    candidates = await read_page(page)
                except (ValueError, TypeError, AttributeError):
                    candidates = None
                if candidates is None:
                    partial = True
                    continue
                unseen = sorted((ident for ident in candidates - known.keys() - probed
                                 if int(ident) > int(head['id'])), key=int)
                available = MAX_THREAD_PROBES - len(probed)
                if len(unseen) > available:
                    partial = True
                for ident in unseen[:available]:
                    await probe(ident)
                    if ident not in known:
                        partial = True
            else:
                partial = True
    except TimeoutError:
        partial = True
    return x_post.project_thread(focal, known.values(), partial=partial)
