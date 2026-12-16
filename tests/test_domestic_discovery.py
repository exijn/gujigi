from collections import Counter
from datetime import date, timedelta

import pytest

from gujigi.company_origin import ORIGIN_EVIDENCE, employer_origin
from gujigi.discovery_plan import (
    DEFAULT_WEIGHTS,
    QUERIES,
    ROLE_GROUP_ORDER,
    ROLE_QUERIES,
    parse_weights,
    search_plan,
)
from gujigi.geography import (
    is_domestic_location,
    metric_region,
    posting_language,
    regions_for_location,
)


@pytest.mark.parametrize(
    ("location", "region"),
    [
        ("서울 강남구", "SEOUL"),
        ("Pangyo, Seongnam", "GYEONGGI_INCHEON"),
        ("경기 광주시", "GYEONGGI_INCHEON"),
        ("광주광역시 광산구", "GWANGJU_JEONNAM"),
        ("광주 동구", "GWANGJU_JEONNAM"),
        ("전남광주 동구", "GWANGJU_JEONNAM"),
        ("Gwangju Metropolitan City", "GWANGJU_JEONNAM"),
        ("나주 혁신도시", "GWANGJU_JEONNAM"),
        ("Busan, South Korea", "OTHER_KOREA"),
        ("Remote within South Korea", "DOMESTIC_REMOTE"),
        ("Gwangju", "UNKNOWN"),
        ("South Korea", "UNKNOWN"),
        ("Tokyo, Japan", "UNKNOWN"),
        ("North Korea", "UNKNOWN"),
        ("Seoul / Incheon", "MULTI_REGION"),
    ],
)
def test_authoritative_location_region(location, region):
    assert metric_region(location) == region


def test_domestic_location_uses_posting_location_not_company_identity():
    assert is_domestic_location("광주")
    assert is_domestic_location("Seoul / Incheon")
    assert not is_domestic_location("Tokyo, Japan")
    assert not is_domestic_location("North Korea")
    assert set(regions_for_location("서울 및 광주광역시")) == {"SEOUL", "GWANGJU_JEONNAM"}


def test_language_is_independent_of_employer_nationality():
    assert posting_language("백엔드 개발자", []) == "KOREAN"
    assert posting_language("Backend Engineer", ["Design reliable services"]) == "ENGLISH"
    assert posting_language("123", []) == "UNKNOWN"


def test_company_origin_requires_source_specific_first_party_evidence():
    assert employer_origin("greenhouse:krafton") == "DOMESTIC"
    assert employer_origin("lever:neowiz") == "DOMESTIC"
    assert employer_origin("lever:clovirtualfashion") == "DOMESTIC"
    assert employer_origin("lever:palantir") == "INTERNATIONAL"
    assert employer_origin("greenhouse:gitlab") == "INTERNATIONAL"
    assert employer_origin("greenhouse:moloco") == "INTERNATIONAL"
    assert employer_origin("lever:xsolla") == "INTERNATIONAL"
    assert employer_origin("workable:lvis-team") == "INTERNATIONAL"
    assert employer_origin("lever:gausslabs") == "UNKNOWN"
    assert employer_origin("greenhouse:unknown") == "UNKNOWN"
    assert all(evidence.startswith("https://") for _, evidence in ORIGIN_EVIDENCE.values())


def test_region_search_plan_rotates_within_existing_pass_budget():
    assert parse_weights(None) == DEFAULT_WEIGHTS
    assert parse_weights("30,30,20,15,5") == (30, 30, 20, 15, 5)
    with pytest.raises(ValueError):
        parse_weights("50,50")
    plans = [search_plan(date(2026, 12, day)) for day in range(1, 21)]
    assert all(1 <= len(plan) <= 3 for plan in plans)
    baseline = set(search_plan(date(2026, 12, 9)))
    expanded = set(search_plan(date(2026, 12, 9), expanded=True))
    assert baseline.isdisjoint(expanded)
    assert any("광주광역시" in " ".join(plan) for plan in plans)
    assert any("판교" in " ".join(plan) for plan in plans)
    assert any("서울" in " ".join(plan) for plan in plans)
    assert search_plan(date(2026, 12, 7), expanded=True) != search_plan(date(2026, 12, 7))
    allocation = Counter(
        next(region for region, phrases in QUERIES.items() if query.split(" / ")[0] in phrases)
        for offset in range(20)
        for query in search_plan(date(2026, 12, 8) + timedelta(days=offset))
    )
    assert tuple(allocation[region] for region in QUERIES) == (21, 18, 12, 6, 3)


def test_research_mode_query_count_actually_changes_the_plan():
    """The fix for V1 defect 5.1: ECONOMY/NORMAL/DEEP must produce a different number of
    actual queries, not just different prompt wording around the same fixed 3 queries."""
    day = date(2026, 12, 10)
    economy = search_plan(day, query_count=2)
    normal = search_plan(day, query_count=6)
    deep = search_plan(day, query_count=12)
    assert len(economy) == 2
    assert len(normal) == 6
    assert len(deep) == 12
    # Broader modes must cover more distinct role groups, not just repeat the same ones.
    normal_roles = {
        role
        for query in normal
        for role in ROLE_GROUP_ORDER
        if query.split(" / ")[1] in ROLE_QUERIES[role]
    }
    economy_roles = {
        role
        for query in economy
        for role in ROLE_GROUP_ORDER
        if query.split(" / ")[1] in ROLE_QUERIES[role]
    }
    assert len(normal_roles) >= len(economy_roles)
    assert len(normal_roles) > 1


def test_adaptive_region_weights_shifts_toward_underserved_regions():
    """Phase 2.5: measured yield, not just the static config, should move search effort."""
    from gujigi.discovery_plan import REGION_ORDER, adaptive_region_weights

    stats = {
        "SEOUL": {"verified": 125, "eligible": 20, "search_evidence_only": 5},
        "GWANGJU_JEONNAM": {"verified": 0, "eligible": 0, "search_evidence_only": 0},
    }
    adjusted = adaptive_region_weights(DEFAULT_WEIGHTS, stats)
    assert sum(adjusted) == 100
    assert len(adjusted) == 5
    by_region = dict(zip(REGION_ORDER, adjusted, strict=True))
    assert by_region["SEOUL"] < DEFAULT_WEIGHTS[0]  # over-served region loses some share
    assert by_region["GWANGJU_JEONNAM"] > DEFAULT_WEIGHTS[2]  # zero-yield region gains share
    # No measured history at all -> stay exactly at the configured baseline.
    assert adaptive_region_weights(DEFAULT_WEIGHTS, {}) == DEFAULT_WEIGHTS
    # A region never searched (weight 0) must never be reintroduced by the adaptation.
    assert adaptive_region_weights((0, 50, 25, 15, 10), stats)[0] == 0
