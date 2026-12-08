import asyncio
import json
import re
from datetime import UTC, date, datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from .geography import is_domestic_location
from .models import FieldStatus, Job, RecruitmentStatus
from .policy import (
    business_type,
    extract_technologies,
    mandatory_degree,
    mandatory_text,
    minimum_experience,
)
from .schedule import KST

BOARD = re.compile(r"^[a-zA-Z0-9-]{1,80}$")
DEADLINE = re.compile(
    r"(?:\uc9c0\uc6d0\s*\ub9c8\uac10(?:\uc77c)?|\uc811\uc218\s*\ub9c8\uac10(?:\uc77c)?|"
    r"\uc11c\ub958\s*\ub9c8\uac10(?:\uc77c)?|application deadline|apply by)"
    r"\s*[:\uff1a]?\s*(20\d{2})[./-](\d{1,2})[./-](\d{1,2})",
    re.IGNORECASE,
)


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(html: str) -> str:
    parser = Text()
    parser.feed(unescape(html))
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


ROLE_HEADING = re.compile(
    r"core responsibilities|key responsibilities|^responsibilities$|"
    r"what you(?:'|’)?ll do|담당 업무|주요 업무|어떤 업무를 담당하나요",
    re.IGNORECASE,
)


def role_responsibilities(description: str, sections: list[tuple[str, str]]) -> str | None:
    """Use an explicitly labeled role section, never a company introduction."""
    for heading, content in sections:
        if ROLE_HEADING.search(heading) and content.strip():
            return content.strip()[:800]
    match = re.search(
        r"(?:^|\n)\s*(?:Core Responsibilities|Key Responsibilities|Responsibilities|"
        r"What You(?:'|’)?ll Do|담당 업무|주요 업무)\s*\n",
        description,
        re.IGNORECASE,
    )
    if match is None:
        return None
    lines = description[match.end() :].splitlines()
    bullets = []
    for line in lines:
        line = line.strip().lstrip("•●- ").strip()
        if not line:
            if bullets:
                break
            continue
        if not bullets and len(line) < 60 and line.endswith(":"):
            break
        bullets.append(f"• {line}")
        if len(bullets) == 4:
            break
    return "\n".join(bullets)[:800] or None


def greenhouse_evidence(description: str) -> list[str]:
    """Retain role qualifications when a long company notice precedes them."""
    evidence = [description[:2000]]
    match = re.search(
        r"\b(?:qualifications|requirements|what you(?:'|’)?ll need)\b|"
        r"\ud544\uc218\s*\uc790\uaca9|\uc9c0\uc6d0\s*\uc790\uaca9",
        description[2000:],
        re.IGNORECASE,
    )
    if match:
        start = 2000 + match.start()
        evidence.append(description[start : start + 2000])
    return evidence


def greenhouse_role_responsibilities(description: str) -> str | None:
    match = re.search(
        r"\bwhat you(?:'|’)?ll do\b|\bcore responsibilities\b|"
        r"\bkey responsibilities\b|\uc8fc\uc694\s*\uc5c5\ubb34|\ub2f4\ub2f9\s*\uc5c5\ubb34",
        description,
        re.IGNORECASE,
    )
    if match is None:
        return None
    tail = description[match.end() :]
    end = re.search(
        r"\bqualifications\b|\brequirements\b|\bnice to have\b|"
        r"\uc790\uaca9\s*\uc694\uac74|\uc6b0\ub300\s*\uc0ac\ud56d",
        tail,
        re.IGNORECASE,
    )
    duties = (tail[: end.start()] if end else tail[:800]).strip(" :\n")
    return duties[:800] or None


def career_field_status(entry: bool, minimum: int | None) -> FieldStatus:
    if entry and minimum is not None and minimum >= 3:
        return FieldStatus.CONFLICT
    if entry or minimum is not None:
        return FieldStatus.PRESENT
    return FieldStatus.UNSPECIFIED


def explicit_deadline(description: str) -> date | None:
    match = DEADLINE.search(description)
    if match is None:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def employment_from_text(title: str, description: str) -> str | None:
    combined = f"{title} {description}"
    is_intern = re.search(r"\uc778\ud134|\bintern(?:ship)?\b", title, re.IGNORECASE)
    is_intern = is_intern or re.search(
        r"\ucc44\uc6a9.?\uc804\ud658\ud615? \uc778\ud134|\ucc44\uc6a9.?\uc5f0\uacc4\ud615? \uc778\ud134",
        description[:500],
        re.IGNORECASE,
    )
    if is_intern:
        if re.search(
            r"\ucc44\uc6a9.?\uc804\ud658|\ucc44\uc6a9.?\uc5f0\uacc4|"
            r"\uc815\uaddc\uc9c1.?\uc804\ud658|conversion.track|"
            r"conversion (?:to )?full.time|convert.*full.time",
            f"{title} {description}",
            re.IGNORECASE,
        ):
            return "\ucc44\uc6a9\uc5f0\uacc4\ud615 \uc778\ud134"
        return "\uc77c\ubc18 \uc778\ud134"
    if re.search(
        r"\uacc4\uc57d\uc9c1|\bcontract\b|fixed[ -]?term", title, re.IGNORECASE
    ) or re.search(
        r"employment (?:type|status)\s*:?\s*(?:contract|fixed[ -]?term)|"
        r"\uace0\uc6a9\s*\ud615\ud0dc\s*:?\s*\uacc4\uc57d\uc9c1|\uacc4\uc57d\uc9c1\s*\ucc44\uc6a9",
        description,
        re.IGNORECASE,
    ):
        return "\uacc4\uc57d\uc9c1"
    if re.search(r"\uc815\uaddc\uc9c1|full[ -]?time|\bpermanent\b", combined, re.IGNORECASE):
        return "\uc815\uaddc\uc9c1"
    return None


async def bounded_json(client: httpx.AsyncClient, url: str, params: dict | None = None):
    """Read an official API response with a hard wire-size limit and no redirects."""
    for attempt in range(2):
        try:
            async with client.stream("GET", url, params=params) as response:
                response.raise_for_status()
                chunks = bytearray()
                if response.is_stream_consumed:
                    if len(response.content) > 8_000_000:
                        raise ValueError("board response too large")
                    chunks.extend(response.content)
                else:
                    async for chunk in response.aiter_raw():
                        if len(chunks) + len(chunk) > 8_000_000:
                            raise ValueError("board response too large")
                        chunks.extend(chunk)
                return json.loads(chunks)
        except httpx.HTTPStatusError as exc:
            if attempt or exc.response.status_code not in {429, 500, 502, 503, 504}:
                raise
            await asyncio.sleep(0.5)
    raise RuntimeError("unreachable")


def normalize_greenhouse(company: str, board: str, row: dict) -> Job:
    url = row["absolute_url"]
    parts = urlsplit(url)
    path = parts.path.strip("/").split("/")
    if (
        parts.scheme != "https"
        or parts.hostname not in {"boards.greenhouse.io", "job-boards.greenhouse.io"}
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
        or len(path) != 3
        or path[0].casefold() != board.casefold()
        or path[1] != "jobs"
        or not path[2].isdigit()
        or path[2] != str(row["id"])
        or parts.query
        or parts.fragment
    ):
        raise ValueError("unexpected Greenhouse posting URL")
    title = str(row["title"]).strip()
    description = plain(str(row.get("content") or ""))
    if len(description) > 12000:
        raise ValueError("posting too long for safe qualification parsing")
    if not title or not company.strip() or not description:
        raise ValueError("incomplete original posting")
    location = str((row.get("location") or {}).get("name") or "")
    qualifications = mandatory_text(description).casefold()
    entry = bool(
        re.search(r"\uc2e0\uc785|new graduate|entry.level|junior|graduate", title, re.IGNORECASE)
        or re.search(
            r"open to new graduates|entry.level applicants|"
            r"\uc2e0\uc785 \uc9c0\uc6d0 \uac00\ub2a5",
            qualifications,
            re.IGNORECASE,
        )
    )
    minimum = max(
        (
            value
            for value in (minimum_experience(qualifications), minimum_experience(title))
            if value is not None
        ),
        default=None,
    )
    edu_text = mandatory_degree(qualifications)
    employment = employment_from_text(title, qualifications)
    if employment is None:
        for field in row.get("metadata") or []:
            if not isinstance(field, dict) or field.get("name") not in {
                "Time Type",
                "Employment Type",
            }:
                continue
            value = field.get("value")
            if isinstance(value, str):
                named_type = value.strip().casefold()
                if named_type in {"professional contractor", "contractor"}:
                    employment = "\uacc4\uc57d\uc9c1"
                elif named_type == "regular":
                    employment = "\uc815\uaddc\uc9c1"
                elif named_type == "internship":
                    employment = "\uc77c\ubc18 \uc778\ud134"
                else:
                    employment = employment_from_text(title, f"Employment type: {value}")
            if employment:
                break
    deadline = explicit_deadline(description)
    role_text = greenhouse_role_responsibilities(description)
    return Job(
        company=company.strip(),
        title=title,
        url=url,
        source=f"greenhouse:{board}",
        external_id=str(row["id"]),
        location=location,
        responsibilities=role_text or description[:500],
        responsibilities_are_role_specific=bool(role_text),
        technologies=extract_technologies(description),
        business_type=business_type(description),
        evidence=greenhouse_evidence(description),
        entry_level=entry if entry else None,
        min_years=minimum,
        career_text="\uc2e0\uc785 \uac00\ub2a5"
        if entry
        else (f"{minimum}\ub144 \uc774\uc0c1" if minimum is not None else None),
        education_text=edu_text,
        employment_type=employment,
        deadline=deadline,
        status=(
            RecruitmentStatus.CLOSED
            if deadline is not None and deadline < datetime.now(KST).date()
            else RecruitmentStatus.OPEN
        ),
        verified_at=datetime.now(UTC),
        education_status=FieldStatus.PRESENT if edu_text else FieldStatus.UNSPECIFIED,
        career_status=career_field_status(entry, minimum),
        employment_status=FieldStatus.PRESENT if employment else FieldStatus.UNSPECIFIED,
        original_verified=True,
        identity_key=f"greenhouse:{board}:{row['id']}",
    )


class GreenhouseCollector:
    name = "greenhouse"

    def __init__(self, boards: dict[str, str], transport=None):
        self.boards = boards
        self.transport = transport
        self.errors = []
        self.invalid_rows: dict[str, dict[str, int]] = {}
        self.partial_jobs: list[Job] = []

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs = self.partial_jobs = []
        async with httpx.AsyncClient(
            timeout=12,
            follow_redirects=False,
            transport=self.transport,
            headers={
                "User-Agent": "Gujigi/1.0 personal recruitment discovery",
                "Accept-Encoding": "identity",
            },
        ) as client:
            for company, board in self.boards.items():
                if not BOARD.fullmatch(board):
                    self.errors.append(f"invalid board token: {company}")
                    continue
                try:
                    data = await bounded_json(
                        client,
                        f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
                        {"content": "true"},
                    )
                    for row in data.get("jobs", []):
                        location = str((row.get("location") or {}).get("name") or "")
                        if not is_domestic_location(location):
                            continue
                        try:
                            jobs.append(normalize_greenhouse(company, board, row))
                        except (KeyError, ValueError) as exc:
                            reason = (
                                "posting_too_long"
                                if str(exc) == "posting too long for safe qualification parsing"
                                else "invalid_original_record"
                            )
                            invalid = self.invalid_rows.setdefault(f"greenhouse:{board}", {})
                            invalid[reason] = invalid.get(reason, 0) + 1
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    self.errors.append(f"{board}: {type(exc).__name__}")
        return jobs


class LeverCollector:
    """Reads only explicitly configured public Lever job boards."""

    name = "lever"

    def __init__(self, sites: dict[str, str], transport=None):
        self.sites = sites
        self.transport = transport
        self.errors = []
        self.invalid_rows: dict[str, dict[str, int]] = {}
        self.partial_jobs: list[Job] = []

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs = self.partial_jobs = []
        async with httpx.AsyncClient(
            timeout=12,
            follow_redirects=False,
            transport=self.transport,
            headers={
                "User-Agent": "Gujigi/1.0 personal recruitment discovery",
                "Accept-Encoding": "identity",
            },
        ) as client:
            for company, site in self.sites.items():
                if not BOARD.fullmatch(site):
                    self.errors.append(f"invalid Lever site: {company}")
                    continue
                try:
                    data = await bounded_json(
                        client, f"https://api.lever.co/v0/postings/{site}", {"mode": "json"}
                    )
                    for row in data:
                        categories = row.get("categories") or {}
                        location = str(categories.get("location") or "")
                        if not is_domestic_location(location) and row.get("country") == "KR":
                            additional = str(row.get("additionalPlain") or "")
                            match = re.search(
                                r"(?:^|\n)\s*(?:\[근무장소\]|근무지\s*[:：]|Work Location\s*[:：])"
                                r"\s*\n?\s*([^\n]{2,120})",
                                additional,
                                re.IGNORECASE,
                            )
                            if match and is_domestic_location(match[1]):
                                location = match[1].strip()
                        if not is_domestic_location(location):
                            continue
                        url = row.get("hostedUrl") or ""
                        parsed = urlsplit(url)
                        path = parsed.path.strip("/").split("/")
                        if (
                            parsed.scheme != "https"
                            or parsed.hostname != "jobs.lever.co"
                            or parsed.username is not None
                            or parsed.password is not None
                            or parsed.port not in (None, 443)
                            or len(path) != 2
                            or path[0].casefold() != site.casefold()
                            or path[1] != str(row["id"])
                            or parsed.query
                            or parsed.fragment
                        ):
                            invalid = self.invalid_rows.setdefault(f"lever:{site}", {})
                            invalid["invalid_original_url"] = (
                                invalid.get("invalid_original_url", 0) + 1
                            )
                            continue
                        raw_description = (
                            row.get("descriptionPlain") or row.get("description") or ""
                        )
                        description = plain(raw_description)
                        sections = [
                            (str(item.get("text") or ""), plain(str(item.get("content") or "")))
                            for item in row.get("lists", [])
                            if isinstance(item, dict)
                        ]
                        full_description = " ".join([description, *(text for _, text in sections)])
                        role_text = role_responsibilities(raw_description, sections)
                        if len(full_description) > 12000:
                            invalid = self.invalid_rows.setdefault(f"lever:{site}", {})
                            invalid["posting_too_long"] = invalid.get("posting_too_long", 0) + 1
                            continue
                        if not full_description.strip() or not row.get("text"):
                            invalid = self.invalid_rows.setdefault(f"lever:{site}", {})
                            invalid["incomplete_original"] = (
                                invalid.get("incomplete_original", 0) + 1
                            )
                            continue
                        commitment = str(categories.get("commitment") or "")
                        senior_only = bool(
                            "시니어" in commitment
                            and not re.search(r"신입|주니어|경력무관", commitment)
                        )
                        entry = (
                            bool(
                                re.search(
                                    r"\uc2e0\uc785|\uc8fc\ub2c8\uc5b4|entry.level|new graduate|junior",
                                    row["text"],
                                    re.IGNORECASE,
                                )
                                or re.search(r"신입|주니어|경력무관", commitment)
                                or re.search(
                                    r"open to new graduates|entry.level applicants|"
                                    r"\uc2e0\uc785 \uc9c0\uc6d0 \uac00\ub2a5",
                                    description,
                                    re.IGNORECASE,
                                )
                            )
                            and not senior_only
                        )
                        requirement_sections = [
                            text
                            for heading, text in sections
                            if re.search(
                                r"\brequir|\bqualification|\bmust\b|\ud544\uc218|\uc790\uaca9|\uacbd\ub825.*\uc5ed\ub7c9.*\ud544\uc694|\uc774\ub7f0\s*\uc0ac\ub78c\uacfc\s*\ud568\uaed8",
                                heading,
                                re.IGNORECASE,
                            )
                        ]
                        required_description = " ".join(
                            [mandatory_text(description)]
                            + [mandatory_text(text) for text in requirement_sections]
                        )
                        minimum = max(
                            (
                                value
                                for value in (
                                    minimum_experience(required_description),
                                    minimum_experience(row["text"]),
                                )
                                if value is not None
                            ),
                            default=None,
                        )
                        degree = mandatory_degree(required_description)
                        employment = employment_from_text(f"{row['text']} {commitment}", commitment)
                        if "intern" in commitment.casefold() or "인턴" in commitment:
                            employment = employment_from_text(
                                f"{row['text']} Intern", full_description
                            )
                        deadline = explicit_deadline(full_description)
                        jobs.append(
                            Job(
                                company=company,
                                title=row["text"],
                                url=url,
                                source=f"lever:{site}",
                                external_id=str(row["id"]),
                                location=location,
                                responsibilities=role_text or description[:500],
                                responsibilities_are_role_specific=bool(role_text),
                                technologies=extract_technologies(full_description),
                                business_type=business_type(full_description),
                                evidence=[required_description[:2000]],
                                entry_level=False if senior_only else (entry if entry else None),
                                min_years=minimum,
                                career_text=(
                                    f"{minimum} years minimum"
                                    if minimum is not None
                                    else ("Entry level" if entry else None)
                                ),
                                education_text=degree,
                                education_status=FieldStatus.PRESENT
                                if degree
                                else FieldStatus.UNSPECIFIED,
                                career_status=career_field_status(entry, minimum),
                                employment_type=employment,
                                employment_status=FieldStatus.PRESENT
                                if employment
                                else FieldStatus.UNSPECIFIED,
                                deadline=deadline,
                                status=(
                                    RecruitmentStatus.CLOSED
                                    if deadline is not None and deadline < datetime.now(KST).date()
                                    else RecruitmentStatus.OPEN
                                ),
                                verified_at=datetime.now(UTC),
                                original_verified=True,
                                identity_key=f"lever:{site}:{row['id']}",
                            )
                        )
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    self.errors.append(f"{site}: {type(exc).__name__}")
        return jobs


def normalize_ashby(company: str, board: str, row: dict) -> Job:
    if row.get("isListed") is not True:
        raise ValueError("unlisted Ashby posting")
    url = str(row["jobUrl"])
    parts = urlsplit(url)
    path = parts.path.strip("/").split("/")
    if (
        parts.scheme != "https"
        or parts.hostname != "jobs.ashbyhq.com"
        or len(path) < 2
        or path[0].casefold() != board.casefold()
    ):
        raise ValueError("unexpected Ashby posting URL")
    external_id = str(UUID(path[1]))
    description = plain(str(row.get("descriptionPlain") or row.get("descriptionHtml") or ""))
    if len(description) > 12000:
        raise ValueError("posting too long for safe qualification parsing")
    title = str(row["title"]).strip()
    if not company.strip() or not title or not description:
        raise ValueError("incomplete original posting")
    required = mandatory_text(description)
    minimum = max(
        (
            value
            for value in (minimum_experience(required), minimum_experience(title))
            if value is not None
        ),
        default=None,
    )
    degree = mandatory_degree(required)
    entry = bool(
        re.search(r"\uc2e0\uc785|entry.level|new graduate|junior", title, re.IGNORECASE)
        or re.search(r"open to new graduates|entry.level applicants", required, re.IGNORECASE)
    )
    employment = {
        "FullTime": "Full-time",
        "Contract": "Contract",
        "Intern": "Intern",
    }.get(str(row.get("employmentType") or ""))
    if employment == "Intern" and re.search(r"\uc804\ud658|\uc5f0\uacc4|conversion", required):
        employment = "Conversion-track Intern"
    location = str(row.get("location") or "")
    country = str(
        ((row.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""
    )
    if not is_domestic_location(location) and country.casefold() not in {
        "kr",
        "kor",
        "south korea",
    }:
        raise ValueError("outside South Korea")
    published = row.get("publishedAt")
    posted_date = datetime.fromisoformat(published).date() if published else None
    return Job(
        company=company.strip(),
        title=title,
        url=url,
        source=f"ashby:{board}",
        external_id=external_id,
        location=location,
        responsibilities=description[:500],
        technologies=extract_technologies(description),
        business_type=business_type(description),
        evidence=[description[:2000]],
        entry_level=entry if entry else None,
        min_years=minimum,
        career_text=(
            f"{minimum} years minimum"
            if minimum is not None
            else ("Entry level" if entry else None)
        ),
        education_text=degree,
        education_status=FieldStatus.PRESENT if degree else FieldStatus.UNSPECIFIED,
        career_status=career_field_status(entry, minimum),
        employment_type=employment,
        employment_status=FieldStatus.PRESENT if employment else FieldStatus.UNPARSED,
        posted_date=posted_date,
        status=RecruitmentStatus.OPEN,
        verified_at=datetime.now(UTC),
        original_verified=True,
        identity_key=f"ashby:{board}:{external_id}",
    )


class AshbyCollector:
    """Technical adapter for Ashby's documented public job board endpoint."""

    name = "ashby"

    def __init__(self, boards: dict[str, str], transport=None):
        self.boards = boards
        self.transport = transport
        self.errors: list[str] = []
        self.invalid_rows: dict[str, dict[str, int]] = {}
        self.partial_jobs: list[Job] = []

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs = self.partial_jobs = []
        async with httpx.AsyncClient(
            timeout=12,
            follow_redirects=False,
            transport=self.transport,
            headers={
                "User-Agent": "Gujigi/1.0 personal recruitment discovery",
                "Accept-Encoding": "identity",
            },
        ) as client:
            for company, board in self.boards.items():
                if not BOARD.fullmatch(board):
                    self.errors.append(f"invalid Ashby board: {company}")
                    continue
                try:
                    data = await bounded_json(
                        client, f"https://api.ashbyhq.com/posting-api/job-board/{board}"
                    )
                    for row in data.get("jobs", []):
                        if row.get("isListed") is not True:
                            continue
                        try:
                            jobs.append(normalize_ashby(company, board, row))
                        except (KeyError, TypeError, ValueError) as exc:
                            if str(exc) != "outside South Korea":
                                invalid = self.invalid_rows.setdefault(f"ashby:{board}", {})
                                invalid["invalid_original_record"] = (
                                    invalid.get("invalid_original_record", 0) + 1
                                )
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    self.errors.append(f"{board}: {type(exc).__name__}")
        return jobs


def normalize_workable(company: str, account: str, row: dict) -> Job:
    shortcode = str(row["shortcode"])
    if not re.fullmatch(r"[A-Za-z0-9]{5,20}", shortcode):
        raise ValueError("invalid Workable shortcode")
    url = str(row["url"])
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != "apply.workable.com"
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or parts.path.rstrip("/") != f"/j/{shortcode}"
        or parts.query
        or parts.fragment
    ):
        raise ValueError("unexpected Workable posting URL")
    if row.get("country") not in {"South Korea", "Korea", "Republic of Korea"} and not any(
        location.get("countryCode") == "KR" for location in row.get("locations", [])
    ):
        raise ValueError("outside South Korea")
    title = str(row["title"]).strip()
    description = plain(str(row.get("description") or ""))
    if not title or not description or len(description) > 12000:
        raise ValueError("incomplete Workable posting")
    required = mandatory_text(description)
    minimum = max(
        (
            value
            for value in (minimum_experience(required), minimum_experience(title))
            if value is not None
        ),
        default=None,
    )
    entry = bool(re.search(r"신입|entry.level|new graduate|junior", title, re.IGNORECASE))
    degree = mandatory_degree(required)
    employment = str(row.get("employment_type") or "").strip()
    if not employment:
        employment = employment_from_text(title, required) or ""
    elif "intern" in employment.casefold():
        employment = employment_from_text(f"{title} Intern", description) or employment
    return Job(
        company=company,
        title=title,
        url=url,
        source=f"workable:{account}",
        external_id=shortcode,
        location=str(row.get("city") or "South Korea"),
        responsibilities=description[:500],
        technologies=extract_technologies(description),
        business_type=business_type(description),
        evidence=[description[:2000]],
        entry_level=entry if entry else None,
        min_years=minimum,
        career_text=(f"{minimum} years minimum" if minimum is not None else None),
        education_text=degree,
        employment_type=employment,
        status=RecruitmentStatus.OPEN,
        verified_at=datetime.now(UTC),
        education_status=FieldStatus.PRESENT if degree else FieldStatus.UNSPECIFIED,
        career_status=career_field_status(entry, minimum),
        employment_status=FieldStatus.PRESENT if employment else FieldStatus.UNSPECIFIED,
        original_verified=True,
        identity_key=f"workable:{account}:{shortcode}",
    )


class WorkableCollector:
    """Officially documented public published-jobs feed on a fixed Workable host."""

    name = "workable"

    def __init__(self, accounts: dict[str, str], transport=None):
        self.accounts = accounts
        self.transport = transport
        self.errors: list[str] = []
        self.invalid_rows: dict[str, dict[str, int]] = {}
        self.partial_jobs: list[Job] = []

    async def collect(self) -> list[Job]:
        self.errors = []
        self.invalid_rows = {}
        jobs = self.partial_jobs = []
        async with httpx.AsyncClient(
            timeout=12,
            follow_redirects=False,
            transport=self.transport,
            headers={
                "User-Agent": "Gujigi/1.0 personal recruitment discovery",
                "Accept-Encoding": "identity",
            },
        ) as client:
            for company, account in self.accounts.items():
                if not BOARD.fullmatch(account):
                    self.errors.append(f"invalid Workable account: {company}")
                    continue
                try:
                    data = await bounded_json(
                        client,
                        f"https://apply.workable.com/api/v1/widget/accounts/{account}",
                        {"details": "true"},
                    )
                    for row in data.get("jobs", []):
                        try:
                            jobs.append(normalize_workable(company, account, row))
                        except (KeyError, TypeError, ValueError) as exc:
                            if str(exc) != "outside South Korea":
                                invalid = self.invalid_rows.setdefault(f"workable:{account}", {})
                                invalid["invalid_original_record"] = (
                                    invalid.get("invalid_original_record", 0) + 1
                                )
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    self.errors.append(f"{account}: {type(exc).__name__}")
        return jobs
