"""Keep untrusted discoveries pending until an authoritative board verifies them."""

import ipaddress
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .codex_worker import Candidate
from .models import Job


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

    async def collect(self) -> list[Job]:
        self.errors = []
        self.pending_discoveries = {}
        requested = set()
        candidate_sources = {}
        for candidate in self.candidates:
            try:
                url = candidate_url(str(candidate.url))
                board = board_identity(str(candidate.url))
                source = (
                    f"{board[0]}:{board[1]}" if board else f"candidate:{urlsplit(url).hostname}"
                )
                candidate_sources[url] = source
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
