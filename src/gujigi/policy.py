import re
from datetime import UTC, date, datetime
from difflib import SequenceMatcher

from .models import (
    STALE_EVIDENCE_DAYS,
    Category,
    EvidenceState,
    Grade,
    Job,
    MatchState,
    RecruitmentStatus,
)
from .profile import OWNER, core_technology_overlap, relevant_experience_for

BACKEND = re.compile(
    r"backend|back-end|server (?:engineer|developer)|\ubc31\uc5d4\ub4dc|\uc11c\ubc84 \uac1c\ubc1c|(?:java|kotlin|spring) \uac1c\ubc1c",
    re.IGNORECASE,
)
DEVOPS = re.compile(
    r"\b(?:devops|sre|site reliability|platform engineer|cloud engineer)\b|\ub370\ube0c\uc635\uc2a4|\ud074\ub77c\uc6b0\ub4dc \uc5d4\uc9c0\ub2c8\uc5b4|\uc778\ud504\ub77c \uc5d4\uc9c0\ub2c8\uc5b4",
    re.IGNORECASE,
)
PM = re.compile(
    r"\b(?:technical |product |project )?(?:pm|po)\b|\bproduct manager assistant\b|\bpma\b|\uc11c\ube44\uc2a4 \uae30\ud68d|\ud504\ub85c\uc81d\ud2b8 \uad00\ub9ac",
    re.IGNORECASE,
)
JUNIOR = re.compile(
    r"\uc2e0\uc785|\uc8fc\ub2c8\uc5b4|junior|graduate|software engineer|\uc18c\ud504\ud2b8\uc6e8\uc5b4 \uac1c\ubc1c",
    re.IGNORECASE,
)
IT_TITLE = re.compile(
    r"\b(?:backend|back.end|software|developer|devops|sre|platform|cloud|"
    r"infrastructure|full.?stack|web engineer|data engineer|technical pm|"
    r"product manager|product owner|it project)\b|"
    r"\ubc31\uc5d4\ub4dc|\uac1c\ubc1c\uc790|\uc18c\ud504\ud2b8\uc6e8\uc5b4|"
    r"\ub370\ube0c\uc635\uc2a4|\ud074\ub77c\uc6b0\ub4dc|\uc778\ud504\ub77c|"
    r"\uc11c\ube44\uc2a4 \uae30\ud68d|\uc6f9 \uac1c\ubc1c|\ud480\uc2a4\ud0dd",
    re.IGNORECASE,
)
NON_ENGINEERING_TITLE = re.compile(
    r"\b(?:marketing|evangelist|advocate|developer relations|sales|recruiter|"
    r"business development|customer success|community manager)\b|"
    r"\ub9c8\ucf00\ud305|\uc601\uc5c5|\ucc44\uc6a9 \ub2f4\ub2f9",
    re.IGNORECASE,
)
PM_CONTEXT = re.compile(
    r"technical|product|software|\bit\b|digital|platform|"
    r"\uc11c\ube44\uc2a4|\uc18c\ud504\ud2b8\uc6e8\uc5b4|\ud50c\ub7ab\ud3fc|\ub514\uc9c0\ud138",
    re.IGNORECASE,
)
SENIOR = re.compile(
    r"\b(?:senior|staff|principal|lead|director|head of)\b|\uc2dc\ub2c8\uc5b4|\ucc45\uc784|\uc218\uc11d",
    re.IGNORECASE,
)
# The owner is a high-school student (profile.OWNER, graduating 2028-01); regardless of
# exact age, Korean youth-protection law categorically restricts minors from certain job
# categories. This never comes up for genuine IT postings, but it is cheap, honest
# defense-in-depth against ever recommending something unsuitable -- not a judgement on
# any specific posting the app has actually seen.
AGE_RESTRICTED_ROLE = re.compile(
    r"유흥주점|단란주점|노래방\s*도우미|"
    r"유흥\s*접객|성인\s*(?:방송|용품|업소)|"
    r"카지노\s*딜러|사행성|경마|경륜|"
    r"복권\s*판매|성매매",
    re.IGNORECASE,
)
QA_ENGINEER = re.compile(r"\b(?:qa|quality assurance|test automation) engineer\b", re.IGNORECASE)
QA_DEVELOPMENT = re.compile(
    r"\b(?:build|develop|design|implement|maintain|scale)\b.{0,80}"
    r"\b(?:automated tests?|test automation|automation frameworks?|testing frameworks?)\b",
    re.IGNORECASE,
)
DEGREE = re.compile(
    r"(?:\brequired\s*:\s*)?(?:\uc804\ubb38\ub300|\uc804\ubb38\ud559\uc0ac|\ud559\uc0ac|\ub300\uc878|"
    r"\ub300\ud559\uad50? \uc878\uc5c5|4\ub144\uc81c|associate degree|bachelor.?s? degree|"
    r"college degree|university degree|\bBA\b|\bBS\b|\bB\.A\.|\bB\.S\.)"
    r"[^.;\n]{0,30}(?:\ud544\uc218|\uc774\uc0c1|required|must|minimum)|"
    r"\brequired\s*:\s*(?:associate|bachelor|college|university)\b[^.;\n]{0,30}degree",
    re.IGNORECASE,
)


def mandatory_text(description: str) -> str:
    """Exclude later preference sections when extracting mandatory requirements."""
    return re.split(
        r"\bpreferred qualifications\b|\bnice to have\b|\bpreferred skills\b|"
        r"\uc6b0\ub300\uc0ac\ud56d|\uc6b0\ub300 \uc694\uac74",
        description,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]


def minimum_experience(description: str) -> int | None:
    required = mandatory_text(description)
    expressions = (
        r"(\d{1,2})\s*\+\s*years?",
        r"(\d{1,2})\s*[-–~]\s*\d{1,2}\s*years?",
        r"at least\s+(\d{1,2})\s+years?",
        r"(?<![-–~])(\d{1,2})\s*years?\s+(?:of\s+)?(?:professional\s+)?experience",
        r"(\d{1,2})\s*\ub144\s*\uc774\uc0c1",
        r"\uacbd\ub825\s*(\d{1,2})\s*[-–~]\s*\d{1,2}\s*\ub144",
        r"\uacbd\ub825\s*(\d{1,2})\s*\ub144(?!\s*\uc774\ud558)",
    )
    values = []
    for expression in expressions:
        for match in re.finditer(expression, required, re.IGNORECASE):
            before = required[max(0, match.start() - 35) : match.start()]
            after = required[match.end() : match.end() + 35]
            if re.search(
                r"(?:preferred|nice to have|\uc6b0\ub300)\s*:?\s*$", before, re.IGNORECASE
            ):
                continue
            if re.match(
                r"\s*(?:of experience|\uc774\uc0c1|\uc774\ud558)?\s*(?:is\s+)?"
                r"(?:preferred|nice to have|\uc6b0\ub300)\b",
                after,
                re.IGNORECASE,
            ):
                continue
            values.append(int(match.group(1)))
    words = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }
    for match in re.finditer(
        r"\b(?:at least\s+|minimum(?: of)?\s+)?"
        r"(one|two|three|four|five|six|seven|eight|nine|ten)"
        r"(?:\s*\+|\s*(?:to|[-–])\s*(?:one|two|three|four|five|six|seven|eight|nine|ten))?"
        r"\s+years?\b(?:\s+(?:of\s+)?(?:professional\s+)?experience)?",
        required,
        re.IGNORECASE,
    ):
        if not re.match(r"(?:at least|minimum)\b", match.group(), re.IGNORECASE) and not re.search(
            r"\bexperience$", match.group(), re.IGNORECASE
        ):
            continue
        before = required[max(0, match.start() - 35) : match.start()]
        after = required[match.end() : match.end() + 35]
        if re.search(r"(?:preferred|nice to have|우대)\s*:?\s*$", before, re.IGNORECASE):
            continue
        if re.match(r"\s*(?:is\s+)?(?:preferred|nice to have|우대)\b", after, re.IGNORECASE):
            continue
        values.append(words[match.group(1).casefold()])
    return max(values) if values else None


def mandatory_degree(description: str) -> str | None:
    required = mandatory_text(description)
    for match in re.finditer(
        r"(?:\ucef4\ud4e8\ud130\uacf5\ud559|\uc18c\ud504\ud2b8\uc6e8\uc5b4\uacf5\ud559)"
        r"\s*(?:\ub610\ub294\s*\uad00\ub828\s*\ud559\uacfc)?\ub97c?\s*\uc804\uacf5\ud55c\s*\ubd84",
        required,
    ):
        after = required[match.end() : match.end() + 80]
        if re.match(
            r"\s*(?:\uc774\uac70\ub098|\ub610\ub294)\s*\uc774\uc5d0\s*\uc900\ud558\ub294", after
        ):
            continue
        return match.group()
    if re.search(
        r"\b(?:required|requirements|qualifications|how do i know if the role is right for me)\b",
        required,
        re.IGNORECASE,
    ):
        for match in re.finditer(
            r"\bdegree in (?:computer science|software engineering|engineering|related field)\b",
            required,
            re.IGNORECASE,
        ):
            alternative = required[match.end() : match.end() + 110]
            if re.match(r"\s*(?:preferred|a plus|우대)\b", alternative, re.IGNORECASE):
                continue
            if not re.search(
                r"\bor\s+(?:at least\s+)?(?:one|two|1|2)\s+years?\b"
                r"[^.;]{0,45}\bexperience\b",
                alternative,
                re.IGNORECASE,
            ):
                return match.group()
    match = DEGREE.search(required)
    if match:
        return match.group()
    if re.search(
        r"\b(?:required|requirements|qualifications)\b"
        r"|필수\s*요건|자격\s*요건",
        required,
        re.IGNORECASE,
    ):
        for match in re.finditer(
            r"\b(?:bachelor(?:['\u2019]s)?(?:\s+or\s+master(?:['\u2019]s)?)?|"
            r"master(?:['\u2019]s)?|associate|college|university)\s+degree\b|학사|대졸|전문대",
            required,
            re.IGNORECASE,
        ):
            after = required[match.end() : match.end() + 60]
            if not re.match(r"[^.;]{0,45}(?:preferred|a plus|우대)", after, re.IGNORECASE):
                return match.group()
    for match in re.finditer(
        r"\b(?:engineering degree|degree in engineering)\b|\uacf5\ud559\s*\ud559\uc704",
        required,
        re.IGNORECASE,
    ):
        after = required[match.end() : match.end() + 35]
        if re.match(r"\s+(?:is\s+)?(?:preferred|a plus|nice to have)\b", after, re.IGNORECASE):
            continue
        if re.match(r"\s+\uc6b0\ub300", after):
            continue
        return match.group()
    return None


def classify(title: str, body: str = "") -> Category:
    if DEVOPS.search(title):
        return Category.DEVOPS
    if PM.search(title) and PM_CONTEXT.search(f"{title} {body}"):
        return Category.PM
    if BACKEND.search(title):
        return Category.BACKEND
    if is_it_role(title, body) and (
        JUNIOR.search(title)
        or re.search(r"\b(?:junior.level|entry.level)\b|\uc2e0\uc785", body, re.IGNORECASE)
    ):
        return Category.JUNIOR
    return Category.OTHER


def is_it_role(title: str, body: str = "") -> bool:
    return bool(
        IT_TITLE.search(title) or (QA_ENGINEER.search(title) and QA_DEVELOPMENT.search(body))
    ) and not is_excluded_role(title)


def is_excluded_role(title: str) -> bool:
    return bool(NON_ENGINEERING_TITLE.search(title))


def matches_keyword(title: str, word: str) -> bool:
    word = word.strip()
    if not word or len(word) > 80:
        return False
    if all(character.isascii() for character in word):
        return bool(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", title, re.IGNORECASE))
    return word.casefold() in title.casefold()


TECHNOLOGIES = (
    ("Spring Boot", r"\bspring[ -]?boot\b"),
    ("Java", r"\bjava\b"),
    ("Kotlin", r"\bkotlin\b"),
    ("Spring", r"\bspring\b"),
    ("JPA", r"\bjpa\b"),
    ("Hibernate", r"\bhibernate\b"),
    ("QueryDSL", r"\bquerydsl\b"),
    ("GraphQL", r"\bgraphql\b"),
    ("REST API", r"\brest(?:ful)?\s+apis?\b"),
    ("MySQL", r"\bmysql\b"),
    ("MariaDB", r"\bmariadb\b"),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b"),
    ("Redis", r"\bredis\b"),
    ("Docker", r"\bdocker\b"),
    ("Kubernetes", r"\bkubernetes\b"),
    ("Linux", r"\blinux\b"),
    ("AWS", r"\baws\b"),
    ("GCP", r"\bgcp\b"),
    ("Nginx", r"\bnginx\b"),
    ("Terraform", r"\bterraform\b"),
    ("Ansible", r"\bansible\b"),
    ("Python", r"\bpython\b"),
    ("Go", r"\bgo\b"),
    ("TypeScript", r"\btypescript\b"),
)


def extract_technologies(description: str) -> list[str]:
    found = [
        name for name, pattern in TECHNOLOGIES if re.search(pattern, description, re.IGNORECASE)
    ]
    if "Spring Boot" in found and "Spring" in found:
        found.remove("Spring")
    return found


def business_type(description: str) -> str | None:
    patterns = (
        ("파견", r"\ud30c\uacac|dispatch"),
        ("SM", r"\bSM\b|\uc2dc\uc2a4\ud15c \uc6b4\uc601"),
        ("SI", r"\bSI\b|\uc2dc\uc2a4\ud15c \ud1b5\ud569"),
        ("외주", r"\uc678\uc8fc|outsourc"),
        ("자사 서비스", r"\uc790\uc0ac \uc11c\ube44\uc2a4|in.house (?:product|service)"),
    )
    return next(
        (label for label, pattern in patterns if re.search(pattern, description, re.IGNORECASE)),
        None,
    )


def disqualified(job: Job) -> tuple[bool, str]:
    """True exclusion only: closed, non-engineering, confirmed senior-only, or
    age-restricted/unsuitable-for-a-minor roles.

    Everything else (degree, experience, employment type, internship conversion) is a
    graded qualification dimension via assess_qualification, not a silent reject -- the
    owner's judgement, not a filter, makes the final call. See docs/discovery-overhaul.md.
    """
    if job.status == RecruitmentStatus.CLOSED:
        return True, "closed"
    if AGE_RESTRICTED_ROLE.search(job.title) or AGE_RESTRICTED_ROLE.search(" ".join(job.evidence)):
        return True, "age_restricted_role"
    if SENIOR.search(job.title) and job.entry_level is not True:
        return True, "senior-only role"
    if is_excluded_role(job.title):
        return True, "excluded_role"
    return False, ""


def eligible(job: Job) -> tuple[bool, str]:
    """Deprecated alias kept for callers not yet migrated to disqualified()."""
    excluded, reason = disqualified(job)
    return not excluded, reason or "eligible"


_TITLE_NOISE = re.compile(r"[()\[\]/·,\-]|신입|경력|채용|모집|공고")
# Conservative on purpose: only an EXACT company-name match (after whitespace/case
# normalization) with a highly similar title from a DIFFERENT source is flagged. Titles
# across platforms often differ by a region name, department, or seniority suffix one
# side omits -- see docs/v2.1-baseline-2026-12-17.md (Tideflo appeared as two separate
# Discord messages, one via Saramin and one via Zighang, with no shared identifier). This
# never auto-merges or suppresses either posting; it only adds an owner-facing note for
# manual judgement, per the explicit instruction not to merge on title/company similarity
# alone.
CROSS_PLATFORM_TITLE_SIMILARITY = 0.8
# V2.2 Phase 8: a second, stricter tier -- near-exact title match (not just "highly
# similar") AND a matching stated location (when both postings give one) is strong
# enough evidence to say so more assertively. It still never merges, suppresses, or
# auto-closes either posting; only the wording of the advisory note changes. Identity
# signals this project genuinely has (company/title/location) are used here --
# fabricating a shared "original posting ID" across platforms that never actually
# exposed a common identifier would not be honest evidence.
CROSS_PLATFORM_HIGH_CONFIDENCE_SIMILARITY = 0.95


def _normalized_company(name: str) -> str:
    return re.sub(r"\s+", "", name).casefold()


def _normalized_title(title: str) -> str:
    cleaned = _TITLE_NOISE.sub(" ", title)
    return re.sub(r"\s+", " ", cleaned).strip().casefold()


def _normalized_location(location: str | None) -> str | None:
    if not location:
        return None
    normalized = re.sub(r"\s+", "", location).casefold()
    return normalized or None


def cross_platform_duplicate_note(
    job: Job, existing: list[tuple[int, str, str, str, str | None]]
) -> str | None:
    """An advisory-only signal that a different source may already carry the same
    posting -- never a merge decision. `existing` is (job_id, company, title, source,
    location)."""
    company_key = _normalized_company(job.company)
    if not company_key:
        return None
    title_key = _normalized_title(job.title)
    if not title_key:
        return None
    job_location = _normalized_location(job.location)
    for other_id, other_company, other_title, other_source, other_location in existing:
        if other_source == job.source or _normalized_company(other_company) != company_key:
            continue
        similarity = SequenceMatcher(None, title_key, _normalized_title(other_title)).ratio()
        if similarity < CROSS_PLATFORM_TITLE_SIMILARITY:
            continue
        location_matches = job_location is not None and job_location == _normalized_location(
            other_location
        )
        if similarity >= CROSS_PLATFORM_HIGH_CONFIDENCE_SIMILARITY and location_matches:
            return (
                f"다른 출처의 공고 #{other_id}({other_source})와 회사·직무명·근무지가 "
                "거의 동일함 - 자동 병합하지는 않았으나 동일 공고일 가능성이 매우 높음, "
                "직접 확인 권장"
            )
        return (
            f"다른 출처에서 유사한 공고가 이미 존재할 수 있음 (공고 #{other_id}, "
            f"{other_source}) - 자동 병합하지 않음, 동일 공고인지 직접 확인 필요"
        )
    return None


def _experience_match(job: Job) -> tuple[MatchState, str | None]:
    title_minimum = minimum_experience(job.title)
    minimum = job.min_years if job.min_years is not None else title_minimum
    if minimum is None:
        if job.entry_level is False:
            return MatchState.MISMATCH, "entry level explicitly excluded"
        return MatchState.UNKNOWN, None
    if minimum > OWNER.max_entry_level_years:
        return (
            MatchState.MISMATCH,
            f"requires at least {minimum} years of professional experience",
        )
    return MatchState.MATCH, None


def _education_match(job: Job) -> tuple[MatchState, str | None]:
    education = job.education_text or ""
    degree = mandatory_degree(education)
    if not degree and job.evidence:
        degree = mandatory_degree(" ".join(job.evidence))
    if not degree and not job.evidence and education:
        degree = mandatory_degree(f"Required: {education}")
    if degree:
        return MatchState.MISMATCH, "requires a mandatory degree the owner does not yet hold"
    if job.education_status.value == "UNPARSED" and not education:
        return MatchState.UNKNOWN, None
    return MatchState.MATCH, None


def _employment_match(job: Job) -> tuple[MatchState, str | None]:
    employment = (job.employment_type or "").casefold()
    if not employment:
        return MatchState.UNKNOWN, None
    if ("\uc778\ud134" in employment or "intern" in employment) and not re.search(
        r"\uc804\ud658|\uc5f0\uacc4|conversion", employment
    ):
        return MatchState.NOT_APPLICABLE, None
    return MatchState.MATCH, None


# "\uc989\uc2dc \uc785\uc0ac/\uadfc\ubb34" (immediate start) is the only start-timing signal postings reliably
# state in free text; there is no structured start-date field anywhere in this pipeline,
# so most postings honestly stay UNKNOWN here rather than guessing a start date that was
# never actually stated.
IMMEDIATE_START = re.compile(
    r"\uc989\uc2dc\s*(?:\uc785\uc0ac|\uadfc\ubb34|\ucc44\uc6a9)|immediate(?:ly)?\s*start|\basap\b",
    re.IGNORECASE,
)
# Internships/seasonal roles are the one case the owner's profile already has a concrete,
# dated availability window for (OWNER.winter_onsite_start/end) -- but the category
# alone is not evidence the posting's actual dates fall inside it (V2.2 Phase 6: do not
# assume compatibility merely because something is labelled an internship).
SEASONAL_OR_INTERN = re.compile(
    r"\uc778\ud134|\ubc29\ud559|\uacc4\uc808\ud559\uae30", re.IGNORECASE
)
# Explicit evidence the posting's own text mentions a window that could plausibly
# overlap the owner's winter availability (2027-01-09 ~ 2027-02-28) -- a plain "\uc778\ud134"
# keyword with no date/duration mention is not enough on its own.
WINTER_WINDOW_MENTION = re.compile(
    r"1\s*\uc6d4|2\s*\uc6d4|\uaca8\uc6b8\s*\ubc29\ud559|\ub3d9\uacc4\s*\ubc29\ud559|1\s*[-~]\s*2\s*\uc6d4",
    re.IGNORECASE,
)


def _availability_match(job: Job) -> tuple[MatchState, str | None]:
    """Phase 6 (V2.1/V2.2): availability fit is kept independent of technical/
    qualification fit -- it answers "can the owner actually start when this posting
    needs them", not "is the owner qualified". Never downgrades the overall grade (see
    assess_qualification -- grade is computed before this is folded in); it is surfaced
    as its own labelled mismatch so the owner can judge timing for themself, consistent
    with every other qualification dimension in this module."""
    text = " ".join(
        (job.title, job.employment_type or "", job.responsibilities or "", *job.evidence)
    )
    if SEASONAL_OR_INTERN.search(f"{job.title} {job.employment_type or ''}"):
        # A seasonal/intern label by itself is not evidence of compatible dates --
        # most postings never state them, so this honestly stays UNKNOWN rather than
        # guessing a match from the category alone.
        if WINTER_WINDOW_MENTION.search(text):
            return MatchState.MATCH, None
        return MatchState.UNKNOWN, None
    if IMMEDIATE_START.search(text):
        fulltime_from = date.fromisoformat(f"{OWNER.fulltime_available_from}-01")
        if date.today() < fulltime_from:
            reason = (
                "requires an immediate start, but the owner is only available full-time "
                f"from {OWNER.fulltime_available_from}"
            )
            return MatchState.MISMATCH, reason
    return MatchState.UNKNOWN, None


class Assessment:
    __slots__ = (
        "availability_fit",
        "education",
        "employment_type",
        "experience",
        "grade",
        "matched_technologies",
        "mismatches",
        "qualification_fit",
        "relevant_experience",
        "technical_fit",
        "unresolved",
    )

    def __init__(self):
        self.education = MatchState.UNKNOWN
        self.experience = MatchState.UNKNOWN
        self.employment_type = MatchState.UNKNOWN
        # Phase 6 (V2.1): technical fit (does the role's domain/stack match the owner's
        # skills), qualification fit (education/experience/employment_type rollup), and
        # availability fit (can the owner actually start when this needs them) are kept
        # as independent dimensions -- none of them is allowed to silently stand in for
        # another. evidence reliability is Job.evidence_state (never duplicated here,
        # since collection.py/policy.py must never derive qualification from how the
        # posting was sourced); notification priority is policy.delivery_priority,
        # computed separately again so a backlog-drain never masquerades as a fit signal.
        self.technical_fit = MatchState.UNKNOWN
        self.qualification_fit = MatchState.UNKNOWN
        self.availability_fit = MatchState.UNKNOWN
        self.mismatches: list[str] = []
        self.unresolved: list[str] = []
        self.relevant_experience: list[str] = []
        self.matched_technologies: list[str] = []
        self.grade = Grade.C


def assess_qualification(job: Job) -> Assessment:
    """Grade a non-excluded job for the owner's profile; never fabricates missing data."""
    assessment = Assessment()
    excluded, _ = disqualified(job)
    if excluded:
        assessment.grade = Grade.EXCLUDED
        return assessment
    assessment.experience, experience_reason = _experience_match(job)
    assessment.education, education_reason = _education_match(job)
    assessment.employment_type, _ = _employment_match(job)
    if assessment.experience == MatchState.MISMATCH and experience_reason:
        assessment.mismatches.append(experience_reason)
    if assessment.education == MatchState.MISMATCH and education_reason:
        assessment.mismatches.append(education_reason)
    if assessment.experience == MatchState.UNKNOWN:
        assessment.unresolved.append("required years of experience is not confirmed")
    if assessment.education == MatchState.UNKNOWN:
        assessment.unresolved.append("education requirement is not confirmed")
    if assessment.employment_type == MatchState.UNKNOWN:
        assessment.unresolved.append("employment type is not confirmed")
    relevant_category = job.category in {Category.BACKEND, Category.JUNIOR, Category.DEVOPS}
    overlap = core_technology_overlap(job.technologies)
    assessment.matched_technologies = overlap
    assessment.relevant_experience = relevant_experience_for(
        " ".join((job.responsibilities or "", *job.evidence))
    )
    has_mismatch = bool(assessment.mismatches)
    has_unknown = bool(assessment.unresolved)
    strong_signal = bool(overlap) or bool(assessment.relevant_experience)
    technical_signal = relevant_category or job.category == Category.PM or strong_signal
    assessment.technical_fit = MatchState.MATCH if technical_signal else MatchState.MISMATCH
    assessment.qualification_fit = (
        MatchState.MISMATCH
        if has_mismatch
        else (MatchState.UNKNOWN if has_unknown else MatchState.MATCH)
    )
    if has_mismatch:
        assessment.grade = (
            Grade.B if (relevant_category or job.category == Category.PM) else Grade.C
        )
    elif relevant_category and strong_signal and not has_unknown:
        assessment.grade = Grade.S
    elif relevant_category or job.category == Category.PM or strong_signal:
        assessment.grade = Grade.A
    else:
        assessment.grade = Grade.C
    # Computed after the grade so availability never influences technical/qualification
    # fit or the resulting grade -- it is an independent dimension, surfaced to the owner
    # as its own labelled mismatch so they can judge timing for themselves.
    assessment.availability_fit, availability_reason = _availability_match(job)
    if assessment.availability_fit == MatchState.MISMATCH and availability_reason:
        assessment.mismatches.append(f"availability: {availability_reason}")
    return assessment


_GRADE_PRIORITY = {Grade.S: 0, Grade.A: 1, Grade.B: 2, Grade.C: 3, Grade.EXCLUDED: 4}


def delivery_priority(job: Job, job_id: int = 0) -> tuple[int, int, int, int, int]:
    """Lower sorts first. Separates recommendation fit from notification urgency (spec 11):
    grade is the primary key, a verified imminent closing date is a secondary tiebreaker
    (an unverified AI-guessed deadline must not create misleading urgency -- only a deadline
    on an evidence-backed job counts). Next, stale unverified evidence is deprioritized
    (V2.2 Phase 7): a SEARCH_EVIDENCE_ONLY posting older than STALE_EVIDENCE_DAYS has no
    approved way to re-confirm it is still open, so within the same grade/urgency tier a
    fresher lead is sent first -- this never excludes or hides the stale one, it just
    waits its turn. A bounded, explainable feedback nudge (V2.2 Phase 5) comes next:
    feedback.personalization_signal already requires MIN_FEEDBACK_SAMPLES matching signals
    before it is ever set (never a single favorite or dislike), so a "positive" signal is
    ordered ahead of, and a "negative" signal behind, same-tier postings with no signal at
    all -- it never changes the grade itself (qualification stays independent of learned
    preference), only breaks a tie within it, and a dislike only deprioritizes *this*
    posting, never suppresses it or anything else mentioning the same technology.
    Discovery recency (job_id, monotonic on first insert) remains the final tiebreaker so
    an older useful candidate is never starved indefinitely behind a stream of same-tier
    new ones. Callers that omit job_id get a stable default (0) rather than an error -- the
    caller is then relying on whatever ordering it fed in, same as Python's stable sort."""
    grade_rank = _GRADE_PRIORITY.get(job.recommendation_grade, 3)
    deadline_urgency = 9999
    if job.deadline and job.evidence_state in (
        EvidenceState.VERIFIED_ORIGINAL,
        EvidenceState.VERIFIED_PLATFORM,
    ):
        days_left = (job.deadline - date.today()).days
        if days_left >= 0:
            deadline_urgency = days_left
    staleness_rank = 0
    if (
        job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY
        and job.verified_at
        and (datetime.now(UTC) - job.verified_at).days >= STALE_EVIDENCE_DAYS
    ):
        staleness_rank = 1
    personalization_rank = {"positive": 0, "negative": 2}.get(job.personalization_signal, 1)
    return (grade_rank, deadline_urgency, staleness_rank, personalization_rank, job_id)
