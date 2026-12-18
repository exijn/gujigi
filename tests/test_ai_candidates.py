import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gujigi.ai_candidates import (
    ReevaluationCollector,
    SearchEvidenceCollector,
    VerifiedCandidateCollector,
    board_identity,
    candidate_url,
    canonical_url,
    search_evidence_job,
)
from gujigi.bot import GujigiBot
from gujigi.codex_worker import Candidate
from gujigi.collection import Summary, collect_once
from gujigi.database import Store, official_career_evidence_url
from gujigi.models import Category, EvidenceState, Grade, Job
from gujigi.schedule import KST


def test_search_evidence_job_carries_salary_and_synthesizes_career_text():
    """V2.3 Phase 1 [P0]: Candidate.salary must reach Job.salary (previously Candidate had
    no salary field at all), and a known min_years_experience must not leave career_text
    empty -- the field.label fallback otherwise shows "확인 불가" for a value Codex actually
    reported."""
    candidate = Candidate(
        company="Example",
        title="Backend Engineer",
        url="https://careers.example.com/jobs/1",
        min_years_experience=3,
        salary="연 5,000만원 ~ 6,000만원",
        responsibilities="API 설계 및 운영",
    )
    job = search_evidence_job(str(candidate.url), candidate, datetime.now(UTC))
    assert job is not None
    assert job.salary == "연 5,000만원 ~ 6,000만원"
    assert job.career_text == "3년 이상"
    # Candidate.responsibilities is populated from a dedicated "주요 업무 요약" prompt field,
    # not a generic company-description fallback, so it is genuinely role-specific.
    assert job.responsibilities_are_role_specific is True


def test_search_evidence_job_leaves_career_text_none_without_min_years():
    candidate = Candidate(
        company="Example",
        title="Backend Engineer",
        url="https://careers.example.com/jobs/2",
    )
    job = search_evidence_job(str(candidate.url), candidate, datetime.now(UTC))
    assert job is not None
    assert job.career_text is None
    assert job.salary is None
    assert job.responsibilities_are_role_specific is False


def test_candidate_url_canonicalization():
    assert (
        canonical_url("https://job-boards.greenhouse.io/example/jobs/1?tracking=x")
        == "https://job-boards.greenhouse.io/example/jobs/1"
    )
    with pytest.raises(ValueError):
        canonical_url("http://job-boards.greenhouse.io/example/jobs/1")
    with pytest.raises(ValueError):
        canonical_url("https://user:pass@job-boards.greenhouse.io/example/jobs/1")
    with pytest.raises(ValueError):
        canonical_url("https://localhost/jobs/1")
    assert candidate_url("https://careers.example.com/jobs/1?tracking=x") == (
        "https://careers.example.com/jobs/1?tracking=x"
    )
    with pytest.raises(ValueError):
        candidate_url("https://127.0.0.1/jobs/1")
    assert candidate_url("https://apply.workable.com/lunit/j/ABC1234567/?source=search") == (
        "https://apply.workable.com/j/ABC1234567"
    )
    assert (
        candidate_url(
            "https://www.saramin.co.kr/zf_user/jobs/relay/view?rec_idx=55691649&searchword=java"
        )
        == "https://m.saramin.co.kr/job-search/view?rec_idx=55691649"
    )
    assert candidate_url("https://m.saramin.co.kr/job-search/view?rec_idx=55691649") == (
        "https://m.saramin.co.kr/job-search/view?rec_idx=55691649"
    )
    assert candidate_url("https://m.jobkorea.co.kr/Recruit/GI_Read/50485603?sc=640") == (
        "https://www.jobkorea.co.kr/Recruit/GI_Read/50485603"
    )
    assert (
        candidate_url("https://recruit.kakaobank.com/jobs/274032?recruitClassNames=Engineering")
        == "https://recruit.kakaobank.com/jobs/274032"
    )
    assert candidate_url("https://careers.example.com/jobs/1?tracking=x") == (
        "https://careers.example.com/jobs/1?tracking=x"
    )
    assert board_identity("https://apply.workable.com/lunit/j/ABC1234567/") == ("workable", "lunit")


@pytest.mark.asyncio
async def test_platform_candidate_deduplication_and_legacy_migration(tmp_path):
    store = Store(tmp_path / "platform-candidates.db")
    await store.initialize()
    first = "https://www.saramin.co.kr/zf_user/jobs/relay/view?rec_idx=55691649&searchword=java"
    second = "https://m.saramin.co.kr/job-search/view?rec_idx=55691649"
    assert await store.queue_candidate(first, "Example", "Backend", "saramin") == "PENDING"
    assert await store.queue_candidate(second, "Example", "Backend", "saramin") == "PENDING"
    assert await store.candidate_pending_count() == 1
    async with store.connect() as db:
        await db.execute("DELETE FROM schema_migrations WHERE version IN (12,13)")
        await db.execute("UPDATE candidate_queue SET url=?", (first,))
        await db.execute(
            "INSERT INTO candidate_queue(url,company,title,source_name,status,location_region) "
            "VALUES(?,?,?,?,'REJECTED','GWANGJU_JEONNAM')",
            (second, "Example", "Backend", "saramin"),
        )
        await db.commit()
    await store.initialize()
    async with store.connect() as db:
        rows = await db.execute_fetchall("SELECT url,status,location_region FROM candidate_queue")
        assert [tuple(row) for row in rows] == [(second, "REJECTED", "GWANGJU_JEONNAM")]
    assert await store.queue_candidate(first, "Example", "Backend", "saramin") == "REJECTED"


@pytest.mark.asyncio
async def test_kakaobank_candidate_migration_merges_filtered_urls(tmp_path):
    store = Store(tmp_path / "corporate-candidates.db")
    await store.initialize()
    canonical = "https://recruit.kakaobank.com/jobs/274032"
    filtered = canonical + "?recruitClassNames=Engineering"
    async with store.connect() as db:
        await db.execute("DELETE FROM schema_migrations WHERE version=13")
        await db.execute(
            "INSERT INTO candidate_queue(url,company,title,source_name,status,location_region) "
            "VALUES(?,?,?,?,'PENDING','UNKNOWN')",
            (filtered, "KakaoBank", "Backend", "corporate:kakaobank"),
        )
        await db.execute(
            "INSERT INTO candidate_queue(url,company,title,source_name,status,location_region) "
            "VALUES(?,?,?,?,'REJECTED','GYEONGGI_INCHEON')",
            (canonical, "KakaoBank", "Backend", "corporate:kakaobank"),
        )
        await db.commit()
    await store.initialize()
    async with store.connect() as db:
        rows = await db.execute_fetchall("SELECT url,status,location_region FROM candidate_queue")
        assert [tuple(row) for row in rows] == [(canonical, "REJECTED", "GYEONGGI_INCHEON")]
    assert (
        await store.queue_candidate(filtered, "KakaoBank", "Backend", "corporate:kakaobank")
        == "REJECTED"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/lever/postings-api",
        "https://jobs.lever.co/company",
        "https://127.0.0.1/careers",
        "https://user@example.com/careers",
        "http://example.com/careers",
        "https://example.com:8443/careers",
    ],
)
def test_board_approval_requires_corporate_career_evidence(url):
    with pytest.raises(ValueError):
        official_career_evidence_url(url)
    assert official_career_evidence_url("https://channel.io/kr/careers") == (
        "https://channel.io/kr/careers"
    )


@pytest.mark.asyncio
async def test_pending_candidate_region_requires_evidence_and_deduplicates(tmp_path):
    store = Store(tmp_path / "candidates.db")
    await store.initialize()
    url = "https://example.com/jobs/1"
    assert (
        await store.queue_candidate(url, "Example", "Developer", "candidate:example.com")
        == "PENDING"
    )
    assert (
        await store.queue_candidate(
            url, "Example", "Developer", "candidate:example.com", region="GWANGJU_JEONNAM"
        )
        == "PENDING"
    )
    assert await store.candidate_pending_count() == 1
    assert await store.pending_candidate_regions() == {"GWANGJU_JEONNAM": 1}
    with pytest.raises(ValueError):
        await store.queue_candidate(url, "Example", "Developer", None, region="OVERSEAS")


@pytest.mark.asyncio
async def test_ai_candidate_requires_approved_original_board():
    approved = Job(
        company="Example",
        title="Junior Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/1",
        source="greenhouse:example",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )

    class Board:
        name = "greenhouse"
        errors = ()

        async def collect(self):
            return [approved]

    candidates = [
        Candidate(
            company="Invented name",
            title="Invented title",
            url="https://job-boards.greenhouse.io/example/jobs/1?source=ai",
        ),
        Candidate(
            company="Fabricated",
            title="Backend",
            url="https://job-boards.greenhouse.io/example/jobs/999",
        ),
    ]
    collector = VerifiedCandidateCollector(candidates, [Board()])
    assert await collector.collect() == [approved]
    assert len(collector.errors) == 1
    assert collector.pending_discoveries == {"greenhouse:example": 1}


@pytest.mark.asyncio
async def test_search_evidence_collector_delivers_leftover_candidate(tmp_path):
    """The core discovery-to-delivery fix: a non-ATS-matched Codex lead is no longer
    stuck in candidate_queue forever -- it becomes a clearly-labelled SEARCH_EVIDENCE_ONLY
    job instead."""
    store = Store(tmp_path / "search-evidence.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="Pilsang",
            title="Backend Developer",
            url="https://careers.pilsang.example/jobs/42",
            location="Seoul",
            employment_type="정규직",
            technologies=["Spring Boot", "Kotlin"],
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.discovered == 1  # not 2: must not be double-counted across both collectors
    assert summary.search_evidence_only == 1
    assert summary.verified == 0
    assert summary.created == 1
    assert summary.source_metrics == {
        "codex-search:corporate:careers.pilsang.example": {
            "discovered": 1,
            "search_evidence_only": 1,
            "eligible": 1,
        }
    }
    jobs, _ = await store.counts()
    assert jobs == 1
    saved = await store.job(1)
    assert saved.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY
    assert saved.original_verified is False
    assert saved.recommendation_grade in {Grade.S, Grade.A, Grade.B, Grade.C}
    assert await store.candidate_pending_count() == 0
    # Candidate lifecycle: STORED (persisted), not DELIVERED (not yet actually sent).
    stored_row = await store.pending_candidates(10)
    assert stored_row == []  # already resolved, no longer PENDING
    async with store.connect() as db:
        rows = await db.execute_fetchall("SELECT status FROM candidate_queue")
    assert rows == [("STORED",)]


@pytest.mark.asyncio
async def test_cross_platform_duplicate_note_attaches_without_merging_either_job(tmp_path):
    """Phase 4 (V2.1): two SEARCH_EVIDENCE_ONLY candidates from different platforms, same
    company, highly similar title -- both must still be stored and deliverable (no silent
    merge/suppression); the second gets an advisory note pointing at the first."""
    store = Store(tmp_path / "cross-platform-duplicate.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="타이드플로",
            title="JAVA/JSP 백엔드 개발자",
            url="https://m.saramin.co.kr/job-search/view?rec_idx=1",
        ),
        Candidate(
            company="타이드플로",
            title="JAVA/JSP 백엔드 개발자 (광주)",
            url="https://zighang.com/recruitment/aaaa-bbbb",
        ),
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 2  # neither posting was merged away or suppressed
    first = await store.job(1)
    second = await store.job(2)
    assert not any("자동 병합하지 않음" in note for note in first.unresolved)
    assert any("자동 병합하지 않음" in note for note in second.unresolved)
    assert any("#1" in note for note in second.unresolved)


@pytest.mark.asyncio
async def test_search_evidence_collector_grades_degree_mismatch_without_dropping_it(tmp_path):
    store = Store(tmp_path / "search-evidence-mismatch.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="Pilsang",
            title="Backend Developer",
            url="https://careers.pilsang.example/jobs/43",
            location="Seoul",
            employment_type="정규직",
            education_requirement="Bachelor's degree required",
            technologies=["Java"],
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 1
    saved = await store.job(1)
    assert saved.recommendation_grade != Grade.EXCLUDED
    assert any("학위" in mismatch for mismatch in saved.mismatches)


@pytest.mark.asyncio
async def test_search_evidence_collector_never_delivers_wanted_leads(tmp_path):
    store = Store(tmp_path / "search-evidence-wanted.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="Example",
            title="Backend Developer",
            url="https://www.wanted.co.kr/wd/12345",
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 0
    jobs, _ = await store.counts()
    assert jobs == 0
    assert await store.candidate_pending_count() == 1


@pytest.mark.asyncio
async def test_disqualified_search_evidence_candidate_is_marked_rejected_not_stuck_pending(
    tmp_path,
):
    """Regression for a real production bug (docs/v2.1-baseline-2026-12-17.md): a
    SEARCH_EVIDENCE_ONLY job built from a queued candidate that later fails the
    non_it_role check must have its candidate_queue row updated to REJECTED with the
    real reason -- not left stuck PENDING forever with the stale "source policy
    unconfirmed" placeholder, which caused it to be reprocessed on every future run."""
    store = Store(tmp_path / "stuck-pending.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="TestCo",
            title="Front-end Engineer",
            url="https://careers.testco.example/jobs/9",
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 0
    assert summary.rejection_reasons.get("비IT 직무") == 1
    jobs, _ = await store.counts()
    assert jobs == 0
    async with store.connect() as db:
        rows = await db.execute_fetchall("SELECT status, reason FROM candidate_queue")
    assert rows == [("REJECTED", "비IT 직무")]
    assert await store.candidate_pending_count() == 0


@pytest.mark.asyncio
async def test_search_evidence_collector_does_not_redeliver_owner_rejected_candidate(tmp_path):
    store = Store(tmp_path / "search-evidence-rejected.db")
    await store.initialize()
    url = "https://careers.pilsang.example/jobs/44"
    assert await store.queue_candidate(
        url, "Pilsang", "Backend Developer", "candidate:careers.pilsang.example"
    ) == ("PENDING")
    pending_id = (await store.pending_candidates())[0][0]
    assert await store.reject_candidate(pending_id, "owner declined")
    candidates = [Candidate(company="Pilsang", title="Backend Developer", url=url)]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 0
    jobs, _ = await store.counts()
    assert jobs == 0


@pytest.mark.asyncio
async def test_search_evidence_never_downgrades_a_verified_original_job(tmp_path):
    """A transient approved-board miss on rediscovery must not overwrite the stronger record."""
    store = Store(tmp_path / "no-downgrade.db")
    await store.initialize()
    verified = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/77",
        source="greenhouse:example",
        category=Category.BACKEND,
        location="Seoul",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    await store.save(verified)

    candidates = [
        Candidate(
            company="Example",
            title="Backend Engineer",
            url="https://job-boards.greenhouse.io/example/jobs/77",
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 0
    saved = await store.job(1)
    assert saved.evidence_state == EvidenceState.VERIFIED_ORIGINAL
    assert saved.location == "Seoul"


@pytest.mark.asyncio
async def test_closed_verified_job_is_never_reopened_by_a_later_search_evidence_rediscovery(
    tmp_path,
):
    """Phase 3 (V2.1): a posting a strong authoritative source already marked CLOSED must
    stay closed (and not be re-recommended) even if Codex rediscovers the same URL later
    via web search -- Codex never reports open/closed status, so a rediscovery always
    looks like status=UNKNOWN, and weaker evidence must not resurrect a stronger record."""
    store = Store(tmp_path / "closed-not-resurrected.db")
    await store.initialize()
    closed = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/91",
        source="greenhouse:example",
        category=Category.BACKEND,
        status="CLOSED",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    await store.save(closed)

    candidates = [
        Candidate(
            company="Example",
            title="Backend Engineer",
            url="https://job-boards.greenhouse.io/example/jobs/91",
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 0
    saved = await store.job(1)
    assert saved.status == "CLOSED"
    assert saved.evidence_state == EvidenceState.VERIFIED_ORIGINAL
    sent, _ = await store.counts()
    assert sent == 1  # still exactly the one original job, not a resurrected duplicate


@pytest.mark.asyncio
async def test_stale_search_evidence_job_ids_only_returns_old_sent_search_evidence_jobs(tmp_path):
    """Store-level query backing the Discord staleness warning (discord_ui.posting_embed):
    only SEARCH_EVIDENCE_ONLY jobs that were actually sent and are past the threshold."""
    from datetime import timedelta

    store = Store(tmp_path / "stale-evidence.db")
    await store.initialize()
    old_search_evidence = Job(
        company="Old",
        title="Backend Engineer",
        url="https://careers.old.example/jobs/1",
        source="codex-search:corporate:careers.old.example",
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=20),
    )
    fresh_search_evidence = Job(
        company="Fresh",
        title="Backend Engineer",
        url="https://careers.fresh.example/jobs/1",
        source="codex-search:corporate:careers.fresh.example",
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=1),
    )
    old_unsent = Job(
        company="Unsent",
        title="Backend Engineer",
        url="https://careers.unsent.example/jobs/1",
        source="codex-search:corporate:careers.unsent.example",
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=20),
    )
    old_original = Job(
        company="Verified",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/verified/jobs/1",
        source="greenhouse:verified",
        original_verified=True,
        verified_at=datetime.now(UTC) - timedelta(days=20),
    )
    for job in (old_search_evidence, fresh_search_evidence, old_unsent, old_original):
        await store.save(job)
    old_id, fresh_id = 1, 2  # save() assigns IDs in insertion order for new URLs
    async with store.connect() as db:
        await db.execute(
            "UPDATE job_messages SET state='SENT' WHERE job_id IN (?,?)", (old_id, fresh_id)
        )
        await db.commit()
    assert await store.stale_search_evidence_job_ids(14) == [old_id]


@pytest.mark.asyncio
async def test_stale_notice_is_only_sent_once_per_job(tmp_path):
    """V2.2 Phase 7: once a staleness warning has been shown, the same job must not
    reappear in stale_search_evidence_job_ids on every later call -- otherwise its
    Discord message would be re-edited every single collection cycle forever."""
    from datetime import timedelta

    store = Store(tmp_path / "stale-notice-once.db")
    await store.initialize()
    old = Job(
        company="Old",
        title="Backend Engineer",
        url="https://careers.old.example/jobs/1",
        source="codex-search:corporate:careers.old.example",
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=20),
    )
    await store.save(old)
    async with store.connect() as db:
        await db.execute("UPDATE job_messages SET state='SENT' WHERE job_id=1")
        await db.commit()
    assert await store.stale_search_evidence_job_ids(14) == [1]
    await store.mark_stale_notice_sent([1])
    assert await store.stale_search_evidence_job_ids(14) == []


@pytest.mark.asyncio
async def test_feedback_technology_signals_separates_positive_and_negative(tmp_path):
    """Store-level query backing Phase 7 personalization (feedback.py): favorited or
    applied/interview/offer jobs are "positive", explicitly not-interested jobs are
    "negative", and a job with no feedback at all contributes nothing."""
    store = Store(tmp_path / "feedback-signals.db")
    await store.initialize()
    favorited = Job(
        company="A",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/a/jobs/1",
        source="greenhouse:a",
        original_verified=True,
        verified_at=datetime.now(UTC),
        technologies=["Java"],
    )
    applied = Job(
        company="B",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/b/jobs/1",
        source="greenhouse:b",
        original_verified=True,
        verified_at=datetime.now(UTC),
        technologies=["Kotlin"],
    )
    not_interested = Job(
        company="C",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/c/jobs/1",
        source="greenhouse:c",
        original_verified=True,
        verified_at=datetime.now(UTC),
        technologies=["Python"],
    )
    no_feedback = Job(
        company="D",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/d/jobs/1",
        source="greenhouse:d",
        original_verified=True,
        verified_at=datetime.now(UTC),
        technologies=["Go"],
    )
    for job in (favorited, applied, not_interested, no_feedback):
        await store.save(job)
    await store.favorite(1, True)
    await store.set_application_status(2, "APPLIED")
    await store.set_application_status(3, "NOT_INTERESTED")
    signals = await store.feedback_technology_signals()
    assert (["Java"], "positive") in signals
    assert (["Kotlin"], "positive") in signals
    assert (["Python"], "negative") in signals
    assert not any(technologies == ["Go"] for technologies, _ in signals)


@pytest.mark.asyncio
async def test_personalization_note_reaches_the_saved_job_from_real_feedback_history(tmp_path):
    """End-to-end: enough real favorite/application history for a technology makes
    collect_once attach an explainable, bounded personalization note -- never changing
    the grade itself."""
    store = Store(tmp_path / "personalization-e2e.db")
    await store.initialize()
    for index in range(3):
        liked = Job(
            company=f"Liked{index}",
            title="Backend Engineer",
            url=f"https://job-boards.greenhouse.io/liked{index}/jobs/1",
            source=f"greenhouse:liked{index}",
            original_verified=True,
            verified_at=datetime.now(UTC),
            technologies=["Java"],
        )
        await store.save(liked)
        await store.favorite(index + 1, True)

    candidates = [
        Candidate(
            company="NewCo",
            title="Backend Developer",
            url="https://careers.newco.example/jobs/1",
            technologies=["Java"],
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    summary = await collect_once(store, [evidence_collector, search_collector])
    assert summary.created == 1
    new_job = await store.job(4)
    assert new_job.personalization_note is not None
    assert "Java" in new_job.personalization_note
    # personalization_note is computed by collection.py entirely outside
    # assess_qualification, which never reads it -- so it structurally cannot affect the
    # grade. This just confirms the normal grading pipeline still ran end-to-end.
    assert new_job.recommendation_grade != Grade.EXCLUDED


@pytest.mark.asyncio
async def test_weak_evidence_cannot_close_a_strongly_verified_job(tmp_path):
    """Only equally-or-more-strongly-verified evidence may mark a posting CLOSED."""
    store = Store(tmp_path / "no-weak-close.db")
    await store.initialize()
    verified = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/88",
        source="greenhouse:example",
        category=Category.BACKEND,
        status="OPEN",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    await store.save(verified)
    weak_closed_claim = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/88",
        source="codex-search:corporate:example.com",
        category=Category.BACKEND,
        status="CLOSED",
        evidence_state="SEARCH_EVIDENCE_ONLY",
        verified_at=datetime.now(UTC),
    )

    class WeakCollector:
        name = "codex_search_evidence"
        errors = ()

        async def collect(self):
            return [weak_closed_claim]

    summary = await collect_once(store, [WeakCollector()])
    assert summary.closed == 0
    saved = await store.job(1)
    assert saved.status == "OPEN"
    assert saved.evidence_state == EvidenceState.VERIFIED_ORIGINAL


@pytest.mark.asyncio
async def test_reevaluation_collector_sweeps_old_stuck_pending_candidates(tmp_path):
    """Phase A.7.1: existing pending candidates are reevaluated under the new policy."""
    store = Store(tmp_path / "reevaluate.db")
    await store.initialize()
    stuck_url = "https://postype.ninehire.site/job_posting/abcd1234"
    assert (
        await store.queue_candidate(
            stuck_url, "포스타입", "[신입/경력] 백엔드 엔지니어", "corporate"
        )
        == "PENDING"
    )
    wanted_url = "https://www.wanted.co.kr/wd/99999"
    assert await store.queue_candidate(wanted_url, "Example", "Backend", "corporate") == "PENDING"
    rows = await store.pending_candidates(limit=10)
    collector = ReevaluationCollector(rows, store)
    summary = await collect_once(store, [collector])
    assert summary.search_evidence_only == 1
    assert summary.created == 1
    jobs, _ = await store.counts()
    assert jobs == 1
    saved = await store.job(1)
    assert saved.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY
    assert saved.company == "포스타입"
    assert await store.candidate_pending_count() == 1  # the Wanted row stays pending, undelivered


@pytest.mark.asyncio
async def test_ai_verified_candidates_survive_later_board_timeout():
    approved = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/2",
        source="greenhouse:example",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )

    class Ready:
        name = "greenhouse"
        errors = ()

        async def collect(self):
            return [approved]

    class Stalled:
        name = "lever"
        errors = ()

        async def collect(self):
            await asyncio.sleep(10)

    collector = VerifiedCandidateCollector(
        [Candidate(company="Example", title="Backend Engineer", url=approved.url)],
        [Ready(), Stalled()],
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(collector.collect(), 0.01)
    assert collector.partial_jobs == [approved]


@pytest.mark.asyncio
async def test_ai_collector_clears_previous_run_errors():
    posting = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/3",
        source="greenhouse:example",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )

    class Flaky:
        name = "greenhouse"
        errors = ()
        attempts = 0

        async def collect(self):
            self.attempts += 1
            if self.attempts == 1:
                raise TimeoutError
            return [posting]

    collector = VerifiedCandidateCollector(
        [Candidate(company="Example", title="Backend Engineer", url=posting.url)],
        [Flaky()],
    )
    assert await collector.collect() == []
    assert collector.errors
    assert await collector.collect() == [posting]
    assert collector.errors == []


@pytest.mark.asyncio
async def test_ai_daily_passes_are_bounded(monkeypatch, tmp_path):
    calls = []

    async def fake_submit(_spool, *, expanded, deep, keywords, **_kwargs):
        calls.append(expanded)
        return SimpleNamespace(status="SUCCESS", candidates=[])

    monkeypatch.setattr("gujigi.bot.submit", fake_submit)
    monkeypatch.setattr("gujigi.bot.worker_health", lambda _spool: "READY")
    store = Store(tmp_path / "ai.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, None, codex_spool=Path(tmp_path))
    try:
        summary = Summary()
        await bot._ai_passes(summary, [])
        assert calls == [False, True]
        assert summary.collector_status["codex_baseline"] == "SUCCESS"
        assert summary.collector_status["codex_expanded"] == "SUCCESS"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_codex_daily_claim_survives_restart_and_source_only_skips(monkeypatch, tmp_path):
    calls = []

    async def fake_submit(_spool, *, expanded, deep, keywords, **_kwargs):
        calls.append(expanded)
        return SimpleNamespace(status="SUCCESS", candidates=[])

    monkeypatch.setattr("gujigi.bot.submit", fake_submit)
    monkeypatch.setattr("gujigi.bot.worker_health", lambda _spool: "READY")
    store = Store(tmp_path / "claims.db")
    await store.initialize()
    for _ in range(2):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot._ai_passes(summary, [])
            assert summary.collector_status["codex_baseline"] == "SUCCESS"
        finally:
            await bot.close()
    assert calls == [False, True]
    bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
    try:
        await bot._ai_passes(Summary(), [], source="greenhouse")
    finally:
        await bot.close()
    assert calls == [False, True]


@pytest.mark.asyncio
async def test_codex_auth_failure_is_persisted_without_retry(monkeypatch, tmp_path):
    monkeypatch.setattr("gujigi.bot.worker_health", lambda _spool: "AUTH_REQUIRED")
    store = Store(tmp_path / "auth.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
    try:
        first = Summary()
        await bot._ai_passes(first, [])
        second = Summary()
        await bot._ai_passes(second, [])
        assert first.collector_status["codex_baseline"] == "AUTH_REQUIRED"
        assert second.collector_status["codex_baseline"] == "AUTH_REQUIRED"
        assert await store.latest_codex_runs()
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_codex_timeout_allows_one_conditional_expanded_pass(monkeypatch, tmp_path):
    calls = []

    async def fake_submit(_spool, *, expanded, deep, keywords, **_kwargs):
        calls.append(expanded)
        return SimpleNamespace(status="SUCCESS", candidates=[])

    monkeypatch.setattr("gujigi.bot.submit", fake_submit)
    monkeypatch.setattr("gujigi.bot.worker_health", lambda _spool: "READY")
    store = Store(tmp_path / "timeout.db")
    await store.initialize()
    day = datetime.now(KST).date().isoformat()
    assert await store.claim_codex_run(day, "baseline", "backfill", False)
    await store.finish_codex_run(day, "baseline", "TIMEOUT", "[]", 150.0, "TIMEOUT")
    bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
    try:
        summary = Summary()
        await bot._ai_passes(summary, [], trigger="backfill")
        assert calls == [True]
        assert summary.collector_status["codex_baseline"] == "TIMEOUT"
        assert summary.collector_status["codex_expanded"] == "SUCCESS"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_new_board_candidate_is_persisted_and_requires_approval(tmp_path):
    store = Store(tmp_path / "queue.db")
    await store.initialize()
    await store.register_source("lever", "https://github.com/lever/postings-api")
    url = "https://jobs.lever.co/newcompany/12345678-1234-1234-1234-123456789abc"
    candidate = Candidate(company="New Company", title="Junior Backend", url=url)
    collector = VerifiedCandidateCollector([candidate], [], store)
    assert await collector.collect() == []
    assert board_identity(url) == ("lever", "newcompany")
    assert (await store.pending_candidates())[0][3] == url
    assert (await store.pending_candidates())[0][5] == "approved original board match unavailable"
    assert (
        "lever:newcompany",
        "DOCUMENTED_PUBLIC_API",
        0,
        "PENDING",
        "https://github.com/lever/postings-api",
    ) in await store.source_details()
    assert not await store.set_source_enabled("lever:newcompany", True)
    assert not await store.source_deliverable("lever:newcompany")
    assert await store.approve_board("lever:newcompany", "https://newcompany.example/careers")
    assert await store.set_source_enabled("lever:newcompany", True)
    assert await store.source_deliverable("lever:newcompany")
    assert await store.set_source_enabled("lever", False)
    assert not await store.source_deliverable("lever:newcompany")
    assert await store.set_source_enabled("lever", True)
    assert await store.source_deliverable("lever:newcompany")
    assert not await store.source_deliverable("lever:unapproved")
    assert ("lever:newcompany", "newcompany", 1) in await store.board_rows()
    await store.set_candidate_status(url, "VERIFIED", "original API match")
    assert await store.pending_candidates() == []


@pytest.mark.asyncio
async def test_corporate_page_discovery_remains_pending_without_fetch(tmp_path):
    store = Store(tmp_path / "corporate.db")
    await store.initialize()
    candidate = Candidate(
        company="Example", title="Backend Engineer", url="https://careers.example.com/jobs/1"
    )
    collector = VerifiedCandidateCollector([candidate], [], store)
    assert await collector.collect() == []
    assert (await store.pending_candidates())[0][3] == str(candidate.url)
    assert (await store.pending_candidates())[0][4] == "candidate:careers.example.com"
    assert (await store.pending_candidates())[0][5] == "source policy unconfirmed"


@pytest.mark.asyncio
async def test_owner_rejected_candidate_stays_excluded_from_ai_and_ordinary_collection(tmp_path):
    store = Store(tmp_path / "rejected-candidate.db")
    await store.initialize()
    url = "https://jobs.lever.co/example/12345678-1234-1234-1234-123456789abc"
    candidate = Candidate(company="Example", title="Junior Backend", url=url)
    pending = VerifiedCandidateCollector([candidate], [], store)
    assert await pending.collect() == []
    candidate_id = (await store.pending_candidates())[0][0]
    assert await store.reject_candidate(candidate_id, "owner excluded")

    verified_job = Job(
        company="Example",
        title="Junior Backend Engineer",
        url=url,
        source="lever:example",
        external_id="12345678-1234-1234-1234-123456789abc",
        location="Seoul",
        employment_type="Full-time",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    calls = []

    class OriginalCollector:
        name = "lever"

        def __init__(self):
            self.errors = []

        async def collect(self):
            calls.append(1)
            return [verified_job]

    assert (
        await VerifiedCandidateCollector([candidate], [OriginalCollector()], store).collect() == []
    )
    assert calls == []
    result = await collect_once(store, [OriginalCollector()])
    assert calls == [1]
    assert (result.verified, result.created, result.rejected) == (1, 0, 1)
    assert result.rejection_reasons == {"소유자가 거부한 후보": 1}
    assert await store.candidate_rejected(url)
    assert await store.pending_candidates() == []


@pytest.mark.asyncio
async def test_unconverted_ai_candidate_is_queued_but_not_double_counted(tmp_path):
    """Without a follow-up SearchEvidenceCollector, an unmatched AI candidate is not yet a
    Job at all, so it must not be counted as "discovered" here -- it stays queued (visible via
    /candidates) and will be counted exactly once, later, if and when it becomes a Job."""
    store = Store(tmp_path / "pending-metrics.db")
    await store.initialize()
    candidate = Candidate(
        company="Example", title="Junior Backend", url="https://careers.example.com/jobs/1"
    )
    summary = await collect_once(store, [VerifiedCandidateCollector([candidate], [], store)])
    assert (summary.discovered, summary.verified, summary.eligible, summary.created) == (
        0,
        0,
        0,
        0,
    )
    assert summary.candidate_pending == 1
    assert summary.source_metrics == {}
    assert await store.source_statistics() == []


@pytest.mark.asyncio
async def test_workable_candidate_proposes_board_without_approval(tmp_path):
    store = Store(tmp_path / "workable.db")
    await store.initialize()
    candidate = Candidate(
        company="Example",
        title="Backend Engineer",
        url="https://apply.workable.com/example/j/ABC1234567/",
    )
    collector = VerifiedCandidateCollector([candidate], [], store)
    assert await collector.collect() == []
    assert (await store.pending_candidates())[0][3] == "https://apply.workable.com/j/ABC1234567"
    assert await store.pending_board("workable:example") == "example"
    assert not await store.set_source_enabled("workable:example", True)


@pytest.mark.asyncio
async def test_configured_board_is_not_collected_twice(monkeypatch, tmp_path):
    store = Store(tmp_path / "unique-board.db")
    await store.initialize()
    await store.register_source("greenhouse", "https://docs.greenhouse.io/job-board")
    await store.register_configured_board(
        "greenhouse", "example", "https://docs.greenhouse.io/job-board"
    )
    bot = GujigiBot(store, {"Example": "example"}, 42, None)
    from gujigi.bot import DESTINATIONS

    bot.channels_by_name = {name: object() for name in DESTINATIONS.values()}
    bot.channels_by_name["즐겨찾기"] = object()
    captured = []

    async def collect_once(_store, collectors):
        captured.extend(collectors)
        return Summary()

    async def deliver_pending(*_args, **_kwargs):
        return 0, 0, 0

    monkeypatch.setattr("gujigi.bot.collect_once", collect_once)
    monkeypatch.setattr("gujigi.bot.deliver_pending", deliver_pending)
    try:
        await bot._collect_locked(None)
    finally:
        await bot.close()
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_disabled_configured_board_is_skipped_by_daily_collection(monkeypatch, tmp_path):
    store = Store(tmp_path / "disabled-board.db")
    await store.initialize()
    await store.register_source("greenhouse", "https://docs.greenhouse.io/job-board")
    for token in ("enabled", "disabled"):
        await store.register_configured_board(
            "greenhouse", token, "https://docs.greenhouse.io/job-board"
        )
    assert await store.set_source_enabled("greenhouse:disabled", False)
    bot = GujigiBot(store, {"Enabled": "enabled", "Disabled": "disabled"}, 42, None)
    from gujigi.bot import DESTINATIONS

    bot.channels_by_name = {name: object() for name in DESTINATIONS.values()}
    bot.channels_by_name["즐겨찾기"] = object()
    captured = []

    async def fake_collect_once(_store, collectors):
        captured.extend(collectors)
        return Summary()

    async def fake_deliver_pending(*_args, **_kwargs):
        return 0, 0, 0

    monkeypatch.setattr("gujigi.bot.collect_once", fake_collect_once)
    monkeypatch.setattr("gujigi.bot.deliver_pending", fake_deliver_pending)
    try:
        await bot._collect_locked(None)
    finally:
        await bot.close()
    assert len(captured) == 1
    assert captured[0].boards == {"Enabled": "enabled"}


@pytest.mark.asyncio
async def test_dynamic_board_uses_persistent_company_name(monkeypatch, tmp_path):
    store = Store(tmp_path / "dynamic-name.db")
    await store.initialize()
    await store.register_source("lever", "https://github.com/lever/postings-api")
    await store.register_configured_board(
        "lever", "gausslabs", "https://github.com/lever/postings-api", "Gauss Labs"
    )
    bot = GujigiBot(store, {}, 42, None)
    from gujigi.bot import DESTINATIONS

    bot.channels_by_name = {name: object() for name in DESTINATIONS.values()}
    bot.channels_by_name["즐겨찾기"] = object()
    captured = []

    async def fake_collect_once(_store, collectors):
        captured.extend(collectors)
        return Summary()

    async def fake_deliver_pending(*_args, **_kwargs):
        return 0, 0, 0

    monkeypatch.setattr("gujigi.bot.collect_once", fake_collect_once)
    monkeypatch.setattr("gujigi.bot.deliver_pending", fake_deliver_pending)
    try:
        await bot._collect_locked(None)
    finally:
        await bot.close()
    assert len(captured) == 1
    assert captured[0].sites == {"Gauss Labs": "gausslabs"}


@pytest.mark.asyncio
async def test_disabled_source_kind_is_skipped_by_backfill(monkeypatch, tmp_path):
    from gujigi.main import run

    path = tmp_path / "disabled-kind.db"
    store = Store(path)
    await store.initialize()
    await store.register_source("greenhouse", "https://docs.greenhouse.io/job-board")
    assert await store.set_source_enabled("greenhouse", False)

    async def unexpected_collect(_self):
        raise AssertionError("disabled source was collected")

    monkeypatch.setattr("gujigi.collectors.GreenhouseCollector.collect", unexpected_collect)
    result = await run(["backfill", "--database", str(path), "--board", "Example=example"])
    assert result == {}
    assert ("greenhouse:example", "example", 1) in await store.board_rows()
    assert not await store.backfill_done("greenhouse:example")


@pytest.mark.asyncio
async def test_disabled_board_is_not_used_for_ai_verification(monkeypatch, tmp_path):
    store = Store(tmp_path / "disabled-ai-board.db")
    await store.initialize()
    await store.register_source("greenhouse", "https://docs.greenhouse.io/job-board")
    await store.register_configured_board(
        "greenhouse", "example", "https://docs.greenhouse.io/job-board"
    )
    assert await store.set_source_enabled("greenhouse:example", False)
    candidate = Candidate(
        company="Example",
        title="Junior Backend",
        url="https://job-boards.greenhouse.io/example/jobs/1234567",
    )

    async def fake_submit(_spool, *, expanded, keywords, **_kwargs):
        return SimpleNamespace(status="SUCCESS", candidates=[candidate])

    approved = []

    async def fake_collect_once(_store, collectors):
        approved.extend(collectors[0].approved_collectors)
        return Summary()

    monkeypatch.setattr("gujigi.bot.submit", fake_submit)
    monkeypatch.setattr("gujigi.bot.collect_once", fake_collect_once)
    bot = GujigiBot(store, {"Example": "example"}, 42, None, codex_spool=tmp_path)
    try:
        await bot._ai_passes(Summary(), [])
    finally:
        await bot.close()
    assert approved == []


@pytest.mark.asyncio
async def test_source_statistics_survive_reopen(tmp_path):
    path = tmp_path / "metrics.db"
    store = Store(path)
    await store.initialize()
    await store.record_source_statistics(
        {"lever:example": {"discovered": 3, "verified": 2, "eligible": 1}}
    )
    reopened = Store(path)
    await reopened.initialize()
    assert (await reopened.source_statistics())[0] == ("lever:example", 3, 2, 1, 0, 0)


@pytest.mark.asyncio
async def test_board_display_name_survives_reopen_and_requires_verified_board(tmp_path):
    path = tmp_path / "board-name.db"
    store = Store(path)
    await store.initialize()
    await store.propose_board("lever", "pending")
    assert not await store.set_board_display_name("lever:pending", "Unverified")
    await store.register_configured_board(
        "lever", "gausslabs", "https://github.com/lever/postings-api", "Gauss Labs"
    )
    assert (await store.board_labels())["lever:gausslabs"] == "Gauss Labs"
    assert await store.set_board_display_name("lever:gausslabs", "Gauss Labs Korea")
    with pytest.raises(ValueError):
        await store.set_board_display_name("lever:gausslabs", "Bad\nName")
    reopened = Store(path)
    await reopened.initialize()
    assert (await reopened.board_labels())["lever:gausslabs"] == "Gauss Labs Korea"


@pytest.mark.asyncio
async def test_source_details_show_pending_and_approved_evidence(tmp_path):
    store = Store(tmp_path / "sources.db")
    await store.initialize()
    evidence = "https://docs.greenhouse.io/job-board"
    await store.propose_board("greenhouse", "example")
    assert ("greenhouse:example", "DOCUMENTED_PUBLIC_API", 0, "PENDING", evidence) in (
        await store.source_details()
    )
    with pytest.raises(ValueError):
        await store.approve_board("greenhouse:example", evidence)
    official = "https://example.com/careers"
    assert await store.approve_board("greenhouse:example", official)
    assert ("greenhouse:example", "DOCUMENTED_PUBLIC_API", 0, "VERIFIED", official) in (
        await store.source_details()
    )


@pytest.mark.asyncio
async def test_backfill_progress_is_durable(tmp_path):
    path = tmp_path / "backfill.db"
    store = Store(path)
    await store.initialize()
    assert not await store.backfill_done("lever:example")
    await store.mark_backfill_done("lever:example", '{"created": 2}')
    reopened = Store(path)
    await reopened.initialize()
    assert await reopened.backfill_done("lever:example")


@pytest.mark.asyncio
async def test_fresh_research_never_replays_todays_automatic_cache(tmp_path):
    """V1 defect 5.2: an explicit manual research request must perform genuinely new
    discovery, independent of whatever codex_discovery_runs already cached for today."""
    store = Store(tmp_path / "fresh-research.db")
    await store.initialize()
    day = datetime.now(KST).date().isoformat()
    cached_candidate = Candidate(
        company="CachedCo", title="Cached Backend", url="https://careers.cached.example/jobs/1"
    )
    assert await store.claim_codex_run(day, "baseline", "daily", False)
    await store.finish_codex_run(
        day,
        "baseline",
        "SUCCESS",
        json.dumps([cached_candidate.model_dump(mode="json")]),
        10.0,
        "",
    )
    fresh_candidate = Candidate(
        company="FreshCo", title="Fresh Backend", url="https://careers.fresh.example/jobs/1"
    )
    submitted_modes = []

    async def fake_submit(_spool, *, mode, keywords, exclude_companies, timeout, **_kwargs):
        submitted_modes.append(mode)
        return SimpleNamespace(
            status="SUCCESS", candidates=[fresh_candidate], reason="", web_search_events=4
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    # Genuinely invoked Codex again (not a cache hit) -- NORMAL ran a second, adaptive
    # stage because the fake result was 100% concentrated on one platform/company.
    assert submitted_modes == ["NORMAL", "NORMAL"]
    assert summary.collector_status["codex_manual"] == "SUCCESS"
    # V2.2 Phase 2: the same URL reappearing in stage 2 must not double-count as a
    # second discovery in the run-level report counters either (previously it did).
    assert summary.ai_discovered_candidates == 1
    jobs, _ = await store.counts()
    assert jobs == 1  # the second stage's identical URL dedupes against the first
    saved = await store.job(1)
    assert saved.company == "FreshCo"  # the fresh result, not the cached CachedCo
    # Today's automatic cache is untouched by the manual run.
    cached = await store.codex_run(day, "baseline")
    assert cached[0] == "SUCCESS"
    assert "CachedCo" in cached[1]
    runs = await store.latest_manual_research_runs()
    assert len(runs) == 1
    assert runs[0][1] == "NORMAL"
    assert runs[0][2] == "SUCCESS"


def test_platform_concentration_pure_function():
    from gujigi.bot import _platform_concentration

    assert _platform_concentration([]) == (None, 0.0)
    one_platform = [
        Candidate(
            company="A", title="Backend", url="https://www.saramin.co.kr/job-search/view?rec_idx=1"
        ),
        Candidate(
            company="B", title="Backend", url="https://www.saramin.co.kr/job-search/view?rec_idx=2"
        ),
    ]
    assert _platform_concentration(one_platform) == ("saramin", 1.0)
    mixed = [
        Candidate(
            company="A", title="Backend", url="https://www.saramin.co.kr/job-search/view?rec_idx=3"
        ),
        Candidate(company="B", title="Backend", url="https://www.jobkorea.co.kr/Recruit/GI_Read/1"),
        Candidate(company="C", title="Backend", url="https://www.jobkorea.co.kr/Recruit/GI_Read/2"),
    ]
    label, share = _platform_concentration(mixed)
    assert label == "jobkorea"
    assert share == pytest.approx(2 / 3)


@pytest.mark.asyncio
async def test_economy_mode_never_runs_a_follow_up_stage(tmp_path):
    """ECONOMY's budget is too small to justify a second Codex call -- even a
    100%-concentrated result must not trigger a follow-up stage."""
    store = Store(tmp_path / "economy-single-stage.db")
    await store.initialize()
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append({"avoid_platforms": list(avoid_platforms)})
        return SimpleNamespace(
            status="SUCCESS",
            candidates=[
                Candidate(
                    company="A",
                    title="Backend",
                    url="https://www.saramin.co.kr/job-search/view?rec_idx=1",
                )
            ],
            reason="",
            web_search_events=1,
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="ECONOMY", requested_by=99)
        finally:
            await bot.close()
    assert len(calls) == 1
    assert "wanted" in calls[0]["avoid_platforms"]  # Phase 1: always avoided, every mode


@pytest.mark.asyncio
async def test_normal_mode_follow_up_stage_avoids_the_dominant_platform(tmp_path):
    """NORMAL gets one follow-up stage when the first stage was heavily concentrated on
    one platform -- the follow-up must explicitly ask Codex to avoid that platform."""
    store = Store(tmp_path / "normal-follow-up.db")
    await store.initialize()
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append({"avoid_platforms": list(avoid_platforms)})
        return SimpleNamespace(
            status="SUCCESS",
            candidates=[
                Candidate(
                    company=f"Saramin{len(calls)}",
                    title="Backend",
                    url=f"https://www.saramin.co.kr/job-search/view?rec_idx={len(calls)}",
                )
            ],
            reason="",
            web_search_events=1,
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    assert len(calls) == 2
    assert "wanted" in calls[0]["avoid_platforms"]
    assert "saramin" in calls[1]["avoid_platforms"]  # follow-up reacts to stage 1's result


@pytest.mark.asyncio
async def test_company_concentration_also_triggers_a_follow_up_stage(tmp_path):
    """V2.2 Phase 3: a stage dominated by one company across *different* platforms is
    also worth a follow-up -- not just platform concentration."""
    store = Store(tmp_path / "company-concentration.db")
    await store.initialize()
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append(list(exclude_companies))
        if len(calls) == 1:
            candidates = [
                Candidate(
                    company="SameCo",
                    title="Backend",
                    url="https://www.saramin.co.kr/job-search/view?rec_idx=1",
                ),
                Candidate(
                    company="SameCo", title="DevOps", url="https://zighang.com/recruitment/aaa"
                ),
            ]
        else:
            candidates = [
                Candidate(
                    company="OtherCo",
                    title="Backend",
                    url="https://www.jobkorea.co.kr/Recruit/GI_Read/9",
                )
            ]
        return SimpleNamespace(
            status="SUCCESS", candidates=candidates, reason="", web_search_events=1
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    assert len(calls) == 2  # two different platforms, one dominant company -> follow-up
    assert "SameCo" in calls[1]


@pytest.mark.asyncio
async def test_run_wide_wall_clock_budget_stops_a_would_be_follow_up_stage(monkeypatch, tmp_path):
    """V2.2 Phase 3: even a heavily concentrated stage must not trigger a follow-up once
    the run-wide wall-clock budget (all stages combined) is already exhausted."""
    monkeypatch.setattr(
        "gujigi.bot.RUN_WALL_CLOCK_BUDGET_SECONDS",
        {"ECONOMY": 210, "NORMAL": 0.0, "DEEP": 1350},
    )
    store = Store(tmp_path / "wall-clock-budget.db")
    await store.initialize()
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append(mode)
        return SimpleNamespace(
            status="SUCCESS",
            candidates=[
                Candidate(
                    company="SameCo",
                    title="Backend",
                    url="https://www.saramin.co.kr/job-search/view?rec_idx=1",
                )
            ],
            reason="",
            web_search_events=1,
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    # Heavily concentrated (single company, single platform) would normally trigger a
    # follow-up, but the run-wide budget was already exhausted before stage 1 even ran.
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_follow_up_stage_stops_immediately_on_an_empty_result(tmp_path):
    """Diminishing returns: a stage that found nothing gives the loop nothing to react
    to, so a DEEP run must not burn its remaining budget on blind repeat calls."""
    store = Store(tmp_path / "deep-empty-stage.db")
    await store.initialize()
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append(mode)
        return SimpleNamespace(status="SUCCESS", candidates=[], reason="", web_search_events=0)

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="DEEP", requested_by=99)
        finally:
            await bot.close()
    assert calls == ["DEEP"]


def test_classify_research_outcome_pure_function():
    from gujigi.bot import _classify_research_outcome

    # Single successful stage: unchanged plain SUCCESS with that stage's own reason.
    assert _classify_research_outcome(["SUCCESS"], [""], 1) == ("SUCCESS", "")
    # Two clean stages: SUCCESS with the "adaptive multi-stage" note.
    status, reason = _classify_research_outcome(["SUCCESS", "SUCCESS"], ["", ""], 2)
    assert status == "SUCCESS"
    assert "2단계" in reason
    # First stage fails outright (no earlier success to preserve): reported as-is.
    assert _classify_research_outcome(["TIMEOUT"], ["timed out"], 0) == (
        "TIMEOUT",
        "timed out",
    )
    # V2.2 Phase 2 fix: a successful first stage followed by a failed second stage must
    # be PARTIAL_SUCCESS, with the second stage's own failure reason preserved -- not a
    # bare SUCCESS that silently drops what happened on the later stage.
    status, reason = _classify_research_outcome(["SUCCESS", "FAILED"], ["", "connection reset"], 1)
    assert status == "PARTIAL_SUCCESS"
    assert "connection reset" in reason
    assert "1단계 성공" in reason
    # A timeout-salvage stage (PARTIAL_SUCCESS) as the only/last stage stays
    # PARTIAL_SUCCESS, preserving its own salvage reason.
    status, reason = _classify_research_outcome(["PARTIAL_SUCCESS"], ["salvaged 3"], 1)
    assert status == "PARTIAL_SUCCESS"
    assert reason == "salvaged 3"


@pytest.mark.asyncio
async def test_a_later_stage_failure_after_an_earlier_success_is_partial_not_hidden(
    tmp_path,
):
    """Integration version of the same V2.2 Phase 2 fix: drive it through
    fresh_research end-to-end, not just the pure classifier."""
    store = Store(tmp_path / "partial-after-success.db")
    await store.initialize()
    concentrated_candidate = Candidate(
        company="Saramin1",
        title="Backend",
        url="https://www.saramin.co.kr/job-search/view?rec_idx=1",
    )
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append(mode)
        if len(calls) == 1:
            return SimpleNamespace(
                status="SUCCESS",
                candidates=[concentrated_candidate],
                reason="",
                web_search_events=1,
            )
        return SimpleNamespace(
            status="FAILED", candidates=[], reason="worker crashed", web_search_events=0
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    assert len(calls) == 2  # stage 1's 100% concentration triggered the follow-up
    assert summary.collector_status["codex_manual"] == "PARTIAL_SUCCESS"
    assert "worker crashed" in summary.ai_failure_reasons["codex_manual"]
    # Stage 1's real result was still persisted -- a later stage's failure must not
    # erase or hide work that already succeeded.
    jobs, _ = await store.counts()
    assert jobs == 1


@pytest.mark.asyncio
async def test_cross_stage_candidate_counts_are_not_double_counted(tmp_path):
    """V2.2 Phase 2: the same URL rediscovered by a follow-up stage must not inflate
    ai_discovered_candidates/ai_unique_candidates a second time just because it
    reappeared -- collect_once already dedupes at the storage level; the report
    counters previously summed per stage with no run-wide identity check."""
    store = Store(tmp_path / "cross-stage-dedup.db")
    await store.initialize()
    repeated = Candidate(
        company="Saramin1",
        title="Backend",
        url="https://www.saramin.co.kr/job-search/view?rec_idx=1",
    )
    genuinely_new = Candidate(
        company="Zighang1", title="Backend", url="https://zighang.com/recruitment/aaaa"
    )
    calls = []

    async def fake_submit(
        _spool, *, mode, keywords, exclude_companies, avoid_platforms, timeout, **_kwargs
    ):
        calls.append(mode)
        candidates = [repeated] if len(calls) == 1 else [repeated, genuinely_new]
        return SimpleNamespace(
            status="SUCCESS", candidates=candidates, reason="", web_search_events=1
        )

    import unittest.mock

    with unittest.mock.patch.multiple(
        "gujigi.bot", submit=fake_submit, worker_health=lambda _spool: "READY"
    ):
        bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
        try:
            summary = Summary()
            await bot.fresh_research(summary, [], mode="NORMAL", requested_by=99)
        finally:
            await bot.close()
    assert len(calls) == 2
    # 2 genuinely distinct URLs across the whole run, not 1 (stage 1) + 2 (stage 2) = 3.
    assert summary.ai_discovered_candidates == 2
    assert summary.ai_unique_candidates == 2
    jobs, _ = await store.counts()
    assert jobs == 2


@pytest.mark.asyncio
async def test_cached_codex_run_duration_is_not_added_to_a_fresh_calls_total(tmp_path):
    """V2.2 Phase 2: reading today's already-cached Codex result must not add the
    ORIGINAL run's duration into a later, unrelated _ai_passes call's own duration
    total -- a cheap cache lookup is not freshly executed research time."""
    store = Store(tmp_path / "cached-duration.db")
    await store.initialize()
    day = datetime.now(KST).date().isoformat()
    assert await store.claim_codex_run(day, "baseline", "daily", False)
    await store.finish_codex_run(day, "baseline", "SUCCESS", "[]", 250.0, "")

    bot = GujigiBot(store, {}, 42, None, codex_spool=tmp_path)
    try:
        summary = Summary()
        await bot._ai_passes(summary, [])
    finally:
        await bot.close()
    assert summary.collector_status["codex_baseline"] == "SUCCESS"
    # The 250s belongs to whichever call actually ran it earlier -- this call only read
    # the cache, so its own duration total must stay at 0 for that phase.
    assert summary.ai_duration_seconds == 0.0
