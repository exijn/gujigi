# Commvault 게시판 검증 (2026-12-07)

- [Commvault 공식 공고](https://www.commvault.com/careers/jobs/5349251008)의 지원 링크가 [Greenhouse 원문 공고](https://job-boards.greenhouse.io/commvault/jobs/5349251008)로 연결된다.
- Greenhouse의 [공개 Job Board API 문서](https://docs.greenhouse.io/job-board)에 따라 `commvault` 게시판을 조회한다. 공식 API 응답의 서울 공고 6건과 원문 URL·제목이 일치했다.
- API `metadata`의 `Time Type: Full Time`은 공식 채용 페이지의 고용 형태와 일치한다. 수집기는 이 필드와 `Employment Type`만 고용 형태 근거로 사용한다.
- 격리 DB에서 수정 전 6건 발견·검증, 고용 형태 미확인 6건이었다. 메타데이터와 필수 학위 판정 수정 후 동일한 6건 중 적격 1건, 제외 5건, 오류 0건이었다.
- 적격 공고는 [Software Engineer - Backend](https://job-boards.greenhouse.io/commvault/jobs/5349251008)다. 학력 제한과 3년 이상의 필수 경력은 명시되지 않았고, 인턴십·학업·개인 프로젝트 경험을 인정한다.
- [Software Engineer - Automation](https://job-boards.greenhouse.io/commvault/jobs/5349236008)은 필수 학사 또는 석사 학위가 있어 제외했다.
