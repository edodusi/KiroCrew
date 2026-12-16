"""A profile bound to a hook's own agent governs whether that hook runs.

An agent spec's hook belongs to its agent (``hook_event_governance.hook_agent``), so
``capabilities.script_hooks`` -- the on/off gate and its ``events``, ``hooks`` and
``commands`` lists -- is judged by a ``{"type": "task", "id": "<agent>"}`` profile
before the surface's, as that agent's tool calls are. A hook no agent owns (a
Hooks-page hook, a ``~/.kiro/hooks`` file, a ``hooks.json`` entry that copies the
spec id shape) is judged by the surface alone, as before. Every place a hook is
judged asks the same question: the run itself, a skills-only hook, KAS's execute
request, the sub-agent hook projection and the heartbeat turn's guard check.
"""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest
from governance_chokepoints_helpers import _isolate  # noqa: F401 (autouse)
from governance_chokepoints_helpers import _install

import kiro_crew.hooks as hooks_mod
from kiro_crew.hooks import (
    HOOK_EVENT_PRE_TOOL_USE,
    HOOK_EVENT_USER_PROMPT_SUBMIT,
    ScriptHook,
    ScriptHookResult,
    run_script_hook,
)
from kiro_crew.platform import governance_profiles as gp

_AGENT = "guarded"
_CRON_KEY = "cron:job"

#: What a task profile names to refuse a hook its surface lets run, per check.
_NARROWING = {
    "capability": {"enabled": False},
    "events": {"enabled": True, "scopes": {"events": {"mode": "allow", "allow": ["Stop"]}}},
    "hooks": {
        "enabled": True,
        "scopes": {"hooks": {"mode": "allow", "allow": ["other/PreToolUse/1"]}},
    },
    "commands": {
        "enabled": True,
        "scopes": {"commands": {"mode": "allow", "allow": ["something else"]}},
    },
}


@pytest.fixture(autouse=True)
def _quiet(_floor_monkeypatch: pytest.MonkeyPatch) -> None:
    _floor_monkeypatch.setattr("kiro_crew.edition.EDITION", "oss")
    _install(None)
    # A CI runner may have no namespace sandbox; the spawn path is still the
    # sandboxed one (``sandboxed_spawn_argv_async``), only its wrapping is a pass-through.
    _floor_monkeypatch.setattr("kiro_crew.sandbox.wrap_argv", lambda argv, **k: (list(argv), None))
    _floor_monkeypatch.setattr("kiro_crew.sandbox.cgroup_scope_argv", lambda argv: list(argv))
    _floor_monkeypatch.setattr(hooks_mod, "get_global_hook_store", lambda: None)


def _profile(name: str, bind_type: str, bind_id: str, script_hooks: dict) -> None:
    assert gp._PROFILES_DIR is not None
    (gp._PROFILES_DIR / f"{name}.json").write_text(
        json.dumps(
            {
                "name": name,
                "bind": {"type": bind_type, "id": bind_id},
                "capabilities": {"script_hooks": script_hooks},
            }
        ),
        encoding="utf-8",
    )
    gp.reset_store()


def _surface(script_hooks: dict, surface: str = "cron") -> None:
    _profile(surface, "surface", surface, script_hooks)


def _task(script_hooks: dict, agent: str = _AGENT) -> None:
    _profile(f"task-{agent}", "task", agent, script_hooks)


def _spec_hook(
    agent: str = _AGENT, command: str = "exit 0", origin: str = "user", event: str = "preToolUse"
) -> ScriptHook:
    from kiro_crew.agent_sdk.spec_hooks import _convert

    (hook,) = _convert(agent, {"hooks": {event: [{"command": command}]}})[0]
    return dataclasses.replace(hook, spec_origin=origin)


async def _runs(hook: ScriptHook, key: str = _CRON_KEY) -> bool:
    result = await run_script_hook(hook, "", {"session_key": key})
    assert result.refused or result.exit_code == 0, result
    return not result.refused


def test_a_spec_hook_belongs_to_its_agent_and_nothing_else_does() -> None:
    from kiro_crew.hook_event_governance import hook_agent

    assert hook_agent(_spec_hook()) == _AGENT
    assert hook_agent(_spec_hook(origin="project")) == _AGENT
    assert hook_agent(_spec_hook(agent="ns:agent")) == "ns:agent"
    spoofed = ScriptHook(id=f"spec:{_AGENT}:PreToolUse:0", name="x", command="exit 0")
    assert hook_agent(spoofed) == ""
    user_file = dataclasses.replace(_spec_hook(agent="userfile:guard"), spec_origin="user_file")
    assert hook_agent(user_file) == ""
    project_file = dataclasses.replace(
        _spec_hook(agent="projectfile:guard"), spec_origin="project_file"
    )
    assert hook_agent(project_file) == ""


@pytest.mark.asyncio
async def test_the_agents_profile_lets_its_hook_run_where_the_surface_refuses() -> None:
    _surface({"enabled": False})
    _task({"enabled": True})
    assert await _runs(_spec_hook())


@pytest.mark.asyncio
async def test_the_agents_profile_lets_its_hook_run_where_no_profile_resolves_deny_all() -> None:
    from kiro_crew.session import HEARTBEAT_KEY

    _task({"enabled": True})
    assert await _runs(_spec_hook(), key=HEARTBEAT_KEY)
    assert not await _runs(_spec_hook(agent="other"), key=HEARTBEAT_KEY)


def _task_without_the_row(agent: str = _AGENT) -> None:
    assert gp._PROFILES_DIR is not None
    (gp._PROFILES_DIR / f"task-{agent}.json").write_text(
        json.dumps(
            {
                "name": f"task-{agent}",
                "bind": {"type": "task", "id": agent},
                "capabilities": {"spawn": {"enabled": False}},
            }
        ),
        encoding="utf-8",
    )
    gp.reset_store()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface_on", [True, False])
async def test_an_agents_profile_that_omits_the_row_leaves_the_surface_deciding(
    surface_on: bool,
) -> None:
    _surface({"enabled": surface_on})
    _task_without_the_row()
    assert await _runs(_spec_hook()) is surface_on


@pytest.mark.asyncio
async def test_an_agents_profile_that_omits_the_row_keeps_the_deny_all() -> None:
    from kiro_crew.session import HEARTBEAT_KEY

    _task_without_the_row()
    assert not await _runs(_spec_hook(), key=HEARTBEAT_KEY)


@pytest.mark.asyncio
async def test_a_policy_that_turns_hooks_off_outranks_the_agents_profile() -> None:
    _install(
        {
            "version": 1,
            "boot": {"fail_closed": True},
            "capabilities": {"script_hooks": {"enabled": False}},
        }
    )
    _surface({"enabled": True})
    _task({"enabled": True})
    assert not await _runs(_spec_hook())


@pytest.mark.asyncio
async def test_an_lts_build_keeps_hooks_off_when_only_the_agents_profile_turns_them_on(
    _floor_monkeypatch: pytest.MonkeyPatch,
) -> None:
    _floor_monkeypatch.setattr("kiro_crew.edition.EDITION", "lts")
    _surface({"enabled": True})
    _task({"enabled": True})
    assert not await _runs(_spec_hook())


@pytest.mark.asyncio
@pytest.mark.parametrize("check", sorted(_NARROWING))
async def test_the_agents_profile_refuses_a_hook_its_surface_lets_run(check: str) -> None:
    _surface({"enabled": True})
    assert await _runs(_spec_hook())
    _task(_NARROWING[check])
    assert not await _runs(_spec_hook())


@pytest.mark.asyncio
@pytest.mark.parametrize("surface_on", [True, False])
async def test_with_no_profile_for_the_agent_the_surface_decides(surface_on: bool) -> None:
    _surface({"enabled": surface_on})
    _task({"enabled": not surface_on}, agent="someone-else")
    assert await _runs(_spec_hook()) is surface_on


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["", "user_file", "project_file"])
async def test_a_hook_no_agent_owns_is_judged_by_the_surface(origin: str) -> None:
    _surface({"enabled": False})
    _task({"enabled": True})
    hook = ScriptHook(
        id=f"spec:{_AGENT}:PreToolUse:0",
        name="page hook",
        event=HOOK_EVENT_PRE_TOOL_USE,
        command="exit 0",
        spec_origin=origin,
    )
    assert not await _runs(hook)


@pytest.mark.asyncio
async def test_a_refusal_row_names_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict] = []
    sink = SimpleNamespace(log_governance_decision=lambda **k: rows.append(k))
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: sink)
    monkeypatch.setattr(hooks_mod, "sel", lambda: sink)
    _surface({"enabled": True})
    _task(_NARROWING["hooks"])
    assert not await _runs(_spec_hook())
    assert rows and {row["agent"] for row in rows} == {_AGENT}


def _skills_only(agent: str = _AGENT) -> ScriptHook:
    return ScriptHook(
        id=f"spec:{agent}:UserPromptSubmit:0",
        name="loader",
        event=HOOK_EVENT_USER_PROMPT_SUBMIT,
        command="",
        skills=["plain"],
        spec_origin="user",
    )


async def _skills_load(tmp_path) -> bool:
    from kiro_crew.hooks import ScriptHookStore

    results = await ScriptHookStore(tmp_path).fire(
        HOOK_EVENT_USER_PROMPT_SUBMIT, "hi", session_key=_CRON_KEY, extra_hooks=[_skills_only()]
    )
    return [r.stdout for r in results] == ["Load skills: $plain"]


@pytest.mark.asyncio
async def test_a_skills_only_hook_follows_its_agents_profile(tmp_path) -> None:
    _surface({"enabled": False})
    assert not await _skills_load(tmp_path)
    _task({"enabled": True})
    assert await _skills_load(tmp_path)


@pytest.mark.asyncio
async def test_a_skills_only_allow_row_names_the_agent(tmp_path, monkeypatch) -> None:
    rows: list[dict] = []
    sink = SimpleNamespace(log_governance_decision=lambda **k: rows.append(k))
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: sink)
    monkeypatch.setattr(hooks_mod, "sel", lambda: sink)
    _surface({"enabled": True})
    assert await _skills_load(tmp_path)
    allowed = [
        r
        for r in rows
        if r.get("outcome") == "allowed"
        and str(r.get("tool_name", "")).startswith("skills_only_hook:")
    ]
    assert allowed and {row["agent"] for row in allowed} == {_AGENT}


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["capability", "events", "hooks"])
async def test_a_skills_only_hook_is_narrowed_by_its_agents_profile(tmp_path, check: str) -> None:
    _surface({"enabled": True})
    assert await _skills_load(tmp_path)
    _task(_NARROWING[check])
    assert not await _skills_load(tmp_path)


async def _kas_executes(monkeypatch: pytest.MonkeyPatch, hook: ScriptHook) -> bool:
    from kiro_crew.acp import kas_wire

    ran: list[str] = []

    async def fake_run(hook, context="", hook_event=None, **_kw):
        ran.append(hook.command)
        return ScriptHookResult(hook_id=hook.id, hook_name=hook.name, event=hook.event, exit_code=0)

    monkeypatch.setattr(kas_wire, "_resolve_listed_hook", lambda *a: hook)
    monkeypatch.setattr(kas_wire, "_audit_execute", lambda *a, **k: None)
    monkeypatch.setattr(kas_wire, "_record_run", lambda *a: None)
    monkeypatch.setattr(hooks_mod, "run_script_hook", fake_run)
    try:
        await kas_wire.hooks_execute(
            {"hookId": "crew:script:x", "userPrompt": "{}"},
            session_key=_CRON_KEY,
            agent="kirocrew",
            listed=kas_wire.ListedHookStore(),
        )
    except kas_wire.HookExecuteRefused:
        assert ran == []
        return False
    assert ran == [hook.command]
    return True


@pytest.mark.asyncio
async def test_a_kas_execute_request_follows_the_hooks_agents_profile(monkeypatch) -> None:
    _surface({"enabled": False})
    assert not await _kas_executes(monkeypatch, _spec_hook(command="true"))
    _task({"enabled": True})
    assert await _kas_executes(monkeypatch, _spec_hook(command="true"))


@pytest.mark.asyncio
@pytest.mark.parametrize("check", sorted(_NARROWING))
async def test_a_kas_execute_request_is_narrowed_by_the_hooks_agents_profile(
    monkeypatch, check: str
) -> None:
    _surface({"enabled": True})
    assert await _kas_executes(monkeypatch, _spec_hook(command="true"))
    _task(_NARROWING[check])
    assert not await _kas_executes(monkeypatch, _spec_hook(command="true"))


@pytest.mark.asyncio
async def test_a_kas_execute_request_for_a_stored_hook_is_judged_by_the_surface(
    monkeypatch,
) -> None:
    _surface({"enabled": False})
    _task({"enabled": True}, agent="kirocrew")
    stored = ScriptHook(id="abc", name="page", event=HOOK_EVENT_PRE_TOOL_USE, command="true")
    assert not await _kas_executes(monkeypatch, stored)


def test_the_sub_agent_projection_follows_the_hooks_agents_profile() -> None:
    from kiro_crew.acp.kas_target_hooks import _policy_permitted

    listed = {"enabled": True, "scopes": {"hooks": {"mode": "allow", "allow": []}}}
    _surface(listed, surface="subagent")
    hook = _spec_hook(command="true")
    assert _policy_permitted(hook, "subagent:run") is False
    _task({"enabled": True, "scopes": {"hooks": {"mode": "allow", "allow": ["guarded/*"]}}})
    assert _policy_permitted(hook, "subagent:run") is True


@pytest.mark.asyncio
async def test_a_heartbeat_agents_profile_does_not_turn_on_its_hook_file_guards(
    monkeypatch,
) -> None:
    # The heartbeat gate fires only hook files, which belong to no agent, so a task
    # profile on the heartbeat agent decides neither the pre-check nor their spawn.
    from test_heartbeat_turn_spec_gate import _AGENT as HEARTBEAT_AGENT
    from test_heartbeat_turn_spec_gate import _guard_hook, _run_task, _Session

    import kiro_crew.sel as sel_mod
    from kiro_crew.agent_sdk import spec_hooks
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS

    asked: list[str] = []

    class _Sel:
        def __getattr__(self, _name):
            return lambda *a, **k: None

    file_guard = dataclasses.replace(
        _guard_hook(), id="spec:userfile:guard:PreToolUse:0", spec_origin="user_file"
    )

    async def one_guard(provider, agent, **_kw):
        asked.append(agent)
        return spec_hooks.TurnSpecHooks([file_guard], "/w", False, True)

    monkeypatch.setattr(sel_mod, "sel", lambda: _Sel())
    monkeypatch.setattr(hooks_mod, "sel", lambda: _Sel())
    monkeypatch.setattr(spec_hooks, "turn_spec_hooks", one_guard)
    _task({"enabled": True}, agent=HEARTBEAT_AGENT)
    session = _Session(ACP_BACKEND_KAS)
    await _run_task(session)
    assert asked == []
    assert (session.rejected, session.approved) == ([], ["rq1"])
