"""Bounded generated-image transport; no credentials or durable image store."""
import base64
import http.client
import io
import json
import re
import threading

from image_profiles import IMAGE_PROFILES, selected_image_profile

MODEL = selected_image_profile()['model']
_profile = None
ARTIFACT_RULE = (
    'Avoid unintended grain, speckled noise, dithering, and grid or checkerboard artifacts. '
    'Preserve intentional textures and effects requested in the prompt or style.'
)
ANATOMY_RULE = (
    'Keep anatomy coherent with the requested subject, pose, perspective and visual style. '
    'For ordinary human hands, use one thumb and four fingers with plausible joints, '
    'proportions, wrist connections and natural contact when holding objects. '
    'Respect foreshortening and occlusion; not every digit must be visible. '
    'Preserve intentional stylization, non-human anatomy, limb differences, prostheses '
    'and any anatomy explicitly requested or established by the reference.'
)
NEGATIVE_ANATOMY_RULE = (
    'Avoid unintended extra, duplicated, missing, fused or disconnected limbs and digits. '
    'Avoid reversed hands and anatomically impossible joint orientation or bending, '
    'including backward-bending elbows, knees and finger joints. '
    'Do not draw six or more digits, counting the thumb, on an ordinary human hand. '
    'Avoid fingers melting into each other or into held objects. '
    'Do not add people, limbs or hands to a scene that does not call for them.'
)
EDIT_ANATOMY_SCOPE = (
    ' For edits, apply these constraints only to newly generated anatomy or anatomy '
    'the user explicitly asks to correct. Preserve all other source anatomy and pose; '
    'text-only translation or replacement must not change bodies or hands.'
)
# Identity wording adapted from the permanent-identity block of
# https://github.com/Neko3000/deepseek-whalechan
# (spec text CC BY-NC-SA 4.0, toolchain code MIT; images carry separate terms).
WHALECHAN_PATTERN = re.compile(
    r'딥시크\s*(?:쨩|짱|챈|찬)|고래\s*소녀|뚱뚱한\s*물고기|whale\s*-?\s*chan',
    re.IGNORECASE)
WHALECHAN_IDENTITY_BLOCK = (
    'DeepSeek Whale-chan, one consistent ageless humanoid whale-fin girl: '
    'broad round face, large expressive eyes, deep-ocean-blue hair fading to '
    'cyan curled ends, paired side whale-fin ears, one forward-curving ahoge, '
    'one coherent naturally attached whale tail; two correct arms and two '
    'correct legs. Navy-and-white ornate maid outfit with white frilled '
    'headpiece and apron with small blue whale emblem unless the user requests '
    'a different outfit. Preserve recognizable face, hair mass, fin-ear '
    'placement, ahoge silhouette and tail construction without changing '
    'apparent age.')
WHALECHAN_STYLE_BLOCK = (
    'Bold near-black navy outer contours with finer interior lines, clean rounded '
    'shapes, restrained soft cel shading and sparse glossy highlights. Cool navy, '
    'ocean blue, cyan-blue, clean white, warm pale skin, restrained muted-gold '
    'accents; moderate saturation and contrast, never neon, washed-out, muddy, '
    'painterly or photorealistic.')
WHALECHAN_COSTUME_BLOCK = (
    'Navy-and-white ornate maid outfit: white frilled headpiece, navy neck bow with '
    'blue gem, dark-navy sleeves and bodice, white frilled collar and apron with a '
    'small blue whale emblem (graphic, not text), muted-gold piping and embroidery, '
    'white frilled hem and socks, dark-blue strap shoes. '
    'Keep this outfit unless the user requests a different one.')
WHALECHAN_FORMS = {
    'standard': ('assets/standard/01_gentle_wave.jpg', '4.0'),
    'compact': ('assets/compact/0102_intimate_relationship_question_rendered_isolated.jpg', '3.3'),
    'semi-chibi': ('assets/semi-chibi/neutral_standing_front_isolated.jpg', '2.8'),
    'chibi': ('assets/chibi/0067_angry_you_are_silly_reply_rendered_isolated.jpg', '2.5'),
    'super-deformed': ('assets/super-deformed/0019_literal_love_reply_rendered_isolated.jpg', '2.1'),
}
WHALECHAN_FORM_PATTERNS = (
    ('super-deformed', ('super-deformed', 'superdeformed', 'super deformed', '슈퍼데포메', '초치비')),
    ('standard', ('standard', '스탠다드', '4등신')),
    ('compact', ('compact', '컴팩트', '3.3등신')),
    ('semi-chibi', ('semi-chibi', 'semichibi', 'semi chibi', '세미치비', '2.8등신')),
    ('chibi', ('chibi', '치비', '2.5등신')),
)


def whalechan_form(query):
    """Explicit form mention in a whalechan request; default semi-chibi."""
    text = query.lower() if isinstance(query, str) else ''
    for form, aliases in WHALECHAN_FORM_PATTERNS:
        if any(alias in text for alias in aliases):
            return form
    return 'semi-chibi'


def is_whalechan_request(prompt, render_style=None):
    """True when the user prompt asks for the whale-fin fan character."""
    text = prompt + '\n' + render_style if isinstance(render_style, str) else prompt
    return bool(isinstance(text, str) and WHALECHAN_PATTERN.search(text))
MAX_BYTES = 10 * 1024 * 1024
MAX_B64 = 4 * ((MAX_BYTES + 2) // 3)
MAX_WIRE_BYTES = MAX_B64 + 256 * 1024
MAX_UPSTREAM = 24 * 1024 * 1024
MAX_SOURCE_BYTES = 1024 * 1024
MAX_SOURCE_B64 = 4 * ((MAX_SOURCE_BYTES + 2) // 3)
_lock = threading.Lock()
_active = False
_attempted = False
_image = None
_epoch = 0
_error = None
_sources = []
_transparent = False
EDIT_RENDER_RULE = "Preserve the source image composition, layout, colors, style, objects and all areas not explicitly requested to change. For text translation, read and translate the source text yourself into the requested language with natural wording, preserving meaning and tone. Replace only the requested text, matching its original position, size, typography and background as closely as possible. Do not restyle or redraw unrelated content."
ERROR_TEXT = {
    'image_content_rejected': '그 내용은 이미지 심사에 걸렸다냐. 표현을 조금 바꿔서 보내달라냐.',
    'image_request_rejected': '이미지 생성 서버가 요청을 처리하지 못했다냐. 잠시 후 다시 요청해달라냐.',
    'image_payload_rejected': '이미지 요청을 전달하는 내부 단계에서 오류가 났다냐. 잠시 후 다시 요청해달라냐.',
    'image_upstream_rate_limit': '그림 쪽이 지금 좀 밀린다냐. 잠깐 뒤에 다시 불러달라냐.',
    'image_hourly_limit': '이번 시간에 그릴 몫을 다 썼다냐. 조금 쉬었다 다시 불러달라냐.',
    'image_proxy_busy': '지금 다른 그림을 붙잡고 있다냐. 잠깐만 있다 다시 불러달라냐.',
    'image_generation_failed': '으, 그림을 못 받아왔다냐. 잠깐 뒤에 다시 해보자냐.',
    'image_transparency_failed': '실제 투명 배경이 있는 결과를 받지 못했다냐. 불투명 이미지는 보내지 않았다냐.',
    'image_png_too_large': '투명 PNG가 첨부 용량 한도 10MiB를 넘었다냐. 더 단순한 이미지나 작은 크기로 요청해달라냐.',
}


def error_text():
    with _lock:
        return ERROR_TEXT.get(_error)


def generation_error(category, epoch):
    global _error
    category = category if category in ERROR_TEXT else 'image_generation_failed'
    with _lock:
        if _active and epoch == _epoch:
            _error = category
    return {'ok': False, 'error_category': category, 'message': ERROR_TEXT[category]}



def transparent_request(text):
    """Background/cutout intent, not transparent objects or negative requests."""
    if not isinstance(text, str):
        return False
    if re.search(r'투명\s*(?:(?:하게|배경)\s*)?(?:하지\s*마|말고|아니|하지\s*않)|(?:불투명|opaque|no transparency)', text, re.I):
        return False
    return bool(re.search(r'투명\s*(?:배경|PNG|png)|배경[^.!?\n]{0,30}투명|투명(?:하게|으로)|누끼|transparent\s+(?:background|png)|background[^.!?\n]{0,30}transparent', text, re.I))


def validate_request(args):
    if not isinstance(args, dict):
        raise ValueError('invalid image request')
    text_args = {key: value for key, value in args.items() if key != 'background'}
    if ('background' in args and args['background'] not in ('transparent', 'opaque')
            or set(text_args) not in ({'prompt'}, {'prompt', 'render_style'})
            or any(not isinstance(value, str) or not value.strip()
                   or not 1 <= len(value) <= (4000 if key == 'prompt' else 1000)
                   or any((ord(c) < 32 and c not in '\n\t') or ord(c) == 127
                          or 0xD800 <= ord(c) <= 0xDFFF for c in value)
                   for key, value in text_args.items())):
        raise ValueError('invalid image request')
    return args


def provider_prompt(args, *, editing=False):
    validate_request(args)
    prompt = args['prompt']
    if is_whalechan_request(prompt, args.get('render_style')):
        prompt = prompt + '\n\n' + WHALECHAN_IDENTITY_BLOCK
        if 'render_style' not in args:
            prompt = prompt + '\n\n' + WHALECHAN_STYLE_BLOCK + '\n\n' + WHALECHAN_COSTUME_BLOCK
    instructions = {'prompt': prompt}
    render_rule = args.get('render_style', EDIT_RENDER_RULE if editing else None)
    if render_rule is not None:
        instructions['render_rule'] = render_rule
    if not editing:
        instructions['artifact_rule'] = ARTIFACT_RULE
    instructions['anatomy_rule'] = ANATOMY_RULE + (EDIT_ANATOMY_SCOPE if editing else '')
    instructions['negative_rule'] = NEGATIVE_ANATOMY_RULE
    return json.dumps(instructions, ensure_ascii=False)


def validate_image(value):
    if (not isinstance(value, dict) or set(value) != {'mime', 'b64'}
            or value['mime'] not in ('image/png', 'image/jpeg')
            or not isinstance(value['b64'], str) or not 0 < len(value['b64']) <= MAX_B64):
        raise ValueError('invalid generated image')
    raw = base64.b64decode(value['b64'], validate=True)
    magic = b'\x89PNG\r\n\x1a\n' if value['mime'] == 'image/png' else b'\xff\xd8\xff'
    if not raw.startswith(magic) or len(raw) > MAX_BYTES:
        raise ValueError('invalid generated image')
    return raw


class ImageOutputError(ValueError):
    """Fixed output-validation category, without image or provider details."""


def normalize_image(encoded, *, transparent=False):
    from PIL import Image
    if not isinstance(encoded, str) or len(encoded) > MAX_UPSTREAM:
        raise ValueError('invalid image response')
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(raw)) as source:
        if source.format not in ('PNG', 'JPEG', 'WEBP') or source.width * source.height > 16777216:
            raise ValueError('invalid image response')
        source.load()
        rgba = source.convert('RGBA')
        alpha_min, alpha_max = rgba.getchannel('A').getextrema()
        if transparent and (alpha_min == 255 or alpha_max == 0):
            raise ImageOutputError('image_transparency_failed')
        preserve_alpha = alpha_min < 255
        image = rgba if preserve_alpha else source.convert('RGB')
    image.thumbnail((2048, 2048))
    if preserve_alpha:
        buffer = io.BytesIO()
        image.save(buffer, 'PNG', optimize=True)
        raw = buffer.getvalue()
        if len(raw) > MAX_BYTES:
            raise ImageOutputError('image_png_too_large')
        return {'mime': 'image/png', 'b64': base64.b64encode(raw).decode('ascii')}
    for quality in (90, 75, 60):
        buffer = io.BytesIO()
        image.save(buffer, 'JPEG', quality=quality)
        raw = buffer.getvalue()
        if len(raw) <= MAX_BYTES:
            return {'mime': 'image/jpeg', 'b64': base64.b64encode(raw).decode('ascii')}
    raise ValueError('image too large')


_anchor_index = None


def note_anchor(index):
    """Pin the turn's bundled identity-anchor position; cleared every turn."""
    global _anchor_index
    _anchor_index = index if type(index) is int and index >= 1 else None


def begin_turn(images=None, *, profile=None, query=None):
    global _active, _attempted, _image, _epoch, _error, _sources, _profile, _anchor_index, _transparent
    if profile is not None and (not isinstance(profile, str) or profile not in IMAGE_PROFILES):
        raise ValueError("invalid image profile")
    sources = [dict(value) for value in (images or [])]
    if len(sources) > 4:
        raise ValueError("too many source images")
    for source in sources:
        if len(validate_image(source)) > MAX_SOURCE_BYTES:
            raise ValueError('source image too large')
    with _lock:
        _epoch += 1
        _active, _attempted, _image, _error = True, False, None, None
        _sources = sources
        _profile = profile
        _anchor_index = None
        _transparent = transparent_request(query)


def end_turn():
    global _active, _image, _error, _sources, _anchor_index, _transparent
    with _lock:
        _active, _image, _error = False, None, None
        _sources = []
        _anchor_index = None
        _transparent = False


def attempted():
    return _attempted


def take_image():
    global _image
    with _lock:
        result, _image = _image, None
        return result


def generate(args):
    global _attempted, _image, _error
    try:
        if not isinstance(args, dict):
            raise ValueError()
        args = dict(args)
        if _transparent or ('background' not in args and transparent_request(args.get('prompt'))):
            args['background'] = 'transparent'
        has_source = "source_image" in args
        source_index = args.pop("source_image", None)
        if has_source and (type(source_index) is not int or source_index not in (1, 2, 3, 4)):
            raise ValueError()
        validate_request(args)
        if (not has_source and _anchor_index is not None
                and is_whalechan_request(args.get('prompt', ''))
                and 1 <= _anchor_index <= len(_sources)):
            has_source, source_index = True, _anchor_index
    except ValueError:
        return {'ok': False, 'error_category': 'invalid_image_prompt'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _attempted:
            return {'ok': False, 'error_category': 'one_image_per_turn'}
        if source_index is not None:
            if source_index > len(_sources):
                return {"ok": False, "error_category": "current_attachment_required"}
            args["image"] = dict(_sources[source_index - 1])
        if _profile is not None:
            args["image_profile"] = _profile
        _attempted = True
        epoch = _epoch
    conn = http.client.HTTPConnection('127.0.0.1', 18080, timeout=130)
    try:
        conn.request('POST', '/v1/images/edits' if source_index is not None else '/v1/images/generations', json.dumps(args).encode(),
                     {'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            category = {400: 'image_request_rejected', 429: 'image_upstream_rate_limit'}.get(
                response.status, 'image_generation_failed')
            try:
                raw_error = response.read(8193)
                payload = json.loads(raw_error) if len(raw_error) <= 8192 else {}
                allowed = ({'image_content_rejected', 'image_request_rejected', 'image_payload_rejected'} if response.status == 400
                           else {'image_upstream_rate_limit', 'image_hourly_limit', 'image_proxy_busy'}
                           if response.status == 429 else set())
                if isinstance(payload, dict) and payload.get('error_category') in allowed:
                    category = payload['error_category']
            except (ValueError, TypeError, OSError, http.client.HTTPException):
                pass
            return generation_error(category, epoch)
        raw = response.read(MAX_UPSTREAM + 1)
        if len(raw) > MAX_UPSTREAM:
            raise ValueError()
        result = json.loads(raw)
        image = normalize_image(result['data'][0]['b64_json'], transparent=args.get('background') == 'transparent')
        with _lock:
            if not _active or epoch != _epoch:
                return {'ok': False, 'error_category': 'image_turn_ended'}
            _image = image
        return {'ok': True, 'delivery': '완료 답변에 생성 이미지 1장이 자동 첨부된다. 경로나 URL을 만들지 않는다.'}
    except ImageOutputError as exc:
        return generation_error(str(exc), epoch)
    except (OSError, ValueError, KeyError, IndexError, TypeError, http.client.HTTPException):
        return generation_error('image_generation_failed', epoch)
    finally:
        conn.close()


class ImageReply(str):
    """Text remains compatible with bounded relay history; bytes are turn-local."""
    def __new__(cls, text, image):
        validate_image(image)
        value = super().__new__(cls, text)
        value.image = image
        return value


class ImageBatchReply(str):
    """Final-only X photo results; files retain their original photo numbers."""
    def __new__(cls, text, images, *, failed=False):
        if not isinstance(images, list) or not 1 <= len(images) <= 4 or type(failed) is not bool:
            raise ValueError('invalid image batch')
        numbers = []
        for item in images:
            if (not isinstance(item, dict) or set(item) != {'number', 'image'}
                    or type(item['number']) is not int or not 1 <= item['number'] <= 4):
                raise ValueError('invalid image batch')
            validate_image(item['image'])
            numbers.append(item['number'])
        if numbers != sorted(set(numbers)):
            raise ValueError('invalid image order')
        value = super().__new__(cls, text)
        value.images, value.failed = images, failed
        return value


async def send_images(channel, text, images, *, reply_source):
    import discord
    ImageBatchReply(text, images)
    if (reply_source.channel.id != channel.id
            or (channel.guild is not None and not channel.permissions_for(channel.guild.me).attach_files)):
        raise ValueError('unapproved image batch delivery')
    buffers, files = [], []
    try:
        for item in images:
            buffer = io.BytesIO(validate_image(item['image']))
            buffers.append(buffer)
            suffix = 'png' if item['image']['mime'] == 'image/png' else 'jpg'
            files.append(discord.File(buffer, filename=f"translated-photo-{item['number']}.{suffix}",
                                      description=f"{item['number']}번 사진 번역 결과"))
        return await channel.send(text, files=files, allowed_mentions=discord.AllowedMentions.none(),
                                  suppress_embeds=True, reference=reply_source.to_reference(fail_if_not_exists=False))
    finally:
        for file in files:
            file.close()
        for buffer in buffers:
            buffer.close()


async def send_image(channel, text, image, *, reply_source=None):
    import discord
    raw = validate_image(image)
    extra = {}
    if reply_source is not None:
        if reply_source.channel.id != channel.id:
            raise ValueError('unapproved image reply source')
        extra['reference'] = reply_source.to_reference(fail_if_not_exists=False)
    if channel.guild is not None and not channel.permissions_for(channel.guild.me).attach_files:
        raise ValueError('attachment permission required')
    buffer = io.BytesIO(raw)
    attachment = None
    try:
        suffix = 'png' if image['mime'] == 'image/png' else 'jpg'
        attachment = discord.File(buffer, filename='generated-image.' + suffix,
                                   description='생성한 이미지')
        return await channel.send(text, file=attachment,
                                  allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True, **extra)
    finally:
        if attachment is not None:
            attachment.close()
        buffer.close()
