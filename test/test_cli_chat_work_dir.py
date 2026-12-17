"""``kirocrew chat`` works in the directory it was started in.

The backend's cwd is the start directory, so a file the agent writes "in this
project" lands in that project, and the REPL names that directory under the banner.
A start directory that cannot be read, whose ``.kiro`` is a kiro home, or that a
spawn delegated to kiro-cli's internal sandbox would refuse, falls back to the
shared terminal-chat workspace and says so.
"""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kiro_crew import cli_chat, cli_chat_work_dir
from kiro_crew.cli_chat_run_session import CLI_SESSION_KEY
from kiro_crew.config import KiroCrewConfig
from kiro_crew.config.loader import _session_work_dir

#: ``_chat`` builds a ``SkillsLoader``, whose index and catalog worker outlive the test.
pytestmark = pytest.mark.usefixtures("close_skills_loaders")


@pytest.fixture
def project(monkeypatch, tmp_path):
    """An isolated data home and workspace, and a project directory the chat starts in."""
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KIROCREW_WORKSPACE", str(tmp_path / "workspace"))
    path = tmp_path / "project"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def chat(monkeypatch, project):
    """``_chat`` with a stubbed backend and turn; ``built`` holds the provider's kwargs."""
    cfg = KiroCrewConfig()
    monkeypatch.setattr(cli_chat.KiroCrewConfig, "load", classmethod(lambda cls: cfg))
    monkeypatch.setattr(cli_chat, "_build_tool_gate", lambda agent, kiro_agent="": MagicMock())
    monkeypatch.setattr(cli_chat, "_send_and_print", AsyncMock())
    monkeypatch.setattr("kiro_crew.agent_sdk.backends.ensure_kiro_cli_kas_verdict", lambda: None)
    built: list[dict] = []
    provider = SimpleNamespace(
        start=AsyncMock(),
        shutdown=AsyncMock(),
        session_id="",
        context_usage_pct=lambda: 0.0,
    )

    def factory(_cfg):
        def build(_session_key, **kwargs):
            built.append(kwargs)
            return provider

        return build

    monkeypatch.setattr(cli_chat, "build_provider_factory", factory)
    return built


def _shared() -> str:
    return str(_session_work_dir(CLI_SESSION_KEY))


@pytest.mark.asyncio
async def test_an_interactive_chat_works_in_its_start_directory_and_names_it(
    monkeypatch, chat, project, capsys
):
    def _eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    await cli_chat._chat(None, None)

    assert [kwargs["cwd"] for kwargs in chat] == [str(project.resolve())]
    assert f"Working in {project.resolve()}" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_single_message_works_there_and_keeps_stdout_for_the_reply(chat, project, capsys):
    await cli_chat._chat("write long.txt in this project", None)

    assert [kwargs["cwd"] for kwargs in chat] == [str(project.resolve())]
    out = capsys.readouterr()
    assert "Working in" not in out.out
    assert out.err == ""


def test_the_start_directory_is_resolved_as_the_run_record_resolves_it(
    monkeypatch, project, tmp_path
):
    link = tmp_path / "link"
    try:
        link.symlink_to(project, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot make a directory link")
    monkeypatch.chdir(link)

    assert cli_chat_work_dir.chat_work_dir() == project.resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot remove a process's cwd")
def test_a_start_directory_that_is_gone_falls_back_to_the_shared_workspace(project, capsys):
    project.rmdir()

    assert str(cli_chat_work_dir.chat_work_dir()) == _shared()
    err = capsys.readouterr().err
    assert "cannot be read" in err and f"It works in {_shared()} instead." in err


@pytest.mark.parametrize("which", ["KIRO_HOME", "HOME"])
def test_a_start_directory_holding_a_kiro_home_falls_back(
    monkeypatch, project, tmp_path, capsys, which
):
    """Its ``.kiro/settings/cli.json`` is the person's own kiro-cli defaults."""
    (project / ".kiro").mkdir()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / ".kiro").mkdir(parents=True)
    if which == "KIRO_HOME":
        kiro, home = project / ".kiro", elsewhere
    else:
        kiro, home = elsewhere / ".kiro", project
    monkeypatch.setenv("KIRO_HOME", str(kiro))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    assert str(cli_chat_work_dir.chat_work_dir()) == _shared()
    err = capsys.readouterr().err
    assert f"This chat does not work in {project.resolve()}: its .kiro folder" in err


def test_a_project_with_its_own_kiro_folder_is_worked_in(monkeypatch, project, tmp_path):
    (project / ".kiro" / "settings").mkdir(parents=True)
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "elsewhere" / ".kiro"))
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))

    assert cli_chat_work_dir.chat_work_dir() == project.resolve()


def test_a_start_directory_the_delegated_sandbox_refuses_falls_back(monkeypatch, project, capsys):
    asked: list = []

    def refuse(work_dir):
        asked.append(work_dir)
        return "workspace overlaps the kiro agents directory. Choose another workspace."

    monkeypatch.setattr(cli_chat_work_dir, "delegated_workspace_exposes_sealed_target", refuse)

    assert str(cli_chat_work_dir.chat_work_dir()) == _shared()
    assert asked == [project.resolve()]
    err = capsys.readouterr().err
    assert f"This chat cannot work in {project.resolve()}: workspace overlaps" in err
    assert f"It works in {_shared()} instead." in err
