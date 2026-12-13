"""Operator-owned, fixed image-generation profiles shared by host proxy and relay."""
import json
from pathlib import Path

from model_profiles import LITELLM_CREDENTIAL, LITELLM_HOST

IMAGE_PROFILES = {
    'flare': {'provider': 'litellm', 'model': 'gpt-image-2.6-flare',
                  'api_model': 'openai/gpt-image-2.6-flare',
                  'host': LITELLM_HOST, 'path': '/v1/images/generations',
                  'credential': LITELLM_CREDENTIAL, 'quality': 'low', 'resolution': '1k',
                  'usd_per_image': 200 * 30 / 1000000,
                  'price_source': 'Legacy GPT low/1K estimate $0.006 retained provisionally; GPT Image 2.6 pricing unverified'},
    'sunburst': {'provider': 'litellm', 'model': 'gpt-image-2.6-sunburst',
                  'api_model': 'openai/gpt-image-2.6-sunburst',
                  'host': LITELLM_HOST, 'path': '/v1/images/generations',
                  'credential': LITELLM_CREDENTIAL, 'quality': 'low', 'resolution': '1k',
                  'usd_per_image': 200 * 30 / 1000000,
                  'price_source': 'Legacy GPT low/1K estimate $0.006 retained provisionally; GPT Image 2.6 pricing unverified'},
    'banana': {'provider': 'litellm', 'model': 'gemini-nano-banana-3',
               'api_model': 'google/gemini-nano-banana-3', 'api_mode': 'gemini',
               'host': LITELLM_HOST, 'path': '/v1/images/generations',
               'credential': LITELLM_CREDENTIAL, 'quality': 'standard', 'resolution': '1k',
               'usd_per_image': 0.0336,
               'price_source': 'Google AI Studio 1K image output estimate, excluding input and thinking'},
}


RETIRED_IMAGE_PROFILES = frozenset({'grok-imagine'})
RETIRED_IMAGE_PRICING = {
    'grok-imagine-image-2.0': 0.04,
    'gpt-image-2': 0.006,
    'gpt-image-2.5-flare': 0.006,
    'gpt-image-2.5-sunburst': 0.006,
}

def selection_path():
    checkout = Path(__file__).resolve().parents[2] / 'config/yaniko/image-profile.json'
    return checkout if checkout.is_file() else Path('/etc/yaniko-bot/image-profile.json')


def selected_image_profile(filename=None):
    value = json.loads(Path(filename or selection_path()).read_text())
    if not isinstance(value, dict) or set(value) != {'profile'} or value['profile'] not in IMAGE_PROFILES:
        raise ValueError('invalid operator image profile')
    return {'name': value['profile'], **IMAGE_PROFILES[value['profile']]}
