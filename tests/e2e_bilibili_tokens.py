"""Operator-only same-video CPA token comparison, without user usage or Discord I/O.

Original >8MiB is benchmark input only; the production model wire bound stays 8MiB.
Public bytes live only in process memory. Requires Oracle root credential access.
"""
import argparse
import asyncio
import base64
import http.client
import json
import os
from pathlib import Path
import sys
import time


async def main(args):
    assert os.geteuid() == 0
    sys.path.insert(0, str(args.source / 'scripts/yaniko' if args.source
                           else Path('/usr/local/libexec/yaniko-bot-discord')))
    from bilibili_video import download
    from attach_video import prepare_video
    from model_profiles import CPA_HOST
    from video_analysis import MODEL
    original = await download(args.url)
    normalized = base64.b64decode((await prepare_video(original)).b64)
    key = Path('/run/credentials/yaniko-bot-model-proxy.service/cpa-key').read_text().strip()
    prompt = '이 영상의 실제 화면과 음성을 읽고 핵심 내용을 한국어 세 문단으로 요약해줘. 영상에서 확인하지 못한 내용은 추측하지 마.'
    receipts = []
    for label, raw in (('original', original), ('one_fps', normalized)):
        if args.input != 'both' and args.input != label:
            continue
        value = {'model': MODEL, 'reasoning_effort': 'low', 'stream': False,
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': prompt},
                {'type': 'video_url', 'video_url': {'url': 'data:video/mp4;base64,'
                                                 + base64.b64encode(raw).decode()}}]}]}
        conn = http.client.HTTPSConnection(CPA_HOST, timeout=120)
        started = time.monotonic()
        try:
            conn.request('POST', '/v1/chat/completions', json.dumps(value).encode(),
                {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                 'User-Agent': 'yaniko-bot/video-analysis'})
            response = conn.getresponse()
            result = json.loads(response.read(262145))
            choices = result.get('choices') or [{}]
            receipt = {'input': label, 'bytes': len(raw), 'http_status': response.status,
                'requested_model': MODEL, 'returned_model': result.get('model'),
                'finish_reason': choices[0].get('finish_reason'), 'usage': result.get('usage'),
                'elapsed_seconds': round(time.monotonic() - started, 2), 'retries': 0}
            receipts.append(receipt)
            print(json.dumps(receipt, ensure_ascii=False), flush=True)
            assert response.status == 200 and result.get('model') == MODEL
            assert choices[0].get('finish_reason') == 'stop'
            assert len(choices[0]['message']['content'].strip()) >= 100
        finally:
            conn.close()
    counts = [r['usage']['prompt_tokens'] for r in receipts]
    assert all(type(n) is int and n > 0 for n in counts)
    print(json.dumps({'prompt_token_reduction_percent': round((1 - counts[1] / counts[0]) * 100, 2) if len(counts) == 2 else None,
                      'same_prompt_model_route': True, 'discord_send': 'none',
                      'accounting': 'direct operator probe, excluded from user totals'}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--input', choices=('both', 'original', 'one_fps'), default='both')
    parser.add_argument('--url', default='https://www.bilibili.com/zh-Hans/video/BV126nt6GE4W/')
    asyncio.run(main(parser.parse_args()))
