"""Owner recruitment profile: editable configuration, not fabricated claims.

Used only for internal relevance scoring and recommendation explanations. Never sent
to external search services as literal personal-identity keywords.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class OwnerProfile:
    name: str = "Han Euijun"
    school: str = "Gwangju Software Meister High School, Software Development Department"
    expected_graduation: str = "2028-01"
    primary_target: str = "junior backend developer"
    related_interests: tuple[str, ...] = (
        "technical PM",
        "project management",
        "product management",
        "DevOps",
        "server operations",
        "full-stack development",
        "AI application development",
        "development automation",
    )
    core_technologies: tuple[str, ...] = (
        "Kotlin",
        "Java",
        "Spring Boot",
        "JPA",
        "Hibernate",
        "MySQL",
        "MariaDB",
        "PostgreSQL",
        "Redis",
        "Docker",
        "Linux",
        "REST API",
        "GraphQL",
    )
    projects: tuple[str, ...] = ("GOMS", "Washer", "GSMC", "Poppy")
    # (project, keywords...) -- tuple of tuples, not a dict, so the frozen dataclass stays
    # hashable like its other fields.
    project_experience: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "GOMS",
            (
                "backend architecture",
                "API design",
                "database design",
                "authentication and authorization",
                "production service operations",
                "project management",
            ),
        ),
        (
            "Washer",
            (
                "backend maintenance",
                "external service integration",
                "production incident investigation",
                "user support",
                "team leadership",
            ),
        ),
        (
            "GSMC",
            (
                "backend development",
                "performance investigation",
                "Redis-related work",
                "GraphQL API design",
                "cross-functional team leadership",
                "requirements coordination",
            ),
        ),
        (
            "Poppy",
            (
                "server and agent integration",
                "deployment",
                "system operations",
            ),
        ),
    )
    public_profile_url: str = "https://exijn.com/"
    github_url: str = "https://github.com/exijn"
    winter_onsite_start: str = "2027-01-09"
    winter_onsite_end: str = "2027-02-28"
    fulltime_available_from: str = "2027-10"
    max_entry_level_years: int = 2
    geographic_preference: tuple[str, ...] = field(
        default_factory=lambda: (
            "SEOUL",
            "GYEONGGI_INCHEON",
            "GWANGJU_JEONNAM",
            "OTHER_KOREA",
            "DOMESTIC_REMOTE",
        )
    )


OWNER = OwnerProfile()

# Reasonable equivalents (spec 10.2), not a claim that two technologies are identical --
# just that relevant hands-on experience in one reasonably transfers to the other. Keys and
# values are casefolded; matching is symmetric (if A implies B, B also implies A here).
TECHNOLOGY_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "spring": ("spring boot",),
    "spring boot": ("spring",),
    "postgresql": ("postgres",),
    "postgres": ("postgresql",),
    "jpa": ("hibernate",),
    "hibernate": ("jpa",),
    "java": ("kotlin",),  # JVM-ecosystem experience, not claimed identical languages
    "github actions": ("ci/cd", "cicd", "continuous integration"),
    "docker": ("docker compose", "container orchestration", "containerization"),
    "docker compose": ("docker", "container orchestration", "containerization"),
}


def core_technology_overlap(technologies: list[str]) -> list[str]:
    """Technologies the owner actually has, or a reasonable equivalent of (spec 10.2).
    Returns the *job's* wording so recommendation text stays explainable (e.g. still says
    "Postgres" if that's what the posting said, not a silently substituted "PostgreSQL")."""
    owned = {name.casefold() for name in OWNER.core_technologies}
    matched = []
    for name in technologies:
        key = name.casefold()
        if key in owned:
            matched.append(name)
            continue
        if any(equivalent in owned for equivalent in TECHNOLOGY_EQUIVALENTS.get(key, ())):
            matched.append(name)
    return matched


def relevant_experience_for(text: str) -> list[str]:
    """Which owner projects have keyword overlap with this job's responsibilities/description
    (spec 10.4's deterministic fallback -- no AI call, so it never fabricates a connection and
    always stays available even if AI analysis is unavailable)."""
    lowered = text.casefold()
    matches = []
    for project, keywords in OWNER.project_experience:
        if any(keyword.casefold() in lowered for keyword in keywords):
            matches.append(project)
    return matches
