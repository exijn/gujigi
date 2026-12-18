import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from gujigi.codex_worker import (
    Candidate,
    _drain_stderr,
    discover,
    enrich,
    sanitize_diagnostic,
    stop_process,
)
from gujigi.worker_spool import (
    MAX_RESULT_BYTES,
    Request,
    Result,
    clean_stale,
    fit_result_to_budget,
    process_once,
    publish,
    spool_paths,
    submit,
    submit_enrichment,
)


@pytest.mark.asyncio
async def test_worker_contract_without_auth(tmp_path):
    root = tmp_path / "spool"
    task = asyncio.create_task(submit(root, timeout=2))
    await asyncio.sleep(0.05)
    assert await process_once(root, tmp_path / "missing-auth") == 1
    result = await task
    assert result.status == "AUTH_REQUIRED"
    assert result.candidates == []
    requests, results = spool_paths(root)
    assert list(requests.iterdir()) == []
    assert list(results.iterdir()) == []


@pytest.mark.asyncio
async def test_worker_result_id_and_size_are_checked(tmp_path):
    root = tmp_path / "spool"
    requests, results = spool_paths(root)
    task = asyncio.create_task(submit(root, timeout=2))
    await asyncio.sleep(0.05)
    request_path = next(requests.glob("*.json"))
    request = Request.model_validate_json(request_path.read_text(encoding="utf-8"))
    publish(
        results / request_path.name,
        Result(id=uuid4(), status="SUCCESS", candidates=[]).model_dump_json(),
    )
    with pytest.raises(ValueError, match="ID mismatch"):
        await task
    assert request.id.hex in request_path.name
    assert list(requests.iterdir()) == []


@pytest.mark.asyncio
async def test_process_once_dispatches_enrich_requests_to_enrich_not_discover(
    monkeypatch, tmp_path
):
    """V2.3 Phase 3: process_once must route kind="ENRICH" requests to enrich(), never to
    discover() (which would silently ignore the single-posting target and return
    unrelated broad-search candidates instead)."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")

    async def fake_discover(*_args, **_kwargs):
        raise AssertionError("discover() must not be called for an ENRICH request")

    async def fake_enrich(_auth_directory, *, target_url, target_company, target_title, **_kw):
        assert target_url == "https://example.com/jobs/1"
        assert target_company == "Example"
        assert target_title == "Backend Engineer"
        from gujigi.codex_worker import Enrichment

        return "SUCCESS", Enrichment(matched=True, company="Example", title="Backend Engineer"), ""

    monkeypatch.setattr("gujigi.worker_spool.discover", fake_discover)
    monkeypatch.setattr("gujigi.worker_spool.enrich", fake_enrich)
    root = tmp_path / "spool"
    task = asyncio.create_task(
        submit_enrichment(
            root,
            target_url="https://example.com/jobs/1",
            target_company="Example",
            target_title="Backend Engineer",
            timeout=2,
        )
    )
    await asyncio.sleep(0.05)
    assert await process_once(root, auth) == 1
    result = await task
    assert result.status == "SUCCESS"
    assert result.enrichment is not None
    assert result.enrichment.matched is True
    assert result.candidates == []


@pytest.mark.asyncio
async def test_codex_structured_result_and_secret_isolation(monkeypatch, tmp_path):
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "must-not-enter-worker")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-enter-worker")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")
    captured = {}

    async def start(*args, **kwargs):
        captured.update(kwargs)
        captured["args"] = args
        stream = asyncio.StreamReader()
        event = {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps(
                    {
                        "candidates": [
                            {
                                "company": "Example",
                                "title": "Backend Engineer",
                                "url": "https://job-boards.greenhouse.io/example/jobs/1",
                            }
                        ]
                    }
                ),
            },
        }
        stream.feed_data((json.dumps(event) + "\n").encode())
        stream.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=stream, wait=wait, returncode=0)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, web_search_events, diagnostic = await discover(auth)
    assert status == "SUCCESS"
    assert diagnostic == ""
    assert len(candidates) == 1
    assert web_search_events >= 0
    assert captured["env"]["CODEX_HOME"] == str(auth.resolve())
    assert "DISCORD_BOT_TOKEN" not in captured["env"]
    assert "OPENAI_API_KEY" not in captured["env"]
    assert "--search" in captured["args"]
    assert "read-only" in captured["args"]
    assert "Java/Kotlin/Spring" in captured["args"][-1]
    assert "웹 검색 약 30회" in captured["args"][-1]


@pytest.mark.asyncio
async def test_codex_timeout_terminates_subprocess(monkeypatch, tmp_path):
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")
    stopped = asyncio.Event()

    class Process:
        stdout = asyncio.StreamReader()
        returncode = None

        async def wait(self):
            await stopped.wait()
            self.returncode = -9

        def kill(self):
            stopped.set()

    async def start(*args, **kwargs):
        return Process()

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, web_search_events, diagnostic = await discover(auth, timeout=0.01)
    assert status == "TIMEOUT"
    assert candidates == []
    assert web_search_events == 0
    assert stopped.is_set()
    assert "timed out" in diagnostic


@pytest.mark.asyncio
async def test_codex_timeout_salvages_candidates_already_received(monkeypatch, tmp_path):
    """V1 defect fixed in Phase 8 (V2.1): a timeout used to always discard every
    candidate, even ones from output that had fully arrived before the deadline."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")
    stopped = asyncio.Event()
    event = {
        "type": "item.completed",
        "item": {
            "type": "agent_message",
            "text": json.dumps(
                {
                    "candidates": [
                        {
                            "company": "Example",
                            "title": "Backend Engineer",
                            "url": "https://job-boards.greenhouse.io/example/jobs/1",
                        }
                    ]
                }
            ),
        },
    }

    class Process:
        stdout = asyncio.StreamReader()
        returncode = None

        async def wait(self):
            await stopped.wait()
            self.returncode = -9

        def kill(self):
            stopped.set()

    process = Process()
    process.stdout.feed_data((json.dumps(event) + "\n").encode())
    # Deliberately never feeds EOF -- the process is still "running" when the deadline
    # hits, exactly like a real Codex call that produced a full result but never exited.

    async def start(*args, **kwargs):
        return process

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, _web_search_events, diagnostic = await discover(auth, timeout=0.05)
    # V2.2 Phase 1: a timeout-salvage is PARTIAL_SUCCESS, never plain SUCCESS -- the run
    # still did not complete as planned even though some output is genuinely usable.
    assert status == "PARTIAL_SUCCESS"
    assert len(candidates) == 1
    assert candidates[0].company == "Example"
    assert "salvaged" in diagnostic
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_codex_concurrent_stderr_drain_prevents_stdout_deadlock(monkeypatch, tmp_path):
    """Phase 1 (V2.2): the previous implementation fully drained stdout, then waited for
    process exit, before ever touching stderr. A real codex process that writes enough
    stderr to fill the OS pipe buffer before anyone reads it would block on that write
    and never produce the stdout this code is waiting for -- a genuine deadlock, not
    just a slow path. This fake process models exactly that dependency: stdout only
    "arrives" once stderr has actually been read, so a regression to sequential
    (stdout-then-stderr) draining would hang here until the outer wait_for below times
    out; the concurrent fix completes almost immediately."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")

    event = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": json.dumps({"candidates": []})},
    }
    stdout_bytes = (json.dumps(event) + "\n").encode()
    stderr_drained = asyncio.Event()

    class GatedStdout:
        def __init__(self):
            self._sent = False

        async def read(self, _n):
            if not self._sent:
                await stderr_drained.wait()
                self._sent = True
                return stdout_bytes
            return b""

    class GatingStderr:
        def __init__(self):
            self._sent = False

        async def read(self, _n):
            if not self._sent:
                self._sent = True
                stderr_drained.set()
                return b"x" * 70_000  # larger than a typical OS pipe buffer
            return b""

    class Process:
        returncode = 0
        stdout = GatedStdout()
        stderr = GatingStderr()

        async def wait(self):
            return None

    async def start(*args, **kwargs):
        return Process()

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, _events, _diagnostic = await asyncio.wait_for(
        discover(auth, timeout=5), timeout=2
    )
    assert status == "SUCCESS"
    assert candidates == []


@pytest.mark.asyncio
async def test_drain_stderr_retains_only_the_tail_regardless_of_total_size():
    """Bounded memory for stderr specifically: keep draining past the retained-diagnostic
    limit instead of stopping (which would risk the same deadlock) or growing unbounded."""
    chunks = [b"a" * 10_000, b"b" * 10_000, b"END_MARKER"]

    class Stream:
        async def read(self, _n):
            return chunks.pop(0) if chunks else b""

    process = SimpleNamespace(stderr=Stream())
    buffer = bytearray()
    await _drain_stderr(process, buffer, retain_limit=20)
    assert len(buffer) == 20
    assert bytes(buffer).endswith(b"END_MARKER")


@pytest.mark.asyncio
async def test_drain_stderr_is_a_no_op_when_process_has_no_stderr_stream():
    process = SimpleNamespace()  # no .stderr at all -- some test fakes omit it
    buffer = bytearray()
    await _drain_stderr(process, buffer)
    assert buffer == bytearray()


def test_sanitize_diagnostic_redacts_credentials_and_private_paths():
    text = (
        "Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz failed; "
        "path /home/user/.codex/auth.json unreadable"
    )
    sanitized = sanitize_diagnostic(text)
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in sanitized
    assert "/home/user/.codex" not in sanitized
    assert "unreadable" in sanitized  # the non-sensitive part is preserved


def test_sanitize_diagnostic_passes_through_ordinary_error_text():
    sanitized = sanitize_diagnostic("invalid_json_schema: 'required' must list every property")
    assert sanitized == "invalid_json_schema: 'required' must list every property"


@pytest.mark.asyncio
async def test_codex_nonzero_exit_classification_uses_stderr_when_stdout_is_empty(
    monkeypatch, tmp_path
):
    """Phase 1 (V2.2): some real codex failures (CLI-level auth/usage errors) only ever
    appear on stderr, with stdout empty or holding an unrelated partial fragment."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")

    async def start(*args, **kwargs):
        stdout = asyncio.StreamReader()
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"Error: usage limit reached for this account\n")
        stderr.feed_eof()

        async def wait():
            return 1

        return SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait, returncode=1)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, _events, diagnostic = await discover(auth)
    assert status == "USAGE_LIMITED"
    assert candidates == []
    assert "usage limit" in diagnostic.casefold()


@pytest.mark.asyncio
async def test_codex_captures_stderr_tail_on_failure(monkeypatch, tmp_path):
    """Phase 8 (V2.1): stderr used to be discarded entirely (stderr=DEVNULL), which is
    exactly what hid the critical structured-output schema bug from production logs."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")

    async def start(*args, **kwargs):
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        stdout = asyncio.StreamReader()
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"Error: invalid_json_schema: 'required' must list every property\n")
        stderr.feed_eof()

        async def wait():
            return 1

        return SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait, returncode=1)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, _web_search_events, diagnostic = await discover(auth)
    assert status == "FAILED"
    assert candidates == []
    assert "invalid_json_schema" in diagnostic


@pytest.mark.asyncio
async def test_codex_preserves_valid_candidates_despite_one_invalid_candidate(
    monkeypatch, tmp_path
):
    """Phase 8 (V2.1): one candidate failing strict validation (e.g. a malformed URL)
    must not discard every other valid candidate in the same batch."""
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")
    event = {
        "type": "item.completed",
        "item": {
            "type": "agent_message",
            "text": json.dumps(
                {
                    "candidates": [
                        {"company": "Valid Co", "title": "Backend Engineer", "url": "not-a-url"},
                        {
                            "company": "Good Co",
                            "title": "Backend Engineer",
                            "url": "https://job-boards.greenhouse.io/good/jobs/1",
                        },
                    ]
                }
            ),
        },
    }

    async def start(*args, **kwargs):
        stdout = asyncio.StreamReader()
        stdout.feed_data((json.dumps(event) + "\n").encode())
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait, returncode=0)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, candidates, _web_search_events, diagnostic = await discover(auth)
    assert status == "SUCCESS"
    assert len(candidates) == 1
    assert candidates[0].company == "Good Co"
    assert "skipped 1 invalid candidate" in diagnostic


@pytest.mark.asyncio
async def test_stop_process_does_not_hang_on_retained_stdout_pipe():
    class Transport:
        closed = False

        def close(self):
            self.closed = True

    class Process:
        returncode = None
        stdout = SimpleNamespace(_transport=Transport())
        killed = False

        def kill(self):
            self.killed = True

        async def wait(self):
            await asyncio.Event().wait()

    process = Process()
    await stop_process(process, wait_timeout=0.01)
    assert process.killed
    assert process.stdout._transport.closed


def test_stale_worker_cleanup_only_removes_protocol_files(tmp_path):
    requests, results = spool_paths(tmp_path / "spool")
    stale = requests / f"{uuid4().hex}.json"
    protected = requests / "unrelated.json"
    recent = results / f"{uuid4().hex}.json"
    for path in (stale, protected, recent):
        path.write_text("{}", encoding="utf-8")
    old = time.time() - 90_000
    os.utime(stale, (old, old))
    os.utime(protected, (old, old))
    assert clean_stale(tmp_path / "spool") == 1
    assert not stale.exists()
    assert protected.exists()
    assert recent.exists()


def test_fit_result_to_budget_preserves_candidates_within_the_raised_limit():
    """A large valid batch that would have exceeded the old 64KB cap must survive intact
    under the raised V2 transport limit (V1 defect 5.3)."""
    candidates = [
        Candidate(
            company=f"Example Company {i}",
            title="Backend Developer",
            url=f"https://careers.example.com/jobs/{i}",
            responsibilities="API 설계와 운영을 담당합니다. " * 20,
        )
        for i in range(120)
    ]
    result = Result(id=uuid4(), status="SUCCESS", candidates=candidates)
    raw_size = len(result.model_dump_json().encode("utf-8"))
    assert raw_size > 64_000  # would have been wholly discarded under the old cap
    fitted = fit_result_to_budget(result)
    assert len(fitted.candidates) == len(candidates)  # nothing lost under the new ceiling


def test_fit_result_to_budget_trims_rather_than_discards_when_still_oversized():
    candidates = [
        Candidate(
            company=f"Example Company {i}",
            title="Backend Developer",
            url=f"https://careers.example.com/jobs/{i}",
            responsibilities="아주 긴 업무 설명입니다. " * 25,
        )
        for i in range(160)
    ]
    result = Result(id=uuid4(), status="SUCCESS", candidates=candidates)
    fitted = fit_result_to_budget(result, limit=20_000)
    assert 0 < len(fitted.candidates) < len(candidates)
    assert len(fitted.model_dump_json().encode("utf-8")) <= 20_000


@pytest.mark.asyncio
async def test_process_once_preserves_large_valid_batch_instead_of_discarding_it(
    monkeypatch, tmp_path
):
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    many_candidates = [
        Candidate(
            company=f"Example Company {i}",
            title="Backend Developer",
            url=f"https://careers.example.com/jobs/{i}",
            responsibilities="API 설계와 운영을 담당합니다. " * 20,
        )
        for i in range(120)
    ]

    async def fake_discover(*_args, **_kwargs):
        return "SUCCESS", many_candidates, 3, ""

    monkeypatch.setattr("gujigi.worker_spool.discover", fake_discover)
    root = tmp_path / "spool"
    requests, results = spool_paths(root)
    request = Request(id=uuid4())
    publish(requests / f"{request.id.hex}.json", request.model_dump_json())
    assert await process_once(root, auth) == 1
    result_path = results / f"{request.id.hex}.json"
    assert result_path.stat().st_size <= MAX_RESULT_BYTES
    result = Result.model_validate_json(result_path.read_text(encoding="utf-8"))
    assert result.status == "SUCCESS"
    assert len(result.candidates) == len(many_candidates)


@pytest.mark.asyncio
async def test_enrich_returns_matched_enrichment_and_isolates_secrets(monkeypatch, tmp_path):
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "must-not-enter-worker")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")
    captured = {}

    async def start(*args, **kwargs):
        captured.update(kwargs)
        captured["args"] = args
        stream = asyncio.StreamReader()
        event = {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps(
                    {
                        "matched": True,
                        "company": "Example",
                        "title": "Backend Engineer",
                        "work_arrangement": "Hybrid",
                        "benefits": ["Health insurance"],
                    }
                ),
            },
        }
        stream.feed_data((json.dumps(event) + "\n").encode())
        stream.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=stream, wait=wait, returncode=0)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, enrichment, diagnostic = await enrich(
        auth,
        target_url="https://job-boards.greenhouse.io/example/jobs/1",
        target_company="Example",
        target_title="Backend Engineer",
    )
    assert status == "SUCCESS"
    assert diagnostic == ""
    assert enrichment is not None
    assert enrichment.matched is True
    assert enrichment.benefits == ["Health insurance"]
    assert "DISCORD_BOT_TOKEN" not in captured["env"]
    assert "read-only" in captured["args"]
    assert "https://job-boards.greenhouse.io/example/jobs/1" in captured["args"][-1]
    assert "Example" in captured["args"][-1]
    # V2.3 Phase 6: the prompt itself must instruct Korean output for an English-source
    # posting while explicitly preserving technology names and the original salary text.
    assert "한국어로 요약" in captured["args"][-1]
    assert "Kotlin" in captured["args"][-1]
    assert "salary_text" in captured["args"][-1]


@pytest.mark.asyncio
async def test_enrich_reports_source_unavailable_when_codex_cannot_confirm_a_match(
    monkeypatch, tmp_path
):
    auth = tmp_path / "dedicated-auth"
    auth.mkdir()
    (auth / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gujigi.codex_worker.shutil.which", lambda _: "codex")

    async def start(*args, **kwargs):
        stream = asyncio.StreamReader()
        event = {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": json.dumps({"matched": False})},
        }
        stream.feed_data((json.dumps(event) + "\n").encode())
        stream.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=stream, wait=wait, returncode=0)

    monkeypatch.setattr("gujigi.codex_worker.asyncio.create_subprocess_exec", start)
    status, enrichment, _diagnostic = await enrich(
        auth, target_url="https://example.com/jobs/1", target_company="X", target_title="Y"
    )
    assert status == "SOURCE_UNAVAILABLE"
    assert enrichment is None


@pytest.mark.asyncio
async def test_enrich_requires_auth_directory():
    status, enrichment, _diagnostic = await enrich(
        Path("/no/such/auth"),
        target_url="https://example.com/jobs/1",
        target_company="X",
        target_title="Y",
    )
    assert status == "AUTH_REQUIRED"
    assert enrichment is None


def test_structured_output_schema_satisfies_strict_mode_requirements():
    """Critical regression: OpenAI's strict structured-output mode requires every key in
    `properties` to also appear in `required` whenever additionalProperties is false --
    an "optional" field must be expressed via a nullable type, not by omission from
    `required`. Omitting 8 of 11 Candidate fields from `required` (a real V1 defect) caused
    every actual Codex invocation to fail instantly with HTTP 400 invalid_json_schema --
    confirmed by directly reproducing a live Codex call against production. This test
    would have caught it without needing a live API call."""
    from gujigi.codex_worker import CANDIDATE_PROPERTIES, SCHEMA

    item_schema = SCHEMA["properties"]["candidates"]["items"]
    assert item_schema["additionalProperties"] is False
    assert set(item_schema["required"]) == set(CANDIDATE_PROPERTIES.keys())
    assert SCHEMA["additionalProperties"] is False
    assert set(SCHEMA["required"]) == set(SCHEMA["properties"].keys())


def test_candidate_schema_includes_salary():
    """V2.3 Phase 1 [P0] gap #1: Candidate previously had no way to carry salary at all, so
    Job.salary was unreachable for every Codex-discovered posting. Pinned explicitly so a
    future schema edit cannot silently drop it while the generic consistency check above
    still passes."""
    from gujigi.codex_worker import CANDIDATE_PROPERTIES, Candidate

    assert "salary" in CANDIDATE_PROPERTIES
    assert (
        Candidate(
            company="Example",
            title="Backend Engineer",
            url="https://careers.example.com/jobs/1",
            salary="연 5,000만원",
        ).salary
        == "연 5,000만원"
    )
