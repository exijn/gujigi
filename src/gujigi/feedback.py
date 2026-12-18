"""Bounded, explainable personalization from the owner's own favorites/application
history -- never a hidden score adjustment, never a grade change, and never acted on
from too small a sample to mean anything (see MIN_FEEDBACK_SAMPLES).
"""

# A single favorited or applied-to job mentioning a technology tells us almost nothing
# about a broad preference; this is a deliberately conservative starting threshold, not
# independently tuned against real usage yet.
MIN_FEEDBACK_SAMPLES = 3


def technology_feedback_counts(
    jobs: list[tuple[list[str], str]],
) -> tuple[dict[str, int], dict[str, int]]:
    """`jobs` is (technologies, signal) pairs where signal is "positive" (favorited or
    applied/interview/offer) or "negative" (explicitly marked not interested). Returns
    (positive_counts, negative_counts) keyed by casefolded technology name."""
    positive: dict[str, int] = {}
    negative: dict[str, int] = {}
    for technologies, signal in jobs:
        target = positive if signal == "positive" else negative if signal == "negative" else None
        if target is None:
            continue
        for name in technologies:
            key = name.casefold()
            target[key] = target.get(key, 0) + 1
    return positive, negative


def personalization_note(
    job_technologies: list[str],
    positive_counts: dict[str, int],
    negative_counts: dict[str, int],
) -> tuple[str | None, str | None]:
    """Returns (note, signal). The note is owner-facing explanatory text; signal is
    "positive"/"negative"/None, used by policy.delivery_priority as a bounded ordering
    tiebreaker *within* a grade -- it never changes the grade itself (qualification
    stays independent of learned preference) and never suppresses any posting. Only
    technologies with at least MIN_FEEDBACK_SAMPLES matching signals are mentioned, so a
    single favorite or one "not interested" posting never generalizes to a trend."""
    matched_positive = sorted(
        {
            name
            for name in job_technologies
            if positive_counts.get(name.casefold(), 0) >= MIN_FEEDBACK_SAMPLES
        }
    )
    matched_negative = sorted(
        {
            name
            for name in job_technologies
            if negative_counts.get(name.casefold(), 0) >= MIN_FEEDBACK_SAMPLES
        }
    )
    if matched_positive and not matched_negative:
        return (
            f"{', '.join(matched_positive)} 관련 공고에 즐겨찾기·지원 이력이 여러 건 있음",
            "positive",
        )
    if matched_negative and not matched_positive:
        return (
            f"{', '.join(matched_negative)} 관련 공고를 이전에 여러 번 관심 없음으로 표시함",
            "negative",
        )
    return None, None
