# 운영 및 복구

## 시작 조건

실제 봇 토큰, 소유자 ID, 대상 서버 초대, 아홉 채널과 권한, 유효한 기업 채용 게시판, 운영 서버 여유 자원을 확인한 뒤 시작합니다. `.env`는 저장소에 넣지 않습니다. 봇 권한은 View Channel, Send Messages, Embed Links, Read Message History가 필요하며 관리자 권한과 privileged intent는 요구하지 않습니다.

```sh
docker compose config --quiet
docker compose build gujigi collector-worker
docker compose run --rm --no-deps gujigi gujigi preflight
docker compose up -d gujigi collector-worker
docker compose ps
docker compose logs --tail=100 gujigi
docker compose restart gujigi
docker compose stop gujigi
```

수동 수집은 소유자가 Discord `봇-관리` 채널에서 `/collect`를 사용합니다. 로컬에서 인증 없이 확인하려면 `uv run gujigi collect --database data/local.db --board Company=verified-board-token`을 사용합니다. Fixture DB를 운영 DB와 혼용하지 않습니다.

## SQLite 백업과 복원

```sh
docker compose exec gujigi gujigi backup --database /app/data/gujigi.db --target /app/data/backup-YYYY-MM-DD.db
```

백업 파일을 별도 안전한 위치로 옮겨 보관합니다. 복원 시 구직이만 중지하고 새 빈 볼륨에 백업을 복사하여 `PRAGMA integrity_check`와 공고 수를 먼저 확인한 뒤, 데이터 경로를 안전하게 전환합니다. 실행 중인 WAL 파일만 단독 복사하지 않습니다. 다른 Compose 프로젝트나 시스템 서비스를 건드리지 않습니다.

## Codex 작업자

Codex 검색은 기본 활성화되어 있으며 격리된 작업자는 일반 기동 시 봇과 함께 시작하고 재시작 후에도 복구됩니다. 인증이 없거나 검색에 실패해도 일반 채용 수집은 계속됩니다. 명시적으로 끄려면 운영 `.env`에 `CODEX_ENABLED=false`를 설정합니다.

```sh
docker compose run --rm --no-deps --entrypoint codex collector-worker login --device-auth
docker compose run --rm --no-deps --entrypoint codex collector-worker login status
docker compose up -d gujigi collector-worker
docker compose logs --tail=100 collector-worker
```

첫 명령은 전용 인증 볼륨에 공식 로그인 상태를 만듭니다. 사용자는 [Codex 인증 안내](https://learn.chatgpt.com/docs/auth?surface=cli)에 따라 ChatGPT 보안 설정에서 장치 코드 로그인을 허용한 뒤 CLI가 표시하는 공식 링크에서 일회용 코드를 입력합니다. 인증 파일이나 코드를 채팅에 붙여 넣지 않습니다. 두 번째 명령으로 인증 방식을 확인합니다. 검색 성공 여부는 실제 비대화형 실행 결과로 확인합니다. 다른 프로젝트의 인증 파일을 복사하지 않습니다. 인증 실패나 사용량 제한은 일반 수집을 중단시키지 않아야 합니다.

## Discord 표시와 기존 메시지

채용공고는 짧은 조건을 가로 필드로 묶고, 검증된 역할별 업무나 자격 요건이 없으면 관련 없는 회사 소개를 `원문 발췌`에 넣지 않습니다. 일일 요약은 Embed로 발송하되 소유자 멘션과 `Gujigi summary:<date>` 표식은 메시지 본문에 남깁니다. 기존 텍스트 요약의 저장 형식과 재조정도 계속 지원합니다.

새 표시 버전으로 처음 기동할 때 저장된 공고 메시지를 최대 100건만 한 번 편집합니다. 봇이 작성한 메시지와 `Gujigi job:<id>` 표식이 모두 일치해야 편집하며 메시지 ID, 즐겨찾기 버튼 ID, 전송 기록은 유지합니다. 별도 역할별 업무가 확인되는 Lever 원문은 해당 부분만 갱신합니다. 기존 텍스트 일일 요약은 통계를 확실히 재구성할 수 없는 경우 편집하지 않습니다. 이 편집 과정은 새 멘션이나 신규 알림을 보내지 않습니다.

## 2026-12-16: 기존 대기 후보 재평가

`docker compose exec gujigi gujigi reevaluate-candidates --database /app/data/gujigi.db`는 구버전 아키텍처에서 "source policy unconfirmed"로 무기한 대기하던 `candidate_queue`의 PENDING 행을 새 정책으로 재평가해 `SEARCH_EVIDENCE_ONLY` Job으로 전환한다. Wanted 호스트는 계속 제외된다. 이 명령 자체는 Discord로 발송하지 않으며, 생성된 Job의 발송 대기 메시지는 다음 `/collect` 또는 일일 자동 수집에서 통상적인 `deliver_pending` 경로로 처리된다. 1회성 백필이며 반복 실행해도 이미 DELIVERED로 표시된 행은 다시 처리하지 않는다.

## 2026-12-16: 검색 모드와 지원 현황 버튼

Codex 실행은 `ECONOMY`(검색 약 6회·후보 목표 15건)·`NORMAL`(약 30회·60건)·`DEEP`(약 80회·150건) 중 하나로 동작한다. 기본 검색은 `NORMAL`, 조건부 추가 검색은 `ECONOMY`, 일요일 기본 검색은 `DEEP`를 사용한다. 애플리케이션은 후보 개수와 실행 시간(최대 480초)을 하드 리밋으로 강제하지만, 프롬프트의 검색 횟수 권고는 모델의 실제 내부 호출을 강제하지 않는다. `web_search_events`는 Codex JSON 이벤트 스트림에서 `web_search` 문자열이 포함된 이벤트 수를 세는 근사치이며 정확한 호출 횟수가 아니다.

공고 메시지의 "지원함으로 표시"/"관심없음으로 표시"/"미지원으로 되돌리기" 버튼은 `applications` 테이블에 저장되며 모집 상태와 독립적이다. 이미 지원함으로 표시된 공고도 동일 식별자로 재발견되면 기존 중복 발송 방지 로직에 의해 새 알림을 보내지 않는다(별도 "지원 완료 공고 숨김" 로직은 추가하지 않았다 -- 기존 dedup으로 충분하다).

## 장애 처리

`/status`에서 최근 실행과 전송 대기를 확인합니다. 전송 상태가 `UNCERTAIN`이면 최근 봇 메시지의 `Gujigi job:<id>` 표식으로 재조정합니다. 표식을 찾지 못하면 중복 전송 방지를 위해 자동 재발송하지 않으므로 운영자가 Discord 기록을 확인해야 합니다. 수집원이 오류를 반환하거나 응답이 불완전하면 마감으로 간주하지 않습니다. 로그에는 토큰, 쿠키, 인증 헤더를 남기지 않습니다.
