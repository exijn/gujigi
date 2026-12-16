# 채용 발견과 원문 검증

## 최신 운영 커버리지 (2026-12-07)

기존 운영 기준은 승인 게시판 2곳에서 원문 확인 9건, 적격 발송 1건이었다. 현재 승인·활성 게시판은 11곳이다. 최초 백필 누적은 발견 169건, 원문 확인 158건, 기존 중복 1건, 제외 103건, 무효 63건, 새 적격 2건이다. 새 적격은 Moloco QA 계약직과 [Commvault 백엔드 개발자](https://job-boards.greenhouse.io/commvault/jobs/5349251008)이며, 두 공고 모두 발송 대기 중이다. 백필 중 Discord 알림은 0건이었다. 11개 게시판을 다시 백필하면 모두 `ALREADY_COMPLETE`가 반환된다. Commvault의 회사 원문 연결·메타데이터·학력 판정 근거는 [별도 검증 기록](commvault-source.md)에 있다. AI 워커는 별도 인증이 없어 아직 실제 검색에 기여하지 않았다.

Codex 검색 결과는 공고가 아니라 **미검증 후보**다. HTTPS URL, 회사명, 제목만 `candidate_queue`에 보존한다. 임의 회사 도메인은 자동 요청하지 않는다. Greenhouse, Lever, Workable URL에서 게시판 식별자를 찾으면 `sources`에 비활성·승인 대기 상태로 제안한다. 소유자의 `/sources approve`는 해당 업체의 문서 URL과 실제 한국 공고가 있는 공개 API 응답을 확인한다. 이어 `/sources enable`로 켜야 수집한다. 소유자는 `/sources label`로 검증된 게시판의 회사 표시명을 저장할 수 있다. 원문 API에 일치하지 않는 후보는 발송하지 않는다. `/candidates list|reject`로 대기 후보를 관리하며, 거부된 URL은 재발견·일반 수집 시에도 발송하지 않는다.

정기 수집은 기존 설정 게시판을 유지하고 승인된 신규 게시판을 하루 최대 12개씩 순환한다. Codex는 기본 활성화되며 하루 기본 검색 1회와 일반 수집의 신규 적격 공고가 10건 미만이거나 주요 수집원이 실패했을 때 추가 검색 최대 1회를 실행한다. 일요일에는 기본 검색을 심층 검색으로 사용한다. 실행 기록을 DB에 남겨 재시작해도 같은 날짜의 검색을 반복하지 않는다. 명시적으로 수집원을 지정한 수동 수집에는 Codex를 실행하지 않는다. 초기 백필은 `gujigi backfill`로 각 허용 게시판의 전체 공개 목록을 조회하며 게시 날짜를 제한하지 않는다. 완료된 게시판은 `backfill_progress`에 기록해 재시작 시 건너뛴다. 기존 `jobs`, `job_sources`, `job_messages` 고유 제약과 발송 상태는 그대로 사용한다. **운영 DB 마이그레이션 전 SQLite Backup API로 일관된 백업을 만들어야 한다.** 백필 CLI 자체는 Discord 메시지를 발송하지 않는다.

## 수집 경로 근거

| 방식 | 근거 | 운영 상태 |
| --- | --- | --- |
| Greenhouse 공개 Job Board API | [공식 문서](https://docs.greenhouse.io/job-board) | 확인된 게시판만 활성화 |
| Lever 공개 Postings API | [공식 문서](https://github.com/lever/postings-api) | 확인된 게시판만 활성화 |
| Workable 공개 공고 위젯 API | [공식 도움말](https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues) | 확인된 계정만 활성화. 문서 주소는 `apply.workable.com/api/v1/widget/accounts/...`로 리다이렉트되므로 고정된 최종 주소에 직접 GET |
| Ashby 공개 Job Postings API | [공식 문서](https://developers.ashbyhq.com/docs/public-job-posting-api) | 반복 수집 권한 확인 전 비활성 |
| Ninehire API | [공식 연동 가이드](https://guide.ninehire.com/ko/articles/14664598-api-%EC%97%B0%EB%8F%99) | 회사 워크스페이스별 Bearer API 키 필요. 해당 회사의 권한 없이 사용 불가; 비활성 |
| Greeting Open API | [공식 인증 문서](https://guide.greetinghr.com/ko/articles/crtfd-1d1b706f) | 비즈니스 플랜의 회사 워크스페이스 API 키 필요. 해당 회사 권한 없이 사용 불가; 비활성 |
| Workday, 국내 채용 플랫폼 | 개별 약관과 공식 공개 피드 확인 필요 | 비활성 |

## 실측 기준

2026-12-06 기준 기존 Palantir Lever 게시판은 서울 공고 5건 확인, 적격 1건이었다. 2026-12-07 별도 시험 DB에서 Palantir·Krafton·LG AI Research는 합계 104건 발견, 93건 원문 확인, 적격 1건, 제외 50건, 무효 53건(고용 형태 미확인 42건·원문 길이 제한 11건), API 실패 0건이었다. 길이 제한 공고는 자격 조건을 안전하게 파싱할 수 없어 발송하지 않으며 출처별 무효 사유로 집계한다. 학위·제목 경력 파서의 오분류를 고친 뒤의 값이다. Workable의 Lunit·AIRS Medical·LVIS는 19건 확인, 적격 0건, 제외 19건, 오류 0건이었다. LVIS의 신입 지원 가능 공고도 기본 자격에 학사 학위를 요구하므로 제외했다. 이 시험은 **발견 범위가 넓어졌음**을 보이지만 적격 공고 수 증가는 아직 입증하지 못한다. 시험 DB의 대기 메시지는 운영 Discord로 발송하지 않았다.

수집 요약의 `source_metrics`와 `rejection_reasons`, SQLite `source_statistics`에 발견·원문 확인·적격·제외·무효 수치를 저장한다. AI가 찾았지만 원문 확인에 실패한 후보도 게시판별(임의 회사 URL은 호스트별) 발견 수치에 포함하며, 원문 확인·적격·발송에는 포함하지 않는다. 기존 구조화 요약은 새 필드의 기본값으로 역직렬화되며 기존 메시지 ID는 변경하지 않는다.

## 운영 반영 결과 (2026-12-07)

운영 DB를 SQLite Backup API로 백업하고 무결성 및 복원을 확인한 뒤, 스키마 v5에서 v8로 마이그레이션했다. 기존 공고 1건과 발송 완료 메시지 ID `1578701527768502284`가 유지됐다. GitLab, Palantir, Lunit, AIRS Medical, LVIS의 공식 공개 게시판 5개를 먼저 승인·활성화했다. 첫 백필은 원문 확인 28건, 기존 공고 중복 1건, 새 적격 0건, 제외 27건, 후보 대기 0건이었다. Discord 발송은 0건이었다.

Krafton·LG AI Research의 공개 Greenhouse API를 별도 DB에서 시험하고 운영 DB·`.env`를 각각 백업한 후 승인·활성화했다. 추가 백필은 Krafton 발견 68/원문 확인 57/제외 32/무효 36, LG AI Research 발견 31/원문 확인 31/제외 14/무효 17이었다. 신규 적격·발송은 모두 0건이다. 따라서 7개 운영 출처의 초기 백필 합계는 **발견 127, 원문 확인 116, 기존 공고 중복 1, 제외 73, 무효 53, 새 적격 0, 후보 대기 0, 발송 0**이다. 기존 운영은 2개 출처에서 9건을 원문 확인하고 적격 공고 1건을 이미 발송한 상태였다. 운영 DB는 여전히 공고 1건과 같은 발송 메시지 ID를 보존하며 `integrity_check=ok`다. 재실행은 7개 모두 `ALREADY_COMPLETE`였다. 별도 Codex 인증 볼륨은 `Not logged in` 상태이므로 AI 검색은 실행·활성화하지 않았다.

추가 조사에서 [Commvault의 서울 백엔드 공고](https://job-boards.greenhouse.io/commvault/jobs/5349251008)는 인턴·개인 프로젝트 경력도 기본 자격으로 인정하고 학위를 필수로 요구하지 않는다. 다만 공고 원문과 Greenhouse 공개 응답에서 고용 형태를 확인할 수 없어 현재 정책상 적격으로 발표할 수 없다. [메가존클라우드 공식 채용 목록](https://career.megazone.com/job_posting)에는 신입 Agentic Engineer가 있으나, 해당 회사 페이지의 반복 수집 권한과 원문 검증 경로가 아직 확인되지 않아 자동 수집을 켜지 않았다. 검색 결과의 채용 가능성은 수집 허가나 발송 근거로 사용하지 않는다.

Moloco [공식 채용 페이지](https://www.moloco.com/company/careers)와 Greenhouse 원문을 확인하고 8번째 운영 게시판으로 등록했다. 동일한 국내 공고 11건의 독립 시험에서 적격 0건이던 결과가 HTML 해독·QA 자동화 역할 검증 수정 후 적격 1건으로 바뀌었다. 운영 백필도 **발견 11, 원문 확인 11, 적격·신규 저장 1, 제외 3, 무효 7, 오류 0, 기존 알림 재발송 0**을 기록했다. 신규 공고는 발송 대기 1건이다. 누적 초기 백필은 **발견 138, 원문 확인 127, 기존 중복 1, 제외 76, 무효 60, 신규 적격 1, 발송 대기 1**이다. 재실행에서 8개 게시판 모두 `ALREADY_COMPLETE`였다. Workable 종류는 개별 승인 게시판 3곳과 설정 계정 3개가 있었지만 비활성으로 남아 있어 활성화했으며, 기존 백필 결과와 발송 기록은 그대로 유지했다.

Xsolla [공식 채용 페이지](https://xsolla.com/careers)의 Lever 원문 링크를 확인해 9번째 게시판으로 등록했다. 독립 시험과 운영 백필 모두 **발견·원문 확인 12, 적격 0, 제외 10, 무효 2, 오류 0**이었다. 운영 초기 백필 누적치는 **발견 150, 원문 확인 139, 기존 중복 1, 제외 86, 무효 62, 신규 적격 1**이다. Xsolla 반영 전 SQLite 온라인 백업을 임시 복원해 무결성 `ok`와 기존 공고 2건을 확인했고, 반영 후 운영 DB도 `integrity_check=ok`였다. 기존 발송 1건과 Moloco 신규 발송 대기 1건은 그대로 유지됐다.

Gauss Labs [공식 채용 페이지](https://www.gausslabs.ai/career)의 Lever 연결을 확인해 10번째 게시판으로 등록했다. 독립 시험과 운영 백필 모두 **발견·원문 확인 13, 적격 0, 제외 12, 무효 1, 오류 0**이었다. 운영 초기 백필 누적치는 **발견 163, 원문 확인 152, 기존 중복 1, 제외 98, 무효 63, 신규 적격 1**이다. 스키마 v9는 게시판 회사 표시명을 영속 저장하며 기존 설정·공고·알림을 보존했다. 마이그레이션 전 온라인 백업을 임시 복원해 무결성 `ok`, 공고 2건, 기존 발송 1건을 확인했다. 운영 DB는 v9·`integrity_check=ok`, 승인·활성 게시판 10곳, 완료 백필 10곳, 기존 발송 1건과 신규 발송 대기 1건이며, 백필 재실행은 모두 `ALREADY_COMPLETE`였다.

## 2026-12-16: 발견-발송 병목 해소 개편

### 근본 원인 재확인

소유자가 Codex를 켠 구직이보다 ChatGPT에 직접 검색을 요청하는 편이 더 유용한 결과를 준다고 느낀 핵심 원인을 코드 수준에서 재확인했다.

1. `VerifiedCandidateCollector`가 승인된 원문 API(Greenhouse·Lever·Workable)와 정확히 일치하지 않는 후보를 전부 `candidate_queue`에 "source policy unconfirmed"로 무기한 대기시켰다 -- **Discord로 절대 전송되지 않았다.** POSTYPE·Tideflo 등 과거에 발견한 후보가 이 상태로 남아 있었다.
2. 프롬프트가 "웹 검색 최대 3회, URL 최대 6개"로 고정돼 있었다.
3. `policy.eligible()`이 학위 필수·경력 3년 이상·고용형태 미확인·일반 인턴을 모두 하드 리젝트해, 적격 공고가 거의 나오지 않았다(14개 게시판 235건 확인에 적격 5건).

### 구현한 변경

- **발견-발송 경로**: `ai_candidates.SearchEvidenceCollector`가 승인 게시판과 일치하지 않는 후보를 `evidence_state=SEARCH_EVIDENCE_ONLY` Job으로 변환해 같은 수집 파이프라인(`collect_once`)을 통과시킨다. 더 이상 승인 게시판 매칭을 발송의 전제 조건으로 쓰지 않는다. Wanted(명시적 자동 재사용 금지)만 예외로 제외한다.
- **등급제 자격 평가**: `policy.disqualified()`(진짜 제외: 마감·비IT·시니어 전용)와 `policy.assess_qualification()`(학력/경력/고용형태를 MATCH/PARTIAL_MATCH/MISMATCH/UNKNOWN으로 평가, S/A/B/C/EXCLUDED 등급 산출)로 분리했다. 학위 필수·경력 3년 이상·일반 인턴은 더 이상 제외 사유가 아니라 Job에 기록되는 불일치 라벨이다.
- **검색 예산 확대**: `codex_worker.RESEARCH_MODES`로 ECONOMY(약 6회/15건)·NORMAL(약 30회/60건)·DEEP(약 80회/150건)를 도입했다. 이는 애플리케이션이 강제하는 상한(최대 후보 160건, 최대 실행 480초)이 아니라 모델에게 주는 권고다.
- **적응형 탐색 1차 구현**: 최근 `candidate_queue`에 쌓인 회사 목록을 프롬프트에 "이미 다룬 회사" 제외 힌트로 전달한다.
- **Candidate 스키마 확장**: company/title/url 외에 location/employment_type/min_years_experience/education_requirement/remote/technologies/responsibilities/source_platform을 선택 필드로 받아 Discord 임베드에 그대로 노출한다(원문에 없는 값은 모델이 추측하지 않도록 프롬프트에 명시).
- **지원 현황 추적**: `applications` 테이블과 Discord "지원함으로 표시" 버튼으로 `NOT_APPLIED/INTERESTED/APPLIED/INTERVIEW/REJECTED/OFFER/NOT_INTERESTED`를 기록한다. 모집 상태와 독립적이며, 기존 식별자 기반 중복 발송 방지가 그대로 "이미 지원한 공고 재알림 금지"에도 적용된다.
- **DB 마이그레이션 v14**: `jobs.evidence_state`, `jobs.application_status` 컬럼과 `applications` 테이블을 추가(additive)했다. 기존 공고는 전부 `VERIFIED_ORIGINAL`로 백필된다. 마이그레이션 게이트 로직도 `MAX(version)<N`에서 `N not in applied`로 고쳤다 -- 전자는 이후 버전이 하나라도 존재하면 이전 버전의 재적용을 영구히 막는 잠재 결함이 있었다(v14 추가 직후 기존 멱등성 테스트 2건이 이를 드러냈다).

### 검증

`uv`가 이 로컬 환경에 설치돼 있지 않아 `.venv`(이전 세션에서 uv로 동기화됨)를 직접 사용했다. `pytest -q` 177 통과, `ruff check .`/`ruff format --check .` 통과, `docker compose config --quiet` 통과, `docker compose build gujigi collector-worker` 성공(컨테이너 내부에서 `uv sync --locked --no-dev` 재실행 포함), 빌드된 이미지에서 전체 모듈 import 확인. 실제 Codex 실행 벤치마크는 운영 서버 배포 후 별도로 측정해 이 문서 또는 별도 벤치마크 문서에 기록한다(아래 "실측 벤치마크" 참고, 작성 전이라면 아직 측정 전임).
