from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class Category(StrEnum):
    BACKEND = "BACKEND"
    JUNIOR = "JUNIOR"
    DEVOPS = "DEVOPS"
    PM = "PM"
    OTHER = "OTHER"


class RecruitmentStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


class FieldStatus(StrEnum):
    PRESENT = "PRESENT"
    UNSPECIFIED = "UNSPECIFIED"
    UNPARSED = "UNPARSED"
    CONFLICT = "CONFLICT"


class Job(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    company: str
    title: str
    url: HttpUrl
    source: str
    external_id: str | None = None
    category: Category | None = None
    status: RecruitmentStatus = RecruitmentStatus.UNKNOWN
    career_text: str | None = None
    min_years: int | None = None
    max_years: int | None = None
    entry_level: bool | None = None
    education_text: str | None = None
    employment_type: str | None = None
    location: str | None = None
    salary: str | None = None
    technologies: list[str] = Field(default_factory=list)
    responsibilities: str | None = None
    responsibilities_are_role_specific: bool = False
    business_type: str | None = None
    posted_date: date | None = None
    deadline: date | None = None
    evidence: list[str] = Field(default_factory=list)
    verified_at: datetime | None = None
    education_status: FieldStatus = FieldStatus.UNPARSED
    career_status: FieldStatus = FieldStatus.UNPARSED
    employment_status: FieldStatus = FieldStatus.UNPARSED
    original_verified: bool = False
    identity_key: str | None = None
