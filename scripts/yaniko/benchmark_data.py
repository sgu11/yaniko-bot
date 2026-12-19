"""Historical benchmark measurements used by the Discord /bench command."""

DATA = {
    'bot': [
        {'model': 'deepseek-flash', 'completed': 48, 'attempted': 48, 'mean': 7.2285, 'p95': 14.0641, 'quality': 88.8},
        {'model': 'gemini-4-helium', 'completed': 48, 'attempted': 48, 'mean': 9.5946, 'p95': 18.7913, 'quality': 84.1},
        {'model': 'gpt-6.3-astra', 'completed': 48, 'attempted': 48, 'mean': 10.6981, 'p95': 23.6336, 'quality': 92.1},
        {'model': 'deepseek-v4.1-flash-fast', 'completed': 47, 'attempted': 48, 'mean': 5.2762, 'p95': 11.7367, 'quality': 88.1},
        {'model': 'muse-ember-1.1', 'completed': 48, 'attempted': 48, 'mean': 5.6868, 'p95': 9.8397, 'quality': 87.2},
    ],
    'ocr': [
        {'model': 'claude-haiku-5-5', 'completed': 10, 'attempted': 10, 'mean': 5.303, 'p95': 6.002, 'quality': 85},
        {'model': 'deepseek-flash', 'completed': 10, 'attempted': 10, 'mean': 5.02, 'p95': 6.864, 'quality': 85},
        {'model': 'google/gemini-4-argon', 'completed': 10, 'attempted': 10, 'mean': 9.791, 'p95': 11.493, 'quality': 90},
        {'model': 'google/gemini-4-carbon', 'completed': 10, 'attempted': 10, 'mean': 6.695, 'p95': 9.685, 'quality': 90},
        {'model': 'google/gemini-4-hydrogen', 'completed': 10, 'attempted': 10, 'mean': 3.883, 'p95': 4.619, 'quality': 90},
        {'model': 'google/gemini-4-neon', 'completed': 10, 'attempted': 10, 'mean': 22.101, 'p95': 30.492, 'quality': 95},
        {'model': 'glm-5.3-flash', 'completed': 10, 'attempted': 10, 'mean': 4.842, 'p95': 7.234, 'quality': 75},
        {'model': 'gpt-6-luna', 'completed': 10, 'attempted': 10, 'mean': 6.911, 'p95': 8.09, 'quality': 90},
        {'model': 'gpt-6-luna-fast', 'completed': 10, 'attempted': 10, 'mean': 5.105, 'p95': 6.744, 'quality': 95},
        {'model': 'gpt-6.1-terra', 'completed': 10, 'attempted': 10, 'mean': 3.723, 'p95': 4.518, 'quality': 90},
        {'model': 'gpt-6.2-sol', 'completed': 10, 'attempted': 10, 'mean': 8.656, 'p95': 10.011, 'quality': 80},
        {'model': 'gpt-6.2-sol-fast', 'completed': 10, 'attempted': 10, 'mean': 5.683, 'p95': 6.713, 'quality': 100},
        {'model': 'gpt-6.2-sol-ultrafast', 'completed': 10, 'attempted': 10, 'mean': 3.362, 'p95': 3.87, 'quality': 80},
        {'model': 'grok-4.7', 'completed': 10, 'attempted': 10, 'mean': 10.849, 'p95': 12.754, 'quality': 95},
        {'model': 'grok-4.7-build-fast', 'completed': 10, 'attempted': 10, 'mean': 10.141, 'p95': 61.142, 'quality': 95},
        {'model': 'mimo-v2.6-flash', 'completed': 10, 'attempted': 10, 'mean': 4.677, 'p95': 7.611, 'quality': 80},
        {'model': 'muse-ember-1.1-free', 'completed': 10, 'attempted': 10, 'mean': 2.4979, 'p95': 3.6979, 'quality': 95},
        {'model': 'muse-spark-1.3-contributor', 'completed': 10, 'attempted': 10, 'mean': 5.221, 'p95': 7.295, 'quality': 90},
    ],
}

LEGACY_GEMINI_BOT = [
    {'model': 'google/gemini-4-argon', 'completed': 80, 'attempted': 80, 'mean': 10.672, 'p95': 20.227, 'quality': 98.8},
    {'model': 'google/gemini-4-carbon', 'completed': 80, 'attempted': 80, 'mean': 11.572, 'p95': 34.597, 'quality': 98.8},
    {'model': 'google/gemini-4-hydrogen', 'completed': 80, 'attempted': 80, 'mean': 3.531, 'p95': 6.83, 'quality': 96.9},
    {'model': 'google/gemini-4-neon', 'completed': 80, 'attempted': 80, 'mean': 14.445, 'p95': 30.543, 'quality': 99.4},
]

FAST_DATA = {
    '일반 대화·맥락·검색': [
        {'profile': 'Sol 6.2 Ultrafast', 'returned': 'default', 'completed': 80, 'attempted': 80, 'mean': 1.8717, 'p95': 3.151},
        {'profile': 'Sol 6.2 Fast', 'returned': 'default', 'completed': 80, 'attempted': 80, 'mean': 2.9335, 'p95': 5.2883},
        {'profile': 'Astra 6.3 Fast', 'returned': 'fast', 'completed': 80, 'attempted': 80, 'mean': 2.3963, 'p95': 3.9051},
    ],
    '검증 OCR 텍스트 → 번역 JSON': [
        {'profile': 'Sol 6.2 Ultrafast', 'returned': 'default', 'completed': 10, 'attempted': 10, 'mean': 2.0489, 'p95': 3.1382},
        {'profile': 'Sol 6.2 Fast', 'returned': 'default', 'completed': 10, 'attempted': 10, 'mean': 6.0021, 'p95': 6.5095},
        {'profile': 'Astra 6.3 Fast', 'returned': 'fast', 'completed': 10, 'attempted': 10, 'mean': 3.3719, 'p95': 3.7869},
    ],
    '합성 이미지 읽기': [
        {'profile': 'Sol 6.2 Ultrafast', 'returned': 'default', 'completed': 10, 'attempted': 10, 'mean': 1.2471, 'p95': 1.4553},
        {'profile': 'Sol 6.2 Fast', 'returned': 'default', 'completed': 10, 'attempted': 10, 'mean': 1.6973, 'p95': 4.0705},
        {'profile': 'Astra 6.3 Fast', 'returned': 'fast', 'completed': 10, 'attempted': 10, 'mean': 1.4424, 'p95': 2.7237},
    ],
}
