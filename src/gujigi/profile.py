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


def core_technology_overlap(technologies: list[str]) -> list[str]:
    owned = {name.casefold() for name in OWNER.core_technologies}
    return [name for name in technologies if name.casefold() in owned]
