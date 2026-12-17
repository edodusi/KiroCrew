"""A hook's background job that keeps git's output open does not hold the run's git.

``git_coord._git`` pipes git's stdout and stderr. A ``post-commit`` hook that starts a
job with ``&`` and no redirect hands that job those pipes, so reading them to end of
file waits for the job, which for a watcher or a dev server is forever. ``_git``
reads them until git exits plus ``git_coord_output.EXIT_DRAIN_SECS``, then closes
them. A hook that runs in the foreground is still waited for, however long it takes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import requires_git
from kiro_crew import git_coord, git_coord_output
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = [
    requires_git,
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="the hooks are sh scripts that report a POSIX pid for the test to end",
    ),
]

_SUBJECT = "step 1: t"


@pytest.fixture(autouse=True)
def _passthrough_sandbox(_floor_monkeypatch):
    """Run the real git unwrapped: the tests exercise how its output is read."""
    _floor_monkeypatch.setattr(
        git_coord,
        "sandboxed_spawn_argv",
        lambda argv, *a, **k: (list(argv), dict(os.environ), None),
    )


@pytest.fixture
def jobs() -> Iterator[list[Path]]:
    """Pid files of hook jobs, each ended by the test that started it."""
    started: list[Path] = []
    yield started
    for pid_file in started:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _repo(tmp_path: Path, hook: str, body: str) -> Path:
    """A repository with one staged file and an executable *hook* running *body*."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=FALLBACK_TIMEOUT_SECS)
    script = repo / ".git" / "hooks" / hook
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "f.txt"], check=True, timeout=FALLBACK_TIMEOUT_SECS
    )
    return repo


def _background_job(pid_file: Path, redirect: bool) -> str:
    """A hook body that leaves a job running, with or without git's output."""
    tail = " >/dev/null 2>&1" if redirect else ""
    return f"sleep 600{tail} &\necho $! > '{pid_file}'"


def _head_subject(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%s"],
        capture_output=True,
        check=True,
        encoding="utf-8",
        timeout=FALLBACK_TIMEOUT_SECS,
    ).stdout.strip()


def _job_alive(pid_file: Path) -> bool:
    try:
        os.kill(int(pid_file.read_text(encoding="utf-8")), 0)
    except ProcessLookupError:
        return False
    return True


def _held_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kiro_crew.git_coord" and "still held its output" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_commit_returns_while_a_hook_job_holds_the_output(
    tmp_path: Path, jobs: list[Path], caplog: pytest.LogCaptureFixture, _floor_monkeypatch
) -> None:
    """The step commit comes back with the hook's job still running, and says so once."""
    _floor_monkeypatch.setattr(git_coord_output, "EXIT_DRAIN_SECS", 0)
    pid_file = tmp_path / "job.pid"
    jobs.append(pid_file)
    repo = _repo(tmp_path, "post-commit", _background_job(pid_file, redirect=False))
    caplog.set_level(logging.WARNING, logger="kiro_crew.git_coord")

    await asyncio.wait_for(
        git_coord._git(str(repo), "commit", "-q", "-m", _SUBJECT), FALLBACK_TIMEOUT_SECS
    )

    assert _head_subject(repo) == _SUBJECT
    # The job outlives the call, so the call did not wait for it to end.
    assert _job_alive(pid_file)
    held = _held_warnings(caplog)
    assert len(held) == 1, held
    assert f"'git commit -q -m {_SUBJECT}'" in held[0]
    assert str(repo) in held[0]


@pytest.mark.asyncio
async def test_a_hook_job_with_its_output_redirected_changes_nothing(
    tmp_path: Path, jobs: list[Path], caplog: pytest.LogCaptureFixture
) -> None:
    """With the job's output redirected the pipes end with git, under the default drain."""
    pid_file = tmp_path / "job.pid"
    jobs.append(pid_file)
    repo = _repo(tmp_path, "post-commit", _background_job(pid_file, redirect=True))
    caplog.set_level(logging.WARNING, logger="kiro_crew.git_coord")

    await asyncio.wait_for(
        git_coord._git(str(repo), "commit", "-q", "-m", _SUBJECT), FALLBACK_TIMEOUT_SECS
    )

    assert _head_subject(repo) == _SUBJECT
    assert _job_alive(pid_file)
    assert _held_warnings(caplog) == []


@pytest.mark.asyncio
async def test_a_hook_running_in_the_foreground_is_waited_for(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, _floor_monkeypatch
) -> None:
    """A ``pre-commit`` that runs past the drain still ends before the commit returns."""
    _floor_monkeypatch.setattr(git_coord_output, "EXIT_DRAIN_SECS", 0)
    repo = _repo(tmp_path, "pre-commit", "sleep 2")
    caplog.set_level(logging.WARNING, logger="kiro_crew.git_coord")

    await asyncio.wait_for(
        git_coord._git(str(repo), "commit", "-q", "-m", _SUBJECT), FALLBACK_TIMEOUT_SECS
    )

    # Git makes the commit only after pre-commit passed, so it exists when the call
    # returns only if the call waited for git to finish.
    assert _head_subject(repo) == _SUBJECT
    assert _held_warnings(caplog) == []


@pytest.mark.asyncio
async def test_output_written_after_the_child_exits_is_kept_within_the_drain(
    _floor_monkeypatch,
) -> None:
    """A leftover writer that ends within the drain has all its output returned."""
    _floor_monkeypatch.setattr(git_coord_output, "EXIT_DRAIN_SECS", FALLBACK_TIMEOUT_SECS)
    # The subshell writes only once its parent has exited and been reaped.
    script = "p=$$; (while kill -0 $p 2>/dev/null; do sleep 0.05; done; echo late) & echo now"
    proc = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    out, err, stopped = await asyncio.wait_for(
        git_coord_output.read_until_exit(proc), FALLBACK_TIMEOUT_SECS
    )

    assert out == b"now\nlate\n"
    assert err == b""
    assert stopped is False
    assert proc.returncode == 0
