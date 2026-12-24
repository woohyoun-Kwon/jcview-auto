# jcview-auto

티스토리 `jcview.com` → Threads `@nue_day.note` 자동 홍보.

## 운영

- `.github/workflows/auto-publish.yml`: 매시간 17분(UTC/KST) 예약 실행. 실제 실행 시각은 GitHub 부하로 지연될 수 있음.
- 정상 예약 첫 실행만 실제 게시. 수동 Run workflow 또는 재실행은 dry-run으로 RSS와 상태만 확인하며 Threads API 호출 및 상태 저장 없음.
- 수동 진단의 `rss_source=auto`는 jcview.com을 먼저 조회, 일시적 오류 시 동일 블로그 원본 RSS로 전환. `origin`은 티스토리 원본 RSS만 조회.
- 기존 방식(제목 본문 → 블로그 링크 답글) 유지. 새 글이 여러 개이면 오래된 신규 글부터 한 번에 한 편씩 처리.
- `THREADS_LONG_TOKEN` GitHub Secret 기존 사용. 값이나 API 응답 전체를 로그에 남기지 않음.
- 모의 테스트: `python -m unittest discover -s tests -v` (네트워크/실제 게시 없음).

## 상태 파일과 실패 복구

`state/last_published.txt`는 기존 마지막 발행 링크를 보존한다. 첫 정상 예약 실행에서 `state/publish_history.json`을 생성하고 기존 발행 기준 이전 RSS 항목을 보수적으로 제외한다. 새 발행은 티스토리 GUID를 사용하며 발행 과정의 각 체크포인트를 원격 main에 저장한다.

| 단계 | 의미 |
|---|---|
| reserved | 발행 대상 예약, 본문 게시 전 |
| main_ready | 본문 컨테이너 생성, 게시 요청 전 |
| main_publishing | 본문 게시 요청 직전의 영구 체크포인트 |
| main_published | 본문 게시 ID 저장 완료, 링크 답글 게시 전 |
| reply_ready | 링크 답글 컨테이너 생성, 게시 요청 전 |
| reply_publishing | 링크 답글 게시 요청 직전의 영구 체크포인트 |
| published | 본문·답글 게시 ID와 마지막 발행 링크 저장 완료 |
| legacy_skipped | 이전 기준의 과거 글로 자동 재발행 제외 (개별 실제 발행을 주장하지 않음) |

- `RSS_FETCH_FAILED`: 초기 요청 포함 최대 4회 조회 후 실패. 다음 예약 실행이 다시 확인한다.
- `THREADS_API_ERROR`: HTTP 상태·API 오류 코드·작업 단계 확인. 토큰 값은 출력하지 말 것.
- `STATE_SAVE_FAILED`: git 저장 또는 원격 push 실패. 뒤따르는 게시 작업은 중단한다.
- `RECONCILE_REQUIRED`: 게시 요청 결과가 불확실하다. **기록 삭제, 기존 버전 재실행, 강제 재게시 금지.** 실제 Threads 본문/답글을 확인하고, 필요하면 실제 게시 ID와 원격 이력을 대조하여 운영자가 검증된 체크포인트를 복구해야 한다. 게시 여부를 확인할 수 없으면 중단 상태를 유지한다.
- 기존 `publish-specific.yml` 및 `threads-test-post.yml`은 별도 수동 워크플로이며 새 자동발행 이력 차단을 거치지 않는다. 중복 방지를 위해 운영 중 임의 실행하지 말 것. 이전 버전의 Actions 실행도 다시 실행하지 말 것.
- 실제 게시 성공 판단: 정상 예약 로그의 `THREADS_PUBLISHED`, 원격 이력의 `published`, Threads 계정의 본문 및 링크 답글을 함께 확인한다.
