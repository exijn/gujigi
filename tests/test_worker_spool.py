import asyncio
import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from gujigi.codex_worker import discover, stop_process
from gujigi.worker_spool import (
    Request,
    Result,
    clean_stale,
    process_once,
    publish,
    spool_paths,
    submit,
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
    status, candidates, web_search_events = await discover(auth)
    assert status == "SUCCESS"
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
    status, candidates, web_search_events = await discover(auth, timeout=0.01)
    assert status == "TIMEOUT"
    assert candidates == []
    assert web_search_events == 0
    assert stopped.is_set()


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
