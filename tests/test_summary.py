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


def test_summary_embed_reports_grade_distribution_and_search_evidence():
    summary = Summary(
        grade_counts={"S": 1, "A": 2, "B": 3, "C": 0},
        search_evidence_only=4,
        ai_search_events=12,
        collector_status={"codex_baseline": "SUCCESS"},
    )
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-09", []))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["추천 등급 분포"] == "S 1건 · A 2건 · B 3건 · C 0건"
    assert "검색 결과 발송 4" in fields["Codex 웹 검색"]
    assert "웹 검색(근사치) 12회" in fields["Codex 웹 검색"]


def test_summary_embed_distinguishes_new_discovery_from_backlog_sends():
    """Phase 9 (V2.1): a large "신규 발송" count must not be read as "N new postings
    found today" when most of it is an older backlog draining through the per-channel
    delivery budget."""
    summary = Summary(notified=41, notified_new_discovery=6)
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-17", []))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["발송 구성"] == "오늘 실제 신규 발견 6건 · 기존 백로그 발송 35건"


def test_summary_embed_omits_send_composition_when_nothing_was_sent():
    summary = Summary(notified=0, notified_new_discovery=0)
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-17", []))
    assert "발송 구성" not in {field.name for field in embed.fields}


def test_summary_embed_surfaces_uncertain_deliveries():
    """V2.2 Phase 2: deliver_pending's uncertain-delivery count was previously tracked
    internally but discarded by the caller -- now visible to the owner."""
    summary = Summary(notified=3, notified_new_discovery=3, delivery_uncertain=2)
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-18", []))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["발송 확인 중"] == "2건 (다음 실행에서 자동 재확인)"


def test_summary_embed_omits_uncertain_field_when_zero():
    summary = Summary(notified=1, notified_new_discovery=1, delivery_uncertain=0)
    embed = summary_embed_from_payload(summary_payload(summary, "2026-12-18", []))
    assert "발송 확인 중" not in {field.name for field in embed.fields}
