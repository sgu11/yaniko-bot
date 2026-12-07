"""Bounded jpg/png receipt; synthetic fixtures only, no network in these tests."""
import asyncio
import importlib.util
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

SPEC = importlib.util.spec_from_file_location(
    'hermes_attach_image', Path(__file__).resolve().parents[1] / 'scripts/yaniko/attach_image.py')
attach = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(attach)


def photo(fmt='PNG', size=(64, 48)):
    from PIL import Image
    stream = BytesIO()
    Image.new('RGB', size, '#203080').save(stream, format=fmt)
    return stream.getvalue()


def item(content_type='image/png', size=1000,
         url='https://cdn.discordapp.com/attachments/1/2/a.png?ex=abc&hm=def'):
    return NS(content_type=content_type, size=size, url=url, filename='a.png')


class GateTests(unittest.TestCase):
    def test_non_image_oversize_excess_or_unshaped_stay_ignored(self):
        gif = item('image/gif', 100, 'https://cdn.discordapp.com/attachments/1/2/a.gif')
        self.assertIsNone(attach.receivable_attachments(NS(attachments=[gif])))
        self.assertIsNone(attach.receivable_attachments(NS(attachments=[item('image/png', 0)])))
        self.assertIsNone(attach.receivable_attachments(
            NS(attachments=[item('image/png', attach.MAX_IMAGE_BYTES + 1)])))
        self.assertIsNone(attach.receivable_attachments(NS(attachments=[item(), item(), item()])))
        self.assertIsNone(attach.receivable_attachments(NS(attachments=[item('image/png', 'big')])))
        self.assertIsNone(attach.receivable_attachments(NS(attachments=[item('image/png', 100, None)])))
        self.assertIsNone(attach.receivable_attachments(NS(attachments='not-a-list')))


class TargetTests(unittest.TestCase):
    def test_only_signed_cdn_targets(self):
        attach.validate_target(item().url)
        for url in ('http://cdn.discordapp.com/attachments/1/2/a.png',
                    'https://cdn.discordapp.com.evil/attachments/1/2/a.png',
                    'https://cdn.discordapp.com/avatars/1/2/a.png',
                    'https://cdn.discordapp.com/attachments/1/2/a.png#frag',
                    'https://user@cdn.discordapp.com/attachments/1/2/a.png',
                    'https://cdn.discordapp.com:8443/attachments/1/2/a.png',
                    'https://example.invalid/attachments/1/2/a.png'):
            with self.subTest(url=url), self.assertRaises(attach.AttachmentError):
                attach.validate_target(url)


class ImageTests(unittest.TestCase):
    def test_mismatch_truncation_shape_and_size_fail(self):
        self.assertEqual(attach.validate_image(photo('PNG'), 'image/png'), photo('PNG'))
        with self.assertRaises(attach.AttachmentError):
            attach.validate_image(photo('JPEG'), 'image/png')
        with self.assertRaises(attach.AttachmentError):
            attach.validate_image(photo('PNG')[:30], 'image/png')
        with self.assertRaises(attach.AttachmentError):
            attach.validate_image(photo('PNG', (8, 8)), 'image/png')
        with self.assertRaises(attach.AttachmentError):
            attach.validate_image(b'x' * (attach.MAX_IMAGE_BYTES + 1), 'image/png')
        output = BytesIO()
        from PIL import Image
        Image.new('RGB', (100, 100), 'white').save(
            output, format='PNG', save_all=True,
            append_images=[Image.new('RGB', (100, 100), 'black')])
        with self.assertRaises(attach.AttachmentError):
            attach.validate_image(output.getvalue(), 'image/png')


class ModelPrepTests(unittest.TestCase):
    def test_downscale_strips_metadata_and_stays_bounded(self):
        from PIL import Image
        source = BytesIO()
        Image.new('RGB', (3000, 2000), '#803020').save(source, format='PNG')
        prepared = attach.prepare_for_model(source.getvalue())
        with Image.open(BytesIO(prepared)) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertLessEqual(max(image.width, image.height), attach.MODEL_MAX_DIMENSION)
            self.assertIsNone(image.info.get('exif'))
        self.assertLessEqual(len(prepared), attach.MODEL_MAX_BYTES)
        high_detail = attach.prepare_for_model(source.getvalue(), high_detail=True, max_bytes=20000)
        with Image.open(BytesIO(high_detail)) as image:
            self.assertEqual(image.size, (2048, 1365))
            self.assertIsNone(image.info.get('exif'))
        self.assertLessEqual(len(high_detail), 20000)

    def test_model_image_envelope(self):
        self.assertTrue(attach.valid_model_image({'mime': 'image/jpeg', 'b64': 'QUJD'}))
        for value in ({'mime': 'image/gif', 'b64': 'QUJD'}, {'mime': 'image/jpeg', 'b64': ''},
                      {'mime': 'image/jpeg'}, {'mime': 'image/jpeg', 'b64': '***'},
                      {'mime': 'image/jpeg', 'b64': 'Q' * (attach.MODEL_MAX_B64 + 1)},
                      'QUJD', None):
            with self.subTest(value=str(value)[:30]):
                self.assertFalse(attach.valid_model_image(value))


class FetchTests(unittest.IsolatedAsyncioTestCase):
    def session(self, responses, calls, options):
        class Response:
            def __init__(self, spec):
                self.spec = spec
                self.status = spec.get('status', 200)
                self.content_length = spec.get('length', len(spec.get('body', b'')))
                self.headers = dict(spec.get('headers', {}))
                self.content = self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def iter_chunked(self, size):
                yield self.spec.get('body', b'')

        class Session:
            def __init__(self, **kwargs):
                options.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url, **kwargs):
                calls.append((url, kwargs))
                return Response(responses.pop(0))

        return Session

    async def drive(self, files, responses):
        import sys
        calls, options = [], []
        fake = NS(ClientSession=self.session(responses, calls, options),
                  ClientError=ConnectionError, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: 'no-cookies')
        with patch.dict(sys.modules, {'aiohttp': fake}):
            result = await attach.fetch_attachments(files)
        return result, calls, options

    async def test_success_uses_keyless_session_without_redirects(self):
        body = photo('PNG')
        images, calls, options = await self.drive(
            [item()], [{'body': body, 'headers': {'Content-Type': 'image/png'}}])
        self.assertEqual(images, [body])
        self.assertIs(calls[0][1]['allow_redirects'], False)
        self.assertFalse(options[0]['trust_env'])
        self.assertEqual(options[0]['cookie_jar'], 'no-cookies')

    async def test_cross_host_endless_wrong_type_and_oversize_fail(self):
        body = photo('PNG')
        cases = [
            ([item()], [{'status': 302, 'headers': {'Location': 'https://example.invalid/x'}, 'body': b''}]),
            ([item()], [{'status': 302, 'headers': {'Location': '/attachments/1/2/a.png'}, 'body': b''},
                        {'status': 302, 'headers': {'Location': '/attachments/1/2/b.png'}, 'body': b''},
                        {'status': 302, 'headers': {'Location': '/attachments/1/2/c.png'}, 'body': b''}]),
            ([item()], [{'status': 404, 'body': b''}]),
            ([item()], [{'body': body, 'headers': {'Content-Type': 'image/gif'}}]),
            ([item()], [{'body': body, 'length': attach.MAX_IMAGE_BYTES + 1,
                         'headers': {'Content-Type': 'image/png'}}]),
        ]
        for files, responses in cases:
            with self.subTest(responses=len(responses)), self.assertRaises(attach.AttachmentError):
                await self.drive(files, responses)

    async def test_hung_request_times_out_without_raw_exception(self):
        import sys
        fake = NS(ClientSession=Mock(side_effect=asyncio.TimeoutError),
                  ClientError=ConnectionError, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: None)
        with patch.dict(sys.modules, {'aiohttp': fake}):
            with self.assertRaises(attach.AttachmentError) as caught:
                await attach.fetch_attachments([item()])
            self.assertEqual(caught.exception.category, "timeout")


if __name__ == '__main__':
    unittest.main()

class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failure_kind_survives_retry_and_no_raw_details(self):
        import sys
        for failure, expected in ((TimeoutError('private'), 'timeout'),(OSError('private'),'download')):
            with patch.dict(sys.modules, {'aiohttp': NS(ClientError=ConnectionError)}), \
                 patch.object(attach, 'fetch_one', new=AsyncMock(side_effect=failure)) as fetch, \
                 patch.object(attach.asyncio, 'sleep', new=AsyncMock()):
                with self.assertRaises(attach.AttachmentError) as caught:
                    await attach.fetch_with_retry(None,item(),100)
                self.assertEqual(caught.exception.category,expected)
                self.assertEqual(fetch.await_count,2)
                self.assertNotIn('private',str(caught.exception))

    async def test_permanent_failure_is_not_retried(self):
        import sys
        for category in ('too_large','dimensions','format','corrupt','source_unavailable'):
            with patch.dict(sys.modules, {'aiohttp': NS(ClientError=ConnectionError)}), \
                 patch.object(attach, 'fetch_one', new=AsyncMock(side_effect=attach.AttachmentError(category))) as fetch:
                with self.assertRaises(attach.AttachmentError) as caught:
                    await attach.fetch_with_retry(None,item(),100)
                self.assertEqual(caught.exception.category,category)
                self.assertEqual(fetch.await_count,1)

class HTTPRetryTests(unittest.IsolatedAsyncioTestCase):
    session = FetchTests.session
    drive = FetchTests.drive

    async def test_total_budget_still_bounds_retries(self):
        async def stall(*args, **kwargs):
            await asyncio.sleep(10)
        with patch.object(attach, 'fetch_one', side_effect=stall), patch.object(attach, 'TOTAL_TIMEOUT', .01):
            with self.assertRaises(attach.AttachmentError) as caught:
                await self.drive([item()], [])
        self.assertEqual(caught.exception.category,'timeout')
