import base64
import io
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts/yaniko'))
import video_analysis as analysis


def fixture():
    raw=b''.join((8).to_bytes(4,'big')+box for box in (b'ftyp',b'moov',b'mdat'))
    return {'query':'프랑스어 대사의 뜻을 알려줘','video':base64.b64encode(raw).decode()}


class AnalysisTests(unittest.TestCase):
    def test_fixed_request_rejects_extra_routes_and_invalid_video(self):
        self.assertEqual(analysis.validate_request(fixture()),fixture())
        for extra in ({'model':'other'},{'url':'https://example.com'},{'video':'invalid'},{'query':'x'*16001}):
            with self.assertRaises(analysis.AnalysisError):analysis.validate_request(dict(fixture(),**extra))

    def test_youtube_selection_and_url_boundary(self):
        url = 'https://www.youtube.com/watch?v=Umq0d_nXqDc'
        for source in ['https://youtu.be/Umq0d_nXqDc?si=abc', url + '&t=20',
                       'https://m.youtube.com/shorts/Umq0d_nXqDc']:
            self.assertEqual(analysis.youtube_request('요약해줘 ' + source), url)
        self.assertEqual(analysis.youtube_request('요약해줘', [{'text': url}]), url)
        self.assertIsNone(analysis.youtube_request('이 링크 기억해줘 ' + url))
        self.assertIsNone(analysis.youtube_request('안녕', [{'text': url}]))
        for source in ['https://youtube.com.evil/watch?v=Umq0d_nXqDc',
                       'https://user@youtube.com/watch?v=Umq0d_nXqDc',
                       'https://youtube.com:443/watch?v=Umq0d_nXqDc',
                       'https://youtube.com/playlist?list=abc']:
            with self.assertRaises(analysis.AnalysisError):
                analysis.validate_request({'query': '요약', 'youtube_url': source})
        with self.assertRaises(analysis.AnalysisError):
            analysis.youtube_request('요약 ' + url + ' https://youtu.be/abcdefghijk')
        with self.assertRaises(analysis.AnalysisError):
            analysis.validate_request(dict(fixture(), youtube_url=url))

    def test_youtube_native_receipt_and_thinking_accounting(self):
        for model, finish in [(analysis.MODEL, 'STOP'), ('gemini-helium', 'STOP'),
                              ('gemini-4-hydrogen', 'STOP'), ('wrong', 'STOP'), (analysis.MODEL, 'MAX_TOKENS')]:
            raw = {'modelVersion': model, 'candidates': [{'finishReason': finish,
                'content': {'parts': [{'text': 'private thought', 'thought': True}, {'text': '영상 요약이다냐.'}]}}],
                'usageMetadata': {'promptTokenCount': 100, 'cachedContentTokenCount': 10,
                                  'candidatesTokenCount': 20, 'thoughtsTokenCount': 5}}
            res=Mock(status=200);res.read1=io.BytesIO(json.dumps(raw).encode()).read
            conn=Mock();conn.getresponse.return_value=res;usage=Mock()
            payload={'query': '영상 요약', 'youtube_url': 'https://www.youtube.com/watch?v=Umq0d_nXqDc'}
            with patch('video_analysis.http.client.HTTPSConnection',return_value=conn),patch('video_analysis.Path.read_text',return_value='야니코'):
                if model not in analysis.YOUTUBE_MODEL_VERSIONS or finish != 'STOP':
                    with self.assertRaises(analysis.AnalysisError):analysis.analyze('fake',payload,usage)
                    continue
                self.assertEqual(analysis.analyze('fake',payload,usage), {'text':'영상 요약이다냐.'})
            args=conn.request.call_args.args
            self.assertEqual(args[1], '/v1beta/models/'+analysis.API_MODEL+':generateContent')
            body=json.loads(args[2])
            self.assertEqual(body['contents'][0]['parts'][1]['fileData']['fileUri'],payload['youtube_url'])
            self.assertEqual(body['generationConfig']['thinkingConfig']['thinkingLevel'],'LOW')
            usage.assert_called_once_with({'input':100,'cached':10,'output':25},'reported')

    def test_model_mismatch_and_incomplete_never_return_answer(self):
        for model,finish in [('wrong','stop'),(analysis.API_MODEL,'length')]:
            raw={'model':model,'choices':[{'finish_reason':finish,'message':{'content':'partial'}}]}
            res=Mock(status=200);res.read1=io.BytesIO(json.dumps(raw).encode()).read
            conn=Mock();conn.getresponse.return_value=res
            with patch('video_analysis.http.client.HTTPSConnection',return_value=conn),patch('video_analysis.Path.read_text',return_value='yaniko'):
                with self.assertRaises(analysis.AnalysisError):analysis.analyze('fake',fixture(),Mock())

class EndpointTests(unittest.TestCase):
    def test_worker_proxy_uid_slots_failures_and_accounting(self):
        import tempfile,threading
        from test_yaniko_discord_worker import w
        from test_yaniko_proxy import proxy
        for module in (w,proxy):
            with tempfile.TemporaryDirectory() as directory:
                server=module.UsageServer(directory+'/s',module.UsageHandler) if module is proxy else module.Server(directory+'/s',module.Handler)
                if module is proxy:
                    backend=module.Server(directory+'/backend',module.Handler)
                    backend.litellm_credential='fake';backend.ledger_dir=directory;server.model_server=backend
                    peer=patch.object(module,'peer_uid',return_value=1003);peer.start()
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                def request(body, path=analysis.PATH):
                    c=analysis.UnixConnection(directory+'/s',timeout=3)
                    c.request('POST',path,json.dumps(body),{'Content-Type':'application/json'})
                    r=c.getresponse();raw=r.read();c.close();return r.status, json.loads(raw) if path == analysis.PATH else None
                try:
                    self.assertIn(request({'prompt': 'synthetic video'}, '/v1/video')[0], (403, 404))
                    name='analyze' if module is proxy else 'request'
                    with patch.object(analysis,name) as invoke:
                        self.assertEqual(request(dict(fixture(),model='other'))[0],400);invoke.assert_not_called()
                        slot=backend.video_slot if module is proxy else server.slot
                        slot.acquire()
                        try:self.assertEqual(request(fixture())[0],429)
                        finally:slot.release()
                        def complete(*args, **kwargs):
                            if module is w:self.assertTrue(server.slot.locked())
                            else:args[2]({'input':100,'cached':0,'output':20},'reported')
                            return {'text':'목요일이란 뜻이다냐.'}
                        invoke.side_effect=complete
                        self.assertEqual(request(fixture()),(200,{'text':'목요일이란 뜻이다냐.'}))
                        invoke.side_effect=analysis.AnalysisError('timeout')
                        self.assertEqual(request(fixture()),(502,{'error_category':'timeout'}))
                    self.assertTrue(slot.acquire(timeout=2));slot.release()
                    if module is w:self.assertFalse(server.slot.locked())
                    else:
                        totals=proxy.read_ledger(directory)
                        self.assertEqual(totals['totals'][analysis.MODEL]['input'],100)
                        with patch.object(module,'peer_uid',return_value=9999):
                            c=analysis.UnixConnection(directory+'/s',timeout=3);c.request('POST',analysis.PATH,json.dumps(fixture()),{'Content-Type':'application/json'});r=c.getresponse();self.assertEqual(r.status,403);r.read();c.close()
                finally:
                    server.shutdown();server.server_close();thread.join()
                    if module is proxy:peer.stop();backend.server_close()
