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


class EnrichmentStatus(StrEnum):
    """Per-job lifecycle state for the Phase 3 enrichment pipeline (ai_enrichment.py)."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETE = "COMPLETE"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    POLICY_RESTRICTED = "POLICY_RESTRICTED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    USAGE_LIMITED = "USAGE_LIMITED"


class FieldEvidenceStatus(StrEnum):
    """Per-field-group provenance state -- independent of Job.evidence_state/
    original_verified, which describe the posting's core identity as a whole. A job can be
    original_verified=True (the core ATS record is confirmed) while an enriched field group
    on it is still AWAITING_ENRICHMENT; job-level verification must never be read as implying
    every enriched field is also verified."""

    CONFIRMED = "CONFIRMED"
    NOT_STATED = "NOT_STATED"
    NOT_VERIFIED = "NOT_VERIFIED"
    CONFLICTING = "CONFLICTING"
    AWAITING_ENRICHMENT = "AWAITING_ENRICHMENT"


class FieldEvidence(BaseModel):
    """Provenance for one enriched field group, keyed by name in Job.field_evidence (e.g.
    "compensation", "benefits", "recruitment_process")."""

    source_url: str | None = None
    source_type: str | None = None
    observed_at: datetime | None = None
    verified_at: datetime | None = None
    original_text: str | None = None
    status: FieldEvidenceStatus = FieldEvidenceStatus.AWAITING_ENRICHMENT


class CompensationType(StrEnum):
    """Never inferred from averages or unrelated postings -- UNVERIFIED/CONFLICTING exist
    so an ambiguous or contradictory source is recorded honestly instead of guessed."""

    FIXED = "FIXED"
    RANGE = "RANGE"
    NEGOTIABLE = "NEGOTIABLE"
    UNDISCLOSED = "UNDISCLOSED"
    UNVERIFIED = "UNVERIFIED"
    CONFLICTING = "CONFLICTING"


class CompensationPeriod(StrEnum):
    ANNUAL = "ANNUAL"
    MONTHLY = "MONTHLY"
    HOURLY = "HOURLY"
    UNKNOWN = "UNKNOWN"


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

    # --- V2.3 Phase 2: extended job detail model (enrichment target fields). All default
    # to None/empty -- an un-enriched job looks exactly as it did before this phase. ---
    team_name: str | None = None
    company_industry: str | None = None
    detailed_location: str | None = None
    work_arrangement: str | None = None
    work_hours: str | None = None
    probation_period: str | None = None
    start_date: date | None = None
    internship_duration: str | None = None
    internship_conversion: bool | None = None
    # `salary` (above) keeps the original wording; these hold the parsed structure for one
    # compensation_period in compensation_currency units. Never derived from averages or
    # unrelated postings -- see CompensationType for how ambiguity/conflict are recorded.
    compensation_type: CompensationType | None = None
    compensation_min: int | None = None
    compensation_max: int | None = None
    compensation_currency: str | None = None
    compensation_period: CompensationPeriod | None = None
    benefits: list[str] = Field(default_factory=list)
    # True only when `benefits` came from this specific posting, not a general company
    # careers/about page -- the two must never be presented as equally posting-specific.
    benefits_posting_specific: bool | None = None
    # Kept distinct from each other and from `responsibilities` -- a preferred qualification
    # must never be silently promoted to mandatory, and vice versa.
    mandatory_qualifications: list[str] = Field(default_factory=list)
    preferred_qualifications: list[str] = Field(default_factory=list)
    recruitment_process: list[str] = Field(default_factory=list)
    # Per-field-group provenance; see FieldEvidenceStatus for why this is independent of
    # evidence_state/original_verified above.
    field_evidence: dict[str, FieldEvidence] = Field(default_factory=dict)
    enrichment_status: EnrichmentStatus = EnrichmentStatus.PENDING
    enrichment_attempted_at: datetime | None = None
    enrichment_updated_at: datetime | None = None

    @model_validator(mode="after")
    def _default_evidence_state(self) -> "Job":
        if self.evidence_state is None:
            self.evidence_state = (
                EvidenceState.VERIFIED_ORIGINAL
                if self.original_verified
                else EvidenceState.UNVERIFIED
            )
        return self


# V2.3 Phase 3/5: evidence states an enrichment pass is allowed to run against. A job with
# weaker evidence (UNVERIFIED/INVALID) is not a confirmed real posting yet, so enriching it
# would be researching something that might not even be a genuine listing.
ENRICHABLE_EVIDENCE_STATES = (
    EvidenceState.VERIFIED_ORIGINAL,
    EvidenceState.VERIFIED_PLATFORM,
    EvidenceState.SEARCH_EVIDENCE_ONLY,
)


def has_all_enrichment_target_fields(job: Job) -> bool:
    return bool(
        job.benefits
        and job.mandatory_qualifications
        and job.recruitment_process
        and (job.salary or job.compensation_type)
    )


def needs_enrichment(job: Job) -> bool:
    """Whether a job is still missing target fields that enrichment could fill. A RUNNING
    status from an interrupted previous attempt is deliberately NOT treated as "doesn't
    need enrichment" here -- that would silently strand a job that crashed mid-attempt.
    Scheduling concurrency control (not scheduling the same job twice at once) is the
    caller's/scheduler's responsibility (see enrichment_scheduler.py), not this function's."""
    if job.evidence_state not in ENRICHABLE_EVIDENCE_STATES:
        return False
    return not has_all_enrichment_target_fields(job)


# V2.3 Phase 4: fields a plain rediscovery (an ordinary collector re-crawl, which knows
# nothing about enrichment) must never be allowed to silently erase just because its own
# freshly-built Job object leaves them at their default/empty value. Deliberately excludes
# fields that are intentionally recomputed fresh on every collection pass regardless of
# prior state (recommendation_grade/mismatches/unresolved/personalization_note/..., which
# must always reflect current policy/feedback, not a frozen old value) and application_
# status/application_feedback (already protected by database.Store.job()'s column
# override, so merging them here would be redundant, not a second layer of safety).
ENRICHMENT_FIELDS_PRESERVED_ON_SPARSER_REDISCOVERY = (
    "team_name",
    "company_industry",
    "detailed_location",
    "work_arrangement",
    "work_hours",
    "probation_period",
    "start_date",
    "internship_duration",
    "internship_conversion",
    "compensation_type",
    "compensation_min",
    "compensation_max",
    "compensation_currency",
    "compensation_period",
    "benefits",
    "benefits_posting_specific",
    "mandatory_qualifications",
    "preferred_qualifications",
    "recruitment_process",
    "enrichment_status",
    "enrichment_attempted_at",
    "enrichment_updated_at",
)
_EMPTY_FIELD_VALUES = (None, [], "", {}, EnrichmentStatus.PENDING)


def merge_job_for_persistence(previous: Job, incoming: Job) -> Job:
    """Store.save() replaces the entire serialized Job payload on every update. A later,
    sparser rediscovery -- e.g. an ordinary ATS re-crawl producing a freshly-built Job
    that has never heard of enrichment fields at all -- must never be allowed to silently
    erase what Phase 3's enrichment pipeline previously confirmed. The incoming job always
    wins when it actually carries a value; `previous`'s value survives only for fields
    `incoming` left at an empty/default value. A genuine conflict (both sides have a
    different non-empty value and nothing confirms the incoming one) is recorded as
    CONFLICTING in field_evidence rather than silently resolved either way."""
    updates: dict = {}
    field_evidence = dict(incoming.field_evidence)
    for name, evidence in previous.field_evidence.items():
        if name not in field_evidence:
            field_evidence[name] = evidence
    for key in ENRICHMENT_FIELDS_PRESERVED_ON_SPARSER_REDISCOVERY:
        old_value = getattr(previous, key)
        new_value = getattr(incoming, key)
        if new_value in _EMPTY_FIELD_VALUES and old_value not in _EMPTY_FIELD_VALUES:
            updates[key] = old_value
        elif (
            old_value not in _EMPTY_FIELD_VALUES
            and new_value not in _EMPTY_FIELD_VALUES
            and old_value != new_value
            and field_evidence.get(key, FieldEvidence()).status != FieldEvidenceStatus.CONFIRMED
        ):
            field_evidence[key] = field_evidence.get(key, FieldEvidence()).model_copy(
                update={"status": FieldEvidenceStatus.CONFLICTING}
            )
    updates["field_evidence"] = field_evidence
    return incoming.model_copy(update=updates)
