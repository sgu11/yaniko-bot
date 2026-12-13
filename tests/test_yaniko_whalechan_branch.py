"""Whalechan quality pipeline: enforced anchor fusion, canonical blocks, forms."""
import base64
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
import generated_image as g

spec = importlib.util.spec_from_file_location('quality_runner', ROOT / 'scripts/yaniko/discord-turn.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def jpeg_fixture():
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (32, 32), 'blue').save(stream, 'JPEG')
    return {'mime': 'image/jpeg', 'b64': base64.b64encode(stream.getvalue()).decode()}


def branch_dir():
    tmp = tempfile.TemporaryDirectory()
    base = Path(tmp.name)
    (base / 'character-spec.md').write_text('IDENTITY-FIXTURE', encoding='utf-8')
    for form, name in (('semi-chibi', 'neutral_standing_front_isolated'),
                       ('chibi', '0067_angry_you_are_silly_reply_rendered_isolated')):
        target = base / 'assets' / form / (name + '.jpg')
        target.parent.mkdir(parents=True)
        target.write_bytes(base64.b64decode(jpeg_fixture()['b64']))
    return tmp, base


def ok_connection(image_b64):
    response = Mock(status=200)
    response.read.return_value = json.dumps({'data': [{'b64_json': image_b64}]}).encode()
    conn = Mock()
    conn.getresponse.return_value = response
    return conn


class WhalechanQualityTests(unittest.TestCase):
    def tearDown(self):
        g.end_turn()

    def test_generate_auto_attaches_anchor(self):
        anchor = jpeg_fixture()
        conn = ok_connection(anchor['b64'])
        with patch.object(g.http.client, 'HTTPConnection', return_value=conn):
            g.begin_turn([anchor])
            g.note_anchor(1)
            result = g.generate({'prompt': '딥시크쨩이 밥 먹는 모습'})
            self.assertTrue(result['ok'])
            _, path, body, _ = conn.request.call_args.args
            self.assertEqual(path, '/v1/images/edits')
            self.assertEqual(json.loads(body)['image'], anchor)
            envelope = json.loads(g.provider_prompt({'prompt': '딥시크쨩이 밥 먹는 모습'}))
            self.assertIn('whale-fin girl', envelope['prompt'])
            self.assertIn('cel shading', envelope['prompt'])

    def test_explicit_source_image_respected(self):
        attach, anchor = jpeg_fixture(), jpeg_fixture()
        conn = ok_connection(attach['b64'])
        with patch.object(g.http.client, 'HTTPConnection', return_value=conn):
            g.begin_turn([attach, anchor])
            g.note_anchor(2)
            result = g.generate({'prompt': '딥시크쨩', 'source_image': 1})
            self.assertTrue(result['ok'])
            self.assertEqual(json.loads(conn.request.call_args.args[2])['image'], attach)

    def test_canonical_block_conditional(self):
        plain = json.loads(g.provider_prompt({'prompt': '고래소녀 스티커'}))
        self.assertIn('maid outfit', plain['prompt'])
        self.assertIn('cel shading', plain['prompt'])
        self.assertNotIn('render_rule', plain)
        custom = json.loads(g.provider_prompt({'prompt': '고래소녀 스티커', 'render_style': '수채화'}))
        self.assertIn('whale-fin girl', custom['prompt'])
        self.assertNotIn('cel shading', custom['prompt'])
        self.assertEqual(custom['render_rule'], '수채화')

    def test_form_mapping(self):
        for query, expected in (('딥시크쨩 치비로 그려줘', 'chibi'),
                                ('딥시크쨩 세미치비', 'semi-chibi'),
                                ('딥시크쨩 그려줘', 'semi-chibi'),
                                ('고래소녀 슈퍼데포메', 'super-deformed'),
                                ('whalechan standard poster', 'standard'),
                                ('뚱뚱한 물고기 컴팩트', 'compact')):
            with self.subTest(query=query):
                self.assertEqual(g.whalechan_form(query), expected)

    def test_branch_support(self):
        tmp, base = branch_dir()
        try:
            spec_text, anchors = runner.whalechan_support('파란 원', None, anchor_dir=base)
            self.assertIsNone(spec_text)
            self.assertEqual(anchors, [])
            spec_text, anchors = runner.whalechan_support('딥시크쨩 치비 스티커', None, anchor_dir=base)
            self.assertIn('IDENTITY-FIXTURE', spec_text)
            self.assertIn('chibi', spec_text)
            self.assertIn('2.5', spec_text)
            self.assertNotIn('source_image=', spec_text)
            self.assertEqual(len(anchors), 1)
            g.validate_image(anchors[0])
            spec_text, anchors = runner.whalechan_support(
                '딥시크쨩', [jpeg_fixture()] * 4, anchor_dir=base)
            self.assertIsNotNone(spec_text)
            self.assertEqual(anchors, [])
        finally:
            tmp.cleanup()
        with tempfile.TemporaryDirectory() as empty:
            spec_text, anchors = runner.whalechan_support('딥시크쨩', None, anchor_dir=Path(empty))
            self.assertIsNone(spec_text)
            self.assertEqual(anchors, [])


if __name__ == '__main__':
    unittest.main()
