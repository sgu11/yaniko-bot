"""Per-call fallback must preserve selection, content boundaries and accounting."""
import io,json
from unittest.mock import Mock,patch
import unittest
import test_yaniko_proxy as fixtures
from test_yaniko_generated_image import fixture
p=fixtures.proxy

def connection(status, value, content_type='application/json'):
    raw=value if isinstance(value,bytes) else json.dumps(value).encode()
    response=Mock(status=status)
    response.getheader.return_value=content_type
    response.read1=io.BytesIO(raw).read
    conn=Mock(sock=None);conn.getresponse.return_value=response
    return conn

def answer(model):
    return {'model':model,'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'{"ok":true}'}]}],
            'usage':{'input_tokens':5,'output_tokens':2}}

class FallbackTests(unittest.TestCase):
    setUp=fixtures.ProxyTests.setUp
    tearDown=fixtures.ProxyTests.tearDown
    request=fixtures.ProxyTests.request

    def test_failure_stops_after_one_fallback_and_bad_request_never_falls_back(self):
        self.server.image_credential=self.server.litellm_credential='fake'
        for code,expected_calls in [(503,2),(400,1),(401,1),(403,1)]:
            conns=[connection(code,{'error':{'code':'unavailable'}}),connection(503,{'error':{'code':'service_overload'}})]
            with patch.object(p.http.client,'HTTPSConnection',side_effect=conns) as create:
                status,_,_=self.request('POST','/v1/responses',json.dumps({'model':p.MODEL}))
            self.assertEqual(create.call_count,expected_calls)
            self.assertEqual(status,502 if code==503 else code)

    def test_image_edit_fallback_preserves_wire_shape_and_actual_usage_model(self):
        self.server.image_credential=self.server.litellm_credential='fake'
        for primary,fallback in [('flare','sunburst'),('sunburst','flare')]:
            failed=connection(503,{'error':{'code':'service_overload'}})
            success=connection(200,{'model':p.IMAGE_PROFILES[fallback].get('api_model',p.IMAGE_PROFILES[fallback]['model']),'data':[{'b64_json':fixture()['b64']}]})
            with patch.object(p.http.client,'HTTPSConnection',side_effect=[failed,success]),patch.object(p,'record_usage',return_value=True) as usage:
                status,_,_=self.request('POST','/v1/images/edits',json.dumps({'prompt':'blue square','image':fixture(),'image_profile':primary}))
            self.assertEqual(status,200)
            raw, headers = success.request.call_args.args[2:]
            self.assertTrue(headers['Content-Type'].startswith('multipart/form-data; boundary='))
            self.assertIn(p.IMAGE_PROFILES[fallback]['api_model'].encode(), raw)
            self.assertIn(b'name="image"; filename="source.png"', raw)
            self.assertEqual([c.args[1] for c in usage.call_args_list],[p.IMAGE_PROFILES[primary]['model'],p.IMAGE_PROFILES[fallback]['model']])

    def test_content_refusal_does_not_fall_back(self):
        self.server.image_credential=self.server.litellm_credential='fake'
        failed=connection(400,{'error':{'code':'content_policy_violation'}})
        with patch.object(p.http.client,'HTTPSConnection',return_value=failed) as create:
            status,_,raw=self.request('POST','/v1/images/generations',json.dumps({'prompt':'synthetic'}))
        self.assertEqual(status,400);self.assertEqual(create.call_count,1)
        self.assertEqual(json.loads(raw)['error_category'],'image_content_rejected')
