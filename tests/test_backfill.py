from datetime import UTC, datetime

import pytest

from gujigi import main
from gujigi.database import Store
from gujigi.models import FieldStatus, Job, RecruitmentStatus


@pytest.mark.asyncio
async def test_backfill_resumes_without_duplicate_delivery(monkeypatch, tmp_path):
    calls = []

    class Collector:
        name = "workable"

        def __init__(self, accounts):
            assert accounts == {"Example": "example"}
            self.errors = []

        async def collect(self):
            calls.append(1)
            return [
                Job(
                    company="Example",
                    title="Junior Backend Engineer",
                    url="https://apply.workable.com/j/ABC1234567",
                    source="workable:example",
                    external_id="ABC1234567",
                    location="Seoul",
                    employment_type="Full-time",
                    education_status=FieldStatus.UNSPECIFIED,
                    career_status=FieldStatus.PRESENT,
                    employment_status=FieldStatus.PRESENT,
                    entry_level=True,
                    status=RecruitmentStatus.OPEN,
                    original_verified=True,
                    verified_at=datetime.now(UTC),
                )
            ]

    monkeypatch.setattr(main, "WorkableCollector", Collector)
    path = str(tmp_path / "backfill.db")
    args = ["backfill", "--database", path, "--workable", "Example=example"]
    first = await main.run(args)
    second = await main.run(args)
    assert first["workable:example"]["created"] == 1
    assert second == {"workable:example": "ALREADY_COMPLETE"}
    assert calls == [1]
    store = Store(path)
    assert await store.counts() == (1, 1)


@pytest.mark.asyncio
async def test_backfill_respects_disabled_configured_board(monkeypatch, tmp_path):
    path = str(tmp_path / "disabled.db")
    store = Store(path)
    await store.initialize()
    await store.register_configured_board(
        "workable",
        "example",
        "https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues",
    )
    assert await store.set_source_enabled("workable:example", False)

    async def forbidden_collect(self):
        raise AssertionError("disabled board must not be fetched")

    monkeypatch.setattr(main.WorkableCollector, "collect", forbidden_collect)
    result = await main.run(["backfill", "--database", path, "--workable", "Example=example"])
    assert result == {}
    assert not await store.backfill_done("workable:example")
    assert not await store.source_deliverable("workable:example")


@pytest.mark.asyncio
async def test_collect_respects_disabled_configured_board(monkeypatch, tmp_path):
    path = str(tmp_path / "disabled-collect.db")
    store = Store(path)
    await store.initialize()
    await store.register_configured_board(
        "workable",
        "example",
        "https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues",
    )
    assert await store.set_source_enabled("workable:example", False)

    async def forbidden_collect(self):
        raise AssertionError("disabled board must not be fetched")

    monkeypatch.setattr(main.WorkableCollector, "collect", forbidden_collect)
    result = await main.run(["collect", "--database", path, "--workable", "Example=example"])
    assert result.discovered == 0
    assert result.collector_status == {"ordinary": "UNCONFIGURED"}
    assert not await store.source_deliverable("workable:example")
