<div align="center">

<img src="assets/yaniko-avatar.png" alt="Yaniko Bot 투명 아바타" width="176" />

# Yaniko Bot

**격리된 Hermes 런타임 · 108개 주제 라우터 · 실시간 시세·통계·지도 시각화 · 한국어 페르소나 Discord 어시스턴트**

[한국어](README.md) · [English](README.en.md)

[기능 맵](#한눈에-보는-기능-맵) · [실제 파이프라인 출력](#실제-파이프라인-출력-예시) · [아키텍처](#시스템-아키텍처) · [요청 라우팅](#요청-라우팅-흐름) · [격리 설계](#격리와-보안-경계) · [문서](#문서)

</div>

---

**Yaniko Bot(야니코 봇)**은 직접 호스팅하는 한국어 Discord 어시스턴트입니다.
단일 통합 게이트웨이가 등록된 서버·채널·허용된 DM의 요청을 받아 서버별 전용 워커와 선별된 장기 기억으로 라우팅하며, 워커는 `network_mode: none` 읽기 전용 Hermes 컨테이너를 구동하고 호스트 측 Unix 소켓 프록시를 통해서만 모델·웹·통계·지도 API에 접근합니다.

---

## 한눈에 보는 기능 맵

아래 마인드맵은 야니코 봇에 내장된 실제 Pele Mermaid 렌더러([`scripts/yaniko/pele/render.mjs`](scripts/yaniko/pele/render.mjs))가 프로덕션 폰트(`NanumGothic`)로 직접 렌더링한 PNG 출력입니다.

<p align="center">
  <img src="assets/example-pele-diagram.png" alt="야니코 봇 기능 맵 (Pele 실제 렌더링 출력)" width="820" />
</p>

---

## 실제 파이프라인 출력 예시

모든 예시와 이미지는 모의 목업이 아니라 이 저장소의 실제 파이프라인·런타임 워커와 프로덕션 폰트(`NanumGothic` / `NotoSansCJKjp`)로 2026-12-07 기준 공개 데이터와 실제 링크를 처리해 생성한 출력입니다.

### 1. 대화형 질의 — 국장 시황 요약 (`market_brief.py` · `market_situation.py`)

시황처럼 확인해야 할 근거가 많은 대화형 질문에는 먼저 호스트가 검증된 지수 시세를 선응답으로 보내고, 이어서 장중 흐름·등락 종목 수(체감)·수급·업종·거시 지표를 종합한 최종 답변을 `SOUL.md` 말투로 완성합니다.

<p align="center">
  <img src="assets/example-market-chat.png" alt="실제 2026-12-07 국장 시황 요약 Discord 대화 예시" width="760" />
</p>

- 앞선 1차 시세 숫자를 반복하지 않고 장중 경로·종목 체감·수급·거시 맥락만 2개 문단으로 압축해 답합니다.
- `지수만`/`숫자만`/`시세만`이라고 물으면 모델을 호출하지 않고 1차 검증 시세 카드 한 번으로 끝납니다.

### 2. X 게시물 원문 · 이미지 자동 번역 (`x_post.py` · `image_tasks.py`)

X(Twitter) 링크를 붙여넣으면 호스트 측 격리 X 프록시([`x-search-server.py`](scripts/yaniko/x-search-server.py))가 본문·인용·첨부 이미지를 수집하고, [`x_post.py`](scripts/yaniko/x_post.py)와 [`image_tasks.py`](scripts/yaniko/image_tasks.py)가 그림체와 말풍선 구도를 유지한 채 외국어 이미지 텍스트를 한국어로 직접 번역해 야니코(`~냐`) 코멘트와 함께 반환합니다.

<p align="center">
  <img src="assets/example-x-translation-portrait.png" alt="X 만화 원본과 야니코의 한국어 번역을 나란히 비교한 예시" width="800" />
</p>

- 실제 적용 사례: [`https://x.com/kuronek08881981/status/2129300074467631462`](https://x.com/kuronek08881981/status/2129300074467631462) (원본 게시물·이미지 출처: `@kuronek08881981`)
- 960×1200 원본을 번역한 실제 출력은 1122×1402입니다. 두 이미지를 원래 비율로 맞춰 표시합니다.
- 이미지 내부 번역문과 원문 본문 번역은 원래 어조를 유지하고, 야니코의 한 줄 코멘트만 `SOUL.md` 반말(`~냐`) 말투로 덧붙입니다.
- 다중 사진 게시물은 `/photo/N`으로 특정 장을 지정하거나 최대 4장을 순서대로 번역할 수 있으며, Discord에 직접 올린 외국어 이미지 첨부 번역도 동일하게 지원합니다.

### 3. 동영상 요약 — YouTube · Bilibili · MP4 첨부 (`video_analysis.py`)

YouTube나 Bilibili 링크, 또는 Discord에 직접 첨부한 MP4 영상을 전달하면 [`video_analysis.py`](scripts/yaniko/video_analysis.py)가 호스트 경계에서 영상 내용을 분석해 핵심 전개와 주요 정보를 한국어로 요약합니다.

<p align="center">
  <img src="assets/example-video-summary.png" alt="실제 YouTube 영상 요약 출력 예시" width="760" />
</p>

- 실제 적용 사례: YouTube 예고편([`watch?v=jd_EHaE1AYQ`](https://www.youtube.com/watch?v=jd_EHaE1AYQ))
- 격리된 Hermes 컨테이너에 외부 네트워크를 열지 않고 호스트 프록시 경계에서 영상 요청·제한·비용 회계를 통제합니다.

### 4. 이미지 생성 · 편집 (`generated_image.py` · `cpa-image`)

그림 생성이나 첨부 이미지 편집 요청은 [`generated_image.py`](scripts/yaniko/generated_image.py)가 호스트 모델 프록시의 이미지 경로로 라우팅합니다. 별도 화풍을 지정하지 않으면 깔끔한 2D 애니메이션 셀 스타일을 기본으로 적용하며, 장면 속 한국어 텍스트도 자연스럽게 반영합니다.

<p align="center">
  <img src="assets/example-image-gen.png" alt="실제 2D 애니메이션 셀 스타일 이미지 생성 출력 예시" width="760" />
</p>

- 텍스트-이미지 신규 생성뿐 아니라 Discord에 첨부한 이미지의 부분 수정·스타일 변환·문자 교체도 지원합니다.
- 서버 관리자는 `/model` 명령으로 서비스 재시작 없이 서버별 이미지 생성 프로필을 전환할 수 있습니다.

### 5. 모델 호출 없는 즉시 시세·캔들 카드 (`$BTC` · `$삼성전자 c` · `$금` · `$야간선물`)

> **사용자**: `$BTC`
>
> **야니코**: *(모델 호출 없이 [`upbit_crypto.py`](scripts/yaniko/upbit_crypto.py) + [`stock_chart.py`](scripts/yaniko/stock_chart.py)가 캔들·거래량 카드를 즉시 렌더링해 단일 PNG로 응답)*

<p align="center">
  <img src="assets/example-crypto-chart.png" alt="실제 업비트 BTC 캔들 차트 출력" width="700" />
</p>

- 국내·해외 주식(`$삼성전자`, `$AAPL`, `$SOXL y`), 별칭(`$곱버스`, `$하닉`, `$삼전우`), 일·주·월·연봉(`c`/`w`/`m`/`y`), 원자재·환율·국채(`$금`, `$유가`, `$환율`, `$미국채10`), 코스피200 야간선물, 업비트 암호화폐(`$BTC`, `$ETH`, `$USDT`)를 별도 빠른 레인으로 처리합니다.
- 성공한 차트의 요약은 해당 사용자의 후속 질문에 활용할 수 있도록 15분간 RAM에만 유지하며 영구 기억을 오염시키지 않습니다.

### 6. 시계열·공개 통계 데이터 차트 (`data_chart.py` · `statistical_sources.py`)

> **사용자**: `@yaniko 최근 1년 달러 환율 추이 차트로 보여주고 흐름 요약해줘`
>
> **야니코**:
> 원/달러 환율은 작년 말 1,470원대에서 올해 중반 1,550원 부근까지 올랐다가 하반기 들어 1,310원대까지 내려온 흐름이다냐.
>
> 최근 1년 기준으로는 상반기 고점 이후 완만한 하락 추세가 이어졌고, 기준일(2026-12-07) 하나은행 고시환율 종가는 1,311.9원이다냐.

<p align="center">
  <img src="assets/example-data-chart.png" alt="실제 USD/KRW 1년 환율 차트 출력" width="760" />
</p>

- [`data_chart.py`](scripts/yaniko/data_chart.py)가 네이버 시장지표 250거래일 관측값을 직접 조회·검증해 실제 날짜 간격 그대로 선/막대 PNG를 그립니다.
- [`statistical_sources.py`](scripts/yaniko/statistical_sources.py)는 OECD·World Bank·OWID 8개 공개 지표를 키 없이 직접 조회해 단위·기간·결측을 검증합니다.

### 7. Discord 자동 표 렌더링 (`visualization.py`)

Discord 본문은 Markdown 표를 안정적으로 렌더링하지 못합니다. 야니코는 항목 비교가 필요할 때 자동으로 Pillow 기반 PNG 표([`visualization.py`](scripts/yaniko/visualization.py))나 Pele Mermaid 도식([`pele/render.mjs`](scripts/yaniko/pele/render.mjs))을 첨부합니다.

<p align="center">
  <img src="assets/example-table.png" alt="실제 Pillow 비교 표 출력" width="780" />
</p>

---

## 시스템 아키텍처

```mermaid
flowchart LR
    discord["Discord<br/>채널 · 스레드 · 포럼 · DM"] <--> gateway["통합 게이트웨이<br/>discord-gateway.py"]
    notify["HTTP 알림 인그레스<br/>notify-ingress.py<br/>POST /v1/notify"] -->|"Unix 소켓<br/>SO_PEERCRED"| gateway

    gateway -->|"빠른 레인<br/>$티커 · /news · /usage"| direct["직접 파서 · 렌더러<br/>stock_chart · naver · upbit"]
    gateway -->|"서버별 FIFO 대기열<br/>108개 주제 라우터"| worker["서버별 전용 워커<br/>discord-worker.py"]

    worker -->|"고정 ARM64 이미지<br/>network_mode: none"| hermes["격리 Hermes 컨테이너<br/>discord-turn.py · SOUL.md"]
    hermes -->|"Unix 소켓 브리지"| proxy["호스트 모델 · 웹 프록시<br/>model-proxy.py"]

    proxy --> upstream["LLM · 웹 브로커 · X<br/>차트 · 통계 · OSM 지도"]
    voice["선택형 XiaoZhi 음성 워커<br/>voice-worker.py"] -->|"Unix 소켓"| voiceAgent["음성 Hermes 런타임<br/>voice-agent.py"]
```

- **게이트웨이와 워커 분리**: 단일 Discord 연결이 서버별 FIFO 대기열(턴 슬롯 1, 대기 최대 3건, 발신자당 1건, TTL 120초)을 중재하며, 서버마다 독립된 워커·모델 선택·장기 기억 스토어를 가집니다.
- **자격 증명 격리**: 컨테이너에는 실제 API 키나 쿠키를 넣지 않습니다. 호스트 측 `systemd` `LoadCredential`로 각 서비스가 자기 자격 증명만 읽고, 컨테이너는 루프백/Unix 소켓 프록시로만 통신합니다.
- **알림 인그레스**: 인증된 `POST /v1/notify` 요청(멱등성 키·속도 제한·허용 대상 검증)을 받아 일반 채널 메시지 또는 포럼 스레드 게시물을 생성합니다.

---

## 요청 라우팅 흐름

```mermaid
flowchart TD
    inMsg["Discord 메시지 수신"] --> kind{"명령 · 트리거 판별"}

    kind -->|"$티커 · /news · /usage · /bench · /model"| fast["빠른 직접 경로<br/>모델 호출 없이 즉시 응답 · PNG 첨부"]
    kind -->|"음성 첨부 · STT 채널"| stt["Soniox STT 전사<br/>한국어 전사문 직접 게시"]
    kind -->|"X 링크 · 이미지 첨부"| media["미디어 전처리 · 번역<br/>최대 4장 사진 순서 번역 · JPEG 정규화"]
    kind -->|"멘션 · 답장 · 스레드 · DM"| router["108개 주제 라우터<br/>topic_routes.py + topic_facts.py"]

    router -->|"국장 · 미장 · 글로벌 시황"| mkt["검증 시세 선응답 (선택)<br/>→ 원문 근거 기반 최종 분석"]
    router -->|"날씨 · 지진 · 통계 · 가격 · 기술"| research["예산별 리서치 정책<br/>quick · topic · coverage · travel"]
    router -->|"일반 대화 · 잡담"| chat["SOUL.md 페르소나 대화<br/>단일 최종 응답"]

    mkt --> vis["시각화 판단<br/>Pillow 표 · data_chart · Pele · OSM 지도"]
    research --> vis
    chat --> deliver["UTF-16 안전 분할 전송<br/>멘션 울림 · 임베드 차단"]
    vis --> deliver
```

---

## 격리와 보안 경계

| 경계 | 설계 원칙 | 구현 위치 |
| --- | --- | --- |
| 컨테이너 격리 | `read_only: true`, `network_mode: none`, `cap_drop: [ALL]`, `no-new-privileges`, `logging: none`, 고정 다이제스트 이미지 | [`config/yaniko/compose.yaml`](config/yaniko/compose.yaml) |
| 자격 증명 분리 | 컨테이너엔 placeholder만 노출, 실제 키·토큰·쿠키는 호스트 `systemd` `LoadCredential`로 서비스별 분리 | [`config/systemd/`](config/systemd/), [`scripts/yaniko/model-proxy.py`](scripts/yaniko/model-proxy.py) |
| 도구 허용 목록 | `terminal`, `file`, `code_execution`, `browser` 등 비활성화 · 검토된 번들 플러그인과 스킬만 읽기 전용 마운트 | [`config/yaniko/config.yaml`](config/yaniko/config.yaml), [`scripts/yaniko/verify-isolation.py`](scripts/yaniko/verify-isolation.py) |
| 웹 · SSRF 방어 | 공개 IP/URL 검증, 사설 IP·CGNAT·로컬호스트 차단, KMA 오류 페이지·비정상 PDF/SPA 셸 거부 | [`config/yaniko/bundled-plugins/web-broker/__init__.py`](config/yaniko/bundled-plugins/web-broker/__init__.py) |
| 근거 · 페르소나 | 관찰·추론·취향 구분, 면책 상투어 제거, 출처 요청 시 검증 URL만 연결, 채널 RAM 문맥과 서버 장기 기억 분리 | [`config/yaniko/SOUL.md`](config/yaniko/SOUL.md) |

---

## 페르소나와 기억 경계

[`config/yaniko/SOUL.md`](config/yaniko/SOUL.md)(285줄)가 야니코의 말투(`나` / `~냐`), 태도, Discord 서식, 조사 원칙, 공유 기억 경계의 단일 정본입니다.

- **핵심 먼저, 불필요한 면책 금지**: 일상 질문은 1–2문장, 검색·분석도 결론과 핵심 근거를 2–3문장으로 먼저 제시하고 요청하지 않은 요약·후속 질문을 덧붙이지 않습니다.
- **정확성 우선**: 코드, URL, 티커, 숫자, 정확한 인용 원문은 말투 때문에 변형하지 않습니다.
- **기억 범위 명확화**: 최근 대화는 채널·스레드 단위 RAM에만 유지하며, 장기 기억(`MEMORY.md`/`USER.md`)은 같은 서버의 등록 채널이 공유합니다. 개인 비밀번호·인증 정보·임시 시세는 저장하지 않습니다.

---

## 저장소 구성

| 경로 | 역할 |
| --- | --- |
| [`scripts/yaniko/`](scripts/yaniko/) | 통합 게이트웨이, 릴레이, 워커, 프록시, 108개 주제 라우터, 시세·차트·통계·지도·미디어·알림·음성 모듈 |
| [`config/yaniko/`](config/yaniko/) | `SOUL.md`, `compose.yaml`, `config.yaml`, 번들 플러그인 5종, 시각화/X 스킬, 모델·이미지 프로필, 배포 매니페스트 |
| [`config/systemd/`](config/systemd/) | `DynamicUser`·`LoadCredential`·소켓 활성화 기반 `yaniko-bot-*` 서비스·소켓·타이머 유닛 15개 |
| [`docs/`](docs/) | 현재 동작 기준 정본 문서 4종, 시각 아키텍처 페이지, 공개 봇 개선 가이드 |
| [`tests/`](tests/) | 단위 테스트 50개 파일(424건) 및 합성 E2E 시나리오 41개 |

---

## 로컬 검증

저장소 루트에서 표준 라이브러리만으로 문서·프라이버시·가이드 빌드·웹 브로커 경계를 바로 검증할 수 있습니다.

```sh
python3 scripts/verify_docs.py
python3 scripts/verify_docs.py --public-tree
python3 scripts/bot-guide.py build
python3 tests/e2e_web_broker.py --source .
```

전체 단위 테스트(`test_yaniko*.py`, 424건)는 격리 Python 환경에 `aiohttp`, `discord.py`, `Pillow`, `PyYAML`과 Unifont(`unifont.otf`)를 준비해 실행합니다.

```sh
PYTHONPATH=tests python3 -m unittest discover -s tests -p 'test_yaniko*.py'
```

런타임 환경 변수, 자격 증명 배치, 셀프 호스팅 절차는 [셀프 호스팅 가이드](docs/self-hosting.md)를 참고하세요.

---

## 문서

| 문서 | 다루는 내용 |
| --- | --- |
| [아키텍처](docs/architecture.md) | 게이트웨이, 요청 수락, 워커, 컨테이너·Unix 소켓 경계 |
| [기능 명세](docs/features.md) | Discord 명령, 시세·통계·날씨·X·미디어·시각화 계약과 근거 검증 규칙 |
| [페르소나](docs/persona.md) | [`SOUL.md`](config/yaniko/SOUL.md) 기반 캐릭터, Discord 서식, 기억 범위 |
| [셀프 호스팅](docs/self-hosting.md) | 필수 환경 변수, `LoadCredential` 자격 증명 격리, 로컬 검증 |
| [공개 봇 개선 가이드](docs/public-bot-guide/guide.md) | 다른 봇 프로젝트에도 적용할 수 있는 응답 품질·설계 원칙 ([HTML 뷰](docs/public-bot-guide/index.html)) |
| [시각 아키텍처 개요](docs/yaniko-architecture.html) | Discord 라우팅·기억 경계 단일 HTML 다이어그램 |

---

## 라이선스

Yaniko Bot 소스는 [MIT 라이선스](LICENSE)를 따릅니다. 서드파티 저작물([whathappened 고지](docs/third-party/whathappened-LICENSE.txt), [`config/yaniko/overrides/LICENSE`](config/yaniko/overrides/LICENSE), 외부 폰트·참조 핀)은 각자의 라이선스를 유지합니다.
