"""Research task planning: combines region and role-group rotation into search queries.

The number of queries actually produced is driven by the caller's research mode
(codex_worker.RESEARCH_MODES["queries"]), not a fixed constant -- this is what connects
ECONOMY/NORMAL/DEEP to the actual executed plan instead of only changing prompt wording.
"""

from datetime import date

REGION_ORDER = ("SEOUL", "GYEONGGI_INCHEON", "GWANGJU_JEONNAM", "OTHER_KOREA", "DOMESTIC_REMOTE")
DEFAULT_WEIGHTS = (35, 30, 20, 10, 5)
QUERIES = {
    "SEOUL": (
        "서울 백엔드 개발자 신입 채용",
        "가산·구로 Java 개발자 학력무관 채용",
        "마곡·성수 주니어 개발자 채용",
    ),
    "GYEONGGI_INCHEON": (
        "판교·성남 Spring 백엔드 신입 채용",
        "경기·인천 SI 개발자 경력무관 채용",
        "수원·용인 클라우드 엔지니어 신입 채용",
    ),
    "GWANGJU_JEONNAM": (
        "광주광역시 소프트웨어 개발자 신입 채용",
        "광주 첨단지구 Java·SI 개발자 채용",
        "나주·전남 백엔드 개발자 학력무관 채용",
    ),
    "OTHER_KOREA": ("대전·세종·부산 신입 개발자 채용", "대구·전북·강원 소프트웨어 개발자 채용"),
    "DOMESTIC_REMOTE": (
        "대한민국 거주 가능 원격 백엔드 개발자 채용",
        "국내 거주 원격 주니어 개발자 채용",
    ),
}

# Role-group search effort preferences (spec 6.2). Configurable allocation of research
# effort, not a delivery quota or an exclusion rule -- a role not drawn this run is simply
# not searched for this run, never excluded from qualification or delivery.
ROLE_GROUP_ORDER = (
    "JVM_BACKEND",
    "GENERAL_BACKEND",
    "JUNIOR_DEGREE_FLEX",
    "INTERNSHIP",
    "PM_PLANNING",
    "DEVOPS_CLOUD",
    "FULLSTACK_SI",
    "AI_OTHER",
)
DEFAULT_ROLE_WEIGHTS = (30, 20, 15, 10, 10, 7, 5, 3)
ROLE_QUERIES = {
    "JVM_BACKEND": (
        "Java 백엔드 개발자 채용",
        "Kotlin Spring Boot 백엔드 개발자 채용",
        "Spring Boot 서버 개발자 채용",
    ),
    "GENERAL_BACKEND": (
        "백엔드 서버 개발자 채용",
        "API 개발자 채용",
        "서버 개발자 신입 채용",
    ),
    "JUNIOR_DEGREE_FLEX": (
        "학력무관 개발자 채용",
        "신입 소프트웨어 개발자 채용",
        "경력무관 개발자 채용",
    ),
    "INTERNSHIP": (
        "백엔드 개발 인턴 채용",
        "소프트웨어 개발 인턴 채용",
        "개발 인턴십 채용",
    ),
    "PM_PLANNING": (
        "테크니컬 PM 채용",
        "프로덕트 매니저 채용",
        "서비스 기획자 채용",
    ),
    "DEVOPS_CLOUD": (
        "DevOps 엔지니어 채용",
        "클라우드 엔지니어 채용",
        "인프라 엔지니어 채용",
    ),
    "FULLSTACK_SI": (
        "풀스택 개발자 채용",
        "SI SM 개발자 채용",
    ),
    "AI_OTHER": (
        "AI 애플리케이션 개발자 채용",
        "개발 자동화 엔지니어 채용",
    ),
}


def adaptive_region_weights(
    base_weights: tuple[int, ...],
    region_stats: dict[str, dict[str, int]],
    *,
    max_shift: int = 10,
) -> tuple[int, ...]:
    """Nudge the configured region allocation toward regions with below-average measured
    yield and away from regions that are already well-covered (Phase 2.5). This only ever
    reallocates effort -- it never excludes a region (every weight stays >= 1 if its base
    weight was > 0), and the shift per region is capped by `max_shift` percentage points so
    one unusually quiet or unusually busy day cannot swing the whole plan.

    `region_stats` is Store.region_statistics(): cumulative {region: {verified, eligible,
    search_evidence_only}}. A region with no recorded history yet is treated as neutral
    (average), not penalized for being new.
    """
    if len(base_weights) != len(REGION_ORDER):
        raise ValueError("invalid Codex region weights")
    yields = []
    for region in REGION_ORDER:
        stats = region_stats.get(region, {})
        yields.append(
            stats.get("eligible", 0) * 2
            + stats.get("verified", 0)
            + stats.get("search_evidence_only", 0)
        )
    total_yield = sum(yields)
    if total_yield == 0:
        return base_weights
    average = total_yield / len(yields)
    adjusted = []
    for weight, measured in zip(base_weights, yields, strict=True):
        if weight == 0:
            adjusted.append(0)
            continue
        # Below-average yield -> shift up; above-average -> shift down. Proportional to how
        # far from average, capped at max_shift in either direction.
        relative = (average - measured) / average if average else 0.0
        shift = max(-max_shift, min(max_shift, round(relative * max_shift)))
        adjusted.append(max(1, weight + shift))
    # Renormalize to sum exactly 100 without reintroducing a zero for a once-nonzero region.
    total = sum(adjusted)
    normalized = [round(value * 100 / total) for value in adjusted]
    drift = 100 - sum(normalized)
    if drift and normalized:
        largest = max(range(len(normalized)), key=lambda i: normalized[i])
        normalized[largest] += drift
    return tuple(max(0, value) for value in normalized)


def parse_weights(value: str | None) -> tuple[int, ...]:
    if not value:
        return DEFAULT_WEIGHTS
    try:
        weights = tuple(int(part.strip()) for part in value.split(","))
    except ValueError as exc:
        raise ValueError("invalid Codex region weights") from exc
    if (
        len(weights) != 5
        or any(weight < 0 or weight > 100 for weight in weights)
        or sum(weights) != 100
    ):
        raise ValueError("Codex region weights must be five nonnegative percentages summing to 100")
    return weights


def _weighted_rotation(weights: tuple[int, ...], length: int = 20) -> list[int]:
    """Smooth weighted round-robin: each index gets its configured share over `length` slots."""
    scores = [0] * len(weights)
    slots = []
    for _ in range(length):
        scores = [score + weight for score, weight in zip(scores, weights, strict=True)]
        chosen = max(range(len(weights)), key=lambda index: scores[index])
        slots.append(chosen)
        scores[chosen] -= 100
    return slots


def search_plan(
    day: date,
    *,
    expanded: bool = False,
    weights: tuple[int, ...] = DEFAULT_WEIGHTS,
    role_weights: tuple[int, ...] = DEFAULT_ROLE_WEIGHTS,
    query_count: int = 3,
) -> tuple[str, ...]:
    """Produce up to `query_count` distinct region+role combined queries.

    `query_count` is normally codex_worker.RESEARCH_MODES[mode]["queries"] (2/6/12 for
    ECONOMY/NORMAL/DEEP) -- this is what makes the research mode actually change how broadly
    the plan searches, not just the prompt's advisory wording.
    """
    if len(weights) != 5 or any(weight < 0 for weight in weights) or sum(weights) != 100:
        raise ValueError("invalid Codex region weights")
    if (
        len(role_weights) != len(ROLE_GROUP_ORDER)
        or any(weight < 0 for weight in role_weights)
        or sum(role_weights) != 100
    ):
        raise ValueError("invalid Codex role-group weights")
    if query_count < 1:
        return ()
    region_slots = _weighted_rotation(weights, max(20, query_count))
    role_slots = _weighted_rotation(role_weights, max(20, query_count))
    baseline_queries = (
        set(search_plan(day, weights=weights, role_weights=role_weights, query_count=query_count))
        if expanded
        else set()
    )
    base_offset = day.toordinal() * query_count + (query_count if expanded else 0)
    queries: list[str] = []
    seen: set[str] = set()
    for step in range(query_count):
        query = None
        for attempt in range(len(region_slots)):
            offset = base_offset + step + attempt
            region = REGION_ORDER[region_slots[offset % len(region_slots)]]
            role = ROLE_GROUP_ORDER[role_slots[offset % len(role_slots)]]
            region_options = QUERIES[region]
            role_options = ROLE_QUERIES[role]
            region_phrase = region_options[(day.toordinal() + step + attempt) % len(region_options)]
            role_phrase = role_options[(day.toordinal() + step + attempt) % len(role_options)]
            candidate = f"{region_phrase} / {role_phrase}"
            if candidate not in baseline_queries and candidate not in seen:
                query = candidate
                break
        if query is None:
            # Every rotation slot collided with the baseline or an already-picked query;
            # keep the original (still valid, just not guaranteed distinct) rather than drop it.
            region = REGION_ORDER[region_slots[(base_offset + step) % len(region_slots)]]
            role = ROLE_GROUP_ORDER[role_slots[(base_offset + step) % len(role_slots)]]
            query = f"{QUERIES[region][0]} / {ROLE_QUERIES[role][0]}"
        seen.add(query)
        queries.append(query)
    return tuple(queries)
