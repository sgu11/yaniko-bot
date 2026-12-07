import copy
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
import x_post
import x_status_page
spec = importlib.util.spec_from_file_location('x_post_adapter_test', ROOT / 'scripts/yaniko/x-search.py')
adapter = importlib.util.module_from_spec(spec); spec.loader.exec_module(adapter)
URL = 'https://x.com/sample/status/123'

def node(identifier, parent=None, quote=None, protected=False):
    return {'rest_id': identifier, 'legacy': {'full_text': '원문 '+identifier, 'in_reply_to_status_id_str': parent,
            'quoted_status_id_str': quote, 'extended_entities': {'media': [{'type': 'photo', 'media_url_https': 'https://pbs.twimg.com/media/test.jpg'}]}},
            'core': {'user_results': {'result': {'legacy': {'screen_name': 'sample', 'protected': protected}}}}}

def page(identifier, result, **extra):
    data = {'data': {'tweet_result_by_rest_id': {'rest_id': identifier, 'result': result}, **extra}}
    return '<script>value:' + json.dumps(json.dumps(data, separators=(',', ':'))) + '</script>'


class ArticleTests(unittest.TestCase):
    def test_article_uses_matched_post_and_article_and_preserves_structured_order(self):
        fixture = node('123')
        article = {'id': 'articleFixture', 'title': 'Article title', 'preview_text': 'Preview only'}
        fixture['article'] = {'article_results': {'result': article}}
        result = x_post.project_detail({'data': [fixture]}, {'url': URL})
        self.assertEqual((result['post']['article_title'], result['post']['text']), ('Article title', 'Preview only'))
        self.assertTrue(result['post']['text_truncated'])

        def article_page(post, article_id, blocks):
            data = {'article': {'article_results': {'result': {'id': article_id, 'content_state': {'blocks': blocks}}}}}
            return page(post, data)

        untrusted = [{'type': 'unstyled', 'text': 'Unrelated'}]
        blocks = [{'type': 'header-two', 'text': 'Section'}, {'type': 'unstyled', 'text': 'Paragraph'},
                  {'type': 'code-block', 'text': 'print("hello")'}, {'type': 'unstyled', 'text': 'After'}]
        html = (article_page('999', 'articleFixture', untrusted) + article_page('123', 'otherArticle', untrusted)
                + article_page('123', 'articleFixture', blocks))
        documents = x_status_page.status_data(html, '123')
        self.assertEqual(x_status_page.article_body(documents, 'articleFixture'),
                         ('## Section\n\nParagraph\n\n```\nprint("hello")\n```\n\nAfter', False))
        self.assertIsNone(x_status_page.article_body(documents, 'unseen'))


class ThreadTests(unittest.IsolatedAsyncioTestCase):
    async def test_from_middle_verifies_ancestry_and_excludes_unrelated_candidates(self):
        request = {'url': URL, 'include_thread': True, 'include_replies': True}
        reply = node('124', '123')
        reply['core']['user_results']['result']['legacy']['screen_name'] = 'other'
        result = x_post.project_detail({'data': [node('123', '122'), reply, node('125', '124')]}, request)
        self.assertEqual([post['id'] for post in result['replies']], ['124'])
        self.assertTrue(result['thread']['partial'])
        self.assertEqual([post['id'] for post in result['thread']['posts']], ['123'])
        available = {ident: x_post.project_detail({'data': [node(ident, parent)]},
                     {'url': f'https://x.com/sample/status/{ident}'})['post']
                     for ident, parent in [('122', None), ('126', '123'), ('127', '126'), ('128', '125')]}
        def candidates(post):
            page_ids = {'122': {'126', '128'}, '126': {'127'}, '127': set()}
            return page_ids[post['id']]
        thread = await x_status_page.extend_thread(result, AsyncMock(side_effect=candidates),
            AsyncMock(side_effect=available.__getitem__), asyncio.get_running_loop().time() + 2)
        self.assertEqual([post['id'] for post in thread['posts']], ['122', '123', '126', '127'])
        self.assertFalse(thread['partial'])
        result['thread'] = thread
        x_post.validate_result(result, request)
        result['thread']['posts'][2]['reply_to'] = '999'
        with self.assertRaises(ValueError):
            x_post.validate_result(result, request)
        unavailable = AsyncMock(return_value=None)
        partial = await x_status_page.extend_thread(
            x_post.project_detail({'data': [node('123', '122')]}, request),
            unavailable, AsyncMock(side_effect=ValueError()), asyncio.get_running_loop().time() + 2)
        self.assertTrue(partial['partial'])
        self.assertEqual([post['id'] for post in partial['posts']], ['123'])

class PostTests(unittest.TestCase):
    def test_identity_quote_and_connected_replies_only(self):
        payload = {'data': [node('123', quote='321'), node('321'), node('124','123'), node('125','124'), node('999','555')]}
        result = x_post.project_detail(payload, {'url': URL, 'include_replies': True})
        self.assertEqual(result['post']['id'], '123')
        self.assertEqual([p['id'] for p in result['quoted_posts']], ['321'])
        self.assertEqual([p['id'] for p in result['replies']], ['124','125'])
        self.assertFalse(result['source_complete'])
        self.assertNotIn('user_results', json.dumps(result))
        self.assertEqual(x_post.project_detail(payload, {'url': URL})['replies'], [])
        with self.assertRaises(ValueError): x_post.validate_result(result, {'url': 'https://x.com/sample/status/999'})

    def test_missing_and_protected_are_not_success(self):
        for payload in ({'data':[node('321')]}, {'data':[node('123',protected=True)]}, {'errors':[{'code':32}]}):
            with self.assertRaises(ValueError): x_post.project_detail(payload, {'url': URL})

    def test_input_and_media_targets(self):
        for url in ('http://x.com/sample/status/123','https://x.com.evil/sample/status/123', 'https://x.com@evil/sample/status/123','https://x.com/sample', 'https://x.com/sample/status/123#x'):
            with self.assertRaises(ValueError): x_post.validate_request({'url':url})
        for url in ('https://pbs.twimg.com/media/test.jpg?x=1','http://pbs.twimg.com/media/test.jpg','https://pbs.twimg.com.evil/media/test.jpg'):
            self.assertFalse(x_post.media_url(url))
        with self.assertRaises(ValueError): x_post.validate_request({'url':URL,'include_replies':'yes'})
        self.assertEqual(x_post.post_id('https://twitter.com/sample/status/123/photo/1?s=20'), '123')

    def test_post_policy_pins_id_endpoint_and_one_call(self):
        from urllib.parse import urlencode
        variables = {'focalTweetId':'123','with_rux_injections':False,'includePromotedContent':True,'withCommunity':True,'withQuickPromoteEligibilityTweetFields':True,'withBirdwatchNotes':True,'withVoice':True,'withV2Timeline':True}
        def url(v): return 'https://x.com'+adapter.DETAIL_PATH+'?'+urlencode({'variables':json.dumps(v)})
        headers = {'authorization':'Bearer fixture','cookie':'untrusted','x-csrf-token':'untrusted'}
        policy = adapter.PostOnlyPolicy({'auth_token':'fixture','ct0':'fixture'}, '123')
        accepted=policy.prepare('GET',url(variables),headers)
        self.assertNotIn('untrusted', str(accepted))
        with self.assertRaises(adapter.PolicyDenied): policy.prepare('GET',url(variables),headers)
        for changed in ({**variables,'focalTweetId':'999'}, {**variables,'cursor':'next'}):
            with self.assertRaises(adapter.PolicyDenied): adapter.PostOnlyPolicy({},'123').prepare('GET',url(changed),headers)
        with self.assertRaises(adapter.PolicyDenied): adapter.PostOnlyPolicy({},'123').prepare('POST',url(variables),headers)

class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_ambient_lookup_or_cross_channel(self):
        channel=SimpleNamespace(id=1,fetch_message=AsyncMock())
        message=SimpleNamespace(id=1,content='안녕',channel=channel,reference=SimpleNamespace(channel_id=2,message_id=2))
        with patch.object(x_post,'fetch_post') as fetch:
            self.assertEqual(await x_post.receive_context(message,'안녕',worker_socket='/fixture'),('',[]))
        fetch.assert_not_called();channel.fetch_message.assert_not_awaited()

    async def test_public_photo_failure_keeps_text_and_failed_lookup_ends_the_read(self):
        from attach_image import AttachmentError
        request = {'url': URL, 'include_replies': False}
        value = x_post.project_detail({'data': [node('123')]}, request)
        value['source'] = 'x_public_post'
        message = SimpleNamespace(id=1, content=URL)
        with patch.object(x_post, 'fetch_post', return_value=value), \
                patch.object(x_post, 'fetch_images', side_effect=AttachmentError('download')):
            context, images = await x_post.receive_context(message, URL + ' 사진도 설명해줘', worker_socket='/fixture')
        self.assertIn('원문 123', context)
        self.assertIn('원본 사진 다운로드에 실패', context)
        self.assertEqual(images, [])
        with patch.object(x_post, 'fetch_post', side_effect=ValueError('post_unavailable')) as fetch:
            context, images = await x_post.receive_context(message, URL, worker_socket='/fixture')
        fetch.assert_called_once_with(request, unix_socket='/fixture')
        self.assertIn('주제 검색으로 대체하지 않는다', context)
        self.assertEqual(images, [])

    async def test_thread_from_discord_is_explicit_and_exposes_ordered_evidence(self):
        thread_request = {'url': URL, 'include_replies': False, 'include_thread': True}
        fixture = {'data': [node('122'), node('123', '122'), node('124', '123')]}
        value = x_post.project_detail(fixture, thread_request)
        message = SimpleNamespace(id=1, content=URL)
        with patch.object(x_post, 'fetch_post', return_value=value) as fetch:
            context, images = await x_post.receive_context(
                message, URL + ' 스레드 전체 요약해줘', worker_socket='/fixture', text_only=True)
        fetch.assert_called_once_with(thread_request, unix_socket='/fixture')
        self.assertIn('thread.posts', context)
        self.assertIn('"partial":true', context)
        self.assertEqual(images, [])
        for query in (URL, URL + ' 본문만 번역해줘', URL + ' 타래 말고 본문만'):
            self.assertFalse(x_post.thread_requested(query))

class ForwardTests(unittest.TestCase):
    def test_framing_and_validated_request_only(self):
        import io
        from email.message import Message
        headers=Message();headers['Content-Type']='application/json'
        body=json.dumps({'url':URL}).encode();headers['Content-Length']=str(len(body))
        h=SimpleNamespace(headers=headers,rfile=io.BytesIO(body),wfile=io.BytesIO(),send_response=lambda code: setattr(h,'code',code),send_header=lambda *args: None,end_headers=lambda: None)
        result=x_post.project_detail({'data':[node('123','111'),node('111'),node('555')]},{'url':URL})
        self.assertEqual([p['id'] for p in result['parent_posts']],['111'])
        with patch.object(x_post,'fetch_post',return_value=result) as fetch:
            x_post.serve_post(h,'/fixture')
        self.assertEqual(h.code,200);self.assertEqual(json.loads(h.wfile.getvalue())['post']['id'],'123')
        fetch.assert_called_once_with({'url':URL},unix_socket='/fixture')
        headers['Transfer-Encoding']='chunked'
        with patch.object(x_post,'fetch_post') as fetch:
            x_post.serve_post(h,'/fixture')
        self.assertEqual(h.code,400);fetch.assert_not_called()
