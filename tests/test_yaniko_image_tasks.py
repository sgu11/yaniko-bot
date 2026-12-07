import base64
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock,patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts/yaniko'))
import image_tasks as tasks
import generated_image as g
from PIL import Image

def picture():
    out=io.BytesIO();Image.new('RGB',(400,300),'white').save(out,'PNG')
    return {'mime':'image/png','b64':base64.b64encode(out.getvalue()).decode()}

def region():
    return {'id':1,'location':'upper-left account balance','source':'Balance 125 USD',
            'target':'잔액 125 USD','uncertain':False}

def approved(corrections=None):
    return {'approved':True,'issues':[],'corrections':corrections or []}

class TranslationTests(unittest.TestCase):
    def tearDown(self):g.end_turn()

    def post_query(self, request='한국어로 번역해서 다시 그려줘'):
        return json.dumps({'task':'x_image_translation', 'request':request,
                           'post_text':'Welcome 125 https://t.co/abc'}, ensure_ascii=False)

    def test_default_x_post_stops_after_one_call_or_keeps_caption_after_review(self):
        caption = '환영합니다 125 https://t.co/abc'
        comment = '사진이 포근해 보인다냐.'
        request = self.post_query(tasks.DEFAULT_IMAGE_INSTRUCTION)
        generate = Mock()
        for needs_translation in (False, None):
            infer = Mock(return_value={'needs_translation': needs_translation, 'description': comment,
                                       'post_translation': caption})
            with patch.object(tasks.time, 'monotonic', return_value=10):
                result = tasks.translate_image(request, picture(), infer=infer, generate=generate)
                self.assertTrue(result['ok'])
                self.assertTrue(result['text'].startswith(caption + '\n\n' + comment))
                self.assertEqual('확인하지 못했다냐' in result['text'], needs_translation is None)
            infer.assert_called_once()
            self.assertIn('~냐', infer.call_args.args[0])
            self.assertEqual(infer.call_args.args[3], 55)
        plan = {'needs_translation': True, 'regions': [region()], 'description': comment,
                'post_translation': caption}
        reject = {'approved': False, 'issues': ['unclear'], 'corrections': [],
                  'post_translation': caption, 'post_translation_verified': True}
        infer = Mock(side_effect=[deepcopy(plan), reject])
        result = tasks.translate_image(request, picture(), infer=infer, generate=generate)
        self.assertTrue(result['ok'])
        self.assertIn(caption, result['text'])
        self.assertEqual(infer.call_count, 2)
        generate.assert_not_called()
        infer = Mock(side_effect=[deepcopy(plan), dict(approved(), post_translation=caption)])
        generate.return_value = {'ok': True}
        self.assertEqual(tasks.translate_image(request, picture(), infer=infer, generate=generate)['text'],
                         caption + '\n\n' + comment)
        generate.assert_called_once()

    def test_global_review_failure_never_renders(self):
        generate = Mock()
        plan = {'regions':[region()], 'post_translation':'환영합니다 125 https://t.co/abc'}
        review = dict(approved(), approved=False, post_translation='환영합니다 125 https://t.co/abc')
        infer = Mock(side_effect=[plan, review])
        with self.assertRaises(tasks.TranslationError):
            tasks.translate_image(self.post_query(), picture(), infer=infer, generate=generate)
        self.assertEqual(infer.call_count, 2)
        generate.assert_not_called()

    def partial_review(self):
        return {'approved':False,'issues':['second region occluded'], 'corrections':[],
                'verified_ids':[1],'unresolved_ids':[2],
                'post_translation':'환영합니다 125 https://t.co/abc', 'post_translation_verified':True}

    def test_partial_review_rejects_incomplete_overlapping_or_empty_partitions(self):
        rows=[region(),dict(region(),id=2,uncertain=True)]
        for verified,unresolved in (([1],[1,2]),([1],[3]),([], [1,2]),([1],[]),([1,1],[2])):
            review={'approved':False,'issues':['unreadable'],'corrections':[],
                    'verified_ids':verified,'unresolved_ids':unresolved}
            with self.assertRaises(tasks.TranslationError):tasks.verified_subset(rows,review)

    def test_partial_image_review_keeps_image_when_caption_is_unverified(self):
        for flag in (False,None):
            review=self.partial_review();review['post_translation_verified']=flag
            generate=Mock(return_value={'ok': True})
            plan = {'regions':[region(),dict(region(),id=2,uncertain=True)],'post_translation':'초안 125 https://t.co/abc'}
            infer = Mock(side_effect=[plan, review])
            result = tasks.translate_image(self.post_query(), picture(), infer=infer, generate=generate)
            self.assertEqual(infer.call_count, 2)
            self.assertEqual(result['regions'], 1)
            self.assertIn('본문 번역은 검증하지 못했다', result['text'])
            self.assertNotIn('환영합니다', result['text'])
            self.assertIn('1곳은 원문으로 남겼다', result['text'])
            generate.assert_called_once()

    def test_partial_review_keeps_numeric_and_uncertain_region_guards(self):
        rows=[dict(region(),uncertain=True),dict(region(),id=2,uncertain=True)]
        review={'approved':False,'issues':['unreadable'],'corrections':[], 'verified_ids':[1],'unresolved_ids':[2]}
        selected,verified,_=tasks.verified_subset(rows,review)
        with self.assertRaisesRegex(tasks.TranslationError,'source_still_uncertain'):
            tasks.reviewed_regions(selected,verified,preserve_numbers=True)
        verified['corrections']=[{'id':1,'source':'Balance 125 USD','target':'잔액 999 USD'}]
        with self.assertRaisesRegex(tasks.TranslationError,'numeric_meaning_changed'):
            tasks.reviewed_regions(selected,verified,preserve_numbers=True)
        query = json.dumps({'task': 'x_image_translation', 'request': tasks.DEFAULT_IMAGE_INSTRUCTION, 'post_text': ''})
        plan = {'needs_translation': True, 'regions': [region(), dict(region(), id=2, target='잔액 999 USD'),
                                                     dict(region(), id=3, uncertain=True)]}
        infer = Mock(side_effect=[plan, approved()])
        generate = Mock(return_value={'ok': True})
        result = tasks.translate_image(query, picture(), infer=infer, generate=generate)
        self.assertEqual(infer.call_count, 2)
        self.assertTrue(all('post_text' not in call.args[1] for call in infer.call_args_list))
        self.assertEqual(result['regions'], 1)
        self.assertIn('숫자가 일치하지 않는 1곳', result['text'])
        self.assertIn('판독이 불확실한 1곳', result['text'])
        self.assertEqual([row['id'] for row in json.loads(generate.call_args.args[0]['prompt'])['regions']], [1])

    def test_region_contract_rejects_missing_duplicate_or_coordinate_data(self):
        for rows in ([],[region(),region()],[dict(region(),location='')],[dict(region(),box=[1,2,3,4])]):
            with self.assertRaises(tasks.TranslationError):tasks.validate_regions({'regions':rows})

    def test_uncertain_source_needs_explicit_review_resolution(self):
        rows=[dict(region(),uncertain=True)]
        with self.assertRaises(tasks.TranslationError):tasks.reviewed_regions(rows,approved(),preserve_numbers=True)
        correction={'id':1,'source':'Balance 125 USD','target':'잔고 125 USD'}
        self.assertEqual(tasks.reviewed_regions(rows,approved([correction]),preserve_numbers=True)[0]['target'],'잔고 125 USD')

    def test_review_rejects_unknown_ids_duplicate_corrections_and_numeric_changes(self):
        good={'id':1,'source':'Balance 125 USD','target':'잔고 125 USD'}
        for edits in ([dict(good,id=2)],[good,good],[dict(good,target='잔고 123 USD')]):
            with self.assertRaises(tasks.TranslationError):tasks.reviewed_regions([region()],approved(edits),preserve_numbers=True)
        self.assertEqual(tasks.reviewed_regions([region()],approved([dict(good,target='잔고 123 USD')]),preserve_numbers=False)[0]['target'],'잔고 123 USD')

    def test_scene_numeral_equivalence_rejects_changed_or_unrelated_numbers(self):
        for source, target in (
                ('场景一', '장면 2'), ('场景四', '장면 3'),
                ('场景十一', '장면 10'), ('一般情况', '일반 상황 1'),
                ('场景一：125 USD', '장면 1: 123 USD'),
                ('场景二：v1.2', '장면 2: v1.3'),
                ('场景三：2026/09/20', '장면 3: 2026/09/21'),
                ('场景一：125 USD', '장면 1'),
                ('场景一：125 USD', '장면 1: 125 USD 125')):
            with self.subTest(source=source, target=target):
                row = dict(region(), source=source, target=target)
                with self.assertRaisesRegex(tasks.TranslationError, 'numeric_meaning_changed'):
                    tasks.reviewed_regions([row], approved(), preserve_numbers=True)
        self.assertTrue(tasks.numbers_preserved('一般情况 125', '일반 상황 125'))
        self.assertTrue(tasks.numbers_preserved('场景一', '장면 하나'))

    def test_transport_rejects_model_mismatch_and_tool_output(self):
        response=Mock(status=200);response.getheader.return_value='application/json'
        for model, output, reason in (
                ('wrong', [], 'vision_model_mismatch'),
                ('gpt-6-luna', [], 'vision_model_mismatch'),
                ('google/gemini-4-hydrogen', [{'type':'function_call'}], 'unexpected_vision_output')):
            response.read.return_value=json.dumps({'status':'completed','model':model,'output':output}).encode()
            with patch.object(tasks.http.client,'HTTPConnection') as factory:
                factory.return_value.getresponse.return_value=response
                with self.assertRaisesRegex(tasks.TranslationError, reason):
                    tasks.vision_json('read', {}, [], time.monotonic()+5)
                self.assertEqual(factory.return_value.request.call_args.args[1],'/v1/image-text')
        luna = {'model': 'gpt-6-luna', 'api_model': 'openai/gpt-6-luna'}
        self.assertTrue(tasks.model_matches('gpt-6-luna', luna))
        self.assertTrue(tasks.model_matches('openai/gpt-6-luna', luna))
        self.assertFalse(tasks.model_matches('gpt-6-luna-2026', luna))
        self.assertFalse(tasks.model_matches('google/gemini-4-hydrogen', luna))
        infer = Mock(side_effect=tasks.TranslationError('vision_model_mismatch'))
        generate = Mock()
        with self.assertRaisesRegex(tasks.TranslationError, 'vision_model_mismatch') as context:
            tasks.translate_image('번역해줘', picture(), infer=infer, generate=generate)
        infer.assert_called_once()
        generate.assert_not_called()
        self.assertEqual(context.exception.diagnostics, [
            {'phase': 'plan', 'reason': 'vision_model_mismatch', 'attempt': 1, 'retrying': False}])

class DeadlineTests(unittest.TestCase):
    def test_slow_call_uses_remaining_shared_budget_and_timeout_is_classified(self):
        with patch.object(tasks.time, 'monotonic', return_value=40), patch.object(tasks.http.client, 'HTTPConnection') as factory:
            factory.return_value.getresponse.side_effect = TimeoutError()
            with self.assertRaisesRegex(tasks.TranslationError, 'translation_timeout'):
                tasks.vision_json('read', {}, [], 190)
            self.assertEqual(factory.call_args.kwargs['timeout'], 150)
            factory.return_value.close.assert_called_once()
        with patch.object(tasks.time, 'monotonic', return_value=191), patch.object(tasks.http.client, 'HTTPConnection') as factory:
            with self.assertRaisesRegex(tasks.TranslationError, 'translation_timeout'):
                tasks.vision_json('review', {}, [], 190)
            factory.assert_not_called()


class ReviewAdditionTests(unittest.TestCase):
    def test_duplicate_uncertain_wrong_number_and_excess_additions_fail(self):
        added = dict(region(), id=2)
        for additions in ([region()], [dict(added,uncertain=True)], [dict(added,target='잔액 999 USD')],
                          [dict(region(),id=i) for i in range(2,26)]):
            with self.assertRaises(tasks.TranslationError):
                tasks.reviewed_regions([region()],dict(approved(),additions=additions),preserve_numbers=True)
