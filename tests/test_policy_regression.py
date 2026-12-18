from gujigi.collectors import plain
from gujigi.models import Category, Grade, Job, MatchState
from gujigi.policy import (
    assess_qualification,
    business_type,
    classify,
    disqualified,
    extract_technologies,
    is_it_role,
    mandatory_degree,
    mandatory_text,
    matches_keyword,
    minimum_experience,
)


def posting(**changes):
    values = {
        "company": "Example",
        "title": "Junior Backend Engineer",
        "url": "https://example.com/jobs/1",
        "source": "fixture",
        "employment_type": "Full-time",
        "education_text": None,
    }
    values.update(changes)
    return Job(**values)


def test_korean_career_and_education_policy():
    assert (
        assess_qualification(posting(career_text="\uc2e0\uc785", entry_level=True)).experience
        != MatchState.MISMATCH
    )
    assert (
        assess_qualification(
            posting(min_years=2, career_text="\uacbd\ub825 2\ub144 \uc774\uc0c1")
        ).experience
        == MatchState.MATCH
    )
    assert (
        assess_qualification(
            posting(min_years=3, career_text="\uacbd\ub825 3\ub144 \uc774\uc0c1")
        ).experience
        == MatchState.MISMATCH
        and not disqualified(posting(min_years=3, career_text="\uacbd\ub825 3\ub144 \uc774\uc0c1"))[
            0
        ]
    )
    assert (
        assess_qualification(posting(education_text="\ub300\uc878 \uc6b0\ub300")).education
        != MatchState.MISMATCH
    )
    assert (
        assess_qualification(posting(education_text="\ub300\uc878 \ud544\uc218")).education
        == MatchState.MISMATCH
    )
    assert (
        assess_qualification(posting(education_text="\uc804\ubb38\ub300 \uc774\uc0c1")).education
        == MatchState.MISMATCH
    )
    assert (
        assess_qualification(posting(education_text="Bachelor's degree")).education
        == MatchState.MISMATCH
    )
    assert (
        assess_qualification(posting(title="Game Security Engineer (5년 이상)")).experience
        == MatchState.MISMATCH
    )
    assert (
        assess_qualification(posting(title="Backend Engineer (3+ years)")).experience
        == MatchState.MISMATCH
    )


def test_employment_scope():
    assert not disqualified(posting(employment_type="\uc815\uaddc\uc9c1"))[0]
    assert not disqualified(posting(employment_type="\uacc4\uc57d\uc9c1"))[0]
    assert not disqualified(posting(employment_type="\ucc44\uc6a9\uc5f0\uacc4\ud615 \uc778\ud134"))[
        0
    ]
    assert (
        not disqualified(posting(employment_type="\uc77c\ubc18 \uc778\ud134"))[0]
        and assess_qualification(
            posting(employment_type="\uc77c\ubc18 \uc778\ud134")
        ).employment_type
        == MatchState.NOT_APPLICABLE
    )
    assert not disqualified(posting(employment_type="Part-time"))[0]
    assert (
        not disqualified(posting(employment_type=None))[0]
        and assess_qualification(posting(employment_type=None)).employment_type
        == MatchState.UNKNOWN
    )


def test_preferred_experience_does_not_become_mandatory():
    text = "Required Qualifications: Python. Preferred Qualifications: 5 years experience."
    assert "5 years" not in mandatory_text(text)
    assert (
        assess_qualification(posting(min_years=3, entry_level=True)).experience
        == MatchState.MISMATCH
        and not disqualified(posting(min_years=3, entry_level=True))[0]
    )
    assert minimum_experience("2+ years shipping production software") == 2
    assert minimum_experience("At least 3 years of experience") == 3
    assert minimum_experience("At least three years of experience") == 3
    assert minimum_experience("Two to four years of professional experience") == 2
    assert minimum_experience("Three years of experience preferred") is None
    assert minimum_experience("The company has operated for three years.") is None
    assert minimum_experience("\uacbd\ub825 3\ub144 \uc774\ud558") is None
    assert minimum_experience("Required: Python. Preferred Qualifications: 5+ years") is None
    assert mandatory_degree("Bachelor's degree required")
    assert mandatory_degree("\ub300\ud559 \uc878\uc5c5 \ud544\uc218")
    assert mandatory_degree("BA required")
    assert mandatory_degree("Bachelor's degree preferred") is None
    assert minimum_experience("Three projects; 3 years of experience preferred") is None
    assert minimum_experience("Preferred: 4+ years of experience") is None
    assert minimum_experience("\uacbd\ub825 3\ub144 \uc774\uc0c1 \uc6b0\ub300") is None
    assert mandatory_degree("Engineering degree preferred") is None
    assert mandatory_degree("\uacf5\ud559 \ud559\uc704 \uc6b0\ub300") is None
    assert mandatory_degree("Engineering degree, preferred in Computer Science")
    assert mandatory_degree("Qualifications: Degree in Computer Science. Python experience.")
    assert mandatory_degree(
        "Qualifications: Degree in Software Engineering or at least 3 years of experience."
    )
    assert (
        mandatory_degree(
            "Qualifications: Degree in Software Engineering or at least one year of experience."
        )
        is None
    )
    assert mandatory_degree(
        "Requirements Basic Qualifications 0–5 years. Bachelor's degree in Computer Science."
    )
    assert (
        mandatory_degree(
            "Requirements Basic Qualifications Bachelor's degree in Computer Science preferred."
        )
        is None
    )


def test_category_uses_role_not_generic_description():
    assert classify("Junior Backend Engineer", "PM works with team") == Category.BACKEND
    assert classify("Junior DevOps Engineer") == Category.DEVOPS
    assert classify("Software Engineer - Autonomy", "Leveling (Junior/Mid)") == Category.JUNIOR
    assert classify("Construction PM") == Category.OTHER
    assert not is_it_role("Junior Business Development Manager")
    assert is_it_role("Full Stack Developer")
    assert is_it_role(
        "QA Engineer",
        "Design and build an automated testing framework for backend services.",
    )
    assert not is_it_role("QA Engineer", "Conduct manual testing and report bugs.")


def test_escaped_html_is_decoded_before_text_extraction():
    assert plain("&lt;p&gt;Build automated tests &amp; review results&lt;/p&gt;") == (
        "Build automated tests & review results"
    )


def test_technology_boundaries_and_evidence_based_business_type():
    assert "Java" not in extract_technologies("JavaScript and Golang")
    assert "Go" not in extract_technologies("Golang")
    assert extract_technologies("Java, Kotlin, Spring Boot and Redis") == [
        "Spring Boot",
        "Java",
        "Kotlin",
        "Redis",
    ]
    assert business_type("SI project") == "SI"
    assert (
        business_type("\uc790\uc0ac \uc11c\ube44\uc2a4 \uac1c\ubc1c")
        == "\uc790\uc0ac \uc11c\ube44\uc2a4"
    )
    assert business_type("standard software company") is None
    assert matches_keyword("Go Backend Engineer", "Go")
    assert not matches_keyword("Golang Backend Engineer", "Go")
    assert (
        classify("\uc8fc\ub2c8\uc5b4 \uc18c\ud504\ud2b8\uc6e8\uc5b4 \uac1c\ubc1c\uc790")
        == Category.JUNIOR
    )


def test_technology_equivalents_are_recognized_without_claiming_identity():
    """Spec 10.2: Spring~Spring Boot, Postgres~PostgreSQL, JPA~Hibernate are reasonable
    equivalents -- the match keeps the job's own wording, not a silently substituted one."""
    from gujigi.profile import core_technology_overlap

    assert core_technology_overlap(["Postgres"]) == ["Postgres"]
    assert core_technology_overlap(["Spring"]) == ["Spring"]
    assert core_technology_overlap(["Hibernate"]) == ["Hibernate"]
    assert core_technology_overlap(["Docker Compose"]) == ["Docker Compose"]
    assert core_technology_overlap(["Ruby on Rails"]) == []  # no fabricated equivalence


def test_relevant_experience_matches_real_project_keywords():
    from gujigi.profile import relevant_experience_for

    assert "Washer" in relevant_experience_for(
        "담당 업무: production incident investigation and user support for a live service."
    )
    assert "GSMC" in relevant_experience_for(
        "We need Redis-related work and GraphQL API design for a cross-functional team."
    )
    assert relevant_experience_for("Marketing copywriting for social media campaigns.") == []
    # A bare technology mention alone (no actual responsibility/experience match) must not
    # claim project relevance -- that overclaims match strength; technology overlap should
    # go through core_technology_overlap instead (see V2 independent review finding #2).
    assert "GSMC" not in relevant_experience_for("We use Redis as our cache layer.")


def test_grade_reaches_s_via_relevant_experience_without_exact_technology_overlap():
    """Spec 10: V1 only graded on exact technology-name overlap -- V2 must also recognize
    the owner's actual project experience, even when the posting's tech-stack list is empty."""
    job = posting(
        category=Category.BACKEND,
        entry_level=True,
        min_years=0,
        education_text="학력무관",
        responsibilities="Own production service operations and incident response for a new service.",
        evidence=[],
    )
    assessment = assess_qualification(job)
    assert assessment.relevant_experience  # GOMS/Washer keywords present
    assert not assessment.unresolved
    assert assessment.grade == Grade.S


def test_delivery_priority_orders_by_grade_then_verified_urgency():
    from datetime import date, timedelta

    from gujigi.models import EvidenceState
    from gujigi.policy import delivery_priority

    s_grade = posting(recommendation_grade=Grade.S)
    c_grade = posting(recommendation_grade=Grade.C, url="https://example.com/jobs/2")
    assert delivery_priority(s_grade) < delivery_priority(c_grade)

    urgent = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        deadline=date.today() + timedelta(days=1),
        url="https://example.com/jobs/3",
    )
    not_urgent = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        deadline=date.today() + timedelta(days=30),
        url="https://example.com/jobs/4",
    )
    assert delivery_priority(urgent) < delivery_priority(not_urgent)

    # An unverified (search-evidence-only) deadline must not create misleading urgency.
    unverified_urgent = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        deadline=date.today() + timedelta(days=1),
        url="https://example.com/jobs/5",
    )
    verified_calm = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        url="https://example.com/jobs/6",
    )
    assert delivery_priority(unverified_urgent) == delivery_priority(verified_calm)


def test_delivery_priority_uses_real_job_id_as_recency_tiebreaker():
    """Independent review finding #3: the recency tiebreaker must come from an actual
    job_id, not a hardcoded placeholder that only worked by accident via stable sort."""
    from gujigi.policy import delivery_priority

    same_grade_a = posting(recommendation_grade=Grade.A, url="https://example.com/jobs/10")
    same_grade_b = posting(recommendation_grade=Grade.A, url="https://example.com/jobs/11")
    assert delivery_priority(same_grade_a, job_id=5) < delivery_priority(same_grade_b, job_id=9)
    assert delivery_priority(same_grade_a, job_id=9) > delivery_priority(same_grade_b, job_id=5)


def test_delivery_priority_uses_feedback_signal_as_a_bounded_within_grade_tiebreaker():
    """V2.2 Phase 5: a positive personalization signal orders a posting ahead of, and a
    negative one behind, same-grade/same-urgency postings with no signal -- but it must
    never change the grade ranking itself (qualification stays independent of learned
    preference)."""
    from gujigi.policy import delivery_priority

    no_signal = posting(recommendation_grade=Grade.A, url="https://example.com/jobs/20")
    liked = posting(
        recommendation_grade=Grade.A,
        personalization_signal="positive",
        url="https://example.com/jobs/21",
    )
    disliked = posting(
        recommendation_grade=Grade.A,
        personalization_signal="negative",
        url="https://example.com/jobs/22",
    )
    assert delivery_priority(liked) < delivery_priority(no_signal) < delivery_priority(disliked)
    # A positive signal on a lower grade must never outrank a higher grade -- the grade
    # tier always wins first.
    higher_grade_no_signal = posting(
        recommendation_grade=Grade.S, url="https://example.com/jobs/23"
    )
    lower_grade_liked = posting(
        recommendation_grade=Grade.A,
        personalization_signal="positive",
        url="https://example.com/jobs/24",
    )
    assert delivery_priority(higher_grade_no_signal) < delivery_priority(lower_grade_liked)


def test_delivery_priority_deprioritizes_stale_unverified_evidence():
    """V2.2 Phase 7: a SEARCH_EVIDENCE_ONLY posting past STALE_EVIDENCE_DAYS has no
    approved way to re-confirm it is still open -- within the same grade/urgency tier, a
    fresher lead is sent first. This must never exclude the stale one outright (it can
    still be sent, just later), and must not apply to VERIFIED_ORIGINAL/PLATFORM jobs
    (those are re-checked by the ATS collectors themselves, not stale by this measure)."""
    from datetime import UTC, datetime, timedelta

    from gujigi.models import STALE_EVIDENCE_DAYS, EvidenceState
    from gujigi.policy import delivery_priority

    fresh = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=1),
        url="https://example.com/jobs/30",
    )
    stale = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        verified_at=datetime.now(UTC) - timedelta(days=STALE_EVIDENCE_DAYS + 1),
        url="https://example.com/jobs/31",
    )
    assert delivery_priority(fresh) < delivery_priority(stale)

    old_but_verified_original = posting(
        recommendation_grade=Grade.A,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        verified_at=datetime.now(UTC) - timedelta(days=STALE_EVIDENCE_DAYS + 1),
        url="https://example.com/jobs/32",
    )
    assert delivery_priority(fresh) == delivery_priority(old_but_verified_original)


def test_cross_platform_duplicate_note_flags_same_company_similar_title_different_source():
    """Phase 4 (V2.1): the real Tideflo case -- same company, near-identical title
    (one side adds a region name), different platforms, no shared identifier."""
    from gujigi.policy import cross_platform_duplicate_note

    job = posting(
        company="타이드플로",
        title="JAVA/JSP 백엔드 개발자 (광주)",
        source="codex-search:zighang",
    )
    existing = [(19, "타이드플로", "JAVA/JSP 백엔드 개발자", "codex-search:saramin", None)]
    note = cross_platform_duplicate_note(job, existing)
    assert note is not None
    assert "#19" in note
    assert "saramin" in note


def test_cross_platform_duplicate_note_ignores_same_source_and_different_company():
    from gujigi.policy import cross_platform_duplicate_note

    job = posting(company="Example", title="Backend Engineer", source="codex-search:saramin")
    same_source = [(1, "Example", "Backend Engineer", "codex-search:saramin", None)]
    assert cross_platform_duplicate_note(job, same_source) is None

    different_company = [(2, "Other Co", "Backend Engineer", "codex-search:zighang", None)]
    assert cross_platform_duplicate_note(job, different_company) is None


def test_cross_platform_duplicate_note_never_merges_unrelated_roles_at_the_same_company():
    """Explicit instruction: do not flag merely because the company matches -- the title
    must also be highly similar, not just share a company name across different roles."""
    from gujigi.policy import cross_platform_duplicate_note

    job = posting(company="Example", title="Backend Engineer", source="codex-search:saramin")
    unrelated_role = [(3, "Example", "Marketing Manager", "codex-search:zighang", None)]
    assert cross_platform_duplicate_note(job, unrelated_role) is None


def test_cross_platform_duplicate_note_uses_stronger_wording_at_high_confidence():
    """V2.2 Phase 8: near-exact title match AND matching stated location is strong
    enough evidence for a more assertive note -- still never a merge/suppression."""
    from gujigi.policy import cross_platform_duplicate_note

    job = posting(
        company="타이드플로",
        title="JAVA/JSP 백엔드 개발자",
        location="광주 남구",
        source="codex-search:zighang",
    )
    existing = [(20, "타이드플로", "JAVA/JSP 백엔드 개발자", "codex-search:saramin", "광주 남구")]
    note = cross_platform_duplicate_note(job, existing)
    assert note is not None
    assert "매우 높" in note
    assert "#20" in note

    # Same near-exact title, but no location given on one side -- not enough evidence
    # for the stronger wording, falls back to the ordinary advisory note.
    job_no_location = posting(
        company="타이드플로", title="JAVA/JSP 백엔드 개발자", source="codex-search:zighang2"
    )
    weaker_note = cross_platform_duplicate_note(job_no_location, existing)
    assert weaker_note is not None
    assert "매우 높" not in weaker_note


def test_age_restricted_roles_are_excluded_regardless_of_technical_match():
    """Phase 5 (V2.1): the owner is a high-school student -- a categorical safety
    exclusion for youth-protection-restricted job categories, independent of exact age."""
    excluded, reason = disqualified(posting(title="백엔드 개발자 (유흥주점 포스 시스템 운영)"))
    assert excluded
    assert reason == "age_restricted_role"
    not_excluded, _ = disqualified(posting(title="Junior Backend Engineer"))
    assert not not_excluded


def test_availability_fit_is_independent_of_grade_and_only_flags_immediate_start_conflicts():
    """Phase 6 (V2.1): availability is its own dimension -- it must never change the
    grade, and most postings (which state no start date at all) stay UNKNOWN rather than
    guessing."""
    from gujigi.profile import OWNER

    no_signal = assess_qualification(
        posting(title="Junior Backend Engineer", technologies=["Java", "Spring"])
    )
    assert no_signal.availability_fit == MatchState.UNKNOWN

    seasonal = assess_qualification(posting(title="겨울방학 백엔드 인턴", employment_type="인턴"))
    assert seasonal.availability_fit == MatchState.MATCH

    # V2.2 Phase 6: an internship *label* alone, with no date/duration evidence in the
    # posting's own text, must not be assumed compatible -- most internships never state
    # when they actually run, so this honestly stays UNKNOWN rather than guessing.
    undated_internship = assess_qualification(
        posting(title="백엔드 개발자 채용연계형 인턴", employment_type="인턴")
    )
    assert undated_internship.availability_fit == MatchState.UNKNOWN

    immediate = assess_qualification(
        posting(
            title="Junior Backend Engineer",
            technologies=["Java", "Spring"],
            responsibilities="즉시 입사 가능자 우대, 정규직 채용",
        )
    )
    assert immediate.availability_fit == MatchState.MISMATCH
    assert any("availability:" in note for note in immediate.mismatches)
    # Grade is driven by technical/qualification fit only -- an availability conflict on
    # an otherwise strong technical match must not silently downgrade it.
    strong_match_without_availability_conflict = assess_qualification(
        posting(title="Junior Backend Engineer", technologies=["Java", "Spring"])
    )
    assert immediate.grade == strong_match_without_availability_conflict.grade
    assert OWNER.fulltime_available_from in next(
        note for note in immediate.mismatches if note.startswith("availability:")
    )
