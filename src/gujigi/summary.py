from .collection import Summary


def daily_text(
    summary: Summary,
    local_date: str,
    reminders: list[str],
    *,
    existing: int = 0,
    next_run: str = "",
) -> str:
    sources = (
        ", ".join(f"{name}={status}" for name, status in summary.collector_status.items())
        or "\uc124\uc815\ub41c \uc218\uc9d1\uc6d0 \uc5c6\uc74c"
    )
    categories = ", ".join(f"{name} {count}" for name, count in summary.categories.items()) or "0"
    lines = [
        f"\uad6c\uc9c1\uc774 \uc77c\uc77c \uc218\uc9d1 {local_date}",
        (
            f"\ubc1c\uacac {summary.discovered} | \uc6d0\ubb38 \ud655\uc778 {summary.verified} | "
            f"\uc801\uaca9 {summary.eligible} | \uc2e0\uaddc {summary.created}"
        ),
        (
            f"\uc804\uc1a1 {summary.notified} | \ub300\uae30 {summary.pending} | "
            f"\uc911\ubcf5 {summary.duplicate} | \uc81c\uc678 {summary.rejected} | "
            f"\ubb34\ud6a8 {summary.invalid} | \uc624\ub958 {summary.failures}"
        ),
        (
            f"\uae30\uc874 {existing} | \uac31\uc2e0 {len(summary.updated_ids)} | "
            f"\ub9c8\uac10 {summary.closed}"
        ),
        f"\ubd84\ub958: {categories}",
        f"\uc218\uc9d1\uc6d0: {sources}",
        f"\uc2e4\ud589 \uc2dc\uac04: {summary.duration_seconds:.2f}\ucd08",
        f"\ub9c8\uac10 \uc54c\ub9bc: {', '.join(reminders) if reminders else '0'}",
        f"\ub2e4\uc74c \uc218\uc9d1: {next_run}" if next_run else "",
    ]
    return "\n".join(line for line in lines if line)[:1800]
