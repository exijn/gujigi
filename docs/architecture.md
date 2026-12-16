# 구조와 데이터 흐름

구직이는 매일 07:00 KST에 실행되는 단일 Discord 봇과 SQLite 데이터베이스로 구성됩니다. 승인·활성화된 Greenhouse·Lever·Workable 기업 게시판을 일반 수집에 사용하며, 등록된 게시판을 순환 수집합니다. 후보마다 원문 API 필드, 회사, 직무, 지역, 채용 형태와 자격 조건을 검증한 뒤 분류하고 저장합니다. 신규 적격 공고에는 전송 대기 행을 먼저 만듭니다.
수집기 전체 시간 제한 또는 예외가 발생해도 이미 정규화한 후보는 부분 성공으로 처리하여 저장합니다. 실패한 게시판 목록만으로 기존 공고를 마감 처리하지 않습니다.

Discord 전송은 `PENDING → SENDING → SENT`로 기록합니다. 전송 결과가 불명확하면 `UNCERTAIN`으로 남기고 최근 봇 메시지의 내부 공고 표식을 찾아 재조정합니다. 찾지 못한 경우 무작정 재발송하지 않습니다. SQLite와 Discord 사이의 완전한 원자성은 없으므로 최근 100건 밖으로 밀린 불명확한 메시지는 수동 확인이 필요합니다.

자동 실행 기록은 날짜별로 저장합니다. 재시작 시 당일 미완료 실행만 복구하며 실패한 실행의 재시도는 한 번으로 제한합니다. 즐겨찾기는 매일, 일반 공고는 7일 간격으로 분산 재검증합니다. 게시판 목록에서 사라진 공고는 확인 시각만 기록하고 마감으로 단정하지 않습니다. D-3·D-1 알림은 KST 날짜와 마감일 조합으로 중복을 막습니다.

선택형 Codex 작업자는 전용 컨테이너와 인증 볼륨을 사용합니다. 봇과는 UUID로 식별되는 제한된 파일 교환 영역만 공유합니다. 작업자에는 Discord 토큰이나 운영 DB를 마운트하지 않습니다. AI가 발견한 새 기업 게시판은 출처·정책 근거와 검증 상태를 기록합니다. 공고 후보는 영속 대기열에 보관하고 승인된 원문 게시판에서 실제 공고와 일치하는지 확인한 뒤에만 일반 수집 절차로 넘깁니다. SearXNG·Playwright는 검증된 허용 소스가 없어 기본 구성에 포함하지 않았습니다.

현재 `jsonld.py`는 허용된 원문 HTML의 구조화 데이터를 오프라인에서 분석하는 기반입니다. 정책이 확인되지 않은 임의 웹사이트를 자동 수집하지 않습니다.

## 2026-12-16 개편: 증거 상태와 등급 분리

`models.EvidenceState`(VERIFIED_ORIGINAL·VERIFIED_PLATFORM·SEARCH_EVIDENCE_ONLY·UNVERIFIED·INVALID)는 공고의 **존재·내용이 어떻게 확인됐는지**를 나타내며, `RecruitmentStatus`(모집 상태)·`recommendation_grade`(S/A/B/C/EXCLUDED, 관련성 순위일 뿐 합격 확률이 아님)와 독립적으로 저장한다. `policy.disqualified()`는 마감·비IT 역할·시니어 전용처럼 진짜 제외 사유만 가리고, `policy.assess_qualification()`은 학력·경력·고용형태 불일치를 MATCH/PARTIAL_MATCH/MISMATCH/UNKNOWN으로 평가해 Job에 `mismatches`/`unresolved`로 기록한다. 과거처럼 학위 필수·경력 3년 이상·고용형태 미확인이라는 이유로 조용히 버리지 않는다 -- 등급과 불일치 사유를 함께 보여주고 소유자가 최종 판단한다.

Codex가 승인된 원문 게시판과 일치시키지 못한 후보는 더 이상 `candidate_queue`에 무기한 대기하지 않는다. `ai_candidates.SearchEvidenceCollector`가 그 후보들을 `evidence_state=SEARCH_EVIDENCE_ONLY` Job으로 변환해 같은 자격 평가·발송 경로를 통과시키며, Discord에는 "검색 결과(원문 미검증)"로 명확히 표시한다. 원문 검증으로 자동 승격되는 일은 없다.

`application_status`(NOT_APPLIED/INTERESTED/APPLIED/INTERVIEW/REJECTED/OFFER/NOT_INTERESTED)는 `applications` 테이블(스키마 v14)에 저장하며 모집 상태와 독립적이다. 공고 Embed의 "지원함으로 표시" 버튼이 이를 순환시키고, 기존 즐겨찾기 중복 발송 방지 로직과 동일하게 동일 식별자 공고는 재알림하지 않는다.

Codex 작업자는 `RESEARCH_MODES`(ECONOMY/NORMAL/DEEP)로 검색·후보 목표를 조정하며, 이는 권고 기준일 뿐 내부 호출 횟수를 강제하지 않는다. 최근 발견된 회사 목록을 프롬프트에 전달해 같은 회사를 반복 검색하지 않도록 유도한다(적응형 탐색의 1차 구현).
