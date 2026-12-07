import importlib.util
import json
from pathlib import Path
import unittest
import stat
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode


SOURCE = Path(__file__).resolve().parents[1] / "scripts/yaniko/x-search.py"
SPEC = importlib.util.spec_from_file_location("yaniko_bot_x_search", SOURCE)
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)
SYNTHETIC = {"auth_token": "a" * 40, "ct0": "b" * 64}


class CookieParserTests(unittest.TestCase):
    def test_systemd_credential_requires_readonly_mount_and_exact_permissions(self):
        def metadata(uid=0, gid=0, mode=0o440):
            return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=stat.S_IFREG | mode, st_size=200)
        self.assertTrue(adapter.cookie_file_is_protected(metadata(), True, readonly=True))
        for value, readonly in ((metadata(), False), (metadata(gid=1234), True),
                                (metadata(mode=0o444), True), (metadata(mode=0o640), True)):
            self.assertFalse(adapter.cookie_file_is_protected(value, True, readonly))
        self.assertFalse(adapter.cookie_file_is_protected(metadata(), False))
        self.assertTrue(adapter.cookie_file_is_protected(metadata(mode=0o600), False))
        with patch.object(adapter.os, 'geteuid', return_value=63578):
            self.assertTrue(adapter.cookie_file_is_protected(metadata(uid=63578, mode=0o400), True, True))

    def test_reject_ambiguous_and_injected_cookies(self):
        valid = '\n'.join(f'{key}: {value}' for key, value in SYNTHETIC.items())
        for text in (valid + '\nauth_token: ' + 'c' * 40,
                     valid + '\nother: value', valid.replace('a' * 40, 'a' * 40 + ';ct0=evil'),
                     'auth_token: ' + 'a' * 40, valid.replace('a' * 40, 'a' * 20 + '\r\nX-Evil: yes')):
            with self.subTest(case=text[:10]), self.assertRaises(adapter.CookieFormatError):
                adapter.parse_cookie_text(text)


class TransportPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = adapter.SearchOnlyPolicy(SYNTHETIC)
        self.headers = {"Cookie": "must-not-leak", "Authorization": "Bearer synthetic-public-token",
                        "X-Csrf-Token": "must-not-leak", "User-Agent": "synthetic"}
        variables = {"rawQuery": "Python programming", "count": 3,
                     "querySource": "typed_query", "product": "Latest"}
        self.url = 'https://x.com' + adapter.SEARCH_PATH + '?' + urlencode({"variables": json.dumps(variables)})

    def test_credentials_injected_only_on_one_search(self):
        headers = self.policy.prepare('GET', self.url, self.headers)
        self.assertEqual(headers['cookie'], '; '.join(f'{k}={SYNTHETIC[k]}' for k in sorted(SYNTHETIC)))
        self.assertEqual(headers['x-csrf-token'], SYNTHETIC['ct0'])
        with self.assertRaises(adapter.PolicyDenied):
            self.policy.prepare('GET', self.url, self.headers)

    def test_public_bootstrap_has_no_account_headers(self):
        for url in ('https://x.com', 'https://x.com/', 'https://x.com/home', 'https://abs.twimg.com/responsive-web/client-web/ondemand.s.123abc.js'):
            cleaned = self.policy.prepare('GET', url, self.headers)
            self.assertFalse({'cookie', 'authorization', 'x-csrf-token'} & {k.lower() for k in cleaned})

    def test_reject_account_writes_private_urls_and_other_reads(self):
        rejected = [('POST', self.url), ('POST', 'https://x.com/home'),
                    ('GET', 'https://x.com/home?account=1'), ('GET', 'https://x.com/account/access'),
                    ('GET', 'https://x.com/i/api/graphql/unknown/HomeTimeline'),
                    ('GET', 'https://x.com/i/api/graphql/unknown/DmInbox'),
                    ('GET', 'https://169.254.169.254/'), ('GET', 'http://x.com/'),
                    ('GET', 'https://x.com.evil.test/'), ('GET', 'https://x.com:444/'),
                    ('GET', 'https://user@x.com/'), ('GET', 'https://abs.twimg.com/other.js')]
        for method, url in rejected:
            with self.subTest(method=method, url=url), self.assertRaises(adapter.PolicyDenied):
                adapter.SearchOnlyPolicy(SYNTHETIC).prepare(method, url, self.headers)

    def test_reject_pagination_and_larger_requests(self):
        for extra in ({'cursor': 'next'}, {'count': 20}, {'product': 'People'}):
            variables = {'rawQuery': 'Python', 'count': 3, 'querySource': 'typed_query', 'product': 'Latest', **extra}
            url = 'https://x.com' + adapter.SEARCH_PATH + '?' + urlencode({'variables': json.dumps(variables)})
            with self.assertRaises(adapter.PolicyDenied):
                self.policy.prepare('GET', url, self.headers)


class SearchResponseTests(unittest.TestCase):
    def test_reject_error_and_unknown_success_bodies(self):
        for payload in ({}, '<html>challenge</html>', {'errors': [{'code': 1}]},
                        {'data': None}, {'data': {'search_by_raw_query': {}}}):
            with self.subTest(payload=payload), self.assertRaises(adapter.SearchProtocolError):
                adapter.validate_search_response(payload)


class PublicProjectionTests(unittest.TestCase):
    def tweet(self, payload):
        return payload['data']['search_by_raw_query']['search_timeline']['timeline']['instructions'][0]['entries'][0]['content']['itemContent']['tweet_results']['result']

    def payload(self, count=1):
        return {'data': {'search_by_raw_query': {'search_timeline': {'timeline': {
            'instructions': [{'entries': [{'entryId': f'tweet-{i}', 'content': {'itemContent': {
                'tweet_results': {'result': {'__typename': 'Tweet', 'rest_id': str(i + 1),
                    'legacy': {'full_text': 'public text' + 'x' * 5000, 'created_at': 'today'},
                    'core': {'user_results': {'result': {'core': {'screen_name': 'NASA'},
                        'private_field': 'do not return', 'legacy': {'followers_count': 999}}}}}}}}}
                for i in range(count)]}]}}}}}

    def test_projection_is_bounded_and_omits_account_data(self):
        posts = adapter.project_public_posts(self.payload(5))
        self.assertEqual(len(posts), 3)
        self.assertEqual(set(posts[0]), {'text', 'date', 'url', 'author', 'is_quote', 'quoted_post'})
        self.assertEqual(len(posts[0]['text']), 4000)
        self.assertEqual(posts[0]['url'], 'https://x.com/NASA/status/1')
        self.assertNotIn('private_field', json.dumps(posts))

    def test_unknown_tweet_shape_does_not_leak(self):
        payload = self.payload()
        result = payload['data']['search_by_raw_query']['search_timeline']['timeline']['instructions'][0]['entries'][0]['content']['itemContent']['tweet_results']['result']
        result['core']['user_results']['result']['core']['screen_name'] = 'bad/path'
        self.assertEqual(adapter.project_public_posts(payload), [])

    def test_reject_untrusted_credential_directory(self):
        with patch.dict('os.environ', {'CREDENTIALS_DIRECTORY': '/tmp/credentials'}):
            with self.assertRaises(adapter.CookieFormatError):
                adapter.read_cookie_file()

    def test_known_protected_authors_are_excluded(self):
        for location in ('privacy', 'legacy', 'root'):
            with self.subTest(location=location):
                payload = self.payload()
                user = payload['data']['search_by_raw_query']['search_timeline']['timeline']['instructions'][0]['entries'][0]['content']['itemContent']['tweet_results']['result']['core']['user_results']['result']
                if location == 'root':
                    user['protected'] = True
                else:
                    user.setdefault(location, {})['protected'] = True
                self.assertEqual(adapter.project_public_posts(payload), [])


if __name__ == '__main__':
    unittest.main()
