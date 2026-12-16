# 수집원 현황

| 수집원 | 근거 | 현재 상태 | 한계 |
| --- | --- | --- | --- |
| Greenhouse Job Board API | [공식 문서](https://docs.greenhouse.io/job-board) | 문서화된 공개 GET 어댑터 | 확인된 기업 게시판 토큰만 수동 설정. 국내 적격 공고 확보가 적음 |
| Lever Postings API | [공식 문서](https://github.com/lever/postings-api) | 문서화된 공개 GET 어댑터 | 확인된 기업 사이트 식별자만 수동 설정. 국내 적격 공고 확보가 적음 |
| Workable 공개 채용 위젯 | [공식 도움말](https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues) | 승인된 기업 계정의 공개 위젯 수집 활성 | 현재 등록된 기업에서 적격 공고 확보가 적음 |
| Ashby 공개 Job Postings API | [공식 문서](https://developers.ashbyhq.com/docs/public-job-posting-api) | 기술 검증용 어댑터, 운영 비활성 | 제3자 반복 수집 권한 미확인. 활성화 명령으로도 허용 상태를 우회할 수 없음 |
| 당근 공식 채용 홈페이지 | [공식 공고](https://careers.daangn.com/jobs/role/8201152003/) | 수동 원문 검증, 자동 수집 비활성 | 채용전환형 백엔드 인턴 공고를 실제 확인했지만 반복 자동 수집 허용 정책과 공개 API는 미확인 |
| 일반 채용 플랫폼 | 각 플랫폼 정책 확인 필요 | 직접 수집 비활성 | 공개 열람과 자동 수집 허용은 다름 |
| SearXNG | 검색 상위 엔진의 허용 설정 필요 | 비활성 | 허용된 상위 검색 엔진에서 유효 결과 미검증 |

실측은 2026-12-04 소량의 공개 API 호출 기준입니다. [Palantir Lever 원문](https://jobs.lever.co/palantir/1bb19522-3936-4adc-9ced-c3df8b5900b9) 1건은 현재 API 목록, 원문 제목, 서울 근무, 정규직, 필수 학위·3년 이상 경력 조건 부재를 확인했습니다. 같은 게시판의 서울 후보 5건 중 1건만 적격이며, 별도의 `What We Require` 목록에 공학 학위가 명시된 다른 공고는 제외했습니다. GitLab 4건, Xsolla 12건, Sonatus 7건, Seoul Robotics 8건에서 적격 공고는 0건이었습니다. Ashby의 VESSL AI, BJAK, Cheiron 게시판에서 31건을 확인하고 3건을 기술적으로 적격 후보로 분류했지만, Ashby의 제3자 반복 수집 정책이 확인되지 않아 운영 발송에 사용하지 않습니다. 이 표본으로 전체 국내 채용 시장의 수집률을 계산할 수 없습니다.

게시판 이름을 추측하거나 다수의 식별자를 무작위로 조회하지 않습니다. 기업의 공식 채용 링크에서 식별자를 확인하고, 요청 빈도와 응답 크기를 제한합니다. HTTP 200이나 검색 결과만으로 실제 모집 중 또는 수집 허용을 선언하지 않습니다.

## 2026-12-16: 검색 증거(SEARCH_EVIDENCE_ONLY) 경로

기존에는 Codex가 찾은 후보 중 승인된 원문 API(Greenhouse·Lever·Workable)와 정확히 일치하지 않으면 `candidate_queue`에 "source policy unconfirmed" 상태로 영구히 머물렀다. 이것이 발견-발송 병목의 실제 원인이었다(owner가 수동으로 ChatGPT에 검색을 요청하면 더 많은 결과를 얻는다고 체감한 이유).

지금은 `SearchEvidenceCollector`가 승인 게시판과 일치하지 않는 후보를 **자동 반복 수집으로 승격하지 않은 채** `evidence_state=SEARCH_EVIDENCE_ONLY`인 Job으로 저장·발송한다. Discord 임베드는 "검색 결과(원문 미검증)"로 명시하고, 자격 불일치·확인 필요 항목을 함께 보여준다. 이는 원문 검증(VERIFIED_ORIGINAL)으로 자동 승격되지 않으며, 소유자가 실제 공고 여부와 지원 가능성을 직접 판단한다.

예외: Wanted(wanted.co.kr)는 자동 재사용을 명시적으로 금지하므로(과거 조사 기록 참고) `SearchEvidenceCollector`가 이 호스트의 후보는 절대 발송하지 않는다. 대기열에는 남지만 Job으로 승격되지 않는다.

`ai_candidates.PLATFORM_LABELS`는 사람인·잡코리아·잡플래닛·점핏·랠릿·직행·로켓펀치·링커리어·Work24·프로그래머스 등 알려진 국내 플랫폼 호스트를 사람이 읽을 수 있는 출처 라벨로만 매핑한다. 이 목록에 있다고 해서 해당 플랫폼의 반복 자동 수집이 허용된 것은 아니다 -- 여전히 검색 증거로만 표시된다. 완전한 자동 수집 승인이 필요하면 각 플랫폼의 공식 API·약관을 별도로 확인해야 한다(현재 미확인).
