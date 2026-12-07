"""Accounting context expiry and Unix-socket authorization boundaries."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import test_yaniko_proxy as pt


class AccountingTests(unittest.TestCase):
    def row(self, **extra):
        return {'ts': int(time.time()), 'model': 'muse-spark-1.3-contributor', 'origin': 'discord',
                'input': 100, 'cached': 20, 'output': 10, **extra}

    def test_context_ignores_prompt_and_expires(self):
        with tempfile.TemporaryDirectory() as directory:
            with pt.proxy.Server(str(Path(directory) / 'proxy.sock'), pt.proxy.Handler) as server:
                with patch.object(pt.proxy.time, 'monotonic', return_value=10):
                    self.assertTrue(server.register_usage_turn('a' * 32, 'discord'))
                    self.assertFalse(server.register_usage_turn('a' * 32, 'other'))
                    self.assertEqual(server.usage_context('a' * 32), ('discord', 'a' * 32))
                    self.assertEqual(server.usage_context(None), ('other', None))
                with patch.object(pt.proxy.time, 'monotonic', return_value=310):
                    self.assertEqual(server.usage_context('a' * 32), ('other', None))

    def test_accounting_socket_context_uid_boundary_and_totals(self):
        import threading
        with tempfile.TemporaryDirectory() as directory:
            endpoint=str(Path(directory)/'usage.sock')
            server=pt.proxy.UsageServer(endpoint,pt.proxy.UsageHandler)
            backend=pt.proxy.Server(str(Path(directory)/'proxy.sock'),pt.proxy.Handler)
            server.model_server=backend
            server.ledger_dir=directory
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                def request(method,url,body=None):
                    client=pt.UnixClient(endpoint)
                    client.request(method,url,body,{'Content-Type':'application/json'})
                    response=client.getresponse();result=(response.status,response.read());client.close();return result
                body=json.dumps({'origin':'discord','turn_id':'a'*32})
                with patch.object(pt.proxy,'peer_uid',return_value=306608):
                    self.assertEqual(request('POST','/v1/context',body)[0],403)
                self.assertEqual(backend.usage_context('a'*32),('other',None))
                with patch.object(pt.proxy,'peer_uid',return_value=1003):
                    self.assertEqual(request('POST','/v1/context',body)[0],200)
                    self.assertEqual(backend.usage_context('a'*32),('discord','a'*32))
                    self.assertEqual(request('DELETE','/v1/context',json.dumps({'turn_id':'a'*32}))[0],200)
                    self.assertEqual(backend.usage_context('a'*32),('other',None))
                    self.assertEqual(request('POST','/v1/context',json.dumps({'origin':'discord','turn_id':'private-user-id'}))[0],400)
                    Path(directory,'usage-202609.jsonl').write_text(json.dumps(self.row())+'\n')
                    code,raw=request('GET','/v1/totals')
                    self.assertEqual(code,200)
                    self.assertEqual(json.loads(raw)['totals']['muse-spark-1.3-contributor']['input'],100)
                    Path(directory,'usage-202609.jsonl').write_text('{')
                    self.assertEqual(request('GET','/v1/totals')[0],503)
            finally:
                server.shutdown();server.server_close();thread.join();backend.server_close()
