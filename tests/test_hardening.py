from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from gujigi.bot import GujigiBot
from gujigi.collection import collect_once
from gujigi.collectors import (
    GreenhouseCollector,
    LeverCollector,
    employment_from_text,
    explicit_deadline,
    normalize_greenhouse,
)
from gujigi.database import Store
from gujigi.delivery import deliver_pending
from gujigi.discord_ui import posting_embed
from gujigi.models import Category, Job, MatchState
from gujigi.policy import (
    assess_qualification,
    classify,
    disqualified,
    eligible,
    is_it_role,
    mandatory_degree,
    minimum_experience,
)


def test_greenhouse_rejects_cross_board_and_userinfo():
    row = {
        "id": 12,
        "title": "Backend Engineer",
        "absolute_url": "https://boards.greenhouse.io/other/jobs/12",
        "content": "Full-time Backend Engineer",
        "location": {"name": "Seoul"},
    }
    with pytest.raises(ValueError, match="posting URL"):
        normalize_greenhouse("Example", "example", row)
    row["absolute_url"] = "https://attacker@boards.greenhouse.io/example/jobs/12"
    with pytest.raises(ValueError, match="posting URL"):
        normalize_greenhouse("Example", "example", row)


@pytest.mark.parametrize(
    "title",
    [
        "Developer Evangelist - Community",
        "Developer Marketing Manager",
        "Business Development Manager",
        "개발자 채용 담당자",
    ],
)
def test_non_engineering_roles_are_not_it_roles(title):
    assert not is_it_role(title)


@pytest.mark.parametrize("title", ["Backend Engineer", "주니어 개발자", "Product Manager"])
def test_engineering_and_product_roles_remain_eligible_categories(title):
    assert is_it_role(title)


def test_product_manager_assistant_uses_pm_channel():
    assert classify("Product Manager Assistant (PMA)") == Category.PM


@pytest.mark.asyncio
async def test_pending_delivery_follows_corrected_category_without_duplicate(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Product Manager Assistant (PMA)",
        url="https://jobs.lever.co/example/abc",
        source="lever:example",
        external_id="abc",
        category=Category.OTHER,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, created = await store.save(job)
    assert created
    job.category = Category.PM
    assert await store.save(job) == (job_id, False)
    rows = await store.pending_messages()
    assert [(row[0], row[1]) for row in rows] == [(job_id, "PM")]


def test_experience_range_and_required_degree_are_mandatory():
    assert minimum_experience("3-5 years of professional experience") == 3
    assert minimum_experience("경력 3~5년") == 3
    assert mandatory_degree("Required: Bachelor's degree in engineering") is not None
    assert (
        mandatory_degree(
            "\ucef4\ud4e8\ud130\uacf5\ud559 \ub610\ub294 \uad00\ub828 \ud559\uacfc\ub97c \uc804\uacf5\ud55c \ubd84"
        )
        is not None
    )


def test_greenhouse_long_notice_does_not_hide_mandatory_degree():
    row = {
        "id": 123,
        "title": "Software Engineer - Automation",
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/123",
        "content": (
            "<p>Full-time. Recruitment notice. "
            + "Company background. " * 160
            + "</p><h2>Qualifications</h2><p>New graduate, or 1+ year of experience. "
            "Bachelor’s or Master’s degree in Computer Science required.</p>"
        ),
        "location": {"name": "Seoul"},
    }
    job = normalize_greenhouse("Example", "example", row)
    assert "Qualifications" in job.evidence[-1]
    assert not disqualified(job)[0]
    assert assess_qualification(job).education == MatchState.MISMATCH
    assert job.responsibilities_are_role_specific is False


def test_greenhouse_role_section_excludes_long_company_notice():
    row = {
        "id": 123,
        "title": "Backend Engineer",
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/123",
        "content": (
            "<p>Recruitment fraud notice. Full-time.</p>"
            "<h2>What You’ll Do</h2><p>Build backend APIs.</p>"
            "<h2>Qualifications</h2><p>Entry-level applicants welcome.</p>"
        ),
        "location": {"name": "Seoul"},
    }
    job = normalize_greenhouse("Example", "example", row)
    assert job.responsibilities_are_role_specific
    assert job.responsibilities == "Build backend APIs."


@pytest.mark.parametrize(
    ("title", "description", "expected"),
    [
        ("백엔드 개발자 (계약직)", "서버 개발", "계약직"),
        ("백엔드 개발자 (채용전환형 인턴)", "정규직 전환 기회", "채용연계형 인턴"),
        ("백엔드 개발자 (인턴)", "일반 인턴십", "일반 인턴"),
        ("Backend Engineer", "Full-time employee", "정규직"),
    ],
)
def test_employment_type_from_original_text(title, description, expected):
    assert employment_from_text(title, description) == expected


def test_greenhouse_conversion_internship_is_eligible_when_other_terms_verified():
    job = normalize_greenhouse(
        "Example",
        "example",
        {
            "id": 13,
            "absolute_url": "https://boards.greenhouse.io/example/jobs/13",
            "title": "백엔드 개발자 (채용전환형 인턴)",
            "content": "신입 지원 가능. 학력무관. 정규직 전환 기회.",
            "location": {"name": "Seoul"},
        },
    )
    assert job.employment_type == "채용연계형 인턴"
    assert eligible(job)[0]


def test_greenhouse_time_type_metadata_confirms_employment():
    job = normalize_greenhouse(
        "Commvault",
        "commvault",
        {
            "id": 5349251008,
            "absolute_url": "https://job-boards.greenhouse.io/commvault/jobs/5349251008",
            "title": "Software Engineer - Backend",
            "content": "Basic Qualifications: Software engineering experience through internships or personal projects.",
            "location": {"name": "Seoul, South Korea"},
            "metadata": [{"name": "Time Type", "value": "Full Time"}],
        },
    )
    assert job.employment_type == "정규직"
    assert eligible(job)[0]


def test_unrelated_greenhouse_metadata_cannot_claim_employment():
    row = {
        "id": 1,
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1",
        "title": "Backend Engineer",
        "content": "Backend systems development.",
        "location": {"name": "Seoul"},
        "metadata": [{"name": "Marketing Note", "value": "Full Time"}],
    }
    assert normalize_greenhouse("Example", "example", row).employment_type is None


@pytest.mark.parametrize(
    ("metadata_value", "expected"),
    [
        ("Professional Contractor", "계약직"),
        ("Regular", "정규직"),
        ("Internship", "일반 인턴"),
    ],
)
def test_greenhouse_employment_metadata_values(metadata_value, expected):
    row = {
        "id": 2,
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/2",
        "title": "Software Engineer",
        "content": "Build software services.",
        "location": {"name": "Seoul"},
        "metadata": [{"name": "Employment Type", "value": metadata_value}],
    }
    job = normalize_greenhouse("Example", "example", row)
    assert job.employment_type == expected
    if metadata_value == "Internship":
        assert not disqualified(job)[0]
        assert assess_qualification(job).employment_type == MatchState.NOT_APPLICABLE


@pytest.mark.asyncio
async def test_escaped_greenhouse_qa_automation_contract_is_collected(tmp_path):
    store = Store(tmp_path / "qa-automation.db")
    await store.initialize()
    row = {
        "id": 15,
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/15",
        "title": "QA Engineer (1-Year Contract)",
        "content": (
            "&lt;p&gt;Qualifications: Degree in Computer Science or at least one year "
            "of software-testing experience.&lt;/p&gt;"
            "&lt;p&gt;Design and build an automated testing framework for backend "
            "services.&lt;/p&gt;"
        ),
        "location": {"name": "Seoul, Korea"},
    }
    job = normalize_greenhouse("Example", "example", row)

    class Collector:
        name = "greenhouse"

        def __init__(self):
            self.errors = []

        async def collect(self):
            return [job]

    result = await collect_once(store, [Collector()])
    assert (result.discovered, result.verified, result.eligible, result.created) == (
        1,
        1,
        1,
        1,
    )
    assert job.education_text is None
    assert "<p>" not in job.evidence[0]


def test_only_explicit_valid_deadlines_are_extracted():
    assert explicit_deadline("지원 마감일: 2099.12.31") is not None
    assert explicit_deadline("Application deadline: 2099-12-31").isoformat() == "2099-12-31"
    assert explicit_deadline("채용 시 마감. 2099-12-31 입사 예정") is None
    assert explicit_deadline("지원 마감: 2099-02-30") is None
    assert explicit_deadline("12월 6일 마감") is None


def test_expired_explicit_deadline_closes_greenhouse_posting():
    job = normalize_greenhouse(
        "Example",
        "example",
        {
            "id": 14,
            "absolute_url": "https://boards.greenhouse.io/example/jobs/14",
            "title": "Backend Engineer",
            "content": "Full-time backend role. Application deadline: 2000-01-01.",
            "location": {"name": "Seoul"},
        },
    )
    assert job.deadline.isoformat() == "2000-01-01"
    assert job.status == "CLOSED"
    assert not eligible(job)[0]


@pytest.mark.asyncio
async def test_lever_rejects_cross_site_original_url():
    def respond(request):
        return httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Backend Engineer",
                    "hostedUrl": "https://jobs.lever.co/other/abc",
                    "descriptionPlain": "Full-time entry-level backend engineer",
                    "categories": {"location": "Seoul", "commitment": "Full-time"},
                }
            ],
        )

    collector = LeverCollector({"Example": "example"}, transport=httpx.MockTransport(respond))
    assert await collector.collect() == []
    assert collector.errors == []
    assert collector.invalid_rows == {"lever:example": {"invalid_original_url": 1}}


@pytest.mark.asyncio
async def test_oversized_greenhouse_posting_is_invalid_not_collector_failure(tmp_path, monkeypatch):
    def respond(request):
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 12,
                        "title": "Backend Engineer",
                        "absolute_url": "https://boards.greenhouse.io/example/jobs/12",
                        "location": {"name": "Seoul"},
                        "content": "x" * 12001,
                    }
                ]
            },
        )

    store = Store(tmp_path / "oversized.db")
    await store.initialize()

    async def unexpected_closure(*args):
        raise AssertionError("incomplete feed must not mark prior jobs closed")

    monkeypatch.setattr(store, "mark_unseen_attempts", unexpected_closure)
    collector = GreenhouseCollector({"Example": "example"}, httpx.MockTransport(respond))
    result = await collect_once(store, [collector])
    assert (result.discovered, result.verified, result.invalid, result.failures) == (1, 0, 1, 0)
    assert result.rejection_reasons == {"posting_too_long": 1}
    assert result.source_metrics["greenhouse:example"] == {"discovered": 1, "invalid": 1}
    assert (await store.source_statistics())[0] == ("greenhouse:example", 1, 0, 0, 0, 1)


@pytest.mark.asyncio
async def test_lever_conversion_internship_from_documented_api():
    def respond(request):
        return httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Backend Engineer Intern",
                    "hostedUrl": "https://jobs.lever.co/example/abc",
                    "descriptionPlain": "Entry-level applicants welcome. Conversion to full-time after internship.",
                    "categories": {"location": "Seoul", "commitment": "Internship"},
                }
            ],
        )

    collector = LeverCollector({"Example": "example"}, transport=httpx.MockTransport(respond))
    jobs = await collector.collect()
    assert len(jobs) == 1
    assert jobs[0].employment_type == "채용연계형 인턴"
    assert eligible(jobs[0])[0]


@pytest.mark.asyncio
async def test_lever_required_list_excludes_mandatory_engineering_degree():
    def respond(request):
        return httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Forward Deployed Software Engineer, New Grad",
                    "hostedUrl": "https://jobs.lever.co/example/abc",
                    "description": (
                        "<p>Build software for customers. "
                        "Preferred Qualifications: Bachelor's degree preferred.</p>"
                    ),
                    "lists": [
                        {"text": "What We Value", "content": "<li>Fast learner</li>"},
                        {
                            "text": "What We Require",
                            "content": "<li>Engineering degree, preferably in Computer Science</li>",
                        },
                    ],
                    "categories": {"location": "Seoul", "commitment": "Full-time"},
                }
            ],
        )

    jobs = await LeverCollector(
        {"Example": "example"}, transport=httpx.MockTransport(respond)
    ).collect()
    assert len(jobs) == 1
    assert jobs[0].education_text == "Engineering degree"
    assert not disqualified(jobs[0])[0]
    assert assess_qualification(jobs[0]).education == MatchState.MISMATCH


@pytest.mark.asyncio
async def test_lever_korean_required_major_is_not_lost_in_role_section():
    def respond(request):
        return httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Software Engineer",
                    "hostedUrl": "https://jobs.lever.co/example/abc",
                    "description": "<p>Build software for customers.</p>",
                    "lists": [
                        {
                            "text": "\uc5b4\ub5a4 \uc5c5\ubb34\ub97c \ub2f4\ub2f9\ud558\ub098\uc694?",
                            "content": "<li>Develop backend services.</li>",
                        },
                        {
                            "text": "\uc774\ub7f0 \uc0ac\ub78c\uacfc \ud568\uaed8 \ud558\uace0 \uc2f6\uc2b5\ub2c8\ub2e4",
                            "content": "<li>\ucef4\ud4e8\ud130\uacf5\ud559 \ub610\ub294 \uad00\ub828 \ud559\uacfc\ub97c \uc804\uacf5\ud55c \ubd84</li>",
                        },
                    ],
                    "categories": {"location": "Seoul", "commitment": "Full-time"},
                }
            ],
        )

    jobs = await LeverCollector(
        {"Example": "example"}, transport=httpx.MockTransport(respond)
    ).collect()
    assert len(jobs) == 1
    assert not disqualified(jobs[0])[0]
    assert assess_qualification(jobs[0]).education == MatchState.MISMATCH


@pytest.mark.asyncio
async def test_uncertain_delivery_history_failure_keeps_record(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job_id, _ = await store.save(
        Job(
            company="Example",
            title="Backend Engineer",
            url="https://example.com/jobs/1",
            source="fixture",
            category=Category.BACKEND,
            original_verified=True,
            verified_at=datetime.now(UTC),
        )
    )
    async with store.connect() as db:
        await db.execute("UPDATE job_messages SET state='UNCERTAIN' WHERE job_id=?", (job_id,))
        await db.commit()

    class Channel:
        guild = SimpleNamespace(me=SimpleNamespace(id=1))

        async def history(self, *, limit):
            raise OSError("temporary Discord outage")
            yield

    assert await deliver_pending(store, {"BACKEND": Channel()}, allow_fixture=True) == (0, 1, 0)
    assert (await store.pending_messages())[0][2] == "UNCERTAIN"


@pytest.mark.asyncio
async def test_favorite_removal_waits_for_message_delete(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job_id, _ = await store.save(
        Job(
            company="Example",
            title="Backend Engineer",
            url="https://example.com/jobs/2",
            source="fixture",
            category=Category.BACKEND,
            original_verified=True,
            verified_at=datetime.now(UTC),
        )
    )
    await store.favorite(job_id, True)
    async with store.connect() as db:
        await db.execute(
            "UPDATE job_messages SET state='SENT',message_id='123' "
            "WHERE job_id=? AND destination='FAVORITE'",
            (job_id,),
        )
        await db.commit()

    class Channel:
        async def fetch_message(self, _):
            raise OSError("Discord unavailable")

    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["\uc990\uaca8\ucc3e\uae30"] = Channel()
    replies = []

    async def reply(*args, **kwargs):
        replies.append((args, kwargs))

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42),
        guild=SimpleNamespace(id=5),
        response=SimpleNamespace(defer=reply),
        followup=SimpleNamespace(send=reply),
    )
    try:
        await bot.favorite_callback(job_id)(interaction)
        assert await store.is_favorite(job_id)
        assert await store.message_id(job_id, "FAVORITE") == "123"
        assert "삭제하지 못했습니다" in replies[-1][0][0]
    finally:
        await bot.close()


def test_embed_stays_within_discord_total_limit():
    job = Job(
        company="회사" * 200,
        title="백엔드 개발자" * 200,
        url="https://example.com/jobs/3",
        source="fixture",
        category=Category.BACKEND,
        career_text="신입 지원 가능" * 200,
        education_text="학력 무관" * 200,
        location="서울" * 300,
        employment_type="정규직" * 200,
        responsibilities="@everyone 중요한 업무" * 200,
        technologies=["Spring Boot"] * 300,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    embed = posting_embed(job, 1)
    assert len(embed) <= 6000
    assert all(len(field.value) <= 1024 for field in embed.fields)
    assert "@everyone" not in str(embed.to_dict())


@pytest.mark.asyncio
async def test_lever_korean_required_career_and_conversion_intern(tmp_path):
    def row(identity, title, commitment, requirement):
        return {
            "id": identity,
            "text": title,
            "hostedUrl": f"https://jobs.lever.co/example/{identity}",
            "descriptionPlain": "서울에서 제품을 개발합니다.",
            "categories": {"location": "Gangnam District, Seoul", "commitment": commitment},
            "lists": [
                {"text": "어떤 업무를 담당하나요?", "content": "<li>API를 설계합니다</li>"},
                {"text": "어떤 경력과 역량이 필요한가요?", "content": requirement},
            ],
        }

    def respond(request):
        return httpx.Response(
            200,
            json=[
                row("senior", "DevOps Engineer", "시니어/정규직", "Kubernetes 운영 경험"),
                row(
                    "five", "Software Engineer", "주니어/시니어/정규직", "백엔드 개발 경력 5년 이상"
                ),
                row(
                    "intern",
                    "Product Manager Assistant",
                    "신입/인턴",
                    "3개월 후 평가를 거쳐 정규직 전환을 검토합니다",
                ),
            ],
        )

    collector = LeverCollector({"Example": "example"}, transport=httpx.MockTransport(respond))
    jobs = await collector.collect()
    assert jobs[0].entry_level is False
    assert jobs[1].min_years == 5
    assert jobs[2].employment_type == "채용연계형 인턴"
    assert jobs[0].responsibilities_are_role_specific
    store = Store(tmp_path / "korean-lever.db")
    await store.initialize()
    summary = await collect_once(store, [collector])
    # Experience/entry-level mismatches are now graded, not rejected: all three are admitted.
    assert "minimum career exceeds two years" not in summary.rejection_reasons
    assert "entry level excluded" not in summary.rejection_reasons
    assert summary.eligible == 3
    assert summary.rejected == 0
    assert sum(summary.grade_counts.values()) == 3
