"""Verify untrusted AI discoveries against configured authoritative API boards."""

from urllib.parse import urlsplit, urlunsplit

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


class VerifiedCandidateCollector:
    """AI output can only select a posting already present on an approved board."""

    name = "codex"

    def __init__(self, candidates: list[Candidate], approved_collectors):
        self.candidates = candidates
        self.approved_collectors = approved_collectors
        self.errors: list[str] = []
        self.partial_jobs: list[Job] = []

    async def collect(self) -> list[Job]:
        self.errors = []
        requested = set()
        for candidate in self.candidates:
            try:
                requested.add(canonical_url(str(candidate.url)))
            except ValueError:
                self.errors.append("invalid candidate URL")
        verified = self.partial_jobs = []
        found = set()
        for collector in self.approved_collectors:
            try:
                postings = await collector.collect()
            except Exception as exc:  # noqa: BLE001 - isolate independently configured APIs
                self.errors.append(f"{collector.name}: {type(exc).__name__}")
                continue
            self.errors.extend(getattr(collector, "errors", []))
            for posting in postings:
                identity = canonical_url(str(posting.url))
                if identity in requested and identity not in found:
                    verified.append(posting)
                    found.add(identity)
        self.errors.extend(
            "candidate not found on approved original board" for _ in requested - found
        )
        return verified
