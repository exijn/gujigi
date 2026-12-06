"""Bounded file exchange between the bot and a separately credentialed worker."""

import asyncio
import os
import re
import time
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from .codex_worker import Candidate, discover

JOB_FILE = re.compile(r"^[0-9a-f]{32}\.json$")


class Request(BaseModel):
    id: UUID
    expanded: bool = False
    keywords: list[str] = Field(default_factory=list, max_length=30)


class Result(BaseModel):
    id: UUID
    status: str = Field(pattern=r"^(SUCCESS|UNAVAILABLE|TIMEOUT|FAILED|INVALID)$")
    candidates: list[Candidate] = Field(max_length=30)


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


def publish(path: Path, payload: str) -> None:
    if len(payload.encode("utf-8")) > 64_000:
        raise ValueError("worker result too large")
    temporary = path.with_name(f"{path.stem}.{uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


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
    root: Path, *, expanded: bool = False, keywords: list[str] | None = None, timeout: float = 150
) -> Result:
    requests, results = spool_paths(root)
    request = Request(id=uuid4(), expanded=expanded, keywords=(keywords or [])[:30])
    request_path = requests / f"{request.id.hex}.json"
    result_path = results / f"{request.id.hex}.json"
    publish(request_path, request.model_dump_json())
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if result_path.is_symlink():
                raise ValueError("worker result is a symlink")
            if result_path.is_file():
                if result_path.stat().st_size > 64_000:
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
        try:
            status, candidates = await discover(
                auth_directory, expanded=request.expanded, keywords=request.keywords
            )
        except Exception:  # noqa: BLE001 - worker failure becomes a recorded result
            status, candidates = "FAILED", []
        result = Result(id=request.id, status=status, candidates=candidates)
        if path.exists():
            publish(target, result.model_dump_json())
        path.unlink(missing_ok=True)
        processed += 1
    return processed


async def run_worker(root: Path, auth_directory: Path) -> None:
    while True:
        clean_stale(root)
        await process_once(root, auth_directory)
        await asyncio.sleep(1)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--auth-directory", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run_worker(args.spool, args.auth_directory))


if __name__ == "__main__":
    main()
