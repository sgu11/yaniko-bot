# Whale-chan 외부 원본 핀 명단

이 디렉터리는 yaniko-bot이 작성한 통합 기록만 둔다. 상류 바이트는 커밋하지
않는다. 상류 체크아웃은 `third_party/deepseek-whalechan/`(gitignore)에 두며,
설치 전에 이 명단의 해시와 대조한다. 불일치하면 fail-closed로 중단한다.

- 상류: https://github.com/Neko3000/deepseek-whalechan
- 핀 커밋: `ced7e609db91e8743e7919611eee31f1c093b7e9` (main, 2026-10-15)
- 용도: 키워드 분기 시 턴 지시에 넣는 스펙 텍스트와 캐릭터 외형을 유지하는 참조 이미지
- 라이선스: 스펙 문서·카탈로그 메타데이터는 CC BY-NC-SA 4.0, 스크립트·상수는
  MIT. 참조 이미지 155종에 대한 일괄 이용 허가는 없으며 귀속만으로 복사·재배포·
  이미지생성서비스 전송이 승인되지 않는다(THIRD-PARTY-NOTICES).
  오너는 README·Skills 문서의 각색·정리를 정식 승인(Issue #3 회신)했다.
- 귀속: `DeepSeek Whale-chan` + 원본 레포 링크, 원저작자 Bilibili
  ZipZipPipe/上善无形 권리 유지, DeepSeek 공식과 무관한 커뮤니티 프로젝트.

## 이미지 이용 근거

오너는 DSH 통합(15종 재배포 + 참조편집식 앵커 전송, 무료·비상업·귀속)에
대해 "没问题，请推进"으로 진행을 승인하고 생태계 확대를 명시했다. 참조
이미지는 프로젝트가 생성·측정한 산출물이며, 서드파티 고지는 모티브 원저작자
크레딧이다. 위 승인은 DSH에 대한 답변이다. 이 저장소는 같은 조건에서
승인 취지를 적용하며 사적·비상업 이용, 귀속 표시, 이의 제기 시 즉시 삭제를 전제로 한다.

[배포 목록](../deployment-files.json)은 파생 JPEG와 아래 참조 문서를 사용한다.
[프로필 검증 코드](../../../scripts/yaniko/profile_switch.py)가 표에서 상대 경로와 SHA-256을 읽는다.

## 파생 앵커 (WebP → JPEG q90, 1024×1024 RGB)

| 앵커 | sha256 | 크기 |
|---|---|---|
| `assets/standard/01_gentle_wave.jpg` | `8af70c6714af0fa1616cc47cb926aec8700fd215b64ed492632aa139818ba256` | 140797 |
| `assets/compact/0102_intimate_relationship_question_rendered_isolated.jpg` | `2b2c6d43808e78ba919717a1d98975e6e34722101d0238cfa5b09a1c5236d211` | 139081 |
| `assets/semi-chibi/neutral_standing_front_isolated.jpg` | `7c1e3700629daaed05c1a278acd31fbe416242aec02051d512b2e101c687265e` | 141732 |
| `assets/chibi/0067_angry_you_are_silly_reply_rendered_isolated.jpg` | `c88cf8b6e24f37547193d532624013b1609ebb1b5ab4d7fb0bccc37a114b31da` | 163212 |
| `assets/super-deformed/0019_literal_love_reply_rendered_isolated.jpg` | `49e86480cf7129bb2169071988b4ad302fafe257fb9aeed1af8a82a3fcea40cf` | 128446 |

위치는 `third_party/whalechan-anchors/`(gitignore). 설치 전 이 표와 대조한다.

## 참조 문서 해시

| 파일 | sha256 |
|---|---|
| `skills/whalechan-image-character/references/character-spec.md` | `46e48f30b5ccb64b1395bf3782f94bec2fd3f7425080bf46c2b005dd3f71b334` |
| `skills/whalechan-image-character/references/form-profiles.md` | `8cc9934b9f6b32f2acab19a94b2aecd0ae43822854bc70e9dfac3b49b1d4f69f` |
| `skills/whalechan-image-character/references/reference-index.md` | `b39c8e98f43e8593bb5cb85229abb326a7881314ccc6851dba744624cfae92ff` |
| `skills/whalechan-image-character/references/reference-catalog.json` | `96fdc1ca74662772e0a95826d82b874203b4462c958507a091de597f2b9fd623` |

## 원본 WebP 해시 (배포 목록에서 제외)

| 파일 | sha256 |
|---|---|
| `skills/whalechan-image-character/assets/reference-images/standard/01_gentle_wave.webp` | `a090bd51056da8fac49128a570a9f071f86768008c546e9391ed6cef015e66fc` |
| `skills/whalechan-image-character/assets/reference-images/compact/0102_intimate_relationship_question_rendered_isolated.webp` | `c730c35ef35b9cb5487a9efe75788f6e5f7c4587dd0df146a6197e104706d6e5` |
| `skills/whalechan-image-character/assets/reference-images/semi-chibi/neutral_standing_front_isolated.webp` | `e27638afe71cbc7edfa770b2f21201b627c7fb10f92d532a91f5e99563d24824` |
| `skills/whalechan-image-character/assets/reference-images/chibi/0067_angry_you_are_silly_reply_rendered_isolated.webp` | `f959fb2267f3d2e5559f2fd80e884e279e7adbce5006deea1b8a9555294086ac` |
| `skills/whalechan-image-character/assets/reference-images/super-deformed/0019_literal_love_reply_rendered_isolated.webp` | `19c50e5373285a7cb834de2b9990b955e4f34d4e49facf7100a7fffe18cc9b77` |

## 새 체크아웃 절차

1. `git clone https://github.com/Neko3000/deepseek-whalechan.git third_party/deepseek-whalechan`
2. 상류 체크아웃에서 위 핀 커밋을 선택한 뒤 `git -C third_party/deepseek-whalechan rev-parse HEAD`로 확인
3. 위 표의 해시와 대조 (하나라도 다르면 중단)
