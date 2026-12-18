"""Bounded file exchange between the bot and a separately credentialed worker."""

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from .codex_worker import Candidate, Enrichment, discover, enrich

JOB_FILE = re.compile(r"^[0-9a-f]{32}\.json$")
logger = logging.getLogger(__name__)
# Raised from the old 64_000 B ceiling (sized for the original company/title/url-only
# Candidate) to fit the richer V2 schema at up to 160 candidates -- still a hard ceiling,
# not unlimited. Requests stay small and use the original, tighter default limit.
MAX_RESULT_BYTES = 480_000


class Request(BaseModel):
    id: UUID
    kind: str = Field(default="DISCOVER", pattern=r"^(DISCOVER|ENRICH)$")
    expanded: bool = False
    deep: bool = False
    keywords: list[str] = Field(default_factory=list, max_length=30)
    mode: str = Field(default="NORMAL", pattern=r"^(ECONOMY|NORMAL|DEEP)$")
    exclude_companies: list[str] = Field(default_factory=list, max_length=40)
    region_weights: tuple[int, int, int, int, int] | None = None
    avoid_platforms: list[str] = Field(default_factory=list, max_length=10)
    # Only used when kind == "ENRICH" -- a single posting's identity to research.
    target_url: str = Field(default="", max_length=2000)
    target_company: str = Field(default="", max_length=160)
    target_title: str = Field(default="", max_length=200)


class Result(BaseModel):
    id: UUID
    status: str = Field(
        pattern=r"^(SUCCESS|PARTIAL_SUCCESS|AUTH_REQUIRED|USAGE_LIMITED|"
        r"WORKER_UNAVAILABLE|TIMEOUT|FAILED|INVALID|SOURCE_UNAVAILABLE)$"
    )
    candidates: list[Candidate] = Field(default_factory=list, max_length=160)
    enrichment: Enrichment | None = None
    duration_seconds: float = 0.0
    reason: str = ""
    web_search_events: int = 0


class WorkerHealth(BaseModel):
    checked_at: float
    authenticated: bool


def worker_health(root: Path) -> str:
    path = root / "worker-status.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024:
            return "WORKER_UNAVAILABLE"
        health = WorkerHealth.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "WORKER_UNAVAILABLE"
    if time.time() - health.checked_at > 120:
        return "WORKER_UNAVAILABLE"
    return "READY" if health.authenticated else "AUTH_REQUIRED"


async def write_worker_health(root: Path, auth_directory: Path):
    authenticated = False
    if (auth_directory / "auth.json").is_file():
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "codex",
                "login",
                "status",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            authenticated = await asyncio.wait_for(process.wait(), 10) == 0
        except (OSError, TimeoutError):
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            authenticated = False
    publish(
        root / "worker-status.json",
        WorkerHealth(checked_at=time.time(), authenticated=authenticated).model_dump_json(),
    )


def spool_paths(root: Path) -> tuple[Path, Path]:
    if root.is_symlink():
        raise ValueError("spool root must not be a symlink")
    root = root.resolve()
    requests = root / "requests"
    results = root / "results"
    requests.mkdir(parents=True, exist_ok=True)
    results.mkdir(parents=True, exist_ok=True)
    if requests.is_symlink() or results.is_symlink():
        raise ValueError("spool directories must not be symlinks")
    return requests, results


def publish(path: Path, payload: str, *, limit: int = 64_000) -> None:
    if len(payload.encode("utf-8")) > limit:
        raise ValueError("worker result too large")
    temporary = path.with_name(f"{path.stem}.{uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def fit_result_to_budget(result: Result, *, limit: int = MAX_RESULT_BYTES) -> Result:
    """Preserve as many validated candidates as fit, instead of discarding a successful
    batch entirely because it slightly exceeds the transport limit (V1 defect 5.3)."""
    if len(result.model_dump_json().encode("utf-8")) <= limit:
        return result
    kept = list(result.candidates)
    while (
        kept
        and len(result.model_copy(update={"candidates": kept}).model_dump_json().encode("utf-8"))
        > limit
    ):
        kept.pop()
    return result.model_copy(update={"candidates": kept})


def clean_stale(root: Path, *, max_age_seconds: int = 86_400) -> int:
    """Remove only expired UUID spool records created by this worker protocol."""
    requests, results = spool_paths(root)
    cutoff = time.time() - max_age_seconds
    removed = 0
    for directory in (requests, results):
        for path in directory.iterdir():
            if (
                JOB_FILE.fullmatch(path.name)
                and not path.is_symlink()
                and path.is_file()
                and path.stat().st_mtime < cutoff
            ):
                path.unlink()
                removed += 1
    return removed


async def submit(
    root: Path,
    *,
    expanded: bool = False,
    deep: bool = False,
    keywords: list[str] | None = None,
    mode: str = "NORMAL",
    exclude_companies: list[str] | None = None,
    timeout: float = 150,
    region_weights: tuple[int, ...] | None = None,
    avoid_platforms: list[str] | None = None,
) -> Result:
    requests, results = spool_paths(root)
    request = Request(
        id=uuid4(),
        expanded=expanded,
        deep=deep,
        keywords=(keywords or [])[:30],
        mode=mode,
        exclude_companies=(exclude_companies or [])[:40],
        region_weights=tuple(region_weights) if region_weights else None,
        avoid_platforms=(avoid_platforms or [])[:10],
    )
    request_path = requests / f"{request.id.hex}.json"
    result_path = results / f"{request.id.hex}.json"
    publish(request_path, request.model_dump_json())
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if result_path.is_symlink():
                raise ValueError("worker result is a symlink")
            if result_path.is_file():
                if result_path.stat().st_size > MAX_RESULT_BYTES:
                    raise ValueError("worker result too large")
                result = Result.model_validate_json(result_path.read_text(encoding="utf-8"))
                if result.id != request.id:
                    raise ValueError("worker result ID mismatch")
                return result
            await asyncio.sleep(0.2)
        return Result(id=request.id, status="TIMEOUT", candidates=[])
    finally:
        request_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)


async def submit_enrichment(
    root: Path,
    *,
    target_url: str,
    target_company: str,
    target_title: str,
    timeout: float = 150,
) -> Result:
    """Same bounded file-exchange contract as submit(), but for a single-posting ENRICH
    request (V2.3 Phase 3) instead of a broad DISCOVER search."""
    requests, results = spool_paths(root)
    request = Request(
        id=uuid4(),
        kind="ENRICH",
        target_url=target_url[:2000],
        target_company=target_company[:160],
        target_title=target_title[:200],
    )
    request_path = requests / f"{request.id.hex}.json"
    result_path = results / f"{request.id.hex}.json"
    publish(request_path, request.model_dump_json())
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if result_path.is_symlink():
                raise ValueError("worker result is a symlink")
            if result_path.is_file():
                if result_path.stat().st_size > MAX_RESULT_BYTES:
                    raise ValueError("worker result too large")
                result = Result.model_validate_json(result_path.read_text(encoding="utf-8"))
                if result.id != request.id:
                    raise ValueError("worker result ID mismatch")
                return result
            await asyncio.sleep(0.2)
        return Result(id=request.id, status="TIMEOUT")
    finally:
        request_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)


async def process_once(root: Path, auth_directory: Path) -> int:
    requests, results = spool_paths(root)
    processed = 0
    for path in sorted(requests.glob("*.json")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_096:
            continue
        try:
            request = Request.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if path.name != f"{request.id.hex}.json":
            continue
        target = results / path.name
        if target.exists():
            continue
        started = time.monotonic()
        candidates: list[Candidate] = []
        enrichment: Enrichment | None = None
        web_search_events = 0
        if request.kind == "ENRICH":
            try:
                status, enrichment, diagnostic = await enrich(
                    auth_directory,
                    target_url=request.target_url,
                    target_company=request.target_company,
                    target_title=request.target_title,
                )
            except Exception as exc:  # noqa: BLE001 - worker failure becomes a recorded result
                status, enrichment, diagnostic = "FAILED", None, type(exc).__name__
        else:
            try:
                status, candidates, web_search_events, diagnostic = await discover(
                    auth_directory,
                    expanded=request.expanded,
                    deep=request.deep,
                    keywords=request.keywords,
                    mode=request.mode,
                    exclude_companies=request.exclude_companies,
                    region_weights=request.region_weights,
                    avoid_platforms=request.avoid_platforms,
                )
            except Exception as exc:  # noqa: BLE001 - worker failure becomes a recorded result
                status, candidates, web_search_events, diagnostic = (
                    "FAILED",
                    [],
                    0,
                    type(exc).__name__,
                )
        result = Result(
            id=request.id,
            status=status,
            candidates=candidates,
            enrichment=enrichment,
            duration_seconds=round(time.monotonic() - started, 2),
            reason=diagnostic or (status if status != "SUCCESS" else ""),
            web_search_events=web_search_events,
        )
        if path.exists():
            fitted = fit_result_to_budget(result)
            if len(fitted.candidates) < len(result.candidates):
                dropped = len(result.candidates) - len(fitted.candidates)
                fitted = fitted.model_copy(
                    update={
                        "reason": (
                            f"transport limit: kept {len(fitted.candidates)}, "
                            f"dropped {dropped} of {len(result.candidates)} candidates"
                        )[:300]
                    }
                )
            publish(target, fitted.model_dump_json(), limit=MAX_RESULT_BYTES)
        logger.info(
            "Codex %s finished: %s in %.2fs",
            request.kind
            if request.kind == "ENRICH"
            else ("expanded" if request.expanded else "baseline"),
            result.status,
            result.duration_seconds,
        )
        path.unlink(missing_ok=True)
        processed += 1
    return processed


async def run_worker(root: Path, auth_directory: Path) -> None:
    last_health = 0.0
    while True:
        if time.monotonic() - last_health >= 60:
            await write_worker_health(root, auth_directory)
            last_health = time.monotonic()
        clean_stale(root)
        await process_once(root, auth_directory)
        await asyncio.sleep(1)


def main() -> None:
    import argparse

    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--auth-directory", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run_worker(args.spool, args.auth_directory))


if __name__ == "__main__":
    main()
