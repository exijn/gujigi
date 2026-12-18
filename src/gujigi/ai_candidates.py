"""Keep untrusted discoveries pending until an authoritative board verifies them."""

import ipaddress
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .codex_worker import Candidate
from .models import EvidenceState, FieldStatus, Job

# Recognized Korean/platform hosts for a human-readable source label only. Listing a host
# here is NOT an automated-collection authorization -- see docs/sources.md for that.
PLATFORM_LABELS = {
    "www.saramin.co.kr": "saramin",
    "m.saramin.co.kr": "saramin",
    "www.jobkorea.co.kr": "jobkorea",
    "m.jobkorea.co.kr": "jobkorea",
    "www.jobplanet.co.kr": "jobplanet",
    "www.jumpit.co.kr": "jumpit",
    "jumpit.saramin.co.kr": "jumpit",
    "www.rallit.com": "rallit",
    "rallit.com": "rallit",
    "zighang.com": "zighang",
    "www.zighang.com": "zighang",
    "www.rocketpunch.com": "rocketpunch",
    "www.jobplanet.co": "jobplanet",
    "linkareer.com": "linkareer",
    "www.linkareer.com": "linkareer",
    "work24.go.kr": "work24",
    "www.work24.go.kr": "work24",
    "programmers.co.kr": "programmers",
    "career.programmers.co.kr": "programmers",
}
# Documented explicit prohibition on automated reuse of Wanted listings (see .work-state
# research history); discovered Wanted leads are queued but never promoted to a delivered
# SEARCH_EVIDENCE_ONLY job.
BLOCKED_PLATFORM_HOSTS = {"www.wanted.co.kr", "wanted.co.kr"}


def platform_label(url: str) -> str:
    host = (urlsplit(url).hostname or "").casefold()
    return PLATFORM_LABELS.get(host, f"corporate:{host}" if host else "unknown")


def canonical_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("unsafe candidate URL")
    if parts.hostname.casefold() not in {
        "job-boards.greenhouse.io",
        "boards.greenhouse.io",
        "jobs.lever.co",
    }:
        raise ValueError("candidate host is not an approved ATS")
    if parts.port not in (None, 443):
        raise ValueError("unexpected candidate port")
    return urlunsplit(("https", parts.netloc.casefold(), parts.path.rstrip("/"), "", ""))


def candidate_url(value: str) -> str:
    """Store public HTTPS discoveries without fetching arbitrary hosts."""
    parts = urlsplit(value)
    host = (parts.hostname or "").casefold()
    if (
        parts.scheme != "https"
        or not host
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or len(value) > 2000
        or host == "localhost"
        or host.endswith((".localhost", ".local"))
        or "." not in host
    ):
        raise ValueError("unsafe candidate URL")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("literal IP candidate URL")
    if host == "apply.workable.com":
        segments = parts.path.strip("/").split("/")
        if (
            len(segments) == 3
            and segments[1] == "j"
            and re.fullmatch(r"[A-Za-z0-9]{5,20}", segments[2])
        ):
            return f"https://apply.workable.com/j/{segments[2]}"
    if host in {"m.saramin.co.kr", "www.saramin.co.kr"} and parts.path in {
        "/job-search/view",
        "/zf_user/jobs/relay/view",
    }:
        ids = parse_qs(parts.query).get("rec_idx", [])
        if len(ids) == 1 and re.fullmatch(r"[0-9]{1,15}", ids[0]):
            return f"https://m.saramin.co.kr/job-search/view?rec_idx={ids[0]}"
    if host in {"m.jobkorea.co.kr", "www.jobkorea.co.kr"}:
        match = re.fullmatch(r"/Recruit/GI_Read/([0-9]{1,15})/?", parts.path, re.IGNORECASE)
        if match:
            return f"https://www.jobkorea.co.kr/Recruit/GI_Read/{match[1]}"
    if host == "recruit.kakaobank.com":
        match = re.fullmatch(r"/jobs/([0-9]{1,12})/?", parts.path)
        if match:
            return f"https://recruit.kakaobank.com/jobs/{match[1]}"
    query = (
        ""
        if host in {"job-boards.greenhouse.io", "boards.greenhouse.io", "jobs.lever.co"}
        else parts.query
    )
    return urlunsplit(("https", host, parts.path.rstrip("/") or "/", query, ""))


def board_identity(value: str) -> tuple[str, str] | None:
    parts = urlsplit(value)
    segments = parts.path.strip("/").split("/")
    if parts.hostname in {"job-boards.greenhouse.io", "boards.greenhouse.io"}:
        if len(segments) == 3 and segments[1] == "jobs":
            kind, token = "greenhouse", segments[0]
        else:
            return None
    elif parts.hostname == "jobs.lever.co" and len(segments) == 2:
        kind, token = "lever", segments[0]
    elif parts.hostname == "apply.workable.com" and len(segments) == 3 and segments[1] == "j":
        kind, token = "workable", segments[0]
    else:
        return None
    if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", token):
        return None
    return kind, token


class VerifiedCandidateCollector:
    """AI output can only select a posting already present on an approved board."""

    name = "codex"

    def __init__(self, candidates: list[Candidate], approved_collectors, store=None):
        self.candidates = candidates
        self.approved_collectors = approved_collectors
        self.store = store
        self.errors: list[str] = []
        self.partial_jobs: list[Job] = []
        self.pending_discoveries: dict[str, int] = {}
        # Leftover candidates not matched to an approved ATS board, keyed by canonical URL
        # and source label; consumed by SearchEvidenceCollector to avoid losing them.
        self.unverified_candidates: dict[str, tuple[Candidate, str]] = {}

    async def collect(self) -> list[Job]:
        self.errors = []
        self.pending_discoveries = {}
        self.unverified_candidates = {}
        requested = set()
        candidate_sources = {}
        candidate_by_url = {}
        for candidate in self.candidates:
            try:
                url = candidate_url(str(candidate.url))
                board = board_identity(str(candidate.url))
                source = (
                    f"{board[0]}:{board[1]}" if board else f"candidate:{urlsplit(url).hostname}"
                )
                candidate_sources[url] = source
                candidate_by_url[url] = candidate
                if self.store is not None:
                    status = await self.store.queue_candidate(
                        url, candidate.company, candidate.title, source
                    )
                    if status == "REJECTED":
                        continue
                    if board:
                        await self.store.propose_board(*board)
                requested.add(url)
            except ValueError:
                self.errors.append("invalid candidate URL")
        verified = self.partial_jobs = []
        if not requested:
            return verified
        found = set()
        for collector in self.approved_collectors:
            try:
                postings = await collector.collect()
            except Exception as exc:  # noqa: BLE001 - isolate independently configured APIs
                self.errors.append(f"{collector.name}: {type(exc).__name__}")
                continue
            self.errors.extend(getattr(collector, "errors", []))
            for posting in postings:
                identity = candidate_url(str(posting.url))
                if identity in requested and identity not in found:
                    verified.append(posting)
                    found.add(identity)
                    if self.store is not None:
                        await self.store.set_candidate_status(
                            identity, "VERIFIED", "original API match"
                        )
        for url in requested - found:
            source = candidate_sources[url]
            self.pending_discoveries[source] = self.pending_discoveries.get(source, 0) + 1
            self.unverified_candidates[url] = (candidate_by_url[url], source)
            if self.store is not None:
                reason = (
                    "source policy unconfirmed"
                    if source.startswith("candidate:")
                    else "approved original board match unavailable"
                )
                await self.store.set_candidate_pending_reason(url, reason)
        if self.store is None:
            self.errors.extend(
                "candidate not found on approved original board" for _ in requested - found
            )
        return verified


class SearchEvidenceCollector:
    """Surface Codex leads that never matched an approved board instead of losing them.

    Fixes the main discovery-to-delivery bottleneck: previously every AI-discovered
    candidate without an approved-board match stayed PENDING in candidate_queue forever.
    This turns the leftovers from a VerifiedCandidateCollector run into Job records with
    evidence_state=SEARCH_EVIDENCE_ONLY -- clearly labelled as an unverified research lead,
    never promoted to VERIFIED_ORIGINAL. Qualification mismatches are graded, not silently
    dropped (see policy.assess_qualification).
    """

    name = "codex_search_evidence"

    def __init__(self, verified_collector: VerifiedCandidateCollector, store=None):
        self.verified_collector = verified_collector
        self.store = store
        self.errors: list[str] = []
        # A candidate must not be marked DELIVERED (or even STORED) merely because a Job
        # object was constructed here -- collect_once marks STORED only after store.save()
        # actually persists it, and delivery.py marks DELIVERED only after a real Discord
        # send. Blocked candidates (e.g. Wanted) are reported as invalid, not silently lost.
        self.invalid_rows: dict[str, dict[str, int]] = {}

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs: list[Job] = []
        now = datetime.now(UTC)
        for url, (candidate, source) in self.verified_collector.unverified_candidates.items():
            job = search_evidence_job(url, candidate, now)
            if job is None:
                reasons = self.invalid_rows.setdefault(source, {})
                reasons["platform_policy_restricted"] = (
                    reasons.get("platform_policy_restricted", 0) + 1
                )
                continue
            jobs.append(job)
        return jobs


def search_evidence_job(url: str, candidate: Candidate, discovered_at: datetime) -> Job | None:
    """Build a SEARCH_EVIDENCE_ONLY Job from a Candidate; None if the host is blocked."""
    host = (urlsplit(url).hostname or "").casefold()
    if host in BLOCKED_PLATFORM_HOSTS:
        return None
    label = platform_label(url)
    evidence = [f"Codex 웹 검색 결과이며 원문 미검증 (SEARCH_EVIDENCE_ONLY). 플랫폼: {label}."]
    if candidate.responsibilities:
        evidence.append(candidate.responsibilities[:600])
    # Candidate.min_years_experience is a parsed integer with no surviving original wording,
    # unlike the ATS collectors (collectors.py) which keep the source text. Synthesize a
    # Korean career_text here so the UI never shows "확인 불가" for a value Codex did report.
    career_text = (
        f"{candidate.min_years_experience}년 이상"
        if candidate.min_years_experience is not None
        else None
    )
    try:
        return Job(
            company=candidate.company,
            title=candidate.title,
            url=url,
            source=f"codex-search:{label}",
            status="UNKNOWN",
            location=candidate.location,
            remote=candidate.remote,
            employment_type=candidate.employment_type,
            min_years=candidate.min_years_experience,
            career_text=career_text,
            education_text=candidate.education_requirement,
            salary=candidate.salary,
            technologies=[name[:60] for name in candidate.technologies],
            responsibilities=candidate.responsibilities,
            # candidate.responsibilities is populated from a dedicated "주요 업무 요약" prompt
            # field (see codex_worker.discover's prompt), not a generic company/page
            # description fallback -- so when present it genuinely is role-specific, unlike
            # the ATS collectors' description[:500] fallback that responsibilities_are_role_
            # specific was designed to distinguish from.
            responsibilities_are_role_specific=bool(candidate.responsibilities),
            evidence=evidence,
            verified_at=discovered_at,
            education_status=(
                FieldStatus.PRESENT if candidate.education_requirement else FieldStatus.UNPARSED
            ),
            career_status=(
                FieldStatus.PRESENT
                if candidate.min_years_experience is not None
                else FieldStatus.UNPARSED
            ),
            employment_status=(
                FieldStatus.PRESENT if candidate.employment_type else FieldStatus.UNPARSED
            ),
            original_verified=False,
            evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        )
    except ValueError:
        return None


class ReevaluationCollector:
    """One-time sweep of pre-existing candidate_queue PENDING rows under the new policy.

    Fixes the specific backlog left behind by the old architecture: rows stuck as
    "source policy unconfirmed" with no automatic path forward. Historical rows only ever
    stored company/title/url, so the resulting Job necessarily has UNKNOWN qualification
    dimensions beyond that -- nothing is fabricated for fields we never actually captured.
    """

    name = "codex_search_evidence_backfill"

    def __init__(self, rows, store=None):
        self.rows = rows  # (id, company, title, url, source_name, reason) from pending_candidates()
        self.store = store
        self.errors: list[str] = []
        self.invalid_rows: dict[str, dict[str, int]] = {}

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs: list[Job] = []
        now = datetime.now(UTC)
        for _id, company, title, url, source_name, _reason in self.rows:
            try:
                candidate = Candidate(company=company, title=title, url=url)
            except ValueError:
                self.errors.append("invalid backfill candidate")
                continue
            job = search_evidence_job(url, candidate, now)
            if job is None:
                reasons = self.invalid_rows.setdefault(source_name or "unknown", {})
                reasons["platform_policy_restricted"] = (
                    reasons.get("platform_policy_restricted", 0) + 1
                )
                continue
            jobs.append(job)
        return jobs
