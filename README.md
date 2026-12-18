# 구직이

개인용 국내 IT 채용공고 수집 Discord 봇입니다. 문서화된 공개 채용 게시판 API에서 공고를 읽고, 자격 조건을 확인해 SQLite에 저장합니다. 새 적격 공고는 직무별 채널에 발송합니다.

## 개발

Python 3.12와 uv를 사용합니다.

```powershell
uv sync --locked
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run gujigi collect --database data/local.db --board GitLab=gitlab
```

`collect` 명령은 Discord 인증 없이 실행됩니다. `--lever Xsolla=xsolla` 형식으로 공개 Lever 게시판을 지정할 수 있습니다. 게시판 토큰은 해당 기업의 공식 채용 페이지에서 확인한 값만 사용하세요. 테스트 fixture는 `--fixture path/to/jobs.json`으로 입력합니다. Fixture 공고는 실제 Discord 채널로 보내지 마세요.

## Discord 설정

`.env.example`을 `.env`로 복사하고 안전한 저장 위치에서 `DISCORD_BOT_TOKEN`과 `OWNER_USER_ID`를 설정합니다. Bot 초대 범위는 `bot`, `applications.commands`이며 대상 채널에서 View Channel, Send Messages, Embed Links, Read Message History 권한이 필요합니다. 여러 서버에 초대했다면 `DISCORD_GUILD_ID`를 설정합니다.

기존 서버에 OVERVIEW 카테고리의 수집-요약·즐겨찾기, JOB LISTINGS 카테고리의 백엔드·주니어-개발·데브옵스·pm-기획·기타-개발, SYSTEM 카테고리의 봇-관리·수집-로그 채널이 있어야 합니다. 카테고리 이름의 이모지 접두사를 허용합니다. 채널은 이름과 카테고리로 자동 확인하며 잘못되거나 중복되면 시작하지 않습니다.

관리 명령은 봇-관리 채널의 소유자만 사용할 수 있습니다. `/collect`, `/status`, `/stats`, `/weekly`, `/enrich`, `/keywords list|add|remove`, `/sources list|approve|enable|disable|label|stats`, `/candidates list|reject`, `/settings show|time`, `/help`를 등록합니다. `/enrich job_id:<id>`는 자동 보강 대기열의 우선순위·대기 시간과 무관하게 특정 공고 한 건을 즉시 보강하며, 결과는 기존 Discord 메시지를 그대로 갱신합니다(중복 발송 없음). `/weekly`는 실제로 발송된 최근 7일 일일 리포트만 집계하며, 발송되지 않은 날이나 레거시 형식 기록은 집계에서 제외하고 그 사실을 함께 표시합니다. `/sources approve`에는 ATS 공통 API 문서가 아니라 소유자가 확인한 **회사 공식 채용 페이지**의 HTTPS 주소를 근거로 입력합니다. 플랫폼의 공개 API 정책 근거는 별도 출처 레코드에 보존됩니다. `/collect source:lever:zoyi`처럼 승인된 게시판 하나만 지정하면 해당 게시판만 수집하며 Codex 검색은 건너뜁니다.

## 운영

실제 토큰, 초대, 아홉 채널의 권한, 유효한 수집원이 검증된 뒤에만 봇을 시작합니다.

```sh
docker compose config
docker compose build
docker compose run --rm --no-deps gujigi gujigi preflight
docker compose up -d
docker compose ps
docker compose logs -f gujigi
docker compose stop gujigi
```

SQLite는 Compose의 영속 볼륨에 저장합니다. 백업은 실행 중 DB 파일 복사 대신 SQLite Backup API를 사용합니다. 예: `docker compose exec gujigi gujigi backup --database /app/data/gujigi.db --target /app/data/backup-2026-12-04.db`. 백업 파일은 별도로 안전한 위치에 보관합니다. 복원할 때는 구직이 컨테이너를 중지하고 백업의 무결성과 대상 경로를 확인한 뒤, 새 데이터 볼륨으로 복원하여 먼저 오프라인에서 확인합니다.

Codex 웹 검색은 기본 활성화되며 독립 작업자가 일반 `docker compose up -d`와 함께 시작됩니다. 필요하면 `CODEX_ENABLED=false`로 봇의 AI 검색을 끌 수 있습니다. 봇에는 전용 인증 저장소가 마운트되지 않으며 작업자는 Discord 토큰과 운영 DB를 받지 않습니다. 작업자의 전용 인증 저장소에서 공식 `codex login --device-auth`를 완료해야 실제 검색이 실행됩니다. 인증·사용 한도·작업자 장애는 일반 수집을 중단하지 않습니다. AI가 찾은 회사 채용 URL은 후보 큐에 보존합니다. 새로운 Greenhouse·Lever·Workable 게시판은 비활성 제안으로 등록하고 소유자 승인·활성화 및 공식 원문 API 확인 후에만 발송할 수 있습니다.

Greenhouse·Lever·Workable의 문서화된 공개 읽기 API를 수집기로 등록했습니다. 플랫폼별 반복 수집 허용 여부가 불명확한 사이트와 SearXNG·Playwright는 활성화하지 않았습니다. 2026-12-08 운영 일일 수집에서는 Codex 기본·조건부 추가 구독 웹 탐색이 실제 성공해 고유 후보 7건을 검증 대기열에 저장했습니다. 원문·정책 검증을 마친 AI 공고는 0건이므로 발송하지 않았습니다. 자세한 수치와 정책은 [발견·검증 기록](docs/discovery-overhaul.md)과 [국내 채용 발견 전환 기록](docs/domestic-discovery.md)에 있습니다.

자세한 구조, 수집원 근거, 운영 절차는 [구조](docs/architecture.md), [수집원](docs/sources.md), [운영](docs/operations.md)에 정리했습니다. Ashby 공개 API에서는 적격 후보를 확인했지만 제3자 반복 수집 권한이 확인되지 않아 운영 발송 대상이 아닙니다.
