"""Korean presentation labels; persisted identifiers remain unchanged."""

from datetime import date, datetime

from .models import (
    ApplicationStatus,
    Category,
    EvidenceState,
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


def korean_date(value: date) -> str:
    return value.strftime("%Y.%m.%d")


def korean_time(value: datetime) -> str:
    return value.astimezone(KST).strftime("%Y.%m.%d %H:%M KST")
