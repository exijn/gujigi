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
