#!/usr/bin/env python3
"""Build and serve the two-file public bot handoff, using only the stdlib."""
import argparse
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1] / 'docs/public-bot-guide'


def inline(text):
    text = html.escape(text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    return re.sub(r'`([^`]+)`', r'<code>\1</code>', text)


def build():
    """Render the guide's small Markdown subset, with no raw HTML support."""
    parts, nav, paragraph = [], [], []
    in_list = in_code = False
    section = 0

    def flush():
        if paragraph:
            parts.append('<p>' + inline(' '.join(paragraph)) + '</p>')
            paragraph.clear()

    for line in (ROOT / 'guide.md').read_text().splitlines():
        if line.startswith('```'):
            flush()
            if in_list:
                parts.append('</ul>')
                in_list = False
            parts.append('</code></pre>' if in_code else '<pre><code>')
            in_code = not in_code
            continue
        if in_code:
            parts.append(html.escape(line) + '\n')
            continue
        if not line or line.startswith(('#', '- ')):
            flush()
            if in_list and not line.startswith('- '):
                parts.append('</ul>')
                in_list = False
        if line.startswith('# '):
            parts.append('<h1>' + inline(line[2:]) + '</h1>')
        elif line.startswith('## '):
            section += 1
            title = inline(line[3:])
            nav.append(f'<a href="#section-{section}">{title}</a>')
            parts.append(f'<h2 id="section-{section}">{title}</h2>')
        elif line.startswith('### '):
            parts.append('<h3>' + inline(line[4:]) + '</h3>')
        elif line.startswith('- '):
            if not in_list:
                parts.append('<ul>')
                in_list = True
            parts.append('<li>' + inline(line[2:]) + '</li>')
        elif line:
            paragraph.append(line)
    flush()
    if in_list:
        parts.append('</ul>')
    if in_code:
        raise ValueError('Unclosed code fence')
    page = '''<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<meta name="description" content="다른 대화 봇에 적용할 기능 설계, 답변 출력 규칙, 복사용 지침과 검증 시나리오.">
<title>대화 봇 개선 가이드 · Yaniko Bot</title>
<style>
:root{color-scheme:light;--ink:#1d2928;--muted:#566866;--accent:#176b58;--line:#dbe4df;--paper:#fcfcf8}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:28px}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.8 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR",sans-serif;word-break:keep-all;overflow-wrap:anywhere}
a{color:var(--accent);text-underline-offset:4px}a:focus-visible,button:focus-visible{outline:3px solid #dfaa31;outline-offset:4px}
.top{border-bottom:1px solid var(--line);padding:19px max(24px,calc((100vw - 1190px)/2));display:flex;justify-content:space-between;gap:18px;font-size:13px;font-weight:700;letter-spacing:.06em}
.layout{max-width:1240px;padding:48px 28px 80px;margin:auto;display:grid;grid-template-columns:240px minmax(0,810px);gap:64px}
aside{position:sticky;top:28px;align-self:start;font-size:14px}aside .label{font-size:12px;color:var(--muted);margin:0 0 14px;letter-spacing:.12em}
nav a{display:block;padding:8px 0;text-decoration:none;color:var(--muted);line-height:1.6}nav a:hover{color:var(--accent)}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:22px 0 30px}.action{font:inherit;font-size:14px;font-weight:650;line-height:1.5;text-decoration:none;border:1px solid var(--accent);border-radius:7px;padding:10px 15px;background:var(--accent);color:white;cursor:pointer}.secondary{background:transparent;color:var(--accent)}
.eyebrow{font-size:12px;font-weight:700;letter-spacing:.12em;color:var(--accent)}h1{font-size:clamp(30px,4vw,46px);line-height:1.28;letter-spacing:-.045em;margin:12px 0 24px;max-width:700px}
h2{font-size:27px;line-height:1.45;margin:58px 0 23px;padding-top:28px;border-top:1px solid var(--line);letter-spacing:-.035em}h3{font-size:20px;line-height:1.5;margin:30px 0 10px;letter-spacing:-.02em}
p{margin:13px 0}strong{font-weight:700}ul{padding-left:23px}li{margin:12px 0;padding-left:3px}li::marker{color:var(--accent)}
pre{background:#eef3ef;border:1px solid var(--line);border-radius:10px;padding:24px;white-space:pre-wrap;word-break:break-word;line-height:1.85;font-size:14px;overflow-wrap:anywhere}code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em}pre code{font-size:inherit}
.note{font-size:13px;color:var(--muted)}footer{border-top:1px solid var(--line);margin-top:45px;padding-top:22px;color:var(--muted);font-size:13px}
@media(max-width:850px){.layout{display:block;padding:28px 22px 60px}aside{position:static;margin-bottom:30px;padding-bottom:22px;border-bottom:1px solid var(--line)}nav{display:grid;grid-template-columns:1fr 1fr;gap:4px 16px}nav a{font-size:13px}h2{font-size:24px;margin-top:44px}.top{padding:16px 22px;font-size:11px}pre{padding:17px}body{font-size:16px}}
@media print{aside,.top,.actions{display:none}.layout{display:block;padding:0}body{font-size:11pt}h2{break-after:avoid}pre{break-inside:avoid}}
</style></head><body>
<header class="top"><span>YANIKO BOT / 대화 봇 개선 가이드</span><span>2026.09.29</span></header>
<div class="layout"><aside><p class="label">이 문서에서</p><nav>__NAV__</nav>
<p class="note">기능 · 출력 규칙 · 적용 순서<br>사람과 LLM을 위한 전달 문서</p></aside>
<main><div class="eyebrow">개발자 · 구현 에이전트를 위한 가이드</div>
<div class="actions"><a class="action" href="guide.md" download>Markdown 다운로드</a><a class="action secondary" href="guide.md">원문 열기</a><button class="action secondary" id="copy" type="button">전체 지침 복사</button></div>
<div id="copy-status" class="note" role="status" aria-live="polite"></div>
<article>__BODY__</article>
<footer>기준: 소스 구현과 기존 평가 기록. 기능별 관찰, 적용 제안, 검증 한계를 함께 적었습니다.</footer>
</main></div><script>
document.getElementById('copy').addEventListener('click',async()=>{
const status=document.getElementById('copy-status');
try{const response=await fetch('guide.md');if(!response.ok)throw new Error();
await navigator.clipboard.writeText(await response.text());status.textContent='전체 Markdown을 복사했습니다.';}
catch{status.textContent='복사할 수 없습니다. 원문 열기 또는 Markdown 다운로드를 이용해 주세요.';}
});
</script></body></html>'''
    (ROOT / 'index.html').write_text(page.replace('__NAV__', ''.join(nav)).replace('__BODY__', ''.join(parts)))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        route = urlsplit(self.path).path
        routes = {'/': ('index.html', 'text/html'), '/index.html': ('index.html', 'text/html'),
                  '/guide.md': ('guide.md', 'text/plain')}
        if route not in routes:
            self.send_error(404)
            return
        name, mime = routes[route]
        data = (ROOT / name).read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Robots-Tag', 'noindex, nofollow')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    do_HEAD = do_GET

    def log_message(self, *_):
        pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('build', 'serve'))
    parser.add_argument('--port', type=int, default=8769)
    args = parser.parse_args()
    if args.action == 'build':
        build()
    else:
        ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
