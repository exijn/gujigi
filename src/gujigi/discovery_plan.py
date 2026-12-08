"""Small, rotating Korean-first query groups within one Codex execution."""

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


def search_plan(
    day: date, *, expanded: bool = False, weights: tuple[int, ...] = DEFAULT_WEIGHTS
) -> tuple[str, ...]:
    """Three grouped searches; weights guide search effort, never eligibility."""
    if len(weights) != 5 or any(weight < 0 for weight in weights) or sum(weights) != 100:
        raise ValueError("invalid Codex region weights")
    # Smooth weighted rotation gives each region its configured share over time.
    scores = [0] * len(weights)
    slots = []
    for _ in range(20):
        scores = [score + weight for score, weight in zip(scores, weights, strict=True)]
        chosen = max(range(len(weights)), key=lambda index: scores[index])
        slots.append(REGION_ORDER[chosen])
        scores[chosen] -= 100
    if not slots:
        return ()
    offset = day.toordinal() * 3 + (3 if expanded else 0)
    selected = [slots[(offset + step) % len(slots)] for step in range(3)]
    baseline_queries = set(search_plan(day, weights=weights)) if expanded else set()
    queries = []
    for step, region in enumerate(selected):
        options = QUERIES[region]
        start = (day.toordinal() + step + int(expanded)) % len(options)
        query = next(
            (
                options[(start + offset) % len(options)]
                for offset in range(len(options))
                if options[(start + offset) % len(options)] not in baseline_queries
            ),
            options[start],
        )
        queries.append(query)
    return tuple(queries)
