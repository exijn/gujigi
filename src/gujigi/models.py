from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator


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


class EvidenceState(StrEnum):
    """How a posting's existence/content was established; independent of recruitment status."""

    VERIFIED_ORIGINAL = "VERIFIED_ORIGINAL"
    VERIFIED_PLATFORM = "VERIFIED_PLATFORM"
    SEARCH_EVIDENCE_ONLY = "SEARCH_EVIDENCE_ONLY"
    UNVERIFIED = "UNVERIFIED"
    INVALID = "INVALID"


# Jobs may be stored with this evidence state in addition to full original verification.
STORABLE_EVIDENCE_STATES = (
    EvidenceState.VERIFIED_ORIGINAL,
    EvidenceState.VERIFIED_PLATFORM,
    EvidenceState.SEARCH_EVIDENCE_ONLY,
)
# A later discovery must never silently downgrade a stronger previously-recorded evidence
# state (e.g. a transient approved-board miss must not overwrite a VERIFIED_ORIGINAL job
# with a thinner SEARCH_EVIDENCE_ONLY rediscovery of the same URL).
EVIDENCE_STRENGTH = {
    EvidenceState.INVALID: 0,
    EvidenceState.UNVERIFIED: 1,
    EvidenceState.SEARCH_EVIDENCE_ONLY: 2,
    EvidenceState.VERIFIED_PLATFORM: 3,
    EvidenceState.VERIFIED_ORIGINAL: 3,
}
# A SEARCH_EVIDENCE_ONLY job is never re-crawled (there is no approved-board API to poll,
# and the app deliberately does not fetch arbitrary corporate/Saramin/JobKorea pages) -- so
# its verified_at timestamp only ever reflects the moment Codex first found it, not whether
# it is still actually open. Past this age it is surfaced to the owner as stale evidence
# rather than silently presented as current (see discord_ui.posting_embed).
STALE_EVIDENCE_DAYS = 14


class MatchState(StrEnum):
    """Per-dimension qualification comparison against the owner profile."""

    MATCH = "MATCH"
    PARTIAL_MATCH = "PARTIAL_MATCH"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class Grade(StrEnum):
    """Ranking preference, not a hiring probability. See docs/discovery-overhaul.md."""

    S = "S"
    A = "A"
    B = "B"
    C = "C"
    EXCLUDED = "EXCLUDED"


class ApplicationStatus(StrEnum):
    NOT_APPLIED = "NOT_APPLIED"
    INTERESTED = "INTERESTED"
    APPLIED = "APPLIED"
    INTERVIEW = "INTERVIEW"
    REJECTED = "REJECTED"
    OFFER = "OFFER"
    NOT_INTERESTED = "NOT_INTERESTED"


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
    remote: bool | None = None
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
    evidence_state: EvidenceState | None = None
    recommendation_grade: Grade | None = None
    mismatches: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    relevant_experience: list[str] = Field(default_factory=list)
    matched_technologies: list[str] = Field(default_factory=list)
    application_status: ApplicationStatus = ApplicationStatus.NOT_APPLIED
    application_feedback: str | None = None
    # Phase 7 (V2.1): a bounded, explainable note derived from the owner's own
    # favorites/application history (feedback.personalization_note) -- never a hidden
    # score adjustment, never changes recommendation_grade. None when no technology on
    # this posting has enough prior feedback signals to say anything (see
    # feedback.MIN_FEEDBACK_SAMPLES).
    personalization_note: str | None = None
    # Phase 5 (V2.2): "positive"/"negative"/None, companion to personalization_note --
    # used by policy.delivery_priority as a bounded within-grade ordering tiebreaker
    # only. Kept as a separate structured field rather than re-parsing the Korean note
    # text, so the ordering logic never depends on exact display wording.
    personalization_signal: str | None = None

    @model_validator(mode="after")
    def _default_evidence_state(self) -> "Job":
        if self.evidence_state is None:
            self.evidence_state = (
                EvidenceState.VERIFIED_ORIGINAL
                if self.original_verified
                else EvidenceState.UNVERIFIED
            )
        return self
