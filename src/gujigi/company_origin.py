"""Company origin only where a first-party source supports it."""

ORIGIN_EVIDENCE = {
    "greenhouse:krafton": ("DOMESTIC", "https://press.krafton.com/About-KRAFTON"),
    "greenhouse:lgairesearch": ("DOMESTIC", "https://www.lgcorp.com/media/release/28482"),
    "workable:lunit": (
        "DOMESTIC",
        "https://www.lunit.io/en/wp-content/uploads/2025/10/2024-Sustainability-Report_ENG.pdf",
    ),
    "workable:airs-medical-inc": ("DOMESTIC", "https://airsmed.com/about-us/"),
    "lever:zoyi": ("DOMESTIC", "https://channel.io/kr/team"),
    "lever:neowiz": (
        "DOMESTIC",
        "https://cdn.neowiz.com/neowiz-site/assets/periodic-report/%282025.11.14%29-%281%29-4mb8z0pl.pdf",
    ),
    "lever:clovirtualfashion": (
        "DOMESTIC",
        "https://www.clovirtualfashion-careers.com/",
    ),
    "lever:palantir": ("INTERNATIONAL", "https://blog.palantir.com/about-palantir-ddddb78aec29"),
    "greenhouse:commvault": (
        "INTERNATIONAL",
        "https://ir.commvault.com/static-files/dd18e274-9ca0-444f-8486-9ffbf6a02b9f",
    ),
}


def employer_origin(source: str) -> str:
    return ORIGIN_EVIDENCE.get(source, ("UNKNOWN", ""))[0]
