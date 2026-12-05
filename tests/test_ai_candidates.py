import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gujigi.ai_candidates import VerifiedCandidateCollector, canonical_url
from gujigi.bot import GujigiBot
from gujigi.codex_worker import Candidate
from gujigi.collection import Summary
from gujigi.database import Store
from gujigi.models import Job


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

    async def fake_submit(_spool, *, expanded):
        calls.append(expanded)
        return SimpleNamespace(status="SUCCESS", candidates=[])

    monkeypatch.setattr("gujigi.bot.submit", fake_submit)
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
