import asyncio
import ipaddress
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import aiosqlite

from .geography import REGIONS
from .models import (
    EvidenceState,
    Grade,
    Job,
    RecruitmentStatus,
    merge_job_for_persistence,
    needs_enrichment,
)
from .policy import delivery_priority
from .schedule import KST

STORABLE_EVIDENCE_STATES = {
    EvidenceState.VERIFIED_ORIGINAL.value,
    EvidenceState.VERIFIED_PLATFORM.value,
    EvidenceState.SEARCH_EVIDENCE_ONLY.value,
}

# V2.3 Phase 5: 7-tier enrichment priority -- stronger evidence first, then higher
# recommendation grade. Ungraded/excluded jobs form the lowest tier (6) regardless of
# evidence strength: there's no recommendation signal yet to justify spending bounded
# enrichment budget ahead of a job the owner would actually be shown.
_GRADE_PRIORITY_BUCKET = {Grade.S: 0, Grade.A: 0, Grade.B: 1, Grade.C: 1}
_EVIDENCE_PRIORITY_RANK = {
    EvidenceState.VERIFIED_ORIGINAL: 0,
    EvidenceState.VERIFIED_PLATFORM: 1,
    EvidenceState.SEARCH_EVIDENCE_ONLY: 2,
}


def _enrichment_priority_tier(job: Job) -> int:
    grade_bucket = _GRADE_PRIORITY_BUCKET.get(job.recommendation_grade)
    if grade_bucket is None:
        return 6
    evidence_rank = _EVIDENCE_PRIORITY_RANK.get(job.evidence_state, 2)
    return evidence_rank * 2 + grade_bucket


POLICY_DOCS = {
    "greenhouse": "https://docs.greenhouse.io/job-board",
    "lever": "https://github.com/lever/postings-api",
    "workable": "https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues",
}


def official_career_evidence_url(value: str) -> str:
    """Accept an owner-provided corporate careers URL without fetching it."""
    if len(value) > 500 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("invalid company careers URL")
    parts = urlsplit(value)
    host = (parts.hostname or "").casefold()
    if (
        parts.scheme != "https"
        or not host
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or "." not in host
        or host == "localhost"
        or host.endswith((".localhost", ".local"))
        or any(
            host == blocked or host.endswith("." + blocked)
            for blocked in (
                "greenhouse.io",
                "lever.co",
                "workable.com",
                "ashbyhq.com",
                "ninehire.site",
                "github.com",
                "jobkorea.co.kr",
                "saramin.co.kr",
                "wanted.co.kr",
            )
        )
    ):
        raise ValueError("company careers URL required")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value
    raise ValueError("literal IP company URL")


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_migrations(version) VALUES(1);
CREATE TABLE IF NOT EXISTS jobs(
    id INTEGER PRIMARY KEY,
    identity_key TEXT UNIQUE,
    url TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL,
    status TEXT NOT NULL,
    discovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    verified_at TEXT
);
CREATE TABLE IF NOT EXISTS job_sources(
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    source TEXT NOT NULL,
    external_id TEXT,
    url TEXT NOT NULL,
    UNIQUE(source, external_id),
    UNIQUE(job_id, source, url)
);
CREATE TABLE IF NOT EXISTS job_messages(
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    destination TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('PENDING','SENDING','SENT','UNCERTAIN')),
    message_id TEXT,
    PRIMARY KEY(job_id,destination)
);
CREATE TABLE IF NOT EXISTS favorites(
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS collection_runs(
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at TEXT,
    status TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS keywords(
    category TEXT NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY(category,word)
);
CREATE TABLE IF NOT EXISTS sources(
    name TEXT PRIMARY KEY,
    policy_status TEXT NOT NULL,
    evidence_url TEXT,
    enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deadline_reminders(
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    deadline TEXT NOT NULL,
    days_before INTEGER NOT NULL,
    sent_at TEXT,
    PRIMARY KEY(job_id,deadline,days_before)
);
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    async def _normalize_candidate_queue(db):
        from .ai_candidates import candidate_url

        rows = await db.execute_fetchall(
            "SELECT id,url,status,location_region FROM candidate_queue ORDER BY id"
        )
        groups = {}
        for row in rows:
            try:
                normalized = candidate_url(row[1])
            except ValueError:
                normalized = row[1]
            groups.setdefault(normalized, []).append(row)
        for normalized, members in groups.items():
            winner = min(
                members,
                key=lambda row: (
                    {"REJECTED": 0, "VERIFIED": 1, "PENDING": 2}.get(row[2], 3),
                    row[0],
                ),
            )
            regions = {row[3] for row in members if row[3] != "UNKNOWN"}
            region = (
                regions.pop() if len(regions) == 1 else ("MULTI_REGION" if regions else "UNKNOWN")
            )
            for row in members:
                if row[0] != winner[0]:
                    await db.execute("DELETE FROM candidate_queue WHERE id=?", (row[0],))
            await db.execute(
                "UPDATE candidate_queue SET url=?,location_region=? WHERE id=?",
                (normalized, region, winner[0]),
            )

    @asynccontextmanager
    async def connect(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA busy_timeout=5000")
            yield db

    async def initialize(self):
        for attempt in range(3):
            try:
                return await self._initialize_once()
            except sqlite3.OperationalError as exc:
                if "database is locked" not in str(exc).casefold() or attempt == 2:
                    raise
                await asyncio.sleep(attempt + 1)

    async def _initialize_once(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self.connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.executescript(SCHEMA)
            await db.commit()
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 2 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute("ALTER TABLE sources ADD COLUMN verified_at TEXT")
                    await db.execute("ALTER TABLE sources ADD COLUMN rate_limit_seconds REAL")
                    await db.execute("ALTER TABLE sources ADD COLUMN limitations TEXT")
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(2)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 3 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "CREATE TABLE daily_summaries("
                        "local_date TEXT PRIMARY KEY, "
                        "state TEXT NOT NULL CHECK(state IN "
                        "('PENDING','SENDING','SENT','UNCERTAIN')), "
                        "content TEXT NOT NULL, message_id TEXT)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(3)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 4 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute("ALTER TABLE jobs ADD COLUMN attempted_at TEXT")
                    await db.execute("UPDATE jobs SET attempted_at=verified_at")
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(4)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 5 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "ALTER TABLE collection_runs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(5)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 6 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute("ALTER TABLE sources ADD COLUMN board_token TEXT")
                    await db.execute(
                        "ALTER TABLE sources ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED'"
                    )
                    await db.execute(
                        "ALTER TABLE sources ADD COLUMN discovered_count INTEGER NOT NULL DEFAULT 0"
                    )
                    await db.execute(
                        "ALTER TABLE sources ADD COLUMN verified_count INTEGER NOT NULL DEFAULT 0"
                    )
                    await db.execute(
                        "ALTER TABLE sources ADD COLUMN eligible_count INTEGER NOT NULL DEFAULT 0"
                    )
                    await db.execute(
                        "CREATE TABLE candidate_queue(id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, company TEXT NOT NULL, title TEXT NOT NULL, source_name TEXT, status TEXT NOT NULL DEFAULT 'PENDING', reason TEXT, discovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, checked_at TEXT)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(6)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 7 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "CREATE TABLE source_statistics("
                        "source TEXT PRIMARY KEY, discovered INTEGER NOT NULL DEFAULT 0,"
                        "verified INTEGER NOT NULL DEFAULT 0, eligible INTEGER NOT NULL DEFAULT 0,"
                        "rejected INTEGER NOT NULL DEFAULT 0, invalid INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(7)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 8 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "CREATE TABLE backfill_progress("
                        "source TEXT PRIMARY KEY, completed_at TEXT, details TEXT NOT NULL DEFAULT '{}')"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(8)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 9 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute("ALTER TABLE sources ADD COLUMN display_name TEXT")
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(9)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 10 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "CREATE TABLE codex_discovery_runs("
                        "local_date TEXT NOT NULL, phase TEXT NOT NULL, trigger TEXT NOT NULL, "
                        "deep INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, "
                        "candidates TEXT NOT NULL DEFAULT '[]', duration_seconds REAL NOT NULL DEFAULT 0, "
                        "reason TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                        "finished_at TEXT, PRIMARY KEY(local_date,phase))"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(10)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 11 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await db.execute(
                        "ALTER TABLE candidate_queue ADD COLUMN location_region "
                        "TEXT NOT NULL DEFAULT 'UNKNOWN'"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(11)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 12 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await self._normalize_candidate_queue(db)
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(12)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 13 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    await self._normalize_candidate_queue(db)
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(13)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 14 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    # Every pre-existing job was saved under the old original_verified gate,
                    # so it is correctly VERIFIED_ORIGINAL; new rows set this explicitly on save().
                    await db.execute(
                        "ALTER TABLE jobs ADD COLUMN evidence_state TEXT NOT NULL "
                        "DEFAULT 'VERIFIED_ORIGINAL'"
                    )
                    await db.execute(
                        "ALTER TABLE jobs ADD COLUMN application_status TEXT NOT NULL "
                        "DEFAULT 'NOT_APPLIED'"
                    )
                    await db.execute(
                        "CREATE TABLE applications("
                        "job_id INTEGER PRIMARY KEY REFERENCES jobs(id), "
                        "status TEXT NOT NULL DEFAULT 'NOT_APPLIED', "
                        "feedback_reason TEXT, "
                        "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(14)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 15 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    # Separate from codex_discovery_runs (local_date,phase) so an explicit
                    # manual research request never silently replays today's automatic
                    # cache (V1 defect 5.2) -- each manual run gets its own run_id.
                    await db.execute(
                        "CREATE TABLE manual_research_runs("
                        "run_id TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL, "
                        "candidates TEXT NOT NULL DEFAULT '[]', duration_seconds REAL NOT NULL DEFAULT 0, "
                        "reason TEXT NOT NULL DEFAULT '', requested_by INTEGER, "
                        "started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(15)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 16 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    # Cumulative per-region yield, used to adapt search weights to actual
                    # measured results instead of a fixed allocation (Phase 2.5).
                    await db.execute(
                        "CREATE TABLE region_statistics("
                        "region TEXT PRIMARY KEY, verified INTEGER NOT NULL DEFAULT 0, "
                        "eligible INTEGER NOT NULL DEFAULT 0, "
                        "search_evidence_only INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(16)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 17 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    # V2.2 Phase 4: region_statistics (v16) is cumulative forever, which
                    # cannot distinguish a region that is genuinely more productive from
                    # one that has simply received more search effort over a longer
                    # history. Day-bucketed rows let allocation look at a bounded recent
                    # window instead. The old cumulative table is left in place
                    # unmodified (historical record), just no longer consulted for
                    # adaptive weighting.
                    await db.execute(
                        "CREATE TABLE region_statistics_daily("
                        "region TEXT NOT NULL, day TEXT NOT NULL, "
                        "verified INTEGER NOT NULL DEFAULT 0, "
                        "eligible INTEGER NOT NULL DEFAULT 0, "
                        "search_evidence_only INTEGER NOT NULL DEFAULT 0, "
                        "PRIMARY KEY(region, day))"
                    )
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(17)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            applied = {
                row[0] for row in await db.execute_fetchall("SELECT version FROM schema_migrations")
            }
            if 18 not in applied:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    # V2.2 Phase 7: without this, stale_search_evidence_job_ids() would
                    # keep returning the same job forever once it crosses the staleness
                    # threshold, re-editing its already-sent Discord message every
                    # single collection cycle even though nothing about it actually
                    # changed since the first warning was shown.
                    await db.execute("ALTER TABLE jobs ADD COLUMN stale_notice_sent_at TEXT")
                    await db.execute("INSERT INTO schema_migrations(version) VALUES(18)")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

    async def record_region_statistics(
        self,
        verified: dict[str, int],
        eligible: dict[str, int],
        search_evidence_only: dict[str, int],
    ):
        regions = set(verified) | set(eligible) | set(search_evidence_only)
        if not regions:
            return
        today = datetime.now(KST).date().isoformat()
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            for region in regions:
                # Historical cumulative record (kept for audit/continuity, no longer
                # consulted for adaptive weighting -- see region_statistics_daily below).
                await db.execute(
                    "INSERT INTO region_statistics(region,verified,eligible,search_evidence_only) "
                    "VALUES(?,?,?,?) ON CONFLICT(region) DO UPDATE SET "
                    "verified=verified+excluded.verified,eligible=eligible+excluded.eligible,"
                    "search_evidence_only=search_evidence_only+excluded.search_evidence_only",
                    (
                        region,
                        verified.get(region, 0),
                        eligible.get(region, 0),
                        search_evidence_only.get(region, 0),
                    ),
                )
                await db.execute(
                    "INSERT INTO region_statistics_daily"
                    "(region,day,verified,eligible,search_evidence_only) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(region,day) DO UPDATE SET "
                    "verified=verified+excluded.verified,eligible=eligible+excluded.eligible,"
                    "search_evidence_only=search_evidence_only+excluded.search_evidence_only",
                    (
                        region,
                        today,
                        verified.get(region, 0),
                        eligible.get(region, 0),
                        search_evidence_only.get(region, 0),
                    ),
                )
            await db.commit()

    async def region_statistics(self, window_days: int | None = 14) -> dict[str, dict[str, int]]:
        """V2.2 Phase 4: a bounded recent window (default 14 days), not the all-time
        cumulative total -- a region that was productive months ago but has gone quiet
        should not keep outranking one with better *recent* results. This bounds
        recency, not actual search effort (no per-query-per-region attribution exists
        in the pipeline to normalize by), so it is a real but partial improvement over
        pure cumulative totals, not full effort-normalization."""
        async with self.connect() as db:
            if window_days is None:
                rows = await db.execute_fetchall(
                    "SELECT region,verified,eligible,search_evidence_only FROM region_statistics"
                )
            else:
                cutoff = (datetime.now(KST).date() - timedelta(days=window_days)).isoformat()
                rows = await db.execute_fetchall(
                    "SELECT region,SUM(verified),SUM(eligible),SUM(search_evidence_only) "
                    "FROM region_statistics_daily WHERE day>=? GROUP BY region",
                    (cutoff,),
                )
            return {
                region: {"verified": verified, "eligible": eligible, "search_evidence_only": seo}
                for region, verified, eligible, seo in rows
            }

    async def start_manual_research_run(self, run_id: str, mode: str, requested_by: int | None):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO manual_research_runs(run_id,mode,status,requested_by) "
                "VALUES(?,?,'RUNNING',?)",
                (run_id, mode, requested_by),
            )
            await db.commit()

    async def finish_manual_research_run(
        self, run_id: str, status: str, candidates: str, duration: float, reason: str
    ):
        async with self.connect() as db:
            await db.execute(
                "UPDATE manual_research_runs SET status=?,candidates=?,duration_seconds=?,"
                "reason=?,finished_at=CURRENT_TIMESTAMP WHERE run_id=?",
                (status, candidates, duration, reason[:300], run_id),
            )
            await db.commit()

    async def manual_research_run(self, run_id: str):
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT mode,status,candidates,duration_seconds,reason,started_at,finished_at "
                "FROM manual_research_runs WHERE run_id=?",
                (run_id,),
            )
            return rows[0] if rows else None

    async def latest_manual_research_runs(self, limit: int = 5):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT run_id,mode,status,duration_seconds,reason,started_at FROM "
                "manual_research_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            )

    async def claim_codex_run(self, local_date: str, phase: str, trigger: str, deep: bool):
        if phase not in {"baseline", "expanded"}:
            raise ValueError("invalid Codex phase")
        async with self.connect() as db:
            cursor = await db.execute(
                "INSERT OR IGNORE INTO codex_discovery_runs(local_date,phase,trigger,deep,status) "
                "VALUES(?,?,?,?, 'RUNNING')",
                (local_date, phase, trigger[:30], int(deep)),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def finish_codex_run(
        self,
        local_date: str,
        phase: str,
        status: str,
        candidates: str,
        duration: float,
        reason: str,
    ):
        async with self.connect() as db:
            await db.execute(
                "UPDATE codex_discovery_runs SET status=?,candidates=?,duration_seconds=?,"
                "reason=?,finished_at=CURRENT_TIMESTAMP WHERE local_date=? AND phase=? "
                "AND status='RUNNING'",
                (status, candidates, duration, reason[:300], local_date, phase),
            )
            await db.commit()

    async def codex_run(self, local_date: str, phase: str):
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT status,candidates,duration_seconds,reason,deep FROM codex_discovery_runs "
                "WHERE local_date=? AND phase=?",
                (local_date, phase),
            )
            return rows[0] if rows else None

    async def latest_codex_runs(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT local_date,phase,status,duration_seconds,reason FROM codex_discovery_runs "
                "ORDER BY local_date DESC,phase LIMIT 2"
            )

    async def recover_stale_codex_runs(self):
        async with self.connect() as db:
            await db.execute(
                "UPDATE codex_discovery_runs SET status='INTERRUPTED',"
                "reason='worker or bot stopped before result',finished_at=CURRENT_TIMESTAMP "
                "WHERE status='RUNNING' AND started_at < datetime('now','-20 minutes')"
            )
            await db.commit()

    async def save(self, job: Job) -> tuple[int, bool]:
        evidence_state = (job.evidence_state.value if job.evidence_state else None) or (
            "VERIFIED_ORIGINAL" if job.original_verified else "UNVERIFIED"
        )
        if evidence_state not in STORABLE_EVIDENCE_STATES or job.verified_at is None:
            raise ValueError("insufficient evidence to store posting")
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                current = None
                if job.external_id:
                    current = await db.execute_fetchall(
                        "SELECT job_id FROM job_sources WHERE source=? AND external_id=?",
                        (job.source, job.external_id),
                    )
                if job.identity_key:
                    current = current or await db.execute_fetchall(
                        "SELECT id FROM jobs WHERE identity_key=?", (job.identity_key,)
                    )
                if not current:
                    current = await db.execute_fetchall(
                        "SELECT id FROM jobs WHERE url=?", (str(job.url),)
                    )
                created = not current
                if created:
                    cursor = await db.execute(
                        "INSERT INTO jobs"
                        "(identity_key,url,data,status,verified_at,attempted_at,"
                        "evidence_state,application_status) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (
                            job.identity_key,
                            str(job.url),
                            job.model_dump_json(),
                            job.status.value,
                            job.verified_at.isoformat(),
                            job.verified_at.isoformat(),
                            evidence_state,
                            job.application_status.value,
                        ),
                    )
                    job_id = cursor.lastrowid
                else:
                    job_id = current[0][0]
                    # V2.3 Phase 4: merge rather than wholesale-replace the stored payload
                    # -- an ordinary rediscovery that knows nothing about enrichment must
                    # never silently erase what Phase 3 previously confirmed.
                    existing_rows = await db.execute_fetchall(
                        "SELECT data FROM jobs WHERE id=?", (job_id,)
                    )
                    to_store = job
                    if existing_rows:
                        try:
                            previous = Job.model_validate_json(existing_rows[0][0])
                        except ValueError:
                            previous = None
                        if previous is not None:
                            to_store = merge_job_for_persistence(previous, job)
                    await db.execute(
                        "UPDATE jobs SET url=?,data=?,status=?,verified_at=?,attempted_at=?,"
                        "evidence_state=? WHERE id=?",
                        (
                            str(job.url),
                            to_store.model_dump_json(),
                            job.status.value,
                            job.verified_at.isoformat(),
                            job.verified_at.isoformat(),
                            evidence_state,
                            job_id,
                        ),
                    )
                    await db.execute(
                        "UPDATE job_messages SET destination=? WHERE job_id=? AND state='PENDING'",
                        (job.category.value if job.category else "OTHER", job_id),
                    )
                await db.execute(
                    "INSERT OR IGNORE INTO job_sources(job_id,source,external_id,url) VALUES(?,?,?,?)",
                    (job_id, job.source, job.external_id, str(job.url)),
                )
                if created:
                    await db.execute(
                        "INSERT INTO job_messages(job_id,destination,state) VALUES(?,?,?)",
                        (job_id, (job.category.value if job.category else "OTHER"), "PENDING"),
                    )
                await db.commit()
                return job_id, created
            except Exception:
                await db.rollback()
                raise

    async def add(self, job: Job) -> bool:
        _, created = await self.save(job)
        return created

    async def find_job_id(self, job: Job) -> int | None:
        async with self.connect() as db:
            if job.external_id:
                rows = await db.execute_fetchall(
                    "SELECT job_id FROM job_sources WHERE source=? AND external_id=?",
                    (job.source, job.external_id),
                )
                if rows:
                    return rows[0][0]
            if job.identity_key:
                rows = await db.execute_fetchall(
                    "SELECT id FROM jobs WHERE identity_key=?", (job.identity_key,)
                )
                if rows:
                    return rows[0][0]
            rows = await db.execute_fetchall("SELECT id FROM jobs WHERE url=?", (str(job.url),))
            return rows[0][0] if rows else None

    async def should_recheck(self, job_id: int, today: date) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT COALESCE(j.attempted_at,j.verified_at), f.job_id FROM jobs j "
                "LEFT JOIN favorites f ON f.job_id=j.id WHERE j.id=?",
                (job_id,),
            )
        if not rows:
            return True
        attempted_at, favorite_id = rows[0]
        if not attempted_at:
            return True
        age = (today - datetime.fromisoformat(attempted_at).astimezone(KST).date()).days
        if favorite_id is not None:
            return age >= 1
        return age >= 7 and job_id % 7 == today.toordinal() % 7

    async def mark_unseen_attempts(self, source: str, seen_urls: set[str], today: date) -> int:
        """Record successful feed checks without claiming that absent jobs have closed."""
        updated = 0
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT j.id,j.url,COALESCE(j.attempted_at,j.verified_at),f.job_id "
                "FROM jobs j LEFT JOIN favorites f ON f.job_id=j.id "
                "WHERE j.status!='CLOSED' AND EXISTS "
                "(SELECT 1 FROM job_sources s WHERE s.job_id=j.id AND s.source LIKE ?)",
                (f"{source}:%",),
            )
            for job_id, url, attempted, favorite_id in rows:
                if url in seen_urls:
                    continue
                age = (
                    (today - datetime.fromisoformat(attempted).astimezone(KST).date()).days
                    if attempted
                    else 999
                )
                due = (
                    age >= 1
                    if favorite_id is not None
                    else (age >= 7 and job_id % 7 == today.toordinal() % 7)
                )
                if due:
                    await db.execute(
                        "UPDATE jobs SET attempted_at=? WHERE id=?",
                        (datetime.now(UTC).isoformat(), job_id),
                    )
                    updated += 1
            await db.commit()
        return updated

    async def counts(self):
        async with self.connect() as db:
            jobs = (await db.execute_fetchall("SELECT COUNT(*) FROM jobs"))[0][0]
            pending = (
                await db.execute_fetchall("SELECT COUNT(*) FROM job_messages WHERE state!='SENT'")
            )[0][0]
            return jobs, pending

    async def statistics(self) -> dict[str, int]:
        queries = {
            "jobs": "SELECT COUNT(*) FROM jobs",
            "sent": "SELECT COUNT(*) FROM job_messages WHERE state='SENT'",
            "pending": "SELECT COUNT(*) FROM job_messages WHERE state!='SENT'",
            "favorites": "SELECT COUNT(*) FROM favorites",
            "runs": "SELECT COUNT(*) FROM collection_runs",
            "candidate_pending": "SELECT COUNT(*) FROM candidate_queue WHERE status='PENDING'",
        }
        async with self.connect() as db:
            return {
                name: (await db.execute_fetchall(query))[0][0] for name, query in queries.items()
            }

    async def enrichment_statistics(self) -> dict[str, int]:
        """V2.3 Phase 9: counts jobs by EnrichmentStatus, scoped to evidence states
        enrichment actually runs against (see models.ENRICHABLE_EVIDENCE_STATES) -- a
        concise operational summary for /stats, not a claim that adding the Phase 2
        schema fields alone improved information quality. Empty dict (not every status
        key with 0) when there is nothing to report, so /stats can omit the field cleanly
        instead of showing an all-zero row."""
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT data FROM jobs WHERE evidence_state IN (?,?,?)",
                (
                    EvidenceState.VERIFIED_ORIGINAL.value,
                    EvidenceState.VERIFIED_PLATFORM.value,
                    EvidenceState.SEARCH_EVIDENCE_ONLY.value,
                ),
            )
        counts: dict[str, int] = {}
        for (data,) in rows:
            try:
                job = Job.model_validate_json(data)
            except ValueError:
                continue
            counts[job.enrichment_status.value] = counts.get(job.enrichment_status.value, 0) + 1
        return counts

    async def latest_run(self) -> tuple[str, str] | None:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT status,started_at FROM collection_runs ORDER BY id DESC LIMIT 1"
            )
            return rows[0] if rows else None

    async def pending_messages(self):
        """UNCERTAIN rows come first (reconciliation is not a new notification and must
        never be delayed by priority ordering). PENDING rows are ordered by recommendation
        priority (Phase 7) so the per-channel delivery budget drains high-grade, urgent
        postings before an old low-grade backlog -- not simply by job_id/discovery order.

        Each row's 5th element is the job's raw discovered_at (UTC, as stored) -- Phase 9
        (V2.1) uses it to report how many of today's actual Discord sends are genuinely
        new discoveries versus an older backlog finally reaching the front of the
        per-channel delivery budget (see delivery.deliver_pending)."""
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                """SELECT m.job_id,m.destination,m.state,j.data,j.discovered_at
                   FROM job_messages m JOIN jobs j ON j.id=m.job_id
                   WHERE m.state IN ('PENDING','UNCERTAIN') ORDER BY m.job_id"""
            )
        parsed = [
            (job_id, destination, state, Job.model_validate_json(data), discovered_at)
            for job_id, destination, state, data, discovered_at in rows
        ]
        uncertain = [row for row in parsed if row[2] == "UNCERTAIN"]
        pending = [row for row in parsed if row[2] != "UNCERTAIN"]
        pending.sort(key=lambda row: delivery_priority(row[3], row[0]))
        return uncertain + pending

    async def mark_sending(self, job_id: int, destination: str) -> bool:
        async with self.connect() as db:
            cursor = await db.execute(
                """UPDATE job_messages SET state='SENDING'
                   WHERE job_id=? AND destination=? AND state='PENDING'""",
                (job_id, destination),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def mark_sent(self, job_id: int, destination: str, message_id: int):
        async with self.connect() as db:
            await db.execute(
                """UPDATE job_messages SET state='SENT',message_id=?
                   WHERE job_id=? AND destination=? AND state='SENDING'""",
                (str(message_id), job_id, destination),
            )
            await db.commit()

    async def mark_uncertain(self, job_id: int, destination: str):
        async with self.connect() as db:
            await db.execute(
                """UPDATE job_messages SET state='UNCERTAIN'
                   WHERE job_id=? AND destination=? AND state='SENDING'""",
                (job_id, destination),
            )
            await db.commit()

    async def mark_reconciled(self, job_id: int, destination: str, message_id: int):
        async with self.connect() as db:
            await db.execute(
                "UPDATE job_messages SET state='SENT',message_id=? "
                "WHERE job_id=? AND destination=? AND state='UNCERTAIN'",
                (str(message_id), job_id, destination),
            )
            await db.commit()

    async def recover_sending(self):
        async with self.connect() as db:
            await db.execute("UPDATE job_messages SET state='UNCERTAIN' WHERE state='SENDING'")
            await db.commit()

    async def prepare_daily_summary(self, local_date: str, content: str):
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO daily_summaries(local_date,state,content) "
                "VALUES(?,'PENDING',?)",
                (local_date, content),
            )
            await db.commit()

    async def daily_summary(self, local_date: str):
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT state,content,message_id FROM daily_summaries WHERE local_date=?",
                (local_date,),
            )
            return rows[0] if rows else None

    async def sent_daily_summaries(self, limit: int = 10):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT local_date,content,message_id FROM daily_summaries "
                "WHERE state='SENT' AND message_id IS NOT NULL "
                "ORDER BY local_date DESC LIMIT ?",
                (limit,),
            )

    async def automatic_run_details(self, local_date: str) -> str | None:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT r.details FROM collection_runs r JOIN settings s "
                "ON s.value=CAST(r.id AS TEXT) WHERE s.key=? "
                "AND r.status IN ('SUCCESS','PARTIAL_SUCCESS')",
                (f"run:automatic:{local_date}",),
            )
            return rows[0][0] if rows else None

    async def mark_summary_sending(self, local_date: str) -> bool:
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE daily_summaries SET state='SENDING' WHERE local_date=? AND state='PENDING'",
                (local_date,),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def mark_summary_sent(self, local_date: str, message_id: int):
        async with self.connect() as db:
            await db.execute(
                "UPDATE daily_summaries SET state='SENT',message_id=? "
                "WHERE local_date=? AND state IN ('SENDING','UNCERTAIN')",
                (str(message_id), local_date),
            )
            await db.commit()

    async def mark_summary_uncertain(self, local_date: str):
        async with self.connect() as db:
            await db.execute(
                "UPDATE daily_summaries SET state='UNCERTAIN' "
                "WHERE local_date=? AND state='SENDING'",
                (local_date,),
            )
            await db.commit()

    async def recover_summaries(self):
        async with self.connect() as db:
            await db.execute("UPDATE daily_summaries SET state='UNCERTAIN' WHERE state='SENDING'")
            await db.commit()

    async def sent_messages(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT job_id,destination,message_id FROM job_messages "
                "WHERE state='SENT' AND message_id IS NOT NULL"
            )

    async def job(self, job_id: int) -> Job | None:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT data,application_status FROM jobs WHERE id=?", (job_id,)
            )
            if not rows:
                return None
            data, application_status = rows[0]
            job = Job.model_validate_json(data)
            job.application_status = application_status
            return job

    async def open_job_identities(self) -> list[tuple[int, str, str, str, str | None]]:
        """(id, company, title, source, location) for every non-closed job -- feeds the
        conservative cross-platform possible-duplicate check
        (policy.cross_platform_duplicate_note). Reads the stored JSON directly rather
        than full Job validation; this project tracks a personal job search, not a
        high-volume crawler, so a full scan at save time is cheap at its actual scale."""
        async with self.connect() as db:
            rows = await db.execute_fetchall("SELECT id,data FROM jobs WHERE status!='CLOSED'")
        identities = []
        for job_id, data in rows:
            try:
                parsed = json.loads(data)
            except ValueError:
                continue
            identities.append(
                (
                    job_id,
                    parsed.get("company", ""),
                    parsed.get("title", ""),
                    parsed.get("source", ""),
                    parsed.get("location"),
                )
            )
        return identities

    async def feedback_technology_signals(self) -> list[tuple[list[str], str]]:
        """(technologies, signal) for every job with an owner-given feedback signal --
        feeds feedback.technology_feedback_counts. "positive" = favorited or applied/
        interview/offer; "negative" = explicitly marked not interested. A job can only
        ever be exactly one signal (favorited OR a terminal application status), so
        there is no double-counting across the two queries below."""
        async with self.connect() as db:
            positive_rows = await db.execute_fetchall(
                "SELECT DISTINCT j.data FROM jobs j LEFT JOIN favorites f ON f.job_id=j.id "
                "WHERE f.job_id IS NOT NULL "
                "OR j.application_status IN ('APPLIED','INTERVIEW','OFFER')"
            )
            negative_rows = await db.execute_fetchall(
                "SELECT data FROM jobs WHERE application_status='NOT_INTERESTED'"
            )
        signals = []
        for rows, signal in ((positive_rows, "positive"), (negative_rows, "negative")):
            for (data,) in rows:
                try:
                    technologies = json.loads(data).get("technologies", [])
                except ValueError:
                    continue
                signals.append((technologies, signal))
        return signals

    async def stale_search_evidence_job_ids(
        self, threshold_days: int, limit: int = 20
    ) -> list[int]:
        """Already-delivered SEARCH_EVIDENCE_ONLY jobs whose evidence is older than
        threshold_days -- used to refresh their Discord message with a staleness warning
        (discord_ui.posting_embed), since nothing ever re-crawls these leads to confirm
        they are still open. Only returns a job once (stale_notice_sent_at IS NULL) --
        V2.2 Phase 7: without this, the same message would be re-edited on every single
        collection cycle forever once it crosses the threshold, even though nothing
        about it has actually changed since the first warning was shown."""
        cutoff = (datetime.now(UTC) - timedelta(days=threshold_days)).isoformat()
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT DISTINCT j.id FROM jobs j JOIN job_messages m ON m.job_id=j.id "
                "WHERE j.evidence_state='SEARCH_EVIDENCE_ONLY' AND m.state='SENT' "
                "AND j.verified_at<? AND j.stale_notice_sent_at IS NULL "
                "ORDER BY j.verified_at ASC LIMIT ?",
                (cutoff, limit),
            )
            return [row[0] for row in rows]

    async def mark_stale_notice_sent(self, job_ids: list[int]):
        if not job_ids:
            return
        async with self.connect() as db:
            await db.executemany(
                "UPDATE jobs SET stale_notice_sent_at=? WHERE id=?",
                [(datetime.now(UTC).isoformat(), job_id) for job_id in job_ids],
            )
            await db.commit()

    async def jobs_needing_enrichment(
        self, *, limit: int, refresh_interval_days: int = 30
    ) -> list[int]:
        """V2.3 Phase 5: candidate job ids for a bounded enrichment cycle, ordered by a
        7-tier priority (stronger evidence first, then higher recommendation grade),
        excluding closed jobs, jobs that already have every target field, and jobs whose
        last enrichment attempt is still within refresh_interval_days (so a FAILED/
        SOURCE_UNAVAILABLE result from yesterday isn't retried every single cycle)."""
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT id, data FROM jobs WHERE evidence_state IN (?,?,?) AND status!=?",
                (
                    EvidenceState.VERIFIED_ORIGINAL.value,
                    EvidenceState.VERIFIED_PLATFORM.value,
                    EvidenceState.SEARCH_EVIDENCE_ONLY.value,
                    RecruitmentStatus.CLOSED.value,
                ),
            )
        now = datetime.now(UTC)
        tiered: list[tuple[int, int]] = []
        for job_id, data in rows:
            try:
                job = Job.model_validate_json(data)
            except ValueError:
                continue
            if not needs_enrichment(job):
                continue
            if (
                job.enrichment_attempted_at is not None
                and (now - job.enrichment_attempted_at).days < refresh_interval_days
            ):
                continue
            tiered.append((_enrichment_priority_tier(job), job_id))
        tiered.sort(key=lambda pair: (pair[0], pair[1]))
        return [job_id for _tier, job_id in tiered[:limit]]

    async def favorite(self, job_id: int, enabled: bool):
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                if enabled:
                    await db.execute("INSERT OR IGNORE INTO favorites(job_id) VALUES(?)", (job_id,))
                    await db.execute(
                        "INSERT OR IGNORE INTO job_messages(job_id,destination,state) "
                        "VALUES(?,'FAVORITE','PENDING')",
                        (job_id,),
                    )
                else:
                    await db.execute("DELETE FROM favorites WHERE job_id=?", (job_id,))
                    await db.execute(
                        "DELETE FROM job_messages WHERE job_id=? AND destination='FAVORITE'",
                        (job_id,),
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def message_id(self, job_id: int, destination: str) -> str | None:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT message_id FROM job_messages WHERE job_id=? AND destination=?",
                (job_id, destination),
            )
            return rows[0][0] if rows else None

    async def clear_message(self, job_id: int, destination: str):
        async with self.connect() as db:
            await db.execute(
                "DELETE FROM job_messages WHERE job_id=? AND destination=?",
                (job_id, destination),
            )
            await db.commit()

    async def is_favorite(self, job_id: int) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall("SELECT 1 FROM favorites WHERE job_id=?", (job_id,))
            return bool(rows)

    async def application_status(self, job_id: int) -> str:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT status FROM applications WHERE job_id=?", (job_id,)
            )
            return rows[0][0] if rows else "NOT_APPLIED"

    async def set_application_status(
        self, job_id: int, status: str, feedback_reason: str | None = None
    ):
        valid = {
            "NOT_APPLIED",
            "INTERESTED",
            "APPLIED",
            "INTERVIEW",
            "REJECTED",
            "OFFER",
            "NOT_INTERESTED",
        }
        if status not in valid:
            raise ValueError("invalid application status")
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO applications(job_id,status,feedback_reason,updated_at) "
                "VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(job_id) DO UPDATE SET "
                "status=excluded.status,feedback_reason=excluded.feedback_reason,"
                "updated_at=excluded.updated_at",
                (job_id, status, (feedback_reason or "")[:300] or None),
            )
            await db.execute("UPDATE jobs SET application_status=? WHERE id=?", (status, job_id))
            await db.commit()

    async def setting(self, key: str, default: str) -> str:
        async with self.connect() as db:
            rows = await db.execute_fetchall("SELECT value FROM settings WHERE key=?", (key,))
            return rows[0][0] if rows else default

    async def set_setting(self, key: str, value: str):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            await db.commit()

    async def keywords(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT category,word FROM keywords ORDER BY category,word"
            )

    async def add_keyword(self, category: str, word: str):
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO keywords(category,word) VALUES(?,?)",
                (category, word),
            )
            await db.commit()

    async def remove_keyword(self, category: str, word: str):
        async with self.connect() as db:
            await db.execute(
                "DELETE FROM keywords WHERE category=? AND word=?",
                (category, word),
            )
            await db.commit()

    async def source_rows(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT name,policy_status,enabled FROM sources ORDER BY name"
            )

    async def source_details(self, limit: int = 30):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT name,policy_status,enabled,verification_status,evidence_url "
                "FROM sources ORDER BY name LIMIT ?",
                (limit,),
            )

    async def queue_candidate(
        self,
        url: str,
        company: str,
        title: str,
        source_name: str | None,
        *,
        region: str = "UNKNOWN",
    ):
        from .ai_candidates import candidate_url

        url = candidate_url(url)
        if region not in (*REGIONS, "UNKNOWN", "MULTI_REGION"):
            raise ValueError("invalid candidate region")
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO candidate_queue"
                "(url,company,title,source_name,location_region) VALUES(?,?,?,?,?)",
                (url, company[:160], title[:200], source_name, region),
            )
            if region != "UNKNOWN":
                await db.execute(
                    "UPDATE candidate_queue SET location_region=? WHERE url=? "
                    "AND location_region='UNKNOWN' AND status='PENDING'",
                    (region, url),
                )
            rows = await db.execute_fetchall(
                "SELECT status FROM candidate_queue WHERE url=?", (url,)
            )
            await db.commit()
            return rows[0][0]

    async def recent_candidate_companies(self, limit: int = 40) -> list[str]:
        """Recent distinct companies already searched, for adaptive query exclusion."""
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT DISTINCT company FROM candidate_queue ORDER BY discovered_at DESC LIMIT ?",
                (limit,),
            )
            return [row[0] for row in rows]

    async def pending_candidate_regions(self) -> dict[str, int]:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT location_region,COUNT(*) FROM candidate_queue "
                "WHERE status='PENDING' GROUP BY location_region"
            )
            return dict(rows)

    async def candidate_rejected(self, url: str) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT 1 FROM candidate_queue WHERE url=? AND status='REJECTED' LIMIT 1",
                (url,),
            )
            return bool(rows)

    async def pending_candidates(self, limit: int = 30):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT id,company,title,url,source_name,reason FROM candidate_queue "
                "WHERE status='PENDING' ORDER BY id LIMIT ?",
                (limit,),
            )

    async def candidate_pending_count(self) -> int:
        async with self.connect() as db:
            return (
                await db.execute_fetchall(
                    "SELECT COUNT(*) FROM candidate_queue WHERE status='PENDING'"
                )
            )[0][0]

    async def reject_candidate(self, candidate_id: int, reason: str) -> bool:
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE candidate_queue SET status='REJECTED',reason=?,"
                "checked_at=CURRENT_TIMESTAMP WHERE id=? AND status='PENDING'",
                (reason[:300], candidate_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def set_candidate_status(self, url: str, status: str, reason: str = ""):
        if status not in {"PENDING", "VERIFIED", "STORED", "REJECTED", "DELIVERED"}:
            raise ValueError("invalid candidate status")
        async with self.connect() as db:
            await db.execute(
                "UPDATE candidate_queue SET status=?,reason=?,checked_at=CURRENT_TIMESTAMP "
                "WHERE url=? AND status='PENDING'",
                (status, reason[:300], url),
            )
            await db.commit()

    async def set_candidate_pending_reason(self, url: str, reason: str):
        async with self.connect() as db:
            await db.execute(
                "UPDATE candidate_queue SET reason=?,checked_at=CURRENT_TIMESTAMP "
                "WHERE url=? AND status='PENDING'",
                (reason[:300], url),
            )
            await db.commit()

    async def verify_queued_url(self, url: str):
        """Mark a candidate VERIFIED only on actual authoritative evidence (an approved
        original/platform board matched it) -- never for search-evidence-only candidates."""
        async with self.connect() as db:
            await db.execute(
                "UPDATE candidate_queue SET status='VERIFIED',reason='original API match',"
                "checked_at=CURRENT_TIMESTAMP WHERE url=? AND status='PENDING'",
                (url,),
            )
            await db.commit()

    async def mark_candidate_stored(self, url: str):
        """A Job was actually persisted for this candidate. Not yet delivered to Discord."""
        async with self.connect() as db:
            await db.execute(
                "UPDATE candidate_queue SET status='STORED',reason='job stored pending delivery',"
                "checked_at=CURRENT_TIMESTAMP WHERE url=? AND status='PENDING'",
                (url,),
            )
            await db.commit()

    async def reconcile_candidate_delivery_status(self) -> int:
        """Correct historical candidate_queue rows marked DELIVERED before any Discord send
        was actually confirmed (a V1 defect). This only relabels a status column -- delivery
        itself has always been gated by job_messages.state, never by this field -- so it
        cannot requeue anything or create a duplicate notification."""
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT cq.url FROM candidate_queue cq JOIN jobs j ON j.url=cq.url "
                "WHERE cq.status='DELIVERED' AND NOT EXISTS "
                "(SELECT 1 FROM job_messages m WHERE m.job_id=j.id AND m.state='SENT')"
            )
            for (url,) in rows:
                await db.execute(
                    "UPDATE candidate_queue SET status='STORED',"
                    "reason='reconciled: not yet actually delivered',checked_at=CURRENT_TIMESTAMP "
                    "WHERE url=?",
                    (url,),
                )
            await db.commit()
            return len(rows)

    async def mark_candidate_delivered(self, url: str):
        """The resulting job_message was actually sent to Discord -- not merely constructed."""
        async with self.connect() as db:
            await db.execute(
                "UPDATE candidate_queue SET status='DELIVERED',reason='delivered to Discord',"
                "checked_at=CURRENT_TIMESTAMP WHERE url=? AND status='STORED'",
                (url,),
            )
            await db.commit()

    async def record_source_statistics(self, metrics: dict[str, dict[str, int]]):
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            for source, counts in metrics.items():
                await db.execute(
                    "INSERT INTO source_statistics(source,discovered,verified,eligible,rejected,invalid) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                    "discovered=discovered+excluded.discovered,"
                    "verified=verified+excluded.verified,eligible=eligible+excluded.eligible,"
                    "rejected=rejected+excluded.rejected,invalid=invalid+excluded.invalid",
                    (
                        source,
                        *(
                            counts.get(key, 0)
                            for key in ("discovered", "verified", "eligible", "rejected", "invalid")
                        ),
                    ),
                )
            await db.commit()

    async def source_statistics(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT source,discovered,verified,eligible,rejected,invalid "
                "FROM source_statistics ORDER BY discovered DESC LIMIT 30"
            )

    async def backfill_done(self, source: str) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT 1 FROM backfill_progress WHERE source=? AND completed_at IS NOT NULL",
                (source,),
            )
            return bool(rows)

    async def mark_backfill_done(self, source: str, details: str):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO backfill_progress(source,completed_at,details) "
                "VALUES(?,CURRENT_TIMESTAMP,?) ON CONFLICT(source) DO UPDATE SET "
                "completed_at=excluded.completed_at,details=excluded.details",
                (source, details),
            )
            await db.commit()

    async def propose_board(self, name: str, token: str):
        if name not in POLICY_DOCS or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", token):
            raise ValueError("unsupported board")
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO sources(name,policy_status,evidence_url,enabled,board_token,verification_status) "
                "VALUES(?, 'DOCUMENTED_PUBLIC_API', ?, 0, ?, 'PENDING')",
                (f"{name}:{token}", POLICY_DOCS[name], token),
            )
            await db.commit()

    async def board_rows(self):
        async with self.connect() as db:
            return await db.execute_fetchall(
                "SELECT name,board_token,enabled FROM sources WHERE board_token IS NOT NULL "
                "AND policy_status='DOCUMENTED_PUBLIC_API' AND verification_status='VERIFIED' "
                "ORDER BY name"
            )

    async def board_labels(self) -> dict[str, str]:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT name,COALESCE(display_name,board_token) FROM sources "
                "WHERE board_token IS NOT NULL AND verification_status='VERIFIED'"
            )
            return dict(rows)

    async def set_board_display_name(self, name: str, display_name: str) -> bool:
        display_name = display_name.strip()
        if not 1 <= len(display_name) <= 100 or any(ord(char) < 32 for char in display_name):
            raise ValueError("invalid display name")
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE sources SET display_name=? WHERE name=? AND board_token IS NOT NULL "
                "AND verification_status='VERIFIED'",
                (display_name, name),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def pending_board(self, name: str):
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT board_token FROM sources WHERE name=? AND verification_status='PENDING' "
                "AND board_token IS NOT NULL",
                (name,),
            )
            return rows[0][0] if rows else None

    async def approve_board(self, name: str, evidence_url: str) -> bool:
        evidence_url = official_career_evidence_url(evidence_url)
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE sources SET verification_status='VERIFIED',evidence_url=?,"
                "verified_at=CURRENT_TIMESTAMP WHERE name=? AND board_token IS NOT NULL "
                "AND policy_status='DOCUMENTED_PUBLIC_API' AND verification_status='PENDING'",
                (evidence_url, name),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def source_deliverable(self, source: str) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT 1 FROM sources AS board JOIN sources AS kind "
                "ON kind.name=substr(board.name,1,instr(board.name,':')-1) "
                "WHERE board.name=? AND board.policy_status='DOCUMENTED_PUBLIC_API' "
                "AND board.enabled=1 AND board.board_token IS NOT NULL "
                "AND board.verification_status='VERIFIED' "
                "AND kind.policy_status='DOCUMENTED_PUBLIC_API' AND kind.enabled=1 LIMIT 1",
                (source,),
            )
            return bool(rows)

    async def register_configured_board(
        self, kind: str, token: str, evidence_url: str, display_name: str | None = None
    ):
        if kind not in {"greenhouse", "lever", "workable"} or not re.fullmatch(
            r"[A-Za-z0-9-]{1,80}", token
        ):
            raise ValueError("invalid configured board")
        display_name = (display_name or "").strip()[:100] or None
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO sources(name,policy_status,evidence_url,enabled,"
                "board_token,verification_status,verified_at,rate_limit_seconds,display_name) "
                "VALUES(?,'DOCUMENTED_PUBLIC_API',?,1,?,'VERIFIED',CURRENT_TIMESTAMP,1.0,?)",
                (f"{kind}:{token}", evidence_url, token, display_name),
            )
            if display_name:
                await db.execute(
                    "UPDATE sources SET display_name=? WHERE name=? AND display_name IS NULL",
                    (display_name, f"{kind}:{token}"),
                )
            await db.commit()

    async def register_source(
        self,
        name: str,
        evidence_url: str,
        *,
        policy_status: str = "DOCUMENTED_PUBLIC_API",
        enabled: bool = True,
    ):
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO sources"
                "(name,policy_status,evidence_url,enabled,verified_at,rate_limit_seconds) "
                "VALUES(?,?,?,?,?,1.0)",
                (
                    name,
                    policy_status,
                    evidence_url,
                    int(enabled),
                    datetime.now(UTC).date().isoformat(),
                ),
            )
            await db.commit()

    async def set_source_enabled(self, name: str, enabled: bool) -> bool:
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE sources SET enabled=? WHERE name=? "
                "AND policy_status='DOCUMENTED_PUBLIC_API' "
                "AND (board_token IS NULL OR verification_status='VERIFIED')",
                (int(enabled), name),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def start_run(self, kind: str, local_date: str) -> int | None:
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            key = f"run:{kind}:{local_date}"
            rows = await db.execute_fetchall("SELECT value FROM settings WHERE key=?", (key,))
            if rows:
                run_id = int(rows[0][0])
                state = await db.execute_fetchall(
                    "SELECT status,retry_count FROM collection_runs WHERE id=?", (run_id,)
                )
                if state and state[0][0] in {"INTERRUPTED", "FAILED"} and state[0][1] < 1:
                    await db.execute(
                        "UPDATE collection_runs SET status='RUNNING',retry_count=retry_count+1 "
                        "WHERE id=?",
                        (run_id,),
                    )
                    await db.commit()
                    return run_id
                await db.rollback()
                return None
            cursor = await db.execute(
                "INSERT INTO collection_runs(status,details) VALUES('RUNNING',?)",
                (f'{{"kind":"{kind}","date":"{local_date}"}}',),
            )
            await db.execute(
                "INSERT INTO settings(key,value) VALUES(?,?)", (key, str(cursor.lastrowid))
            )
            await db.commit()
            return cursor.lastrowid

    async def start_manual_run(self) -> int:
        async with self.connect() as db:
            cursor = await db.execute(
                "INSERT INTO collection_runs(status,details) VALUES('RUNNING',?)",
                ('{"kind":"manual"}',),
            )
            await db.commit()
            return cursor.lastrowid

    async def recover_runs(self):
        async with self.connect() as db:
            await db.execute(
                "UPDATE collection_runs SET status='INTERRUPTED' WHERE status='RUNNING'"
            )
            await db.commit()

    async def finish_run(self, run_id: int, status: str, details: str):
        async with self.connect() as db:
            await db.execute(
                "UPDATE collection_runs SET status=?,details=?,ended_at=CURRENT_TIMESTAMP WHERE id=?",
                (status, details, run_id),
            )
            await db.commit()

    async def automatic_run_done(self, local_date: str) -> bool:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                """SELECT 1 FROM collection_runs r JOIN settings s
                   ON s.value=CAST(r.id AS TEXT)
                   WHERE s.key=? AND r.status IN ('SUCCESS','PARTIAL_SUCCESS')""",
                (f"run:automatic:{local_date}",),
            )
            return bool(rows)

    async def due_favorites(self, local_date: str):
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT j.id,j.data FROM favorites f JOIN jobs j ON j.id=f.job_id "
                "WHERE j.status!='CLOSED'"
            )
            due = []
            today = date.fromisoformat(local_date)
            for job_id, data in rows:
                job = Job.model_validate_json(data)
                if not job.deadline:
                    continue
                days = (job.deadline - today).days
                if days not in (3, 1):
                    continue
                recorded = await db.execute_fetchall(
                    "SELECT 1 FROM deadline_reminders WHERE job_id=? AND deadline=? "
                    "AND days_before=?",
                    (job_id, job.deadline.isoformat(), days),
                )
                if not recorded:
                    due.append((job_id, job, days))
            return due

    async def mark_reminder(self, job_id: int, deadline: str, days_before: int):
        async with self.connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO deadline_reminders"
                "(job_id,deadline,days_before,sent_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",
                (job_id, deadline, days_before),
            )
            await db.commit()

    async def evidence_state_counts(self) -> dict[str, int]:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT evidence_state,COUNT(*) FROM jobs GROUP BY evidence_state"
            )
            return dict(rows)

    async def applied_job_ids(self) -> set[int]:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT job_id FROM applications WHERE status IN "
                "('APPLIED','INTERVIEW','OFFER','NOT_INTERESTED')"
            )
            return {row[0] for row in rows}

    async def backup(self, target):
        destination = Path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        async with self.connect() as source:
            target_db = sqlite3.connect(destination)
            try:
                await source.backup(target_db)
            finally:
                target_db.close()
