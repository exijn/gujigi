from gujigi.collection import Summary
from gujigi.summary import daily_text


def test_daily_summary_distinguishes_zero_from_failed_collection():
    successful = Summary(collector_status={"greenhouse": "SUCCESS"})
    text = daily_text(
        successful,
        "2026-12-04",
        [],
        existing=7,
        next_run="2026-12-05 07:00 KST",
    )
    assert "greenhouse=SUCCESS" in text
    assert "2026-12-05 07:00 KST" in text
    assert "7" in text
    failed = Summary(failures=1, collector_status={"greenhouse": "FAILED"})
    assert "greenhouse=FAILED" in daily_text(failed, "2026-12-04", [])
