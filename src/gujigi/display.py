"""Korean presentation labels; persisted identifiers remain unchanged."""

from datetime import date, datetime

from .models import Category, FieldStatus, RecruitmentStatus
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
