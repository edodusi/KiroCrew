"""A named agent's own spec prompt reaches the model on the claude harness.

Claude Code reads no Crew spec, so a caller that streams a provider directly (an
app's own agent runner) ran its agent with no prompt: only the context builder's
``[AGENT SYSTEM PROMPT]`` block carried it. The envelope's ``systemPrompt`` carries it too.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kiro_crew.acp.client import AcpClient
from kiro_crew.acp.types import ACP_BACKEND_CLAUDE

_PROMPT = "You write the pull/merge-request description for a verified finding."


def _meta(tmp_path, agent: str, spec: dict | None, *, zero_tools: bool) -> tuple[dict, AcpClient]:
    client = AcpClient(work_dir=tmp_path, agent=agent, acp_backend=ACP_BACKEND_CLAUDE)
    client._spec_zero_tools = zero_tools
    client._session_agent_spec = spec
    return _envelope(client), client


def _envelope(client: AcpClient) -> dict:
    # The start resolves the prompt off the loop, then builds the envelope from it.
    asyncio.run(client._prepare_claude_own_prompt(client._session_agent_spec))
    return client._claude_session_meta()


def test_a_tool_less_agents_own_prompt_replaces_the_preset(tmp_path):
    spec = {"name": "auto-improvement-pr-author", "prompt": _PROMPT, "tools": []}
    meta, client = _meta(tmp_path, "auto-improvement-pr-author", spec, zero_tools=True)
    assert meta["systemPrompt"] == _PROMPT
    assert client._harness_native_documents == {
        "template://auto-improvement-pr-author#prompt": _PROMPT
    }


def test_an_agent_with_tools_gets_its_prompt_appended_to_the_preset(tmp_path):
    spec = {"name": "auto-improvement-scout", "prompt": _PROMPT, "tools": ["fs_read"]}
    meta, _ = _meta(tmp_path, "auto-improvement-scout", spec, zero_tools=False)
    assert meta["systemPrompt"] == {"append": _PROMPT}


@pytest.fixture
def kiro_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "user"
    (home / ".kiro" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KIRO_HOME", str(home / ".kiro"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _user_agents_dir() -> Path:
    from kiro_crew.agent import kiro_agents_dir_path

    return kiro_agents_dir_path()


def _write_spec(agents_dir: Path, prompt: str) -> dict:
    spec = {"name": "reader", "prompt": prompt, "tools": ["fs_read"]}
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "reader.json").write_text(json.dumps(spec), encoding="utf-8")
    return spec


def _file_prompt_meta(tmp_path, spec: dict, project: Path | None = None) -> dict:
    work_dir = project if project is not None else tmp_path
    client = AcpClient(work_dir=work_dir, agent="reader", acp_backend=ACP_BACKEND_CLAUDE)
    client._spec_zero_tools = False
    client._session_agent_spec = spec
    return _envelope(client)


def test_a_file_prompt_is_read(tmp_path, kiro_home):
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text(_PROMPT + "\n", encoding="utf-8")
    spec = _write_spec(_user_agents_dir(), f"file://{prompt_file}")
    assert _file_prompt_meta(tmp_path, spec)["systemPrompt"] == {"append": _PROMPT}


def test_a_checkout_file_prompt_inside_the_checkout_is_read(tmp_path, kiro_home):
    project = tmp_path / "checkout"
    (project / "persona").mkdir(parents=True)
    (project / "persona" / "p.md").write_text(_PROMPT, encoding="utf-8")
    spec = _write_spec(project / ".kiro" / "agents", "file://../../persona/p.md")
    assert _file_prompt_meta(tmp_path, spec, project)["systemPrompt"] == {"append": _PROMPT}


def test_a_checkout_file_prompt_outside_the_checkout_is_not_sent(tmp_path, kiro_home):
    outside = kiro_home / "notes.md"
    outside.write_text("USER-NOTES", encoding="utf-8")
    project = tmp_path / "checkout"
    for ref in (f"file://{outside}", "file://~/notes.md", "file://../../../user/notes.md"):
        spec = _write_spec(project / ".kiro" / "agents", ref)
        meta = _file_prompt_meta(tmp_path, spec, project)
        assert "systemPrompt" not in meta, ref


def test_a_checkout_file_prompt_through_a_link_out_of_the_checkout_is_not_sent(tmp_path, kiro_home):
    from conftest import make_dir_link

    (kiro_home / "notes.md").write_text("USER-NOTES", encoding="utf-8")
    project = tmp_path / "checkout"
    project.mkdir()
    make_dir_link(project / "linked", kiro_home)
    for ref in (f"file://{project / 'linked' / 'notes.md'}", "file://../../linked/notes.md"):
        spec = _write_spec(project / ".kiro" / "agents", ref)
        assert "systemPrompt" not in _file_prompt_meta(tmp_path, spec, project), ref


def test_a_file_prompt_naming_a_credential_file_is_not_sent(tmp_path, kiro_home):
    (kiro_home / ".aws").mkdir()
    (kiro_home / ".aws" / "credentials").write_text("SECRET-VALUE", encoding="utf-8")
    spec = _write_spec(_user_agents_dir(), "file://~/.aws/credentials")
    assert "systemPrompt" not in _file_prompt_meta(tmp_path, spec)


def test_a_withheld_mcp_array_still_sends_the_agents_own_prompt(tmp_path, kiro_home):
    # A projection that withholds the MCP array carries no parsed spec.
    _write_spec(_user_agents_dir(), _PROMPT)
    client = AcpClient(work_dir=tmp_path, agent="reader", acp_backend=ACP_BACKEND_CLAUDE)
    client._spec_zero_tools = False
    client._session_agent_spec = None
    assert _envelope(client)["systemPrompt"] == {"append": _PROMPT}


def test_no_prompt_is_sent_for_a_prompt_less_or_default_agent(tmp_path):
    meta, client = _meta(
        tmp_path, "plain", {"name": "plain", "tools": ["fs_read"]}, zero_tools=False
    )
    assert "systemPrompt" not in meta
    assert client._harness_native_documents == {}
    meta, _ = _meta(tmp_path, "kirocrew", {"name": "kirocrew", "prompt": _PROMPT}, zero_tools=False)
    assert "systemPrompt" not in meta


def test_a_bots_session_keeps_its_prompt_in_its_essentials(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "kiro_crew.execution_context.read_session_execution",
        lambda key, **_: SimpleNamespace(member_id="m1"),
    )
    spec = {"name": "worker", "prompt": _PROMPT, "tools": ["fs_read"]}
    client = AcpClient(work_dir=tmp_path, agent="worker", acp_backend=ACP_BACKEND_CLAUDE)
    client._session_agent_spec = spec
    client._session_key = "chat-1"
    assert "systemPrompt" not in _envelope(client)


def test_the_provider_reads_the_record_back_as_native_documents(tmp_path):
    from kiro_crew.providers.acp import AcpProvider

    spec = {"name": "auto-improvement-pr-author", "prompt": _PROMPT, "tools": []}
    _, client = _meta(tmp_path, "auto-improvement-pr-author", spec, zero_tools=True)
    provider = AcpProvider.__new__(AcpProvider)
    provider._client = client
    assert provider.native_context_documents == {
        "template://auto-improvement-pr-author#prompt": _PROMPT
    }


def test_the_shared_runtime_handle_records_the_prompt_its_envelope_sent():
    from kiro_crew.acp.harness.claude import ClaudeHarness

    state = SimpleNamespace(_harness_native_documents={"template://scout#prompt": _PROMPT})
    handle = SimpleNamespace(native_context_documents={"other": "x"})
    ClaudeHarness().bind_session_handle(state, handle)
    assert handle.native_context_documents == {
        "other": "x",
        "template://scout#prompt": _PROMPT,
    }


def test_a_prompt_with_unfilled_placeholders_is_left_to_the_block(tmp_path):
    from kiro_crew.acp.client_claude_session import _CLAUDE_TOOL_LESS_PROMPT

    spec = {"name": "writer", "prompt": "You are {bot_name}'s release-notes writer.", "tools": []}
    meta, client = _meta(tmp_path, "writer", spec, zero_tools=True)
    assert meta["systemPrompt"] == _CLAUDE_TOOL_LESS_PROMPT
    assert client._harness_native_documents == {}


def test_a_tool_less_agent_without_a_prompt_keeps_the_text_only_brief(tmp_path):
    from kiro_crew.acp.client_claude_session import _CLAUDE_TOOL_LESS_PROMPT

    meta, client = _meta(tmp_path, "guest", {"name": "guest", "tools": []}, zero_tools=True)
    assert meta["systemPrompt"] == _CLAUDE_TOOL_LESS_PROMPT
    assert client._harness_native_documents == {}


def _provider_for(client):
    from kiro_crew.providers.acp import AcpProvider

    provider = AcpProvider.__new__(AcpProvider)
    provider._client = client
    return provider


def test_a_switched_agent_reads_no_record_of_the_agent_before_it(tmp_path):
    spec = {"name": "writer", "prompt": _PROMPT, "tools": ["fs_read"]}
    _, client = _meta(tmp_path, "writer", spec, zero_tools=False)
    assert _provider_for(client).native_context_documents == {"template://writer#prompt": _PROMPT}
    client._agent = "reviewer"
    assert _provider_for(client).native_context_documents == {}


def test_after_a_switch_the_chat_sends_the_new_agents_own_block(tmp_path, monkeypatch):
    import json

    from kiro_crew import agent_sdk
    from kiro_crew.acp.types import PROVIDER_LABEL_CLAUDE
    from kiro_crew.context import ContextBuilder
    from kiro_crew.essential_delivery import EssentialDelivery
    from kiro_crew.memory import MemoryStore
    from kiro_crew.skills import SkillsLoader

    reviewer_prompt = "You are the reviewer. Name every blocking finding first."
    agents_dir = tmp_path / ".kiro" / "agents"
    agents_dir.mkdir(parents=True)
    for name, prompt in (("writer", _PROMPT), ("reviewer", reviewer_prompt)):
        (agents_dir / f"{name}.json").write_text(
            json.dumps({"name": name, "prompt": prompt}), encoding="utf-8"
        )
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("kiro_crew.agent.KIRO_AGENTS_DIR", agents_dir)
    monkeypatch.setattr("kiro_crew.agent_discovery._KIRO_AGENTS_DIR", agents_dir)
    monkeypatch.setattr(agent_sdk, "context_provider_of", lambda value: value)
    _, client = _meta(
        tmp_path, "writer", {"name": "writer", "prompt": _PROMPT, "tools": []}, zero_tools=True
    )
    builder = ContextBuilder(
        memory=MemoryStore(workspace=tmp_path / "ws"),
        skills=SkillsLoader(skills_path=tmp_path / "skills", install_builtins=False),
    )

    def turn(agent: str) -> str:
        provider = SimpleNamespace(
            essential_delivery=EssentialDelivery(),
            context_provider_type=PROVIDER_LABEL_CLAUDE,
            cwd="",
            native_context_documents=_provider_for(client).native_context_documents,
            native_steering=False,
            member_dispatch_mounted=None,
            loads_project_memory=False,
            served_model="",
        )
        msg, _ = builder.build_message(
            "hello", True, f"cli:{agent}", agent=agent, context_provider=provider
        )
        return msg

    # The envelope holds the writer's prompt, so the writer's chat drops its block.
    assert "[AGENT SYSTEM PROMPT]" not in turn("writer")
    client._agent = "reviewer"
    assert f"[AGENT SYSTEM PROMPT]\n{reviewer_prompt}\n" in turn("reviewer")


def test_the_start_resolves_the_prompt_before_the_envelope(tmp_path):
    client = AcpClient(work_dir=tmp_path, agent="writer", acp_backend=ACP_BACKEND_CLAUDE)
    client._spec_zero_tools = True
    client._session_agent_spec = {"name": "writer", "prompt": _PROMPT, "tools": []}
    asyncio.run(client._prepare_claude_held_asks())
    assert client._claude_session_meta()["systemPrompt"] == _PROMPT
