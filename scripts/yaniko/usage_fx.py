"""Naver Hana USD/KRW notice rate for internal usage cost estimates.

The relay refreshes once per KST day. Market quotes and cost estimates now
share the same bounded Naver adapter; token costs remain estimates.
"""
import json

MAX_BYTES = 65536


def parse_rate(raw):
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('rate_size')
    data = json.loads(bytes(raw).decode('utf-8'))
    if not isinstance(data, dict) or data.get('result') != 'success':
        raise ValueError('rate_shape')
    rates = data.get('rates')
    if not isinstance(rates, dict):
        raise ValueError('rate_shape')
    rate = rates.get('KRW')
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 100 <= rate <= 10000:
        raise ValueError('rate_range')
    return float(rate)


async def fetch_usd_krw():
    try:
        from naver_market import fetch_snapshot
        result = await fetch_snapshot('FX_USDKRW')
        if not result['ok']:
            return {'ok': False}
        rate = result['snapshot']['current_price']
        if not 100 <= rate <= 10000:
            return {'ok': False}
        return {'ok': True, 'rate': rate}
    except Exception:
        return {'ok': False}
