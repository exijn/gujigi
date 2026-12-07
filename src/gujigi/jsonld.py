"""Bounded extraction of public JobPosting structured data from authorized HTML."""

import json
from datetime import date, datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .collectors import plain
from .geography import is_domestic_location
from .models import FieldStatus, Job, RecruitmentStatus
from .policy import (
    business_type,
    extract_technologies,
    mandatory_degree,
    minimum_experience,
)
from .schedule import KST


def _objects(value):
    if isinstance(value, list):
        for item in value:
            yield from _objects(item)
    elif isinstance(value, dict):
        kind = value.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield value
        if "@graph" in value:
            yield from _objects(value["@graph"])


def job_postings(html: str, *, max_html: int = 2_000_000) -> list[dict]:
    if len(html.encode("utf-8")) > max_html:
        raise ValueError("HTML exceeds parsing limit")
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        if not script.string or len(script.string) > 512_000:
            continue
        try:
            data = json.loads(script.string)
        except (ValueError, TypeError):
            continue
        found.extend(_objects(data))
        if len(found) > 30:
            raise ValueError("too many JobPosting objects")
    return found


def normalize_job_posting(
    data: dict,
    *,
    page_url: str,
    source: str,
    verified_at: datetime,
) -> Job:
    """Normalize schema data from a separately authorized original-page fetch."""
    structured_url = str(data.get("url") or page_url)
    page, structured = urlsplit(page_url), urlsplit(structured_url)
    if (
        page.scheme != "https"
        or structured.scheme != "https"
        or page.hostname != structured.hostname
        or page.path.rstrip("/") != structured.path.rstrip("/")
    ):
        raise ValueError("JobPosting URL differs from original page")
    organization = data.get("hiringOrganization") or {}
    company = organization.get("name") if isinstance(organization, dict) else None
    title = data.get("title")
    description = plain(str(data.get("description") or ""))
    if not company or not title or not description:
        raise ValueError("incomplete JobPosting")
    location_data = data.get("jobLocation") or {}
    if isinstance(location_data, list):
        location_data = location_data[0] if location_data else {}
    address = location_data.get("address") or {} if isinstance(location_data, dict) else {}
    if not isinstance(address, dict):
        raise TypeError("unparsed JobPosting address")
    location = " ".join(
        str(address.get(key) or "")
        for key in ("addressLocality", "addressRegion", "addressCountry")
    ).strip()
    if not is_domestic_location(location) and str(
        address.get("addressCountry") or ""
    ).casefold() not in {
        "kr",
        "kor",
        "south korea",
    }:
        raise ValueError("outside South Korea")
    education_value = data.get("educationRequirements")
    if isinstance(education_value, dict):
        education = str(education_value.get("credentialCategory") or "")
        if education:
            education += " required"
    elif isinstance(education_value, str):
        education = education_value
    elif education_value is None:
        education = ""
    else:
        raise ValueError("unparsed education requirement")
    experience = data.get("experienceRequirements")
    career_text = experience if isinstance(experience, str) else None
    minimum = minimum_experience(f"{career_text or ''} {description}")
    entry_level = any(
        phrase in f"{title} {career_text or ''}".casefold()
        for phrase in ("junior", "entry level", "new graduate", "신입", "주니어")
    )
    if isinstance(experience, dict) and experience.get("monthsOfExperience") is not None:
        minimum = max(minimum or 0, int(experience["monthsOfExperience"]) // 12)
    employment = str(data.get("employmentType") or "")
    employment_type = {
        "FULL_TIME": "Full-time",
        "CONTRACTOR": "Contract",
        "CONTRACT": "Contract",
    }.get(employment, employment or None)
    posted = data.get("datePosted")
    deadline = data.get("validThrough")
    posted_date = date.fromisoformat(str(posted)[:10]) if posted else None
    deadline_date = date.fromisoformat(str(deadline)[:10]) if deadline else None
    return Job(
        company=str(company),
        title=str(title),
        url=page_url,
        source=source,
        status=(
            RecruitmentStatus.CLOSED
            if deadline_date and deadline_date < verified_at.astimezone(KST).date()
            else RecruitmentStatus.UNKNOWN
        ),
        career_text=career_text,
        min_years=minimum,
        entry_level=entry_level or None,
        education_text=education or mandatory_degree(description),
        employment_type=employment_type,
        location=location,
        technologies=extract_technologies(description),
        responsibilities=description[:500],
        business_type=business_type(description),
        posted_date=posted_date,
        deadline=deadline_date,
        evidence=[description[:2000]],
        verified_at=verified_at,
        education_status=FieldStatus.PRESENT if education else FieldStatus.UNSPECIFIED,
        career_status=FieldStatus.PRESENT
        if career_text or minimum is not None or entry_level
        else FieldStatus.UNSPECIFIED,
        employment_status=FieldStatus.PRESENT if employment_type else FieldStatus.UNPARSED,
        original_verified=True,
    )
