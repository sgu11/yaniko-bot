import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/yaniko'))
from news_search import parse_feed, MAX_BYTES

NOW = datetime(2026, 9, 10, 13, tzinfo=timezone.utc)


def item(title='제목', date='Thu, 10 Sep 2026 12:00:00 GMT', link='https://news.google.com/rss/articles/abc'):
    return f'<item><title>{title}</title><source>합성 매체</source><pubDate>{date}</pubDate><link>{link}</link></item>'


def feed(items):
    return ('<rss><channel>'+items+'</channel></rss>').encode()


class FeedTests(unittest.TestCase):
    def test_invalid_xml_entities_and_size_are_rejected(self):
        for raw in [b'<html/>', b'<rss>', b'x'*(MAX_BYTES+1),
                    b'<!DOCTYPE rss [<!ENTITY x "text">]><rss><channel/></rss>']:
            with self.assertRaises(Exception): parse_feed(raw, NOW)

    def test_only_google_article_links_and_escaped_titles(self):
        for link in ['http://news.google.com/rss/articles/abc',
                     'https://news.google.com.evil.test/rss/articles/abc',
                     'https://127.0.0.1/rss/articles/abc',
                     'https://news.google.com/rss/articles/abc?x=)attack',
                     'https://news.google.com:443/rss/articles/abc']:
            self.assertEqual(parse_feed(feed(item(link=link)), NOW), [])
        title = parse_feed(feed(item(title='[제목](유도)')), NOW)[0]['title']
        self.assertEqual(title, r'\[제목\]\(유도\)')
