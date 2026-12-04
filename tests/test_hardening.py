from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from gujigi.bot import GujigiBot
from gujigi.collectors import LeverCollector, normalize_greenhouse
from gujigi.database import Store
from gujigi.delivery import deliver_pending
from gujigi.discord_ui import posting_embed
from gujigi.models import Category, Job
from gujigi.policy import is_it_role, mandatory_degree, minimum_experience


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


def test_experience_range_and_required_degree_are_mandatory():
    assert minimum_experience("3-5 years of professional experience") == 3
    assert minimum_experience("경력 3~5년") == 3
    assert mandatory_degree("Required: Bachelor's degree in engineering") is not None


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
    assert collector.errors == ["example: invalid posting URL"]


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

    assert await deliver_pending(store, {"BACKEND": Channel()}, allow_fixture=True) == (0, 1)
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
