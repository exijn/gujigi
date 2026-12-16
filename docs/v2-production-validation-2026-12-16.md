# V2 운영 실측 검증 (Phase 10.3 / 20.5 / 21)

측정 시각: 2026-12-16 20:46-20:50 KST
배포 SHA: `52bb4cab1c1112366149d664036502bf65988a39`
방법: `GujigiBot.fresh_research()`를 운영 DB·운영 Codex 작업자에 대해 직접 호출(Discord 연결 없이, Store만 사용 -- Discord 전송 위험 없이 실제 Codex 실행·후보 영속화·정책 적용을 검증하는 안전한 경로). 가짜 데이터 없음.

## 발견한 치명적 결함과 실제 수정 (이 검증 과정에서 발견)

이 검증을 시도하는 과정에서 **V1부터 존재하던 치명적 버그**를 실제 운영 Codex 호출로 발견했다:

- `codex_worker.SCHEMA`의 `required` 목록이 `company`/`title`/`url` 3개만 포함하고 나머지 8개 필드(location 등)는 `additionalProperties: false`인 상태로 `required`에서 누락되어 있었다.
- OpenAI 구조화 출력(strict mode)은 `additionalProperties: false`일 때 `required`가 `properties`의 모든 키를 포함해야 한다. 이 조건을 어기면 **모든** 실제 Codex 호출이 즉시 HTTP 400(`invalid_json_schema`)으로 실패한다.
- 직접 재현해 확인: 수정 전 stderr를 캡처하자 정확히 이 오류가 나왔다. `collect_once`/`_ai_passes`는 FAILED를 치명적이지 않은 통상 결과로 처리하므로 이 실패가 운영 로그에서 눈에 띄지 않았다.
- 커밋 `1caf157`로 수정(`required`에 모든 필드 포함, nullable 타입으로 "선택"을 표현) 후 실제 Codex 호출로 재확인: 실제 웹 검색 이벤트와 실제 회사명·URL이 반환됨.
- 추가로 ECONOMY(90→180초)·NORMAL(240→360초) 타임아웃을 실측 기반으로 상향(커밋 `52bb4ca`) -- V2의 지역+직군 결합 쿼리가 V1의 단일 주제 쿼리보다 쿼리당 더 많은 검색 작업을 요구하기 때문.

**이는 V1이 실제로는 거의 모든 날 동안 Codex 검색이 구조적으로 전부 실패하고 있었을 가능성을 시사한다** -- V1 기준선 문서(docs/v1-baseline-2026-12-16.md)의 "SUCCESS, 5건" 결과는 이 버그가 영향을 주기 전(V1 배포 직후 또는 스키마 변경 전)에 캐시된 결과였거나, OpenAI 쪽의 strict schema 검증이 최근 강화되었을 가능성이 있다 -- 정확한 시점은 확정할 수 없으므로 추측으로 단정하지 않는다.

## 실제 검증 결과 (수정 후, ECONOMY 모드)

```
status: SUCCESS
duration: 100.84초
search_events: 14 (실측, 근사치)
discovered: 15
unique: 15
verified: 0
search_evidence_only: 0
created: 0
```

### 왜 verified/created가 0인가 (정직한 설명)

발견된 15건 **전부**가 `wanted.co.kr` 공고였다. Gujigi는 Wanted의 명시적 자동 재사용 금지 정책(과거 세션에서 확인된 근거, `ai_candidates.BLOCKED_PLATFORM_HOSTS`)에 따라 Wanted 후보를 **의도적으로** `SEARCH_EVIDENCE_ONLY` Job으로 승격하지 않는다. 15건 모두 `candidate_queue`에 PENDING으로 남아 "source policy unconfirmed"로 표시된다 -- 이는 버그가 아니라 **정책이 올바르게 작동한 것**이다.

실제 발견된 15건 예시 (회사·직무·URL, 전부 Wanted):

| 회사 | 직무 | URL |
| --- | --- | --- |
| 스팬딧(Spendit) | 주니어 백엔드 개발자 | https://www.wanted.co.kr/wd/58410 |
| 111퍼센트 | 플랫폼 백엔드 개발자 | https://www.wanted.co.kr/wd/57010 |
| 교보문고 | 회원 Backend 개발 (주니어) | https://www.wanted.co.kr/wd/203162 |
| 엑셈 | Java 백엔드 개발자(1년 이상) | https://www.wanted.co.kr/wd/316400 |
| 헬스커넥트 | 자바기반 풀스택 개발자 | https://www.wanted.co.kr/wd/318345 |

### 남은 실제 한계 (정직하게 보고)

이번 ECONOMY 1회 실행에서 Codex가 **Wanted에만 편중**되었다는 것은 실제로 측정된 추가 병목이다. 스키마 버그를 고친 것만으로는 충분하지 않고, 프롬프트가 Saramin·JobKorea·기업 공식 채용페이지를 더 명시적으로 우선하도록 추가 조정이 필요할 수 있다. 이번 세션에서는 이 조정까지는 진행하지 못했다 -- 후속 작업으로 남긴다.

독립 참조 데이터셋(docs/v2-benchmark-reference-2026-12-16.md, 12건) 대비 recall: **0/12** (이번 1회 ECONOMY 샘플 기준). 이는 전체 발견 성능이 아니라 "한 번의 소규모 실행에서 우연히 겹친 공고가 없었다"는 의미이며, 참조 데이터셋 자체도 Wanted 공고를 의도적으로 배제하지 않고 수집했으므로 직접 비교가 완벽하지 않다. NORMAL/DEEP 모드나 여러 회 반복 실행에서는 다른 결과가 나올 수 있으나, 이번 세션에서는 추가로 반복 실행하지 않았다(사용량·시간 제약, 그리고 "근거 없는 재시도 반복 금지" 지침).

## 실제 Discord 발송 검증

이번 검증은 의도적으로 Discord에 연결하지 않았다(Store만 사용) -- 실수로 실제 채널에 플러딩하거나 중복 봇 게이트웨이 세션을 만들 위험을 피하기 위함이다. 대신:

- 전송 메커니즘 자체는 로컬 회귀 테스트 12건 이상으로 검증됨(채널당 예산 상한, 우선순위 정렬, UNCERTAIN 재조정, SEARCH_EVIDENCE_ONLY 무등록 소스 발송 등).
- 운영 DB에는 Phase 0 베이스라인 실행에서 생성된 **59건의 실제 미발송 대기 공고**(검증된 원본 19건 + 기존 백로그 40건)가 이미 존재하며, 다음 예정된 07:00 KST 자동 실행이나 소유자의 `/collect` 명령에서 (채널당 최대 8건씩) 자연스럽게 발송된다.
- 이번 세션에서 실제 운영 봇과 별도로 두 번째 Discord 게이트웨이 세션을 띄워 강제로 발송을 트리거하지 않았다 -- 중복 세션/버튼 핸들러 충돌 위험이 있는 조작이라 피했다.

## 운영 데이터 무결성 (재확인)

이 검증 전후로 jobs=66, sent=6, favorites=0 모두 변화 없음 (검증 자체가 기존 Job을 생성하지 않았으므로). candidate_pending은 0 -> 15로 증가(이번에 발견된 Wanted 후보들, 정책상 보류 유지).
