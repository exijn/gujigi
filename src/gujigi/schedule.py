from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def due_today(now: datetime, scheduled: time, already_done: bool) -> bool:
    local = now.astimezone(KST)
    return not already_done and local.time().replace(tzinfo=None) >= scheduled


def reminder_offsets(now: datetime, deadline) -> tuple[int, ...]:
    days = (deadline - now.astimezone(KST).date()).days
    return (days,) if days in (3, 1) else ()


def next_run(now: datetime, scheduled: time) -> datetime:
    local = now.astimezone(KST)
    candidate = datetime.combine(local.date(), scheduled, KST)
    return candidate if candidate > local else candidate + timedelta(days=1)
