# Yaniko C6 음성 워커

음성용 [SOUL.md](SOUL.md)는 중국어권 [dafeiyu-astrbot의 QQ 페르소나](https://github.com/whyever77/dafeiyu-astrbot)와 [wechat-bot 캐릭터 설정](https://github.com/mengyunqwq/wechat-bot/blob/main/docs/%E5%A4%A7%E8%82%A5%E9%B1%BC%E8%A7%92%E8%89%B2%E8%AE%BE%E5%AE%9A.md)을 참고해 쓴 한국어 음성용 설정이다. 똑똑하고 은근히 장난스러운 고래 메이드 딥시크쨩이 자연스러운 해요체로 응답한다.

전사 이후의 본답변과 조회를 맡는다. Hermes v0.22.4의 공식 AMD64 매니페스트를 고정하고, 등록된 도구가 웹 검색, 검색 결과·공식 기상 출처 본문, 시세 조회와 정확히 일치하는지 부팅 때 확인한다. 웹 브로커와 Naver 시세 파서를 재사용한다. 날씨 요청은 지정한 지역을 우선하고 지역이 없으면 서울 강남구의 관측·예보를 확인한다. 발표시각과 유효시간은 공통 기상 정책을 따른다.

XiaoZhi와 워커는 Compose 프로젝트의 `./voice-run`에 있는 Unix 소켓을 공유한다. 소켓은 `0660`, 호스트 디렉터리는 운영 계정 소유 `0700`이다. 워커는 한 번에 한 턴을 수락하며, 연결이 닫히면 해당 턴의 Hermes 프로세스를 종료한 뒤 슬롯을 다시 연다. 최근 완료 대화는 가명 처리한 기기 키별 3턴을 최대 32개까지 RAM에 보관한다. 시작할 때 읽는 모델 설정은 호스트가 관리하는 `secrets/hermes-voice-model.json`이며, 음성 모델의 이름·URL·자격을 담는다.

이 파일의 [Compose 오버레이](compose.yaml)를 기존 XiaoZhi 서비스의 로컬 오버레이로 설치한다. `HERMES_VOICE_IMAGE`에 이미지, `YANIKO_WEB_HOST` 또는 기존 `HERMES_VOICE_WEB_HOST`에 웹 브로커 호스트를 지정한다. 워커를 먼저 시작해 소켓과 네이티브 모델을 시험하고 XiaoZhi를 연결한다. 롤백은 이전 Compose 파일 두 개를 복원하고 두 서비스를 재생성한다. 외부 공개 포트는 구성에 포함되지 않는다.

## 지역 날씨

“오늘 날씨”는 날씨누리가 사용하는 강남 AWS 관측소(400)의 최신 기온과
강남구(1168000000) 동네예보를 조회한다. 명시된 지역은 기상청 지점 검색
결과의 이름과 주소로 검증한다. 예보는 해당 지역 코드·발표 시각·유효일을
검증하고, 관측 기온에는 관측 시각을 붙인다. 한쪽 자료만 있으면 확보한 값을
읽고 빠진 항목을 짧게 알린다.

“그렇게 해 줘”, “시간대별로”, “내일은?”은 같은 기기의 직전 날씨 맥락에서
지역을 이어받는다. 짧은 상세 요청은 최대 세 시각의 예보 기온을 덧붙인다.
지역 확인이 어렵거나 두 자료가 모두 실패하면 기존 Hermes 조회를 사용한다.
특보와 재난 질문은 기존 공식 출처 안내를 따른다.

Discord 야니코의 날씨 참조는 육상·요약 페이지를 수집하고 짧은 확인
발화를 독립 입력으로 분류한다. 2026-11-20 설치 경로 검사에서 지역별 수치를
담은 직접 근거가 비어 있었고 “어, 그렇게 해줘”는 날씨 분기에 들지 않았다.

## 음성 시세 조회

“삼성전자 주가 얼마야”, “오늘 유가 알려 줘”, “천연가스 가격”처럼 최신
시세를 묻는 질문은 야니코와 같은 네이버 종목·시장지표, 지역 지수, 업비트
시세 스크립트가 처리한다. 스크립트에서 값·단위·기준시각을 확인하면 가격을
먼저 해요체로 읽는다. 유가는 WTI·국내 휘발유·브렌트·두바이를 동시에
조회하고 확보한 값을 보존한다. 시세 조회에서는 차트용 일봉이나 이미지를
요청하지 않는다.

가격이 확인된 턴은 본답변과 첫 맞장구 모두 모델을 생략한다. 발생 원인,
시장 시황, 과거 시세, 조회 실패는 기존 Hermes 대화가 처리하며 모델도 같은
시세 도구를 사용할 수 있다.

## 일반 조사 예산·온디맨드 지침·2단계 점진 조사(`S3*`)·Exa 폴백

모델 대화 턴(`voice-agent.py`)은 클라이언트가 `stream_segments: true`를 보낸 경우 2단계 점진 조사(`S3*`)를 활성화하고, 생략 시 기존 단일 `final` 프로토콜을 그대로 유지한다.

- **1단계 빠른 스캔(`reasoning_effort="none"`, `fast=True` 본문 추출)**: 일반 단건 질문은 `voice_web_search` 최대 3회·`voice_web_extract` 최대 2회·14초 창(레거시 22초)·최대 4회전으로 한 번에 끝내 `final`을 반환한다. 비교·복합·심층 조사 질문(`needs_comparison_evidence`, `DEEP_RESEARCH`, `protocol_feature`, `compute_sizing`, `trip_logistics`, `cost_research`, `breaking_release`, `interview_context` 등)은 `search=2, extract=1, max_iterations=3, 9초 창`으로 빠르게 1차 사실을 확보한다.
- **협력적 2단계 이관(`continue_deep_research`) 및 안전망 승격**: 1단계에서 최소 1회 조회 후 확인된 핵심 사실(구어체 160~180자 내외, 50~600자 검증·단순 대기 멘트/JSON/DSML 차단)을 `continue_deep_research` 도구로 넘기면 `agent.interrupt(tool_reason="stage2_handoff")`로 1단계를 추가 LLM 호출 없이 종료하고 `segment(seq=1, final=false)`와 `stage2_started`를 즉시 송출한다. 도구를 호출하지 않았더라도 1단계 예산 소진·조회 실패와 미확인 문구가 겹치면 안전망 승격으로 2단계를 이어간다.
- **2단계 백그라운드 심층 조사(재생 중 실행)**: 1단계 음성이 C6에서 재생되는 동안 `search=6, extract=4, max_iterations=6, 26초 창(실행 예산 30초)`과 일반 본문 추출(`fast=False`)로 누락 항목을 보완한다. 기획·프로토콜·연산량·환율 비교 등 추론이 필요한 라우트에만 선택적으로 `reasoning_effort="low"`를 켜고, 단순 누락 사실 복구는 `none`을 유지한다. 턴 종료 `finally`에서 `agent.reasoning_config`, 반복 한도, 인터럽트 상태를 항상 복원한다.
- **Exa 키리스 폴백**: 이미지의 기존 `COPY` 레이어에 검토된 `config/yaniko/overrides/keyless_mcp.py`(타임아웃·무료 한도 감지 포함)를 추가 레이어 없이 포함하고 지연 임포트한다. SearXNG 검색 실패·빈 결과 또는 Firecrawl 추출 실패·얇은 본문 시 `exa_search_keyless`/`exa_extract_keyless`로 폴백하며, 모든 URL은 `web_broker.public_url()`로 검증하고 `raw_content` 제거 및 9,000자 제한을 유지한다.
- **소켓 프로토콜·타임아웃·이력 병합**: `voice-worker.py`는 1단계 타임아웃 22초, 1단계 세그먼트 송출 후 2단계 32초(전체 상한 56초, XiaoZhi 60초 상한 이내)를 적용한다. 2단계 타임아웃·실패 시에도 단말이 대기 상태로 굳지 않도록 `segment(seq=2, final=true, fallback=true)`로 마무리하고, 1단계 텍스트를 기기 이력에 보존하며 `route_context.failed=True`를 남겨 `"다시 해봐"` 후속 상속을 유지한다. KEY 취소로 연결이 닫히면 2단계 중이라도 resident를 즉시 종료·회수하고 이력을 오염시키지 않는다. 로그는 불투명 메타데이터(`turn`, `mode`, `s1_ms`, `s2_ms`, `tools`, `reasoning`, `fallback`)만 출력한다.

`topic_routes.py`와 `prompt_modules.py`로 판별한 음성용 온디맨드 지침(`breaking_release`, `protocol_feature`, `interview_context`, `compute_sizing`, `cost_research`, `trip_logistics`, `time_conversion`)은 고정 `SOUL.md` 대신 턴 입력 JSON의 `guidance` 필드에 주입해 프리픽스 캐시를 유지한다. X 도구·URL·표 지시는 제거하고 색인 지연 시 미출시 단정 금지 규칙으로 치환한다. `speech_text()`는 DSML 태그와 원시 런타임/HTTP 오류 문구를 차단하며, 두 단계 모두 `tool_choice="none"`을 제거한다.

## 설치 확인

`2026-11-23` 배포에서 확인한 AMD64 음성 워커 이미지의 ID는
`sha256:231b9b2202c40a2898d31bebb74ac3de26d57e5f2637d9ee7c37b59ef09f56bb`다.
이 이미지를 재사용할 때는 ID를 대조한 뒤 `local/yaniko-bot-voice:a9683d71` 태그를 지정한다.
연동 대상은 `local/xiaozhi-esp32-server:c08dc0d1`
(`sha256:0d889b741da0a12c19d73feeb31a4c2671ea5aa39ac3397589893c8a718f9b77`)이며,
2026-11-23 배포 후 두 컨테이너 모두 `running`/`healthy`(`restarts=0`)와
음성 워커 소켓 `{"type":"ready"}`를 확인했다. 이미지 내부 비루트(`1000:1000`,
`--network=none`) 검증에서 `/opt/hermes-voice/*.py` 13개 `py_compile`과
`web_broker.LIMIT_NOTE`·온디맨드 지침·DSML 차단·후속 맥락 로드를 확인했고,
로컬 단위 테스트 5건이 통과했다.

운영자가 보관한 백업의 Compose 파일을 복원하고
`docker compose up -d --no-deps --wait hermes-voice xiaozhi-esp32-server`로
직전 운영 조합(`local/yaniko-bot-voice:73cd8c59` / `e09c35dc`)으로 복구한다.
이전 배포 이력은 `git log`에서 확인한다.
