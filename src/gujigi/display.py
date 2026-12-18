"""Korean presentation labels; persisted identifiers remain unchanged."""

from datetime import date, datetime

from .models import (
    ApplicationStatus,
    Category,
    CompensationPeriod,
    CompensationType,
    EvidenceState,
    FieldEvidenceStatus,
    FieldStatus,
    Grade,
    RecruitmentStatus,
)
from .schedule import KST

CATEGORY_LABELS = {
    Category.BACKEND: "백엔드",
    Category.JUNIOR: "주니어 개발",
    Category.DEVOPS: "데브옵스",
    Category.PM: "PM · 기획",
    Category.OTHER: "기타 개발",
}
SOURCE_LABELS = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "codex": "Codex",
    "codex_baseline": "Codex 기본 검색",
    "codex_expanded": "Codex 추가 검색",
    "codex-search": "Codex 검색 결과(미검증)",
    "ordinary": "일반 수집",
    "fixture": "테스트 자료",
}
STATE_LABELS = {
    "RUNNING": "실행 중",
    "PENDING": "대기 중",
    "SUCCESS": "정상",
    "PARTIAL_SUCCESS": "일부 실패",
    "FAILED": "실패",
    "DISABLED": "비활성화",
    "SKIPPED": "건너뜀",
    "INTERRUPTED": "중단됨",
    "UNAVAILABLE": "사용 불가",
    "WORKER_UNAVAILABLE": "작업자 연결 안 됨",
    "AUTH_REQUIRED": "인증 필요",
    "USAGE_LIMITED": "사용 한도 도달",
    "READY": "인증 및 작업자 준비",
    "UNCONFIGURED": "설정되지 않음",
    "TIMEOUT": "시간 초과",
    "INVALID": "결과 무효",
    "COMPLETE": "완료",
    "SOURCE_UNAVAILABLE": "원문 확인 불가",
    "POLICY_RESTRICTED": "정책상 제한됨",
}
STATUS_LABELS = {
    RecruitmentStatus.OPEN: "모집 중",
    RecruitmentStatus.CLOSED: "마감",
    RecruitmentStatus.UNKNOWN: "모집 상태 미확인",
}
EVIDENCE_LABELS = {
    EvidenceState.VERIFIED_ORIGINAL: "원문 확인됨",
    EvidenceState.VERIFIED_PLATFORM: "플랫폼 확인됨",
    EvidenceState.SEARCH_EVIDENCE_ONLY: "검색 결과(원문 미검증)",
    EvidenceState.UNVERIFIED: "미검증",
    EvidenceState.INVALID: "무효",
}
GRADE_LABELS = {
    Grade.S: "S · 최우선 추천",
    Grade.A: "A · 추천",
    Grade.B: "B · 도전/향후 기회",
    Grade.C: "C · 참고용",
    Grade.EXCLUDED: "제외",
}
APPLICATION_LABELS = {
    ApplicationStatus.NOT_APPLIED: "미지원",
    ApplicationStatus.INTERESTED: "관심 있음",
    ApplicationStatus.APPLIED: "지원함",
    ApplicationStatus.INTERVIEW: "면접 진행",
    ApplicationStatus.REJECTED: "불합격",
    ApplicationStatus.OFFER: "합격/오퍼",
    ApplicationStatus.NOT_INTERESTED: "관심 없음",
}
FIELD_EVIDENCE_LABELS = {
    FieldEvidenceStatus.CONFIRMED: "확인됨",
    FieldEvidenceStatus.NOT_STATED: "원문에 명시 없음",
    FieldEvidenceStatus.NOT_VERIFIED: "미검증(참고용)",
    FieldEvidenceStatus.CONFLICTING: "상충되는 정보 있음",
    FieldEvidenceStatus.AWAITING_ENRICHMENT: "보강 대기 중",
}
COMPENSATION_TYPE_LABELS = {
    CompensationType.FIXED: "고정",
    CompensationType.RANGE: "범위",
    CompensationType.NEGOTIABLE: "협의 가능",
    CompensationType.UNDISCLOSED: "비공개",
    CompensationType.UNVERIFIED: "미검증",
    CompensationType.CONFLICTING: "상충되는 정보",
}
COMPENSATION_PERIOD_LABELS = {
    CompensationPeriod.ANNUAL: "연봉",
    CompensationPeriod.MONTHLY: "월급",
    CompensationPeriod.HOURLY: "시급",
    CompensationPeriod.UNKNOWN: "기간 미상",
}


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source.split(":", 1)[0], "기타 수집원")


def field_label(value: str | None, status: FieldStatus) -> str:
    if value:
        return value
    if status == FieldStatus.UNSPECIFIED:
        return "미명시"
    if status == FieldStatus.CONFLICT:
        return "미확인 (원문 정보 상충)"
    return "확인 불가"


# Known English employment_type literals written by the jsonld/greenhouse collectors
# (collectors.py), which map directly from schema.org employmentType/ATS category values
# rather than free text. A bounded, exact-match dictionary is safe here because this is a
# small categorical vocabulary the app itself writes -- unlike career_text/education_text,
# which carry original free-form wording that a fixed dictionary could mistranslate.
EMPLOYMENT_TYPE_LABELS = {
    "Full-time": "정규직",
    "Part-time": "파트타임",
    "Contract": "계약직",
    "Intern": "일반 인턴",
    "Conversion-track Intern": "채용연계형 인턴",
    "Temporary": "임시직",
}


def employment_type_label(value: str | None, status: FieldStatus) -> str:
    if value and value in EMPLOYMENT_TYPE_LABELS:
        return EMPLOYMENT_TYPE_LABELS[value]
    return field_label(value, status)


def remote_label(value: bool | None) -> str:
    if value is True:
        return "재택/원격 가능"
    if value is False:
        return "사무실 출근"
    return "미확인"


def compensation_summary(
    compensation_type: CompensationType | None,
    compensation_min: int | None,
    compensation_max: int | None,
    compensation_currency: str | None,
    compensation_period: CompensationPeriod | None,
) -> str | None:
    """None when nothing structured was ever recorded -- callers should fall back to the
    original `salary` wording in that case, not assume undisclosed."""
    if compensation_type is None:
        return None
    type_label = COMPENSATION_TYPE_LABELS.get(compensation_type, compensation_type.value)
    period_label = COMPENSATION_PERIOD_LABELS.get(compensation_period, "")
    currency = compensation_currency or ""
    if compensation_min is not None and compensation_max is not None:
        amount = (
            f"{compensation_min:,}{currency}"
            if compensation_min == compensation_max
            else f"{compensation_min:,} ~ {compensation_max:,}{currency}"
        )
        return f"{period_label} {amount} ({type_label})".strip()
    return type_label


# policy.mandatory_degree's English-source branch only ever returns one of these 4 exact
# phrases (a regex match on a fixed alternation, not free text), so a dictionary lookup is
# safe here. The degree-or-experience / bachelor-or-master alternatives captured by
# discord_ui.education_display's own regexes include genuinely free-form original wording
# and are deliberately left untranslated -- a fixed dictionary could not cover them safely.
EDUCATION_TEXT_LABELS = {
    "degree in computer science": "컴퓨터공학 전공",
    "degree in software engineering": "소프트웨어공학 전공",
    "degree in engineering": "공학 전공",
    "degree in related field": "관련 분야 전공",
}


def education_text_label(value: str | None, status: FieldStatus) -> str:
    if value and value.casefold() in EDUCATION_TEXT_LABELS:
        return EDUCATION_TEXT_LABELS[value.casefold()]
    return field_label(value, status)


def korean_date(value: date) -> str:
    return value.strftime("%Y.%m.%d")


def korean_time(value: datetime) -> str:
    return value.astimezone(KST).strftime("%Y.%m.%d %H:%M KST")
