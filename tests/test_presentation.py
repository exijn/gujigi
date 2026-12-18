import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from gujigi.bot import GujigiBot
from gujigi.collection import Summary
from gujigi.collectors import role_responsibilities
from gujigi.database import Store
from gujigi.discord_ui import CLOSED_COLOR, detail_embed, posting_embed, posting_view
from gujigi.display import (
    CATEGORY_LABELS,
    STATE_LABELS,
    education_text_label,
    employment_type_label,
    field_label,
    korean_time,
    remote_label,
    source_label,
)
from gujigi.models import (
    ApplicationStatus,
    Category,
    CompensationPeriod,
    CompensationType,
    EnrichmentStatus,
    EvidenceState,
    FieldEvidence,
    FieldEvidenceStatus,
    FieldStatus,
    Grade,
    Job,
    RecruitmentStatus,
)
from gujigi.summary import (
    daily_text,
    reconstruct_legacy_summary,
    summary_embed,
    summary_embed_from_payload,
    summary_payload,
)


def test_legacy_summary_requires_exact_saved_run_data():
    summary = Summary(discovered=2, eligible=1, notified=1, collector_status={"lever": "SUCCESS"})
    details = json.dumps(summary.__dict__)
    content = "<@42>\n" + daily_text(
        summary, "2026-12-05", [], existing=3, next_run="2026-12-06 07:00 KST"
    )
    embed = reconstruct_legacy_summary(content, details, "2026-12-05", 42)
    assert embed is not None
    assert embed.footer.text == "Gujigi summary:2026-12-05"
    assert (
        reconstruct_legacy_summary(content.replace("2 |", "9 |"), details, "2026-12-05", 42) is None
    )
    assert reconstruct_legacy_summary(content, details, "2026-12-05", 99) is None
    assert reconstruct_legacy_summary(content, "{}", "2026-12-05", 42) is None


@pytest.mark.asyncio
async def test_legacy_summary_refresh_edits_same_message_without_mention(tmp_path):
    store = Store(tmp_path / "legacy-refresh.db")
    await store.initialize()
    summary = Summary(discovered=1, eligible=1, notified=1, collector_status={"lever": "SUCCESS"})
    local_date = "2026-12-05"
    content = "<@42>\n" + daily_text(
        summary, local_date, [], existing=0, next_run="2026-12-06 07:00 KST"
    )
    run_id = await store.start_run("automatic", local_date)
    await store.finish_run(run_id, "SUCCESS", json.dumps(summary.__dict__))
    await store.prepare_daily_summary(local_date, content)
    assert await store.mark_summary_sending(local_date)
    await store.mark_summary_sent(local_date, 501)
    edits = []

    class Channel:
        message = SimpleNamespace(
            author=SimpleNamespace(id=1),
            content=f"{content}\nGujigi summary:{local_date}",
            embeds=[],
        )

        async def fetch_message(self, message_id):
            assert message_id == 501

            async def edit(**kwargs):
                edits.append(kwargs)
                self.message.content = kwargs["content"]
                self.message.embeds = [kwargs["embed"]]

            self.message.edit = edit
            return self.message

    bot = GujigiBot(store, {}, 42, 5)
    bot._connection.user = SimpleNamespace(id=1)
    bot.channels_by_name["\uc218\uc9d1-\uc694\uc57d"] = Channel()
    try:
        assert await bot.refresh_legacy_summaries()
        assert len(edits) == 1
        assert edits[0]["embed"].footer.text == f"Gujigi summary:{local_date}"
        assert edits[0]["allowed_mentions"].users is False
        assert (await store.daily_summary(local_date))[2] == "501"
        assert await bot.refresh_legacy_summaries()
        assert len(edits) == 1
    finally:
        await bot.close()


def test_compact_posting_layout_and_korean_labels():
    job = Job(
        company="예시 회사",
        title="주니어 백엔드 엔지니어",
        url="https://example.com/jobs/1",
        source="lever:example",
        category=Category.BACKEND,
        status=RecruitmentStatus.UNKNOWN,
        location="서울",
        employment_type="정규직",
        employment_status=FieldStatus.PRESENT,
        career_status=FieldStatus.UNSPECIFIED,
        education_status=FieldStatus.UNSPECIFIED,
        deadline=date(2026, 12, 31),
        responsibilities="• API 설계\n• 서비스 운영",
        responsibilities_are_role_specific=True,
        verified_at=datetime(2026, 12, 5, 9, 16, tzinfo=UTC),
    )
    embed = posting_embed(job, 7)
    assert embed.title == "주니어 백엔드 엔지니어"
    assert embed.author.name == "백엔드 · 모집 상태 미확인"
    assert embed.description == "**예시 회사**"
    assert embed.fields[0].name == "증거 상태"
    assert [field.inline for field in embed.fields[:8]] == [True] * 8
    assert [field.value for field in embed.fields[1:8]][3:5] == ["미명시", "미명시"]
    assert embed.fields[6].value == "2026.12.31"
    assert any(field.name == "재택/원격" for field in embed.fields)
    assert any(field.name == "주요 업무" for field in embed.fields)
    assert "Lever · 2026.12.05 18:16 KST" in embed.fields[-1].value
    assert embed.footer.text == "Gujigi job:7"
    assert [item.custom_id for item in posting_view(job, 7, False).children if item.custom_id] == [
        "gujigi:favorite:7"
    ]
    job.status = RecruitmentStatus.CLOSED
    closed = posting_embed(job, 7)
    assert closed.color.value == CLOSED_COLOR
    assert "마감" in closed.author.name
    assert closed.footer.text == embed.footer.text


def test_search_evidence_posting_shows_grade_and_mismatch():
    job = Job(
        company="Pilsang",
        title="Backend Developer",
        url="https://careers.pilsang.example/jobs/1",
        source="codex-search:corporate:careers.pilsang.example",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        recommendation_grade=Grade.B,
        mismatches=["requires at least 5 years of professional experience"],
        unresolved=["employment type is not confirmed"],
        original_verified=False,
        verified_at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
    )
    embed = posting_embed(job, 11)
    assert "B" in embed.author.name
    assert embed.fields[0].value == "검색 결과(원문 미검증)"
    assert any(field.name == "자격 불일치" for field in embed.fields)
    assert any(field.name == "확인 필요" for field in embed.fields)
    assert "검색 시각" in embed.fields[-1].name


def test_personalization_note_appears_in_the_recommendation_reason_field():
    """Phase 7 (V2.1): a bounded feedback-history note shows up alongside the existing
    matched-technology/relevant-experience reasons, not as a separate unexplained field."""
    job = Job(
        company="Example",
        title="Backend Developer",
        url="https://example.com/jobs/1",
        source="codex-search:corporate:example.com",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        personalization_note="Java 관련 공고에 즐겨찾기·지원 이력이 여러 건 있음",
        verified_at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
    )
    embed = posting_embed(job, 1)
    reason_field = next(field for field in embed.fields if field.name == "추천 이유")
    assert "개인화:" in reason_field.value
    assert "Java" in reason_field.value


def test_detail_button_absent_without_a_callback_present_with_one():
    """V2.3 Phase 7: the "상세정보 보기" button must never appear unless a callback is
    explicitly wired -- an older code path re-registering a view without detail_callback
    (e.g. a stale caller) must keep working exactly as before, button simply omitted."""
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
    )
    without = posting_view(job, 7, False)
    assert "gujigi:detail:7" not in [item.custom_id for item in without.children if item.custom_id]
    with_detail = posting_view(job, 7, False, detail_callback=lambda interaction: None)
    custom_ids = [item.custom_id for item in with_detail.children if item.custom_id]
    assert "gujigi:detail:7" in custom_ids
    assert "gujigi:favorite:7" in custom_ids  # existing button untouched
    detail_button = next(
        item for item in with_detail.children if item.custom_id == "gujigi:detail:7"
    )
    assert detail_button.label == "상세정보 보기"


def test_detail_embed_covers_every_enriched_section():
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="greenhouse:example",
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        original_verified=True,
        verified_at=datetime(2026, 12, 18, tzinfo=UTC),
        team_name="플랫폼팀",
        company_industry="SaaS",
        detailed_location="서울 강남구",
        work_arrangement="하이브리드",
        work_hours="자율 출퇴근",
        compensation_type=CompensationType.RANGE,
        compensation_min=50_000_000,
        compensation_max=65_000_000,
        compensation_currency="원",
        compensation_period=CompensationPeriod.ANNUAL,
        responsibilities="API 설계",
        responsibilities_are_role_specific=True,
        mandatory_qualifications=["Kotlin 3년 이상"],
        preferred_qualifications=["Kubernetes 운영 경험"],
        technologies=["Kotlin", "Spring Boot"],
        benefits=["4대 보험"],
        benefits_posting_specific=True,
        recruitment_process=["서류", "면접", "처우 협의"],
        evidence=["원문 발췌 1"],
        enrichment_status=EnrichmentStatus.COMPLETE,
        field_evidence={
            "benefits": FieldEvidence(status=FieldEvidenceStatus.CONFIRMED),
        },
    )
    embed = detail_embed(job, 42)
    section_names = {field.name for field in embed.fields}
    assert section_names == {
        "기업 정보",
        "근무 조건",
        "급여",
        "주요 업무",
        "필수 자격",
        "우대 자격",
        "기술 스택",
        "복리후생",
        "채용 절차",
        "근무 가능 일정 적합성",
        "추천 이유",
        "출처 및 확인 상태",
        "원문 표현",
    }
    by_name = {field.name: field.value for field in embed.fields}
    assert "플랫폼팀" in by_name["기업 정보"]
    assert "하이브리드" in by_name["근무 조건"]
    assert "50,000,000" in by_name["급여"] and "65,000,000원" in by_name["급여"]
    assert by_name["주요 업무"] == "API 설계"
    assert by_name["필수 자격"] == "Kotlin 3년 이상"
    assert by_name["복리후생"] == "4대 보험"
    assert by_name["채용 절차"] == "서류 → 면접 → 처우 협의"
    assert "확인된 일정 불일치 없음" in by_name["근무 가능 일정 적합성"]
    assert "benefits: 확인됨" in by_name["출처 및 확인 상태"]
    assert by_name["원문 표현"] == "원문 발췌 1"
    assert embed.footer.text == "Gujigi job:42"


def test_detail_embed_falls_back_safely_with_no_enrichment_at_all():
    """A never-enriched job (the common case today) must render every section without
    crashing, honestly showing "미명시"/"확인 불가" rather than fabricating content."""
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
    )
    embed = detail_embed(job, 1)
    by_name = {field.name: field.value for field in embed.fields}
    assert by_name["급여"] == "미명시"
    assert by_name["필수 자격"] == "미명시"
    assert by_name["복리후생"] == "미명시"
    assert "확인된 일정 불일치 없음" in by_name["근무 가능 일정 적합성"]
    assert "원문 표현" not in by_name  # no evidence stored -- section omitted, not faked


def test_detail_embed_flags_company_wide_benefits_as_not_posting_specific():
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
        benefits=["재택근무", "스톡옵션"],
        benefits_posting_specific=False,
    )
    embed = detail_embed(job, 1)
    by_name = {field.name: field.value for field in embed.fields}
    assert "회사 전체 복지 안내 기준" in by_name["복리후생"]


def test_availability_note_surfaces_a_recorded_mismatch_not_a_guess():
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
        mismatches=["입사 가능 시기: 즉시 입사를 요구하나 소유자는 2027-03부터 정규직 근무 가능"],
    )
    embed = detail_embed(job, 1)
    by_name = {field.name: field.value for field in embed.fields}
    assert "즉시 입사를 요구" in by_name["근무 가능 일정 적합성"]


def test_application_select_offers_all_states_and_embed_shows_status():
    """Phase 8: all 7 ApplicationStatus values are directly selectable, not just a
    NOT_APPLIED<->APPLIED<->NOT_INTERESTED cycle."""
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="lever:example",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
        application_status=ApplicationStatus.APPLIED,
    )
    embed = posting_embed(job, 12)
    assert any(field.name == "지원 현황" and field.value == "지원함" for field in embed.fields)
    view = posting_view(job, 12, False, application_callback=lambda interaction: None)
    custom_ids = [item.custom_id for item in view.children if item.custom_id]
    assert "gujigi:application-select:12" in custom_ids
    select = next(
        item for item in view.children if item.custom_id == "gujigi:application-select:12"
    )
    assert {option.value for option in select.options} == {
        status.value for status in ApplicationStatus
    }
    default_option = next(option for option in select.options if option.default)
    assert default_option.value == ApplicationStatus.APPLIED.value


def test_remote_shown_in_embed_regardless_of_value():
    """V2.3 Phase 1 [P0] gap #2: job.remote existed but posting_embed never referenced it."""
    assert remote_label(True) == "재택/원격 가능"
    assert remote_label(False) == "사무실 출근"
    assert remote_label(None) == "미확인"
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/remote",
        source="fixture",
        remote=True,
    )
    embed = posting_embed(job, 50)
    remote_field = next(field for field in embed.fields if field.name == "재택/원격")
    assert remote_field.value == "재택/원격 가능"


def test_employment_type_english_literal_is_translated_not_passed_through():
    """V2.3 Phase 1 [P0] gap #6: collectors.py writes known English employment_type
    literals (schema.org/ATS category values); these must not reach Discord untranslated."""
    assert employment_type_label("Full-time", FieldStatus.PRESENT) == "정규직"
    assert (
        employment_type_label("Conversion-track Intern", FieldStatus.PRESENT) == "채용연계형 인턴"
    )
    # Already-Korean or unrecognized free text passes through unchanged (no mistranslation).
    assert employment_type_label("정규직", FieldStatus.PRESENT) == "정규직"
    assert employment_type_label(None, FieldStatus.UNSPECIFIED) == "미명시"
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/employment",
        source="fixture",
        employment_type="Full-time",
        employment_status=FieldStatus.PRESENT,
    )
    embed = posting_embed(job, 51)
    employment_field = next(field for field in embed.fields if field.name == "고용 형태")
    assert employment_field.value == "정규직"


def test_education_text_known_english_phrase_is_translated():
    """V2.3 Phase 1 [P0] gap #6: policy.mandatory_degree's English branch returns one of a
    fixed 4-phrase set that previously reached Discord verbatim."""
    assert (
        education_text_label("degree in computer science", FieldStatus.PRESENT) == "컴퓨터공학 전공"
    )
    assert education_text_label("Degree in Related Field", FieldStatus.PRESENT) == "관련 분야 전공"
    assert education_text_label("전산학 학사", FieldStatus.PRESENT) == "전산학 학사"


def test_missing_vs_unparsed_and_long_untrusted_content():
    assert field_label(None, FieldStatus.UNSPECIFIED) == "미명시"
    assert field_label(None, FieldStatus.UNPARSED) == "확인 불가"
    assert field_label(None, FieldStatus.CONFLICT).startswith("미확인")
    assert CATEGORY_LABELS[Category.JUNIOR] == "주니어 개발"
    assert STATE_LABELS["PARTIAL_SUCCESS"] == "일부 실패"
    assert source_label("lever:palantir") == "Lever"
    assert korean_time(datetime(2026, 12, 5, 9, 16, tzinfo=UTC)) == "2026.12.05 18:16 KST"
    job = Job(
        company="@everyone",
        title="*" * 300,
        url="https://example.com/jobs/long",
        source="fixture",
        career_status=FieldStatus.UNPARSED,
        education_status=FieldStatus.CONFLICT,
        responsibilities="@here " * 2000,
        technologies=["Spring"] * 500,
    )
    embed = posting_embed(job, 8)
    assert len(embed) <= 6000
    assert len(embed.title) <= 256
    assert all(len(field.value) <= 1024 for field in embed.fields)
    assert "@everyone" not in str(embed.to_dict())
    assert "@here" not in str(embed.to_dict())
    assert not any(field.name == "원문 발췌" for field in embed.fields)


def test_labeled_role_section_avoids_company_introduction():
    description = (
        "A World-Changing Company\nCompany introduction.\n\nCore Responsibilities\n"
        "• Design APIs\n• Operate services\n"
    )
    result = role_responsibilities(description, [])
    assert result == "• Design APIs\n• Operate services"
    assert role_responsibilities("Company introduction only", []) is None
    assert role_responsibilities("Intro", [("What We Require", "Degree required")]) is None


def test_verified_degree_or_experience_alternative_is_not_truncated():
    job = Job(
        company="Example",
        title="QA Engineer",
        url="https://example.com/jobs/qa",
        source="greenhouse:example",
        education_text="degree in computer science",
        education_status=FieldStatus.PRESENT,
        evidence=[
            (
                "Qualifications: Degree in Computer Science or at least one year of "
                "software-testing experience."
            )
        ],
        responsibilities="Generic corporate introduction and fraud warning",
    )
    embed = posting_embed(job, 42)
    education = next(field.value for field in embed.fields if field.name == "학력")
    assert "or at least one year of software-testing experience" in education
    assert not any(field.name == "원문 발췌" for field in embed.fields)


def test_verified_mandatory_degree_paths_are_displayed_together():
    job = Job(
        company="Example",
        title="Software Engineer",
        url="https://example.com/jobs/qa",
        source="greenhouse:example",
        education_text="degree in computer science",
        evidence=[
            "Qualifications: Bachelor’s or Master’s degree in Computer Science, Engineering, or a related field."
        ],
    )
    embed = posting_embed(job, 42)
    education = next(field.value for field in embed.fields if field.name == "학력")
    assert education.startswith("Bachelor’s or Master’s degree")


def test_stale_search_evidence_shows_a_staleness_warning_not_a_silent_old_date():
    """Phase 3 (V2.1): a SEARCH_EVIDENCE_ONLY job is never re-crawled, so an old
    verified_at must be flagged, not presented as if it were current."""
    from datetime import timedelta

    fresh = Job(
        company="Example",
        title="Backend Engineer",
        url="https://careers.example.com/jobs/1",
        source="codex-search:corporate:careers.example.com",
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=1),
    )
    fresh_embed = posting_embed(fresh, 1)
    fresh_field = next(field for field in fresh_embed.fields if field.name.startswith("출처"))
    assert "재검토 필요" not in fresh_field.value

    stale = fresh.model_copy(update={"verified_at": datetime.now(UTC) - timedelta(days=20)})
    stale_embed = posting_embed(stale, 1)
    stale_field = next(field for field in stale_embed.fields if field.name.startswith("출처"))
    assert "재검토 필요" in stale_field.value
    assert "20일 전 확인됨" in stale_field.value

    # Original-board-verified postings are re-checked by the ATS collectors themselves,
    # so the same old timestamp must not get the search-evidence staleness warning.
    original = fresh.model_copy(
        update={
            "evidence_state": EvidenceState.VERIFIED_ORIGINAL,
            "verified_at": datetime.now(UTC) - timedelta(days=20),
        }
    )
    original_embed = posting_embed(original, 1)
    original_field = next(field for field in original_embed.fields if field.name.startswith("출처"))
    assert "재검토 필요" not in original_field.value


def test_summary_embed_states_and_versioned_payload():
    summary = Summary(
        discovered=9,
        verified=9,
        eligible=1,
        created=1,
        notified=1,
        rejected=8,
        categories={"JUNIOR": 1},
        collector_status={
            "greenhouse": "SUCCESS",
            "lever": "SUCCESS",
            "codex_baseline": "DISABLED",
            "codex_expanded": "DISABLED",
        },
        duration_seconds=5.2,
    )
    payload = summary_payload(
        summary, "2026-12-05", [], existing=0, next_run="2026-12-06 07:00 KST"
    )
    embed = summary_embed_from_payload(payload)
    assert embed.title == "일일 채용공고 수집 결과"
    assert "토요일" in embed.description
    assert "새로운 채용공고 1건" in embed.description
    assert "주니어 개발: 1건" in str(embed.to_dict())
    assert "Codex 기본 검색: 비활성화" in str(embed.to_dict())
    assert "JUNIOR" not in str(embed.to_dict())
    assert "codex_baseline" not in str(embed.to_dict())
    assert embed.footer.text == "Gujigi summary:2026-12-05"
    assert len(embed) <= 6000
    assert summary_embed_from_payload("<@42> legacy summary") is None
    assert (
        summary_embed_from_payload(json.dumps(json.loads(payload), separators=(",", ":"))).title
        == embed.title
    )
    with pytest.raises(ValueError, match="unsupported"):
        summary_embed_from_payload('{"kind":"gujigi.daily-summary.v9"}')
    assert (
        "새로 발송할 채용공고는 없어요"
        in summary_embed(
            Summary(collector_status={"lever": "SUCCESS"}), "2026-12-05", []
        ).description
    )
    failed = summary_embed(
        Summary(failures=1, collector_status={"lever": "FAILED"}), "2026-12-05", []
    )
    assert "완료하지 못했어요" in failed.description
    assert failed.color.value != embed.color.value
    pending = summary_embed(Summary(pending=1), "2026-12-05", [])
    assert "전송 대기" in pending.description


@pytest.mark.asyncio
async def test_new_summary_delivery_and_footer_only_reconciliation(tmp_path):
    class Channel:
        def __init__(self):
            self.messages = []

        async def send(self, content, *, embed, allowed_mentions):
            message = SimpleNamespace(
                id=501, content=content, embeds=[embed], author=SimpleNamespace(id=1)
            )
            self.messages.append(message)
            assert not allowed_mentions.everyone
            assert len(allowed_mentions.users) == 1
            return message

        async def history(self, *, limit):
            for message in self.messages[:limit]:
                yield message

    store = Store(tmp_path / "summary-v2.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot._connection.user = SimpleNamespace(id=1)
    channel = Channel()
    bot.channels_by_name["수집-요약"] = channel
    try:
        payload = summary_payload(Summary(notified=1), "2026-12-05", [])
        await store.prepare_daily_summary("2026-12-05", payload)
        assert await bot.send_daily_summary("2026-12-05")
        assert len(channel.messages) == 1
        assert channel.messages[0].embeds[0].footer.text == "Gujigi summary:2026-12-05"
        assert await bot.send_daily_summary("2026-12-05")
        assert len(channel.messages) == 1
        channel.messages[0].content = ""
        async with store.connect() as db:
            await db.execute(
                "UPDATE daily_summaries SET state='UNCERTAIN',message_id=NULL "
                "WHERE local_date='2026-12-05'"
            )
            await db.commit()
        assert await bot.send_daily_summary("2026-12-05")
        assert len(channel.messages) == 1
        assert (await store.daily_summary("2026-12-05"))[0] == "SENT"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_historical_refresh_edits_only_bot_owned_matching_message(tmp_path):
    store = Store(tmp_path / "refresh.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="greenhouse:example",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    assert await store.mark_sending(job_id, "BACKEND")
    await store.mark_sent(job_id, "BACKEND", 123)
    edits = []

    class Channel:
        author_id = 1

        async def fetch_message(self, message_id):
            assert message_id == 123

            async def edit(**kwargs):
                edits.append(kwargs)

            return SimpleNamespace(
                author=SimpleNamespace(id=self.author_id),
                embeds=[SimpleNamespace(footer=SimpleNamespace(text=f"Gujigi job:{job_id}"))],
                edit=edit,
            )

    bot = GujigiBot(store, {}, 42, 5)
    bot._connection.user = SimpleNamespace(id=1)
    channel = Channel()
    bot.channels_by_name["백엔드"] = channel
    try:
        assert await bot.refresh_existing_presentation()
        assert len(edits) == 1
        assert edits[0]["embed"].footer.text == f"Gujigi job:{job_id}"
        assert not edits[0]["allowed_mentions"].everyone
        assert any(
            item.custom_id == f"gujigi:favorite:{job_id}"
            for item in edits[0]["view"].children
            if item.custom_id
        )
        channel.author_id = 999
        assert await bot.refresh_existing_presentation()
        assert len(edits) == 1
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_historical_refresh_enriches_verified_role_section_without_resending(
    tmp_path, monkeypatch
):
    store = Store(tmp_path / "lever-refresh.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://jobs.lever.co/example/123",
        source="lever:example",
        external_id="123",
        category=Category.BACKEND,
        responsibilities="Company introduction",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    assert await store.mark_sending(job_id, "BACKEND")
    await store.mark_sent(job_id, "BACKEND", 321)
    candidate = job.model_copy(
        update={
            "responsibilities": "• Design APIs",
            "responsibilities_are_role_specific": True,
        }
    )

    class Collector:
        def __init__(self, sites):
            assert sites == {"Example": "example"}

        async def collect(self):
            return [candidate]

    monkeypatch.setattr("gujigi.bot.LeverCollector", Collector)
    edits = []

    class Channel:
        async def fetch_message(self, message_id):
            assert message_id == 321

            async def edit(**kwargs):
                edits.append(kwargs)

            return SimpleNamespace(
                author=SimpleNamespace(id=1),
                embeds=[SimpleNamespace(footer=SimpleNamespace(text=f"Gujigi job:{job_id}"))],
                edit=edit,
            )

    bot = GujigiBot(store, {}, 42, 5, lever_sites={"Example": "example"})
    bot._connection.user = SimpleNamespace(id=1)
    bot.channels_by_name["백엔드"] = Channel()
    try:
        assert await bot.refresh_existing_presentation()
        assert edits[0]["embed"].fields[8].name == "주요 업무"
        assert "Design APIs" in edits[0]["embed"].fields[8].value
        assert (await store.job(job_id)).responsibilities_are_role_specific
        assert await store.message_id(job_id, "BACKEND") == "321"
        assert await store.counts() == (1, 0)
    finally:
        await bot.close()
