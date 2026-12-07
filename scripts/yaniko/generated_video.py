"""Fixed CPA video capability; transient bytes, no provider keys in the relay."""
import http.client
import io
import json
import re
import socket
import time
from urllib.parse import urlsplit
from model_profiles import CPA_HOST

MODEL = 'grok-imagine-video-1.5'
USD_PER_SECOND = 0.08
USD_PER_IMAGE = 0.01
MAX_BYTES = 8 * 1024 * 1024
MAX_BODY = 1100000
TIMEOUT = 240
PROXY_SOCKET = '/run/yaniko-bot-model-proxy-usage/usage.sock'
ERROR_TEXT = {
    'invalid_request': '영상 요청을 확인해달라냐. 이미지 한 장, 길이 1~15초까지 받을 수 있다냐.',
    'busy': '지금 다른 영상을 만들고 있다냐. 잠시 후 다시 불러달라냐.',
    'hourly_limit': '영상 생성의 시간당 한도에 걸렸다냐. 잠시 후 다시 요청해달라냐.',
    'content_rejected': '영상 생성 서버의 콘텐츠 필터가 생성을 거절했다냐. 구체적으로 어떤 내용이 걸렸는지는 확인하지 못했다냐.',
    'provider_rejected': '영상 생성 서버가 요청을 거절했지만 구체적인 사유는 확인하지 못했다냐.',
    'status_unavailable': '영상 생성 요청은 접수됐지만 진행 상태를 확인하지 못했다냐. 완료 여부도 아직 확인되지 않았다냐.',
    'provider_rate_limit': '영상 생성 서버의 사용량 제한에 걸렸다냐. 잠시 후 다시 요청해달라냐.',
    'provider_auth_failed': '영상 생성 서버의 인증·접근 확인에서 막혔다냐. 서버 연결 설정을 점검해야 한다냐.',
    'provider_failed': '영상 생성 서버에서 작업을 마치지 못했다냐. 잠시 후 다시 요청해달라냐.',
    'timeout': '영상이 아직 안 나왔다냐. 조금 있다 다시 불러달라냐.',
    'too_large': '완성된 영상이 첨부 크기 한도를 넘었다냐. 더 짧은 영상으로 요청해달라냐.',
    'unavailable': '영상 생성 결과를 받지 못했다냐. 잠시 후 다시 불러달라냐.',
}

class VideoError(ValueError):
    def __init__(self, category='unavailable', *, phase=None, upstream_status=None):
        self.category = category if category in ERROR_TEXT else 'unavailable'
        self.phase = phase if phase in ('submit', 'poll', 'download') else None
        self.upstream_status = upstream_status if type(upstream_status) is int and 100 <= upstream_status <= 599 else None
        super().__init__(self.category)

class VideoReply(str):
    def __new__(cls, raw):
        validate_video(raw)
        obj = super().__new__(cls, '영상 만들어뒀다냐.')
        obj.video = raw
        return obj

def requested(query):
    from image_tasks import _ACTION, _NEGATIVE
    return bool(isinstance(query, str) and re.search(r'영상|동영상|비디오|\bvideo\b',query,re.I)
                and _ACTION.search(query) and not _NEGATIVE.search(query))

def request_payload(query, images=None):
    matches = re.findall(r'(-?\d+(?:\.\d+)?)\s*초',query)
    if matches and not re.fullmatch(r'\d+',matches[-1]):raise VideoError('invalid_request')
    payload = {'prompt':query,'duration':int(matches[-1]) if matches else 6,
               'aspect_ratio':'9:16' if re.search(r'세로|9\s*:\s*16',query) else '16:9'}
    if images:
        if len(images) != 1:raise VideoError('invalid_request')
        payload['image'] = images[0]
    validate_request(payload)
    return payload

def validate_request(value):
    from generated_image import validate_image
    if (not isinstance(value,dict) or not {'prompt','duration','aspect_ratio'} <= set(value)
            or not set(value) <= {'prompt','duration','aspect_ratio','image'}
            or not isinstance(value['prompt'],str) or not 1 <= len(value['prompt'].strip()) <= 4000
            or any((ord(c)<32 and c not in '\n\t') or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in value['prompt'])
            or type(value['duration']) is not int or not 1 <= value['duration'] <= 15
            or value['aspect_ratio'] not in ('16:9','9:16')):
        raise VideoError('invalid_request')
    if 'image' in value:
        try:validate_image(value['image'])
        except (ValueError,TypeError,KeyError):raise VideoError('invalid_request') from None
    return value

def validate_video(raw, *, max_bytes=MAX_BYTES):
    if not isinstance(raw,bytes) or not 24 <= len(raw) <= max_bytes:
        raise VideoError('too_large' if isinstance(raw,bytes) and len(raw)>max_bytes else 'unavailable')
    offset, boxes = 0, set()
    while offset < len(raw):
        if len(raw)-offset<8:raise VideoError()
        size=int.from_bytes(raw[offset:offset+4],'big');kind=raw[offset+4:offset+8];header=8
        if size==1:
            if len(raw)-offset<16:raise VideoError()
            size=int.from_bytes(raw[offset+8:offset+16],'big');header=16
        elif size==0:size=len(raw)-offset
        if size<header or offset+size>len(raw):raise VideoError()
        if offset==0 and kind!=b'ftyp':raise VideoError()
        boxes.add(kind);offset+=size
    if not {b'ftyp',b'moov',b'mdat'} <= boxes:raise VideoError()
    return raw

def _read(response, limit, deadline):
    data=bytearray()
    while True:
        if time.monotonic()>=deadline:raise VideoError('timeout')
        chunk=response.read1(min(65536,limit+1-len(data)))
        if not chunk:break
        data.extend(chunk)
        if len(data)>limit:raise VideoError('too_large')
    return bytes(data)

def content_rejected(value):
    """Recognize explicit moderation rejection; never expose provider text."""
    if not isinstance(value, dict):
        return False
    error = value.get('error')
    if isinstance(error, dict):
        code, message = error.get('code'), error.get('message')
    else:
        code, message = value.get('code'), error if isinstance(error, str) else value.get('message')
    if code in ('content_policy_violation', 'moderation_blocked', 'content_moderation_blocked'):
        return True
    if not isinstance(message, str) or len(message) > 8192:
        return False
    text = message.lower()
    if re.search(r'unavailable|timed?\s*out|timeout|service\s+(?:failed|error)|moderation\s+(?:failed|error)|not\s+(?:rejected|blocked)', text):
        return False
    return bool(re.search(r'content\s+(?:moderation|policy)|safety\s+(?:filter|policy)', text)
                and re.search(r'\b(?:rejected|blocked|violation|violates|flagged)\b', text))


def _api(key,method,path,payload,deadline):
    phase = 'submit' if method == 'POST' else 'poll'
    remaining=deadline-time.monotonic()
    if remaining<=0:raise VideoError('timeout', phase=phase)
    conn=http.client.HTTPSConnection(CPA_HOST,timeout=min(60,remaining))
    status = None
    try:
        conn.request(method,path,json.dumps(payload).encode() if payload is not None else None,
                     {'Authorization':'Bearer '+key,'Content-Type':'application/json'})
        response=conn.getresponse()
        status = response.status
        if response.status!=200:
            category = ('provider_rate_limit' if status == 429 else 'provider_auth_failed' if status in (401, 403)
                        else 'status_unavailable' if phase == 'poll'
                        else 'provider_rejected' if status in (400, 422) else 'unavailable')
            if status in (400, 403, 422):
                try:
                    error = json.loads(_read(response, 8192, deadline))
                    if content_rejected(error):
                        category = 'content_rejected'
                except (VideoError, OSError, http.client.HTTPException, ValueError, TypeError):
                    pass
            raise VideoError(category, phase=phase, upstream_status=status)
        result=json.loads(_read(response,65536,deadline))
        if not isinstance(result,dict):raise VideoError('status_unavailable' if phase == 'poll' else 'unavailable', phase=phase, upstream_status=status)
        return result
    except TimeoutError:
        raise VideoError('timeout', phase=phase, upstream_status=status) from None
    except (OSError, http.client.HTTPException, json.JSONDecodeError):
        raise VideoError('status_unavailable' if phase == 'poll' else 'unavailable', phase=phase, upstream_status=status) from None
    finally:conn.close()

def download_url(url,deadline):
    if not isinstance(url,str) or len(url)>8192 or any(ord(c)<33 or ord(c)>126 for c in url):raise VideoError()
    u=urlsplit(url)
    if (u.scheme!='https' or u.hostname not in {'vidgen.x.ai'} or u.port not in (None,443)
            or u.username or u.password or u.fragment or not u.path.startswith('/')):raise VideoError()
    remaining=deadline-time.monotonic()
    if remaining<=0:raise VideoError('timeout')
    conn=http.client.HTTPSConnection(u.hostname,timeout=min(60,remaining))
    try:
        conn.request('GET',u.path+('?' + u.query if u.query else ''))
        response=conn.getresponse()
        if response.status!=200:raise VideoError()
        return validate_video(_read(response,MAX_BYTES,deadline))
    finally:conn.close()

def generate(key,payload,*,on_complete=None):
    validate_request(payload)
    body={'model':MODEL,'prompt':payload['prompt'],'duration':payload['duration'],
          'aspect_ratio':payload['aspect_ratio'],'resolution':'480p'}
    if 'image' in payload:
        source=payload['image'];body['image']={'url':'data:'+source['mime']+';base64,'+source['b64']}
    deadline=time.monotonic()+TIMEOUT
    try:
        start=_api(key,'POST','/v1/videos/generations',body,deadline)
        identifier=start.get('request_id')
        if not isinstance(identifier,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',identifier):raise VideoError()
        while time.monotonic()<deadline:
            value=_api(key,'GET','/v1/videos/'+identifier,None,deadline)
            state=value.get('status')
            if state=='done':
                video=value.get('video')
                if (value.get('model')!=MODEL or not isinstance(video,dict)
                        or video.get('respect_moderation') is not True):raise VideoError('provider_failed')
                duration = video.get('duration')
                reported = type(duration) is int and 1 <= duration <= 15
                if on_complete is not None:
                    on_complete(duration if reported else payload['duration'],
                                'reported' if reported else 'estimated')
                return download_url(video.get('url'),deadline)
            if state in ('failed','expired','cancelled','error'):
                raise VideoError('content_rejected' if content_rejected(value) else 'provider_failed', phase='poll', upstream_status=200)
            if state not in ('pending','processing','queued','in_progress'):raise VideoError()
            time.sleep(min(3,max(0,deadline-time.monotonic())))
        raise VideoError('timeout')
    except TimeoutError:raise VideoError('timeout') from None
    except (OSError,http.client.HTTPException,json.JSONDecodeError):raise VideoError() from None

class UnixConnection(http.client.HTTPConnection):
    def __init__(self,socket_path,timeout=270):
        super().__init__('localhost',timeout=timeout);self.socket_path=socket_path
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX);self.sock.settimeout(self.timeout);self.sock.connect(self.socket_path)

def request_video(socket_path,payload,*,operator=False):
    validate_request(payload)
    conn=UnixConnection(socket_path)
    try:
        headers = {'Content-Type':'application/json'}
        if operator:
            headers['X-Hermes-Operator'] = '1'
        conn.request('POST','/v1/video',json.dumps(payload).encode(),headers)
        response=conn.getresponse()
        if response.status!=200:
            try:category=json.loads(response.read(8192)).get('error_category')
            except (ValueError,TypeError):category='unavailable'
            raise VideoError(category)
        if response.getheader('Content-Type','').split(';')[0]!='video/mp4':raise VideoError()
        return validate_video(_read(response,MAX_BYTES,time.monotonic()+270))
    except TimeoutError:raise VideoError('timeout') from None
    finally:conn.close()

def read_request(handler):
    try:
        if (handler.headers.get('Content-Type','').split(';')[0]!='application/json'
                or handler.headers.get('Transfer-Encoding') or len(handler.headers.get_all('Content-Length',[]))!=1):raise VideoError('invalid_request')
        length=int(handler.headers['Content-Length'])
        if not 0<length<=MAX_BODY:raise VideoError('invalid_request')
        return validate_request(json.loads(handler.rfile.read(length)))
    except (ValueError,TypeError,UnicodeError):raise VideoError('invalid_request') from None

def send_body(handler,raw):
    handler.send_response(200);handler.send_header('Content-Type','video/mp4')
    handler.send_header('Content-Length',str(len(raw)));handler.send_header('Connection','close')
    handler.end_headers();handler.close_connection=True;handler.wfile.write(raw)

async def send_video(channel,text,raw,*,reply_source):
    import discord
    validate_video(raw)
    guild = getattr(channel, 'guild', None)
    if reply_source.channel.id != channel.id or (guild is not None and not channel.permissions_for(guild.me).attach_files):
        raise VideoError()
    if len(raw) > getattr(guild, 'filesize_limit', MAX_BYTES):
        raise VideoError('too_large')
    buffer=io.BytesIO(raw);attachment=None
    try:
        attachment=discord.File(buffer,filename='generated-video.mp4',description='생성한 영상')
        return await channel.send(text,file=attachment,reference=reply_source.to_reference(fail_if_not_exists=False),
                                  allowed_mentions=discord.AllowedMentions.none(),suppress_embeds=True)
    finally:
        if attachment is not None:attachment.close()
        buffer.close()
