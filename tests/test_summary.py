from gujigi.collection import Summary
from gujigi.summary import daily_text, summary_embed_from_payload, summary_payload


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


def test_summary_embed_includes_source_and_rejection_metrics():
    summary = Summary(
        discovered=3,
        verified=3,
        candidate_pending=1,
        rejection_reasons={"mandatory degree": 2},
        source_metrics={"workable:example": {"discovered": 3, "verified": 3, "eligible": 1}},
    )
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-07", []))
    fields = {field.name: field.value for field in embed.fields}
    assert "mandatory degree" in fields["제외 사유"]
    assert "workable:example" in fields["수집원별 결과"]
    assert fields["원문 검증 대기 후보"] == "1건"


def test_summary_embed_reports_evidence_backed_pending_regions():
    summary = Summary(
        candidate_pending=3,
        candidate_regions={"GWANGJU_JEONNAM": 2, "UNKNOWN": 1},
    )
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-08", []))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["원문 검증 대기 후보"] == "3건 · 지역 확인 2건"
