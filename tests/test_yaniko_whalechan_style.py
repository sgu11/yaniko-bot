"""Whale-chan keyword trigger for image generation; no network or credentials."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
import generated_image as g


class WhalechanTriggerTests(unittest.TestCase):
    def test_keywords_trigger(self):
        for query in ('딥시크쨩 그려줘', '딥시크짱 밥 먹는 모습',
                      '고래소녀 스티커', '고래 소녀 일러스트',
                      '뚱뚱한 물고기 캐릭터', 'draw whalechan',
                      'Draw Whale-Chan poster'):
            with self.subTest(query=query):
                self.assertTrue(g.is_whalechan_request(query))

    def test_ordinary_prompt_does_not_trigger(self):
        for query in ('파란 원을 그려줘', '딥시크 로고를 그려줘',
                      '고래 사진을 그려줘', '물고기 일러스트'):
            with self.subTest(query=query):
                self.assertFalse(g.is_whalechan_request(query))

    def test_provider_prompt_injects_identity_for_new_generation(self):
        body = json.loads(g.provider_prompt({'prompt': '딥시크쨩이 밥 먹는 모습'}))
        self.assertIn('딥시크쨩이 밥 먹는 모습', body['prompt'])
        self.assertIn('whale-fin girl', body['prompt'])
        self.assertIn('whale tail', body['prompt'])
        self.assertIn(g.WHALECHAN_STYLE_BLOCK, body['prompt'])
        self.assertNotIn('render_rule', body)

    def test_provider_prompt_preserves_custom_render_style(self):
        body = json.loads(g.provider_prompt(
            {'prompt': '고래소녀 수채화', 'render_style': '수채화'}))
        self.assertIn('고래소녀 수채화', body['prompt'])
        self.assertIn('whale-fin girl', body['prompt'])
        self.assertEqual(body['render_rule'], '수채화')

    def test_edit_path_injects_identity(self):
        body = json.loads(g.provider_prompt(
            {'prompt': '뚱뚱한 물고기로 바꿔줘'}, editing=True))
        self.assertIn('뚱뚱한 물고기', body['prompt'])
        self.assertIn('whale-fin girl', body['prompt'])
        self.assertIn('Preserve all other source anatomy', body['anatomy_rule'])


if __name__ == '__main__':
    unittest.main()
