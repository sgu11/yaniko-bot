"""Image-only fixed host route; no provider credential enters Hermes."""
import json
import sys

sys.path.insert(0, '/opt/yaniko-bot')
from generated_image import generate

SCHEMA = {
    'name': 'generate_image',
    'description': '사용자가 새 이미지 생성을 명시적으로 요청했을 때만 사용한다. 선택된 이미지 모델로 요청당 1장을 생성하여 완료 답변에 첨부한다. 실패 시 재시도하지 않는다. 현재 요청에 첨부된 이미지 편집·이미지 속 텍스트 번역 후 재생성은 source_image로 원본을 선택한다. 원본 보존이 기본이다. 첨부 편집 시 사용자 요청을 그대로 prompt에 담고, 원문 판독이나 번역문 작성은 이미지 모델에 맡긴다. 이전 대화 이미지는 재첨부해야 한다. 편집은 모든 이미지 프로필에서 지원한다. 투명 배경·누끼·투명 PNG 요청은 background=transparent로 지정하고 prompt에도 요구를 보존한다. 투명한 유리 같은 피사체만으로는 지정하지 않는다. 투명 배경은 선택된 이미지 모델로 요청하며 실제 알파 채널이 있는 PNG로 반환한다. 딥시크쨩/고래소녀/뚱뚱한 물고기/whalechan이 prompt에 있으면 그대로 전달한다. 고래소녀 고정 묘사와 전용 화풍·의상은 호스트에서 처리한다. 사용자가 화풍을 따로 지정하면 그 요청을 render_style에 담는다. 이번 턴 지시에 묶음 지침이 있으면 장면 묘사에 집중하고, 신원 앵커의 source_image 지정은 호스트에 맡긴다. 명시적 첨부 편집 때만 source_image를 지정한다.',
    'parameters': {'type': 'object', 'properties': {
        'background': {'type': 'string', 'enum': ['transparent', 'opaque'], 'description': '사용자가 실제 투명 배경·투명 PNG·누끼를 요청하면 transparent. 불투명 배경을 명시하면 opaque. 그 외 생략한다.'},
        'source_image': {'type': 'integer', 'enum': [1, 2, 3, 4], 'description': '편집할 현재 첨부 이미지 순서(1부터). 이미지 편집/텍스트 교체 요청이면 반드시 지정한다. 새 이미지 생성이면 생략한다.'},
        'prompt': {'type': 'string', 'description': '생성할 이미지의 내용 설명. 최대 4000자. 사용자가 지정하지 않은 렌더 스타일을 추가하지 않는다.'},
        'render_style': {'type': 'string', 'description': '현재 사용자가 렌더 스타일을 명시적으로 요청했을 때만 그 요청을 담는다. 예를 들어 수채화, 실사, 3D, 2D 애니메이션 셀 스타일을 담을 수 있다. 스타일 요청이 없으면 생략한다. 일반 생성의 화풍은 이미지 모델이 장면에 맞춰 정한다. 첨부 편집은 원본 스타일을 보존한다. 최대 1000자.'}},
        'required': ['prompt'], 'additionalProperties': False},
}


def handle_image(args, **_kwargs):
    return json.dumps(generate(args), ensure_ascii=False)


def register(ctx):
    ctx.register_tool(name='generate_image', toolset='cpa_image', schema=SCHEMA,
                      handler=handle_image, requires_env=[], description=SCHEMA['description'])
