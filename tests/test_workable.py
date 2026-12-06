import httpx
import pytest

from gujigi.collectors import WorkableCollector, normalize_workable


def row():
    return {
        "title": "Junior Backend Engineer",
        "shortcode": "ABC1234567",
        "url": "https://apply.workable.com/j/ABC1234567",
        "country": "South Korea",
        "city": "Seoul",
        "locations": [{"countryCode": "KR"}],
        "employment_type": "Full-time",
        "description": "<p>Build backend services with Python.</p>",
    }


def test_workable_rejects_untrusted_posting_url():
    posting = row()
    posting["url"] = "https://localhost/j/ABC1234567"
    with pytest.raises(ValueError):
        normalize_workable("Example", "example", posting)


@pytest.mark.asyncio
async def test_documented_workable_feed_normalization():
    def reply(request):
        assert request.url.host == "apply.workable.com"
        assert request.url.path == "/api/v1/widget/accounts/example"
        return httpx.Response(200, json={"jobs": [row()]})

    collector = WorkableCollector({"Example": "example"}, httpx.MockTransport(reply))
    jobs = await collector.collect()
    assert collector.errors == []
    assert len(jobs) == 1
    assert jobs[0].original_verified
    assert jobs[0].employment_type == "Full-time"
    assert jobs[0].source == "workable:example"
