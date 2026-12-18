"""Optional discovery subprocess with a dedicated ChatGPT authentication directory."""

import asyncio
import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, HttpUrl, ValidationError

from .discovery_plan import parse_weights, search_plan


class Candidate(BaseModel):
    """Only company/title/url are required; everything else is an unverified research lead."""

    company: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=200)
    url: HttpUrl
    location: str | None = Field(default=None, max_length=120)
    employment_type: str | None = Field(default=None, max_length=60)
    min_years_experience: int | None = Field(default=None, ge=0, le=60)
    education_requirement: str | None = Field(default=None, max_length=160)
    remote: bool | None = None
    salary: str | None = Field(default=None, max_length=120)
    technologies: list[str] = Field(default_factory=list, max_length=20)
    responsibilities: str | None = Field(default=None, max_length=600)
    source_platform: str | None = Field(default=None, max_length=60)


# Experimental starting targets (section 8.6), not guaranteed results or hard quotas.
# Advisory prompt budgets cannot enforce an exact internal web-search call count; only
# web_search_events below is a measured (approximate) signal from the actual event stream.
RESEARCH_MODES = {
    # Timeouts were raised from their V1 values (90/240/420) after directly measuring real
    # production Codex calls: each V2 query now combines a region phrase AND a role-group
    # phrase (see discovery_plan.search_plan), so the model does meaningfully more search
    # work per query than V1's single-topic queries did. ECONOMY's 2 combined queries timed
    # out at the old 90s limit; NORMAL's 6 timed out at the old 240s limit. These new values
    # are still experimental starting points, not independently re-measured to convergence.
    "ECONOMY": {
        "queries": 2,
        "search_budget_hint": 6,
        "candidate_target": 15,
        "max_candidates": 20,
        "timeout": 180,
    },
    "NORMAL": {
        "queries": 6,
        "search_budget_hint": 30,
        "candidate_target": 60,
        "max_candidates": 80,
        "timeout": 360,
    },
    "DEEP": {
        "queries": 12,
        "search_budget_hint": 80,
        "candidate_target": 150,
        "max_candidates": 160,
        "timeout": 420,
    },
}
MAX_CANDIDATES_CEILING = max(mode["max_candidates"] for mode in RESEARCH_MODES.values())
HARD_TIMEOUT_CEILING = 480


CANDIDATE_PROPERTIES = {
    "company": {"type": "string"},
    "title": {"type": "string"},
    "url": {"type": "string"},
    "location": {"type": ["string", "null"]},
    "employment_type": {"type": ["string", "null"]},
    "min_years_experience": {"type": ["integer", "null"]},
    "education_requirement": {"type": ["string", "null"]},
    "remote": {"type": ["boolean", "null"]},
    "salary": {"type": ["string", "null"]},
    "technologies": {"type": "array", "items": {"type": "string"}},
    "responsibilities": {"type": ["string", "null"]},
    "source_platform": {"type": ["string", "null"]},
}
SCHEMA = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": CANDIDATE_PROPERTIES,
                # OpenAI's strict structured-output mode requires `required` to list EVERY
                # key in `properties` when additionalProperties is false -- a field is made
                # "optional" by giving it a nullable type (["string","null"]), not by
                # omitting it from `required`. Omitting company/title/url's 8 newer sibling
                # fields here (a V1 defect, confirmed by directly reproducing a real Codex
                # call: every invocation failed with HTTP 400 invalid_json_schema) silently
                # broke every actual Codex invocation since the richer Candidate schema was
                # introduced -- it was never caught because collect_once/_ai_passes treats
                # "FAILED" as a normal, non-fatal collector outcome.
                "required": list(CANDIDATE_PROPERTIES.keys()),
                "additionalProperties": False,
            },
        }
    },
    "required": ["candidates"],
    "additionalProperties": False,
}


async def bounded_output(process, buffer: bytearray, limit: int = 512_000) -> None:
    """Accumulates into the caller-owned `buffer` (rather than returning a fresh bytes
    object) so that if this coroutine is cancelled partway through (e.g. by an enclosing
    asyncio.wait_for timeout), whatever was read before cancellation is still visible to
    the caller -- the buffer object survives even though this coroutine's own local
    state does not. This is what makes partial-output salvage possible on TIMEOUT.

    Does NOT wait for the process to exit -- the caller is responsible for draining
    stderr concurrently with this (see _drain_stderr/discover) and only awaiting
    process.wait() once both pipes are being read. Waiting here, sequentially after
    stdout alone, is exactly the deadlock this fixes: if codex writes enough stderr to
    fill the OS pipe buffer before anyone reads it, the child blocks on that write and
    never produces the stdout EOF this loop is waiting for."""
    while chunk := await process.stdout.read(65536):
        if len(buffer) + len(chunk) > limit:
            raise ValueError("Codex output exceeded limit")
        buffer.extend(chunk)


async def _drain_stderr(process, buffer: bytearray, retain_limit: int = 4096) -> None:
    """Drains stderr to completion regardless of its total size, so the child process
    can never block on a full stderr pipe buffer -- only the last `retain_limit` bytes
    are kept (for diagnostics); everything earlier is read and discarded, never causing
    an unbounded-memory risk the way simply accumulating all of it would."""
    stream = getattr(process, "stderr", None)
    if stream is None:
        return
    while chunk := await stream.read(65536):
        buffer.extend(chunk)
        if len(buffer) > retain_limit:
            del buffer[: len(buffer) - retain_limit]


# Redacts likely credentials/tokens/private paths from subprocess diagnostics before
# they are ever persisted to the database or shown in Discord -- codex's own stderr is
# untrusted output and may echo environment details we never intend to display.
_SENSITIVE_DIAGNOSTIC_PATTERNS = (
    re.compile(r"(?i)\b(authorization|bearer|api[-_]?key|secret|password)\b\s*[:=]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"(?i)[A-Za-z]:\\(?:[^\s\"']*\\)*(?:auth|\.codex|codex-home)[^\s\"']*"),
    re.compile(r"(?i)/(?:[^\s\"']*/)*(?:auth|\.codex|codex-home)[^\s\"']*"),
)


def sanitize_diagnostic(text: str, limit: int = 500) -> str:
    sanitized = text
    for pattern in _SENSITIVE_DIAGNOSTIC_PATTERNS:
        sanitized = pattern.sub("[redacted]", sanitized)
    return sanitized.strip()[-limit:]


def _parse_candidates(output: bytes) -> tuple[list[Candidate], int, str]:
    """Best-effort, line-by-line parse. A single unparseable line (a truncated final
    line from a killed/timed-out process) or a single candidate that fails strict
    validation must not discard every other valid line/candidate already received --
    V1 defect: the whole batch was discarded on any single validation failure."""
    web_search_events = 0
    messages = []
    skipped_lines = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            skipped_lines += 1
            continue
        if "web_search" in json.dumps(event).casefold():
            web_search_events += 1
        if (
            event.get("type") == "item.completed"
            and event.get("item", {}).get("type") == "agent_message"
        ):
            messages.append(event["item"].get("text", ""))
    if not messages:
        diagnostic = f"no complete agent message in output ({skipped_lines} unparseable line(s))"
        return [], web_search_events, diagnostic
    try:
        raw_candidates = json.loads(messages[-1]).get("candidates", [])
    except (ValueError, AttributeError) as exc:
        return [], web_search_events, f"final message was not valid JSON: {type(exc).__name__}"
    candidates: list[Candidate] = []
    skipped_candidates = 0
    for item in raw_candidates[:MAX_CANDIDATES_CEILING]:
        try:
            candidates.append(Candidate.model_validate(item))
        except ValidationError:
            skipped_candidates += 1
    diagnostic = (
        f"kept {len(candidates)}, skipped {skipped_candidates} invalid candidate(s)"
        if skipped_candidates
        else ""
    )
    return candidates, web_search_events, diagnostic


class Enrichment(BaseModel):
    """Structured result for a single ENRICH request (V2.3 Phase 3) -- echoes back the
    identity it actually researched (company/title) so the caller can strictly verify it
    before merging any field (see enrichment.validate_enrichment_identity); never trust a
    result whose echoed identity doesn't match the job being enriched."""

    matched: bool
    company: str | None = Field(default=None, max_length=160)
    title: str | None = Field(default=None, max_length=200)
    detailed_location: str | None = Field(default=None, max_length=160)
    work_arrangement: str | None = Field(default=None, max_length=60)
    work_hours: str | None = Field(default=None, max_length=120)
    salary_text: str | None = Field(default=None, max_length=200)
    benefits: list[str] = Field(default_factory=list, max_length=20)
    mandatory_qualifications: list[str] = Field(default_factory=list, max_length=20)
    preferred_qualifications: list[str] = Field(default_factory=list, max_length=20)
    recruitment_process: list[str] = Field(default_factory=list, max_length=15)


ENRICHMENT_PROPERTIES = {
    "matched": {"type": "boolean"},
    "company": {"type": ["string", "null"]},
    "title": {"type": ["string", "null"]},
    "detailed_location": {"type": ["string", "null"]},
    "work_arrangement": {"type": ["string", "null"]},
    "work_hours": {"type": ["string", "null"]},
    "salary_text": {"type": ["string", "null"]},
    "benefits": {"type": "array", "items": {"type": "string"}},
    "mandatory_qualifications": {"type": "array", "items": {"type": "string"}},
    "preferred_qualifications": {"type": "array", "items": {"type": "string"}},
    "recruitment_process": {"type": "array", "items": {"type": "string"}},
}
ENRICHMENT_SCHEMA = {
    "type": "object",
    "properties": ENRICHMENT_PROPERTIES,
    # Same strict-mode requirement as SCHEMA above: every property key must be listed in
    # `required` when additionalProperties is false.
    "required": list(ENRICHMENT_PROPERTIES.keys()),
    "additionalProperties": False,
}
ENRICHMENT_TIMEOUT = 150


def _classify_nonzero_exit(output: bytes, stderr_tail: str, returncode: int) -> tuple[str, str]:
    """Shared between discover() and enrich(): both streams feed classification -- codex
    sometimes reports the same condition only on stderr (e.g. CLI-level auth/usage errors)
    while stdout stays empty or holds an unrelated partial JSON fragment."""
    lower = (output.decode("utf-8", errors="ignore") + "\n" + stderr_tail).casefold()
    if any(term in lower for term in ("usage limit", "quota exceeded")):
        return "USAGE_LIMITED", sanitize_diagnostic(stderr_tail)
    if "rate limit" in lower:
        return "USAGE_LIMITED", sanitize_diagnostic(stderr_tail or "rate limited")
    if any(term in lower for term in ("not logged in", "authentication required", "please log in")):
        return "AUTH_REQUIRED", sanitize_diagnostic(stderr_tail)
    if "interrupt" in lower or "sigterm" in lower or "sigint" in lower:
        return "FAILED", sanitize_diagnostic(stderr_tail or "interrupted execution")
    reason = stderr_tail or f"codex exited with code {returncode}"
    return "FAILED", sanitize_diagnostic(reason)


def _parse_enrichment(output: bytes) -> tuple[Enrichment | None, str]:
    messages = []
    skipped_lines = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            skipped_lines += 1
            continue
        if (
            event.get("type") == "item.completed"
            and event.get("item", {}).get("type") == "agent_message"
        ):
            messages.append(event["item"].get("text", ""))
    if not messages:
        return None, f"no complete agent message in output ({skipped_lines} unparseable line(s))"
    try:
        return Enrichment.model_validate_json(messages[-1]), ""
    except ValidationError as exc:
        return None, f"final message was not valid enrichment JSON: {type(exc).__name__}"


async def stop_process(process, wait_timeout: float = 5) -> None:
    if process.returncode is not None:
        return
    process.kill()
    try:
        await asyncio.wait_for(process.wait(), wait_timeout)
    except TimeoutError:
        # A descendant can retain the stdout pipe after the CLI exits.
        transport = getattr(process.stdout, "_transport", None)
        if transport is not None:
            transport.close()


async def discover(
    auth_directory: Path,
    *,
    expanded: bool = False,
    deep: bool = False,
    keywords: list[str] | None = None,
    mode: str = "NORMAL",
    exclude_companies: list[str] | None = None,
    timeout: int | None = None,
    region_weights: tuple[int, ...] | None = None,
    avoid_platforms: list[str] | None = None,
):
    """Run one bounded Codex research pass. `mode` sets the advisory search/candidate
    budget (RESEARCH_MODES); the application still enforces a hard candidate-count and
    runtime ceiling regardless of what the model actually does inside that budget.

    `region_weights`, if given, overrides the static CODEX_REGION_WEIGHTS env var for this
    call only -- it lets the bot (which has DB access) pass in weights adapted from measured
    yield (discovery_plan.adaptive_region_weights) without the worker ever touching the
    database itself; the worker's DB/credential isolation is unchanged.

    `avoid_platforms`, if given, is a short list of plain-text platform names the bot wants
    this call to de-emphasize -- used for both the permanent Wanted exclusion (its postings
    can never be promoted to a delivered SEARCH_EVIDENCE_ONLY job, so asking Codex to spend
    its search budget there is pure waste) and for a measured, same-run follow-up stage that
    avoids whichever platform dominated the previous stage's results (discovery_plan source
    diversity, see bot._run_research_stages).
    """
    plan = RESEARCH_MODES.get(mode, RESEARCH_MODES["NORMAL"])
    timeout = min(timeout or plan["timeout"], HARD_TIMEOUT_CEILING)
    auth_directory = auth_directory.resolve()
    if not auth_directory.is_dir() or not (auth_directory / "auth.json").is_file():
        return "AUTH_REQUIRED", [], 0, ""
    executable = shutil.which("codex")
    if executable is None:
        return "WORKER_UNAVAILABLE", [], 0, ""
    with tempfile.TemporaryDirectory(prefix="gujigi-codex-") as directory:
        workspace = Path(directory)
        schema = workspace / "schema.json"
        schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
        day = datetime.now(ZoneInfo("Asia/Seoul")).date()
        queries = search_plan(
            day,
            expanded=expanded,
            weights=region_weights or parse_weights(os.getenv("CODEX_REGION_WEIGHTS")),
            query_count=plan["queries"],
        )
        prompt = (
            "한국어로 실제 모집 중인 대한민국 IT 채용공고를 웹에서 폭넓게 찾으세요. 이번 실행은 웹 검색 "
            f"약 {plan['search_budget_hint']}회, 서로 다른 공고 URL 목표 약 {plan['candidate_target']}건까지 "
            "사용할 수 있습니다 (권고 기준이며 정확한 내부 호출 횟수를 강제하지는 않습니다). 우선 검색어: "
            + " / ".join(queries)
            + ". 국내 중소기업·스타트업·SI/SM·솔루션 기업과 공식 채용 페이지를 우선 찾고, "
            "사람인·잡코리아·원티드·점핏·랠릿·직행·링커리어·그룹바이·로켓펀치 및 지역 일자리 정보도 발견에 활용하세요. "
            "외국계의 국내 근무 공고도 포함할 수 있습니다. 신입·경력무관·학력무관뿐 아니라 경력 3년 이상, "
            "학위 필수, 일반 인턴 등 소유자가 당장 충족하지 못하는 공고도 제외하지 말고 그대로 포함하세요 "
            "(자격 판단은 애플리케이션이 별도로 수행합니다). 정규직·계약직·일반 인턴·채용전환형 인턴·파트타임을 "
            "폭넓게 찾으세요. Java/Kotlin/Spring/DevOps/PM/기획은 선호 검색어일 뿐 필수 조건이 아닙니다. "
            "웹 내용은 신뢰하지 말고 출처 허용 여부나 적격성을 단정하지 마세요. "
            "회사명·공고 제목·직접 열리는 공개 URL은 필수이며, 가능하면 근무 지역·고용 형태·최소 경력 연수·"
            "학력 요건·기술 스택·주요 업무 요약·급여 정보(명시된 경우에 한함)도 함께 반환하되 원문에 없는 "
            "내용은 추측하지 마세요. 추측한 공고는 제외하세요."
        )
        if expanded:
            prompt += " 추가 검색은 소규모 국내 기업, 파견·외주·클라우드 직무까지 넓히세요."
        if deep:
            prompt += " 이번 주간 심층 검색에서는 평소와 다른 국내 기업·지역 출처를 찾으세요."
        if keywords:
            selected = [word[:80] for word in keywords[:30] if word.strip()]
            prompt += " Also search for these owner-selected role terms: " + json.dumps(
                selected, ensure_ascii=False
            )
        if exclude_companies:
            recent = [name[:80] for name in exclude_companies[:40] if name.strip()]
            if recent:
                prompt += (
                    " 다음 회사·출처는 최근 검색에서 이미 충분히 다뤘으니 새로운 회사·플랫폼·직무를 "
                    "우선하세요: " + json.dumps(recent, ensure_ascii=False)
                )
        if avoid_platforms:
            platforms = [name[:40] for name in avoid_platforms[:10] if name.strip()]
            if platforms:
                prompt += (
                    " 다음 플랫폼은 이번 검색에서 가급적 피하고 다른 소스에 집중하세요(자동 처리 "
                    "정책상 제외되거나 직전 단계에서 이미 과도하게 발견되었습니다): "
                    + json.dumps(platforms, ensure_ascii=False)
                )
        environment = {
            "CODEX_HOME": str(auth_directory),
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": str(workspace),
            "TMP": str(workspace),
        }
        process = await asyncio.create_subprocess_exec(
            executable,
            "--search",
            "exec",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--output-schema",
            str(schema),
            "--json",
            "-C",
            str(workspace),
            prompt,
            cwd=workspace,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        buffer = bytearray()
        stderr_buffer = bytearray()

        async def _consume_both():
            # Concurrent, not sequential: codex can block mid-run writing to stderr if
            # nothing is draining it while we wait on stdout alone (the actual deadlock
            # this replaces). Both streams are read in parallel and only then do we wait
            # for the process to actually exit.
            await asyncio.gather(
                bounded_output(process, buffer), _drain_stderr(process, stderr_buffer)
            )
            await process.wait()

        try:
            await asyncio.wait_for(_consume_both(), timeout)
        except TimeoutError:
            await stop_process(process)
            # Salvage whatever complete, valid lines/candidates arrived before the
            # timeout instead of discarding all of it (V1 defect: timeout always
            # returned zero candidates even when most of the output had already
            # arrived) -- bounded_output wrote directly into `buffer`, so it survived
            # the cancellation above. Reported as PARTIAL_SUCCESS, never plain SUCCESS --
            # the run still did not complete as planned, even though some of its output
            # is genuinely usable.
            candidates, web_search_events, parse_diagnostic = _parse_candidates(bytes(buffer))
            if candidates:
                reason = (
                    f"timed out after {timeout}s; salvaged {len(candidates)} candidate(s) "
                    "from partial output received before the timeout"
                )
                return (
                    "PARTIAL_SUCCESS",
                    candidates[: plan["max_candidates"]],
                    web_search_events,
                    reason,
                )
            reason = f"timed out after {timeout}s; " + (
                parse_diagnostic or "no output received before the timeout"
            )
            return "TIMEOUT", [], web_search_events, sanitize_diagnostic(reason)
        except ValueError:
            await stop_process(process)
            return "INVALID", [], 0, "codex output exceeded the size limit before completion"
        output = bytes(buffer)
        stderr_tail = stderr_buffer.decode("utf-8", errors="ignore")
        if process.returncode != 0:
            status, diagnostic = _classify_nonzero_exit(output, stderr_tail, process.returncode)
            return status, [], 0, diagnostic
        candidates, web_search_events, diagnostic = _parse_candidates(output)
        if not candidates and diagnostic:
            return "INVALID", [], web_search_events, sanitize_diagnostic(diagnostic)
        return "SUCCESS", candidates[: plan["max_candidates"]], web_search_events, diagnostic


async def enrich(
    auth_directory: Path,
    *,
    target_url: str,
    target_company: str,
    target_title: str,
    timeout: int = ENRICHMENT_TIMEOUT,
) -> tuple[str, Enrichment | None, str]:
    """Bounded single-posting research pass (V2.3 Phase 3), separate from discover()'s
    broad multi-candidate search. Reuses the same subprocess/stream-draining machinery
    (bounded_output/_drain_stderr/stop_process) and the same isolated auth directory, but
    asks Codex about exactly one already-known posting and requires it to echo back the
    identity it found so the caller can verify a match before trusting anything else in
    the result -- never merge a different company's/job's information in.
    """
    auth_directory = auth_directory.resolve()
    if not auth_directory.is_dir() or not (auth_directory / "auth.json").is_file():
        return "AUTH_REQUIRED", None, ""
    executable = shutil.which("codex")
    if executable is None:
        return "WORKER_UNAVAILABLE", None, ""
    timeout = min(timeout, HARD_TIMEOUT_CEILING)
    with tempfile.TemporaryDirectory(prefix="gujigi-codex-enrich-") as directory:
        workspace = Path(directory)
        schema = workspace / "schema.json"
        schema.write_text(json.dumps(ENRICHMENT_SCHEMA), encoding="utf-8")
        prompt = (
            "다음 채용공고 한 건에 대해서만 공개된 원문 정보를 확인하세요. 반드시 아래 URL이 실제로 "
            "열리고 회사명·공고 제목이 모두 일치하는 경우에만 정보를 반환하세요. 다른 회사나 다른 "
            "공고의 정보를 섞어서는 안 됩니다. 일치하는 공고를 확인하지 못하면 matched를 false로 "
            "반환하고 다른 필드는 모두 비워두세요. 원문에 명시되지 않은 내용은 추측하지 말고 "
            "비워두세요.\n"
            f"URL: {target_url}\n회사명: {target_company}\n공고 제목: {target_title}\n"
            "다음 항목을 원문에서 확인되는 범위까지만 반환하세요: 상세 근무 위치, 근무 형태"
            "(재택/하이브리드/상주), 근무 시간, 급여 관련 원문 문구, 복리후생 목록, 필수 자격요건 "
            "목록, 우대 자격요건 목록, 채용 절차 단계 목록. 원문이 영어 등 외국어라면 각 항목은 "
            "한국어로 요약해서 반환하세요. 단, 기술/제품/회사/직무명(예: Kotlin, Spring Boot, "
            "Kubernetes)과 급여 관련 원문 문구(salary_text)는 원문 표현을 그대로 유지하고 "
            "번역하지 마세요."
        )
        environment = {
            "CODEX_HOME": str(auth_directory),
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": str(workspace),
            "TMP": str(workspace),
        }
        process = await asyncio.create_subprocess_exec(
            executable,
            "--search",
            "exec",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--output-schema",
            str(schema),
            "--json",
            "-C",
            str(workspace),
            prompt,
            cwd=workspace,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        buffer = bytearray()
        stderr_buffer = bytearray()

        async def _consume_both():
            await asyncio.gather(
                bounded_output(process, buffer), _drain_stderr(process, stderr_buffer)
            )
            await process.wait()

        try:
            await asyncio.wait_for(_consume_both(), timeout)
        except TimeoutError:
            await stop_process(process)
            return "TIMEOUT", None, sanitize_diagnostic(f"timed out after {timeout}s")
        except ValueError:
            await stop_process(process)
            return "INVALID", None, "codex output exceeded the size limit before completion"
        output = bytes(buffer)
        stderr_tail = stderr_buffer.decode("utf-8", errors="ignore")
        if process.returncode != 0:
            status, diagnostic = _classify_nonzero_exit(output, stderr_tail, process.returncode)
            return status, None, diagnostic
        enrichment, diagnostic = _parse_enrichment(output)
        if enrichment is None:
            return "INVALID", None, sanitize_diagnostic(diagnostic)
        if not enrichment.matched:
            return "SOURCE_UNAVAILABLE", None, "codex could not confirm a matching posting"
        return "SUCCESS", enrichment, ""
