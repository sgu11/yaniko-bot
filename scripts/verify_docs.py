#!/usr/bin/env python3
"""Check documentation links, the agent alias, and repository privacy."""
import argparse
from collections import Counter
from functools import cache
from html import unescape
from html.parser import HTMLParser
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import subprocess
import sys
from unicodedata import category
from urllib.parse import unquote, urlsplit

REQUIRED = (
    'AGENTS.md', 'README.md', 'README.en.md', 'LICENSE',
    'docs/architecture.md', 'docs/features.md', 'docs/persona.md', 'docs/self-hosting.md',
    'docs/public-bot-guide/guide.md', 'docs/public-bot-guide/index.html',
    'docs/third-party/whathappened-LICENSE.txt', 'docs/yaniko-architecture.html',
    'config/yaniko/SOUL.md',
)
INTERNAL_URL = re.compile(
    r'(?<![\w/])(?:[a-z][a-z0-9+.-]*:)?//(?:[^\s/?#"\'<>@]+@)?'
    r'((?:[a-z0-9-]+\.)+(?:local|lan|internal|home\.arpa))\.?(?![\w.-])',
    re.I,
)
IPV4 = re.compile(r'(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?!\w|\.\w)')
REVIEWED_SSRF_VALUES = {
    'tests/e2e_web_broker.py': {'100.64.0.1'},
    'tests/test_yaniko_proxy.py': {'10.0.0.1', '100.64.0.1'},
    'tests/test_yaniko_voice_agent.py': {'internal.local'},
}


def is_private_ipv4(address):
    first, second, _, _ = address.packed
    return (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
        or (first == 100 and 64 <= second <= 127)
    )

FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
HEADING = re.compile(r'^ {0,3}#{1,6}(?:[ \t]+(.*)|$)')
SETEXT = re.compile(r'^ {0,3}(?:=+|-+)[ \t]*$')
INLINE_CODE = re.compile(r'(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)', re.S)
LABEL = r'\[(?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*\]'
INLINE_LINK = re.compile(r'(?<!\\)!?' + LABEL + r'\(\s*')
REFERENCE = re.compile(r'(?m)^ {0,3}' + LABEL + r':[ \t]*(?:\n[ \t]*)?')
DESTINATION_TOKEN = re.compile(r'\\.|[()\s]')
TITLE_END = re.compile(r"""\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\))\s*\)""")


class HtmlMarkup(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.anchors = set()
        self.links = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if value and (name == 'id' or (tag == 'a' and name == 'name')):
                self.anchors.add(value)
            if value and name in {'href', 'src'}:
                self.links.append((self.getpos()[0], value))


def markdown_body(source):
    """Blank comments and fenced examples while preserving line numbers."""
    source = re.sub(r'<!--.*?(?:-->|\Z)', lambda m: '\n' * m[0].count('\n'), source, flags=re.S)
    fence = ''
    lines = []
    for line in source.splitlines():
        token = FENCE.match(line)
        if fence:
            if token and token[1][0] == fence[0] and len(token[1]) >= len(fence) and not token[2].strip():
                fence = ''
            lines.append('')
        elif token:
            fence = token[1]
            lines.append('')
        else:
            lines.append(line)
    return '\n'.join(lines)


def destination(source, start):
    if source.startswith('<', start):
        match = re.match(r'<((?:\\.|[^<>\n\\])*)>', source[start:])
        return (match[1], start + match.end()) if match else ('', start)
    depth = 0
    for token in DESTINATION_TOKEN.finditer(source, start):
        if token[0] == '(':
            depth += 1
        elif token[0] == ')' and depth:
            depth -= 1
        elif token[0] == ')' or token[0].isspace():
            return source[start:token.start()], token.start()
    return source[start:], len(source)


def markdown_links(source):
    body = INLINE_CODE.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), markdown_body(source))
    for pattern in (INLINE_LINK, REFERENCE):
        for match in pattern.finditer(body):
            target, end = destination(body, match.end())
            if target and (pattern is REFERENCE or re.match(r'\s*\)', body[end:]) or TITLE_END.match(body, end)):
                target = unescape(re.sub(r'\\([^\w\s])', r'\1', target))
                yield body.count('\n', 0, match.start()) + 1, target
    yield from HtmlMarkup(body).links


def heading_anchors(body):
    slugs = set()
    previous = ''
    for line in body.splitlines():
        atx = HEADING.match(line)
        text = atx[1] if atx else previous if SETEXT.fullmatch(line) else None
        previous = line if not (atx or SETEXT.fullmatch(line)) else ''
        if not text:
            continue
        text = re.sub(r'!?(' + LABEL + r')(?:\([^)]*\)|' + LABEL + r')',
                      lambda m: m[1][1:-1], text)
        text = re.sub(r'<[^>]+>|(?<!\w)(__?)(\S(?:.*?\S)?)\1(?!\w)', r'\2', text)
        normalized = unescape(text).strip().lower()
        slug = ''.join('-' if ch.isspace() else ch for ch in normalized
                       if ch.isalnum() or category(ch).startswith('M') or ch in '_-' or ch.isspace())
        candidate = slug
        count = 1
        while candidate in slugs:
            candidate = f'{slug}-{count}'
            count += 1
        slugs.add(candidate)
    return slugs


@cache
def file_anchors(path):
    source = path.read_text(encoding='utf-8')
    if path.suffix.lower() == '.md':
        body = markdown_body(source)
        return HtmlMarkup(body).anchors | heading_anchors(body)
    return HtmlMarkup(source).anchors


def link_error(root, path, link):
    try:
        url = urlsplit(link)
        if url.scheme or url.netloc or url.path.startswith('/'):
            return None
        target = (path.parent / unquote(url.path)).resolve() if url.path else path
        if not target.is_relative_to(root) or not target.exists():
            return 'broken relative link'
        anchor = unquote(url.fragment)
        if not anchor:
            return None
        if target.suffix.lower() in {'.md', '.html', '.htm', '.svg'}:
            return None if anchor in file_anchors(target) else 'missing link anchor'
        lines = re.fullmatch(r'L([1-9][0-9]*)(?:-L([1-9][0-9]*))?', anchor)
        if lines and target.is_file():
            start = int(lines[1])
            end = int(lines[2] or lines[1])
            if start <= end <= len(target.read_bytes().splitlines()):
                return None
        return 'missing link anchor'
    except (OSError, RuntimeError, ValueError):
        return 'invalid relative link'


def privacy_errors(name, contents):
    if name == 'scripts/verify_docs.py':
        return set()
    reviewed = REVIEWED_SSRF_VALUES.get(name, ())
    errors = set()
    if '/Users/' in contents:
        errors.add('local user path')
    if any(match[1].lower() not in reviewed for match in INTERNAL_URL.finditer(contents)):
        errors.add('internal host URL')
    for match in IPV4.finditer(contents):
        try:
            address = IPv4Address(match[0])
        except ValueError:
            continue
        if not name.startswith('config/systemd/') and match[0] not in reviewed and is_private_ipv4(address):
            errors.add('private IPv4 range')
    return errors


def tree_files(root, public_tree):
    if not public_tree:
        files = subprocess.run(['git', 'ls-files', '--cached', '-z'], cwd=root, check=True,
                               stdout=subprocess.PIPE).stdout
        return {root / os.fsdecode(name) for name in files.split(b'\0') if name}

    files = set()
    for directory, dirs, names in os.walk(root):
        if '.git' in dirs:
            dirs.remove('.git')
        files.update(Path(directory) / name for name in names if name != '.git')
        files.update(Path(directory) / name for name in dirs if (Path(directory) / name).is_symlink())
    return files


def verify(root, *, public_tree=False):
    file_anchors.cache_clear()
    root = root.resolve()
    has_git = (root / '.git').exists()
    alias = root / 'CLAUDE.md'
    errors = [f'{name}: missing required file' for name in REQUIRED if not (root / name).is_file()]
    if (has_git or alias.exists() or alias.is_symlink()) and (
            not alias.is_symlink() or os.readlink(alias) != 'AGENTS.md'):
        errors.append('CLAUDE.md: expected a relative symlink to AGENTS.md')

    files = tree_files(root, public_tree or not has_git)
    counts = Counter()
    for path in sorted(files | {root / name for name in REQUIRED}):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            errors.extend(f'{name}: {reason}' for reason in sorted(privacy_errors(name, os.readlink(path))))
            continue
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b'\0' in data:
            continue
        source = data.decode('utf-8', errors='replace')
        counts['text files'] += 1
        errors.extend(f'{name}: {reason}' for reason in sorted(privacy_errors(name, source)))
        suffix = path.suffix.lower()
        if suffix in {'.md', '.html', '.htm'}:
            counts['documents'] += 1
            links = markdown_links(source) if suffix == '.md' else HtmlMarkup(source).links
            for line, link in links:
                if problem := link_error(root, path, link):
                    errors.append(f'{name}:{line}: {problem}')
    return errors, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public-tree', action='store_true', help='walk the exported tree instead of the Git index')
    args = parser.parse_args()
    errors, counts = verify(Path(__file__).resolve().parents[1], public_tree=args.public_tree)
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print(f'Verified {counts["documents"]} documents and privacy in {counts["text files"]} text files.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
