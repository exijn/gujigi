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
