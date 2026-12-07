import copy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/yaniko'))
import naver_stock as n

NOW = datetime(2026,9,17,13,0,tzinfo=timezone.utc)
def data():
    return {'meta':{'mock':False,'env':'real','source':'KIS inquire-price (FHMIF10000000)'},
            'quotes':[{'session':'day','symbol':'A01612','price':1000},
                      {'session':'night','symbol':'A01612','price':1010,'change':10,
                       'changeRate':1,'updatedAt':'2026-09-17T13:00:00Z'}]}

class NightTests(unittest.IsolatedAsyncioTestCase):
    def test_only_fixed_public_endpoint_is_allowed(self):
        n.validate_target(n.NIGHT_URL,{})
        for url,params in [(n.NIGHT_URL,{'token':'no'}),(n.NIGHT_URL+'?x=1',{}),(n.NIGHT_URL.replace('/api/futures','/api/visitors'),{})]:
            with self.assertRaises(n.ProviderError):n.validate_target(url,params)
