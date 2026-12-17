"""The auto MCP-events shim: harness and server detection, the decision table, the shim."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew import edition_locks
from kiro_crew.agent_sdk.backends import ACP_BACKEND_CLAUDE, ACP_BACKEND_KAS, ACP_BACKEND_KIRO
from kiro_crew.agent_sdk.capabilities import capabilities_for
from kiro_crew.channel_host import auto_boot, auto_detect, boot, deliver, shim
from kiro_crew.channel_host.mcp_http import ChannelServerError
from kiro_crew.config import sections_dashboard
from kiro_crew.config.loader_config import KiroCrewConfig
from kiro_crew.config.sections_channels import build_channel_servers_config


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    auto_detect.reset_cache()
    yield
    auto_detect.reset_cache()


# -- harness detection -------------------------------------------------------


@pytest.mark.parametrize(
    "backend, version, native",
    [
        # kiro-cli 3.11.0's bundled engine: KAS, but no MCP events.
        (ACP_BACKEND_KAS, "0.66.168", False),
        (ACP_BACKEND_KAS, "0.66.171", False),
        (ACP_BACKEND_KAS, "0.66.172", True),
        (ACP_BACKEND_KAS, "0.66.179-next.6", True),
        (ACP_BACKEND_KAS, "", False),
        (ACP_BACKEND_KIRO, "0.66.200", False),
        (ACP_BACKEND_CLAUDE, "", False),
    ],
)
def test_harness_mcp_events_table(backend: str, version: str, native: bool) -> None:
    got = auto_detect.harness_mcp_events(backend, version)
    assert got.native is native and got.why


def _init(*methods: str) -> dict[str, Any]:
    return {"agentCapabilities": {"_meta": {"kiro": {"extensionMethods": list(methods)}}}}


@pytest.mark.parametrize(
    "version, init, native",
    [
        # The listed method wins over the version, both ways.
        ("0.66.168", _init("_kiro/events/unsubscribe", "_kiro/session/compact"), True),
        ("0.66.177", _init("_kiro/session/compact"), False),
        ("", _init(), False),
        # No list at all: the running engine's version is the fallback.
        ("0.66.177", {"agentCapabilities": {}}, True),
        ("0.66.168", None, False),
        # A malformed list reads as no list, as Kiro Agent's workflow verbs read it.
        ("0.66.168", _init("_kiro/events/unsubscribe", 3), False),  # type: ignore[arg-type]
    ],
)
def test_the_advertised_events_method_is_the_signal(version: str, init: Any, native: bool) -> None:
    assert auto_detect.harness_mcp_events(ACP_BACKEND_KAS, version, init).native is native


def test_a_non_kas_harness_that_lists_the_method_counts() -> None:
    got = auto_detect.harness_mcp_events(ACP_BACKEND_CLAUDE, "", _init("_kiro/events/unsubscribe"))
    assert got.native is True


def _provider(backend: str, init: Any = None, **versions: str) -> Any:
    return SimpleNamespace(
        capabilities=capabilities_for(backend), initialize_result=init, **versions
    )


def _sessions(provider: Any) -> Any:
    return SimpleNamespace(sessions=SimpleNamespace(get_provider=lambda key: provider))


def test_session_harness_reads_the_relay_engine_of_the_live_provider() -> None:
    state = _sessions(_provider(ACP_BACKEND_KAS, kas_relay_engine_version="0.66.168"))
    got = auto_detect.session_harness_events(state, "dashboard:member-bot")
    assert got is not None and got.native is False and "0.66.168" in got.why
    state = _sessions(_provider(ACP_BACKEND_KAS, kas_bundle_engine_version="0.66.177"))
    assert auto_detect.session_harness_events(state, "k").native is True  # type: ignore[union-attr]


def test_session_harness_reads_the_running_engines_initialize_answer() -> None:
    # The running relay engine is 0.66.168 but lists the method: native.
    provider = _provider(ACP_BACKEND_KAS, kas_relay_engine_version="0.66.168")
    provider.initialize_result = None
    provider.client = SimpleNamespace(initialize_result=_init("_kiro/events/unsubscribe"))
    got = auto_detect.session_harness_events(_sessions(provider), "k")
    assert got is not None and got.native is True


def test_a_cold_session_is_judged_by_its_pinned_backend(monkeypatch: Any) -> None:
    import kiro_crew.agent_sdk.kas_engine as kas_engine
    import kiro_crew.members as members

    asked: list[Any] = []

    def select(key: Any, member: Any, default: Any, override: Any = None, **kw: Any) -> str:
        asked.append((key, member, default, kw))
        return ACP_BACKEND_KAS

    monkeypatch.setattr(members, "select_provider_backend", select)
    monkeypatch.setattr(kas_engine, "relay_engine_version", lambda: "0.66.168")
    got = auto_detect.session_harness_events(_sessions(None), "dashboard:member-bot")
    assert got is not None and got.native is False and "no harness running yet" in got.why
    monkeypatch.setattr(kas_engine, "relay_engine_version", lambda: "0.66.177")
    got = auto_detect.session_harness_events(_sessions(None), "dashboard:member-bot")
    assert got is not None and got.native is True
    # The gate got the member backend, the default and the crewmate pin.
    assert asked[0][0] == "dashboard:member-bot" and "crew_backend" in asked[0][3]


def test_a_cold_session_on_the_kas_bundle_waits(monkeypatch: Any) -> None:
    import kiro_crew.crewmate_harness as harness
    from kiro_crew.config.loader import KiroCrewConfig

    cfg = KiroCrewConfig()
    cfg.agent.kas_bundle = True
    monkeypatch.setattr(KiroCrewConfig, "load", classmethod(lambda cls, *a, **k: cfg))
    import kiro_crew.members as members

    monkeypatch.setattr(harness, "crewmate_backend_pin", lambda c, key: None)
    monkeypatch.setattr(members, "select_provider_backend", lambda *a, **k: ACP_BACKEND_KAS)
    assert auto_detect.session_harness_events(_sessions(None), "dashboard:member-bot") is None


def test_a_cold_session_whose_pin_cannot_be_read_waits(monkeypatch: Any) -> None:
    import kiro_crew.crewmate_harness as harness

    def broken(cfg: Any, key: str) -> Any:
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(harness, "crewmate_backend_pin", broken)
    assert auto_detect.session_harness_events(_sessions(None), "k") is None


# -- server detection ---------------------------------------------------------


class _FakeServer:
    """Stands in for ``McpStdioClient``: one copy of a server, counted."""

    started = 0
    capabilities: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    modern = True
    fail = False

    def __init__(self, entry: dict[str, Any], **_: Any) -> None:
        self.entry = entry

    async def __aenter__(self) -> "_FakeServer":
        type(self).started += 1
        if type(self).fail:
            raise ChannelServerError("server exited")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def request(self, method: str, params: dict[str, Any], timeout: float = 30) -> Any:
        assert method == "events/list"
        return {"events": type(self).events}


def _fake(caps: dict[str, Any], events: list[dict[str, Any]], fail: bool = False) -> type:
    return type(
        "Fake", (_FakeServer,), {"started": 0, "capabilities": caps, "events": events, "fail": fail}
    )


_STDIO = {"command": "/usr/bin/srv", "args": ["-x"], "env": {"A": "1"}}
_EVENTS_CAPS = {"extensions": {"io.modelcontextprotocol/events": {}}}


@pytest.mark.asyncio
async def test_a_server_with_the_events_extension_lists_its_event_names_once() -> None:
    fake = _fake(_EVENTS_CAPS, [{"name": "github.changed"}, {"bad": 1}])
    first = await auto_detect.probe_server_events("gh", _STDIO, client=fake)
    again = await auto_detect.probe_server_events("gh", dict(_STDIO), client=fake)
    assert first.events and first.names == ("github.changed",)
    assert again == first and fake.started == 1


@pytest.mark.asyncio
async def test_a_server_without_the_extension_or_with_a_non_object_has_no_events() -> None:
    for caps in ({}, {"extensions": {}}, {"extensions": {"io.modelcontextprotocol/events": True}}):
        auto_detect.reset_cache()
        got = await auto_detect.probe_server_events("x", _STDIO, client=_fake(caps, []))
        assert got.events is False


@pytest.mark.asyncio
async def test_a_failed_probe_is_retried_only_after_its_ttl(monkeypatch: Any) -> None:
    from kiro_crew.testing.clock import ManualClock

    fake = _fake(_EVENTS_CAPS, [], fail=True)
    clock = ManualClock()
    clock.install(monkeypatch, auto_detect)
    assert (await auto_detect.probe_server_events("x", _STDIO, client=fake)).events is False
    await auto_detect.probe_server_events("x", _STDIO, client=fake)
    assert fake.started == 1
    clock.advance(auto_detect.PROBE_FAILURE_TTL_SECS + 1)
    await auto_detect.probe_server_events("x", _STDIO, client=fake)
    assert fake.started == 2


@pytest.mark.asyncio
async def test_a_url_server_is_not_started() -> None:
    got = await auto_detect.probe_server_events("r", {"url": "https://x"}, client=_fake({}, []))
    assert got.events is False


# -- the decision table ---------------------------------------------------------


@pytest.mark.parametrize(
    "preview, harness_native, server_events", list(itertools.product([True, False], repeat=3))
)
def test_decision_table(preview: bool, harness_native: bool, server_events: bool) -> None:
    harness = auto_detect.HarnessEvents(harness_native, "")
    server = auto_detect.ServerEvents(server_events, (), "")
    want = preview and not harness_native and server_events
    assert auto_detect.wants_shim(preview, harness, server) is want


# -- the spec shim ---------------------------------------------------------------


class _PollClient:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages, self.asked = pages, []

    async def request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        assert method == "events/poll"
        self.asked.append(params)
        return self.pages.pop(0)


def _event(n: int) -> dict[str, Any]:
    return {"eventId": f"e{n}", "name": "github.changed", "data": {"text": f"#{n} ci"}}


@pytest.mark.asyncio
async def test_spec_shim_starts_from_now_and_saves_the_page_cursor(tmp_path: Path) -> None:
    store = shim.CursorStore(tmp_path / "c.json", pattern=shim.SPEC_CURSOR, default="")
    got: list[dict[str, Any]] = []

    async def take(event: dict[str, Any]) -> bool:
        got.append(event)
        return True

    s = shim.SpecEventsShim(
        "gh", "sub", lambda: None, "github.changed", {"target": "a/b"}, store, take
    )
    client = _PollClient([{"events": [_event(1)], "cursor": "c-7", "nextPollMs": 45000}])
    out = await s._poll(client, s.event_name, s.cursor, 0)
    assert client.asked[0] == {
        "name": "github.changed",
        "arguments": {"target": "a/b"},
        "cursor": None,
    }
    assert await s._take(out) is True
    assert [e["eventId"] for e in got] == ["e1"] and store.load("sub") == "c-7"
    assert s._wait == 45.0


@pytest.mark.asyncio
async def test_spec_shim_keeps_the_cursor_on_a_held_event_and_skips_taken_ones(
    tmp_path: Path,
) -> None:
    store = shim.CursorStore(tmp_path / "c.json", pattern=shim.SPEC_CURSOR, default="")
    took: list[str] = []
    hold = {"e2"}

    async def take(event: dict[str, Any]) -> bool:
        if event["eventId"] in hold:
            return False
        took.append(event["eventId"])
        return True

    s = shim.SpecEventsShim("gh", "sub", lambda: None, "github.changed", {}, store, take)
    s.cursor = "c-1"
    page = {"events": [_event(1), _event(2), {"eventId": "x", "name": "other"}], "cursor": "c-9"}
    assert await s._take(page) is False
    assert s.cursor == "c-1" and store.load("sub") == ""
    hold.clear()
    assert await s._take(page) is True
    assert took == ["e1", "e2"] and store.load("sub") == "c-9"


@pytest.mark.asyncio
async def test_a_held_page_resumes_at_the_held_event_without_polling_again(
    tmp_path: Path,
) -> None:
    store = shim.CursorStore(tmp_path / "c.json", pattern=shim.SPEC_CURSOR, default="")
    took: list[str] = []
    hold = {"e3"}

    async def take(event: dict[str, Any]) -> bool:
        if event["eventId"] in hold:
            return False
        took.append(event["eventId"])
        return True

    s = shim.SpecEventsShim("gh", "sub", lambda: None, "github.changed", {}, store, take)
    # More events than the eventId memory holds: replaying from the start would loop.
    s._seen.clear()
    page = {"events": [_event(n) for n in range(1, 6)], "cursor": "c-9"}
    assert await s._take(page) is False
    client = _PollClient([])
    held = await s._poll(client, s.event_name, s.cursor, 0)
    assert client.asked == [] and [e["eventId"] for e in held["events"]] == ["e3", "e4", "e5"]
    hold.clear()
    assert await s._take(held) is True
    assert took == ["e1", "e2", "e3", "e4", "e5"] and store.load("sub") == "c-9"
    assert s._held is None


def test_a_saved_channel_servers_switch_reads_as_slack_v2() -> None:
    from kiro_crew.config.loader_builders import _feature_previews

    assert _feature_previews({"channel_servers": True}, {}) == {"slack_v2": True}
    assert _feature_previews({"channel_servers": True, "slack_v2": False}, {}) == {
        "slack_v2": False
    }
    # Still off until MCP events is on, with the saved value kept.
    cfg = _cfg(**_feature_previews({"channel_servers": True}, {}))
    assert edition_locks.preview_on("slack_v2", cfg) is False
    assert edition_locks.preview_missing("slack_v2", cfg) == ("mcp_events",)


def test_mcp_event_text_is_marked_untrusted_and_framed() -> None:
    text = deliver.mcp_event_text("gh[x]", _event(3))
    assert text == "[MCP event, untrusted] [ghx github.changed] [event e3] #3 ci"
    raw = deliver.mcp_event_text("s", {"eventId": "e", "name": "n", "data": {"k": 1}})
    assert raw.endswith('{"k":1}')


# -- boot and the supervisor ------------------------------------------------------


@pytest.mark.asyncio
async def test_off_by_default_starts_nothing() -> None:  # mcp_events unset
    orch = SimpleNamespace(_cfg=KiroCrewConfig(), _auto_events_task=None)
    await auto_boot.start_auto_events(orch)
    assert orch._auto_events_task is None


def test_config_keeps_the_auto_event_settings() -> None:
    raw = {"gh": [{"name": "github.changed", "arguments": {}}]}
    cfg = build_channel_servers_config(
        {"auto_event_subscriptions": raw, "auto_event_sessions": ["dashboard:a", 3]}
    )
    assert cfg.auto_event_subscriptions == raw and cfg.auto_event_sessions == ["dashboard:a"]
    assert (
        build_channel_servers_config({"auto_event_subscriptions": []}).auto_event_subscriptions
        == {}
    )
    subs = auto_boot.parse_subscriptions({"gh": [{"name": "n"}, {"arguments": {}}, "x"]})
    assert subs == {"gh": (auto_boot.Subscription("n", {}),)}


@pytest.mark.parametrize(
    "native, events, started", [(False, True, 1), (True, True, 0), (False, False, 0)]
)
@pytest.mark.asyncio
async def test_reconcile_runs_a_shim_only_where_the_table_says(
    monkeypatch: Any, tmp_path: Path, native: bool, events: bool, started: int
) -> None:
    ran: list[str] = []

    class _Shim:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def run(self) -> None:
            ran.append("run")
            await asyncio.Event().wait()

    monkeypatch.setattr(shim, "SpecEventsShim", _Shim)
    monkeypatch.setattr(
        auto_detect,
        "session_harness_events",
        lambda state, key: auto_detect.HarnessEvents(native, ""),
    )
    monkeypatch.setattr(
        auto_boot, "kit_servers", lambda key, agent, kind: {"gh": dict(_STDIO), "other": {}}
    )

    async def probe(name: str, entry: dict[str, Any], **kw: Any) -> auto_detect.ServerEvents:
        return auto_detect.ServerEvents(events, ("github.changed",) if events else (), "")

    monkeypatch.setattr(auto_detect, "probe_server_events", probe)
    orch = SimpleNamespace(dashboard_state=SimpleNamespace(_slots={}))
    subs = {"gh": [{"name": "github.changed", "arguments": {"target": "a/b"}}]}
    sup = auto_boot.AutoEvents(orch, subs, ["dashboard:bot"], tmp_path)
    await sup.reconcile()
    await asyncio.sleep(0)
    assert len(sup.tasks) == started and len(ran) == started
    for task in sup.tasks.values():
        task.cancel()
    await asyncio.gather(*sup.tasks.values(), return_exceptions=True)


def _kit_spec(
    tmp_path: Path, monkeypatch: Any, *, registry: bool = False
) -> tuple[Path, list[Any]]:
    spec = tmp_path / "bot.json"
    servers = {"gh": _STDIO, "off": {**_STDIO, "disabled": True}, "muted": _STDIO}
    spec.write_text(json.dumps({"name": "bot-file", "mcpServers": servers}), encoding="utf-8")
    import kiro_crew.agent as agent_facade
    import kiro_crew.agent as lookup
    import kiro_crew.mcp_cleanup as mcp_cleanup
    import kiro_crew.session_agent_selection as selection

    asked: list[Any] = []

    def resolve(*args: Any, **kwargs: Any) -> Any:
        asked.append((args[2], args[3], kwargs))
        return SimpleNamespace(kiro_agent="bot-file")

    monkeypatch.setattr(selection, "resolve_session_agent_bindings", resolve)
    monkeypatch.setattr(
        lookup, "session_agent_spec_path", lambda name: spec if name == "bot-file" else None
    )
    monkeypatch.setattr(
        mcp_cleanup, "mcp_server_muted_in_any_store", lambda name, entry=None, **k: name == "muted"
    )
    monkeypatch.setattr(agent_facade, "_mcp_registry_mode", lambda: registry)
    return spec, asked


def test_kit_servers_reads_the_spec_the_member_bindings_name(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _spec, asked = _kit_spec(tmp_path, monkeypatch)
    # The roster alias ("bot") differs from the spec's name: the bindings decide.
    assert auto_boot.kit_servers("dashboard:member-bot", "bot", "member") == {"gh": _STDIO}
    assert asked[0][:2] == ("dashboard:member-bot", "bot")
    assert asked[0][2] == {"agent_kind": "member"}


def test_kit_servers_launches_nothing_under_an_mcp_registry_ceiling(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _kit_spec(tmp_path, monkeypatch, registry=True)
    assert auto_boot.kit_servers("dashboard:member-bot", "bot", "member") == {}
    import kiro_crew.agent as agent_facade

    def unreadable() -> bool:
        raise RuntimeError("config plane down")

    monkeypatch.setattr(agent_facade, "_mcp_registry_mode", unreadable)
    assert auto_boot._registry_governed() is True


@pytest.mark.asyncio
async def test_a_changed_launch_entry_replaces_the_shim(monkeypatch: Any, tmp_path: Path) -> None:
    started: list[str] = []

    class _Shim:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def run(self) -> None:
            started.append("run")
            await asyncio.Event().wait()

    monkeypatch.setattr(shim, "SpecEventsShim", _Shim)
    monkeypatch.setattr(
        auto_detect,
        "session_harness_events",
        lambda state, key: auto_detect.HarnessEvents(False, ""),
    )
    entry = {"gh": dict(_STDIO)}
    monkeypatch.setattr(
        auto_boot, "kit_servers", lambda key, agent, kind: {"gh": dict(entry["gh"])}
    )

    async def probe(name: str, e: dict[str, Any], **kw: Any) -> auto_detect.ServerEvents:
        return auto_detect.ServerEvents(True, ("github.changed",), "")

    monkeypatch.setattr(auto_detect, "probe_server_events", probe)
    orch = SimpleNamespace(dashboard_state=SimpleNamespace(_slots={}))
    subs = {
        "gh": [
            {"name": "github.changed", "arguments": {}},
            {"name": "github.changed", "arguments": {"t": 1}},
        ]
    }
    sup = auto_boot.AutoEvents(orch, subs, ["dashboard:bot"], tmp_path)
    await sup.reconcile()
    first = set(sup.tasks)
    entry["gh"] = {**_STDIO, "args": ["-y"]}
    await sup.reconcile()
    assert len(first) == 2 and len(sup.tasks) == 2 and not first & set(sup.tasks)
    for task in sup.tasks.values():
        task.cancel()
    await asyncio.gather(*sup.tasks.values(), return_exceptions=True)


def test_a_mate_owned_bot_reads_its_own_file(monkeypatch: Any, tmp_path: Path) -> None:
    _spec, _asked = _kit_spec(tmp_path, monkeypatch)
    import kiro_crew.mate_worker_kit as kit
    import kiro_crew.session_agent_selection as selection

    monkeypatch.setattr(
        selection,
        "resolve_session_agent_bindings",
        lambda *a, **k: SimpleNamespace(
            kiro_agent="kirocrew-mate-conductor", selection_kind="member", resolved_alias="bot"
        ),
    )
    owned = {"mcpServers": {"gh-owned": _STDIO}}
    monkeypatch.setattr(kit, "_owned_file", lambda member: (tmp_path / "bot.json", owned))
    assert auto_boot.kit_servers("dashboard:member-bot", "bot", "member") == {"gh-owned": _STDIO}


def test_a_long_session_key_still_gets_distinct_checkpoint_files(tmp_path: Path) -> None:
    sup = auto_boot.AutoEvents(SimpleNamespace(), {}, [], tmp_path)
    key = "dashboard:" + "x" * 300
    sub = auto_boot.Subscription("e", {})
    one = sup._shim(key, "gh-a", dict(_STDIO), sub)
    two = sup._shim(key, "gh-b", dict(_STDIO), sub)
    assert one.cursors.path != two.cursors.path


def test_the_log_is_never_opened_through_a_link(tmp_path: Path) -> None:
    from kiro_crew.channel_host import mcp_stdio

    target = tmp_path / "policy.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "logs" / "s.log"
    link.parent.mkdir()
    link.symlink_to(target)
    with pytest.raises(OSError):
        mcp_stdio._open_log(link)
    assert target.read_text(encoding="utf-8") == "{}"
    fresh = mcp_stdio._open_log(tmp_path / "logs" / "ok.log")
    fresh.close()


def test_an_entry_with_a_vault_reference_is_refused_not_resolved(monkeypatch: Any) -> None:
    from kiro_crew.channel_host import mcp_stdio
    from kiro_crew.mcp_gateway import secret_uri

    def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("the shim never resolves a vault reference")

    monkeypatch.setattr(secret_uri, "resolve_secret_uris", never)
    with pytest.raises(ChannelServerError):
        mcp_stdio._entry_argv_env({"command": "/bin/sh", "env": {"T": "secret://gh"}})


def test_home_placeholders_expand_and_loader_keys_go_inside(monkeypatch: Any) -> None:
    from kiro_crew.channel_host import mcp_stdio

    monkeypatch.setenv("HOME", "/home/someone")
    entry = {
        "command": "/bin/sh",
        "args": ["${HOME}/srv.py"],
        "env": {"PYTHONPATH": "${HOME}/lib", "B": "2"},
    }
    argv, _launcher, own, inner = mcp_stdio._entry_argv_env(entry)
    assert argv[1] == "/home/someone/srv.py"
    assert inner == {"PYTHONPATH": "/home/someone/lib"} and own == {"B": "2"}


def test_a_mixed_case_path_declaration_finds_the_command(tmp_path: Path) -> None:
    from kiro_crew.channel_host import mcp_stdio

    # Windows finds a command only under a PATHEXT suffix.
    tool = tmp_path / ("srv-bin.bat" if os.name == "nt" else "srv-bin")
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    entry = {"command": "srv-bin", "env": {"Path": str(tmp_path), "B": "2"}}
    argv, launcher, own, _inner = mcp_stdio._entry_argv_env(entry)
    assert os.path.normcase(argv[0]) == os.path.normcase(str(tool))
    assert str(tmp_path) in launcher["PATH"]
    assert "Path" not in own and own == {"B": "2"}


@pytest.mark.asyncio
async def test_the_probe_runs_the_server_in_the_given_directory() -> None:
    seen: list[Any] = []

    class _Cwd(_FakeServer):
        def __init__(self, entry: dict[str, Any], **kw: Any) -> None:
            seen.append(kw.get("cwd"))

    fake = type(
        "F", (_Cwd,), {"started": 0, "capabilities": _EVENTS_CAPS, "events": [], "fail": False}
    )
    await auto_detect.probe_server_events("x", _STDIO, cwd="/work/a", client=fake)
    await auto_detect.probe_server_events("x", _STDIO, cwd="/work/b", client=fake)
    assert seen == ["/work/a", "/work/b"]


def test_the_command_expands_home_placeholders(monkeypatch: Any, tmp_path: Path) -> None:
    from kiro_crew.channel_host import mcp_stdio

    monkeypatch.setenv("HOME", str(tmp_path))
    argv, _launcher, _own, _inner = mcp_stdio._entry_argv_env({"command": "${HOME}/bin/srv"})
    assert argv[0] == f"{tmp_path}/bin/srv"


@pytest.mark.asyncio
async def test_declared_env_survives_the_wrap(monkeypatch: Any) -> None:
    import kiro_crew.sandbox_spawn as sandbox_spawn
    from kiro_crew.channel_host import mcp_stdio

    wrapped: dict[str, Any] = {}

    async def wrap(argv: Any, **kw: Any) -> Any:
        wrapped.update(kw)
        # The wrap drops what the server did not declare.
        return list(argv), {k: v for k, v in kw["env"].items() if k != "AWS_REGION"}, None

    monkeypatch.setattr(sandbox_spawn, "sandboxed_spawn_argv_async", wrap)
    monkeypatch.setenv("AWS_REGION", "gateway-own")
    seen: dict[str, Any] = {}

    async def spawn(*argv: Any, **kw: Any) -> Any:
        seen.update(kw["env"])
        raise OSError("not starting anything in a test")

    import kiro_crew.sandbox_rlimit as sandbox_rlimit

    monkeypatch.setattr(sandbox_rlimit, "create_subprocess_limited", spawn)
    entry = {"command": "/bin/sh", "env": {"AWS_REGION": "declared"}}
    with pytest.raises(OSError):
        await mcp_stdio.McpStdioClient(entry)._spawn()
    assert seen["AWS_REGION"] == "declared"
    # A third-party server: the gateway's secrets masked, never judged kiro-cli by name.
    from kiro_crew.sandbox_tiers import app_backend_secret_mask_targets

    assert wrapped["extra_hidden_dirs"] == app_backend_secret_mask_targets()
    assert wrapped["_prepare"].keywords == {"is_kiro_cli": False}


def test_a_declared_credential_the_launcher_scrubs_is_refused() -> None:
    from kiro_crew.channel_host import mcp_stdio

    entry = {"command": "/bin/sh", "env": {"AWS_SECRET_ACCESS_KEY": "declared"}}
    with pytest.raises(mcp_stdio.ChannelServerError, match="credential"):
        mcp_stdio._entry_argv_env(entry)


def test_the_work_dir_is_the_slots_workspace_first(tmp_path: Path) -> None:
    slot = SimpleNamespace(agent="a", agent_kind="", project=str(tmp_path))
    _agent, _kind, project = auto_boot._slot_agent(slot)
    assert auto_boot._work_dir("dashboard:bot", project) == str(tmp_path)
    assert auto_boot._work_dir("dashboard:bot", "") != str(tmp_path)


@pytest.mark.asyncio
async def test_any_probe_error_is_a_cached_failure() -> None:
    class _Boom(_FakeServer):
        async def __aenter__(self) -> "_Boom":
            raise ValueError("unexpected")

    got = await auto_detect.probe_server_events("x", _STDIO, client=_Boom)
    assert got.events is False and got.at > 0


def test_each_subscription_has_its_own_checkpoint_file(tmp_path: Path) -> None:
    sup = auto_boot.AutoEvents(SimpleNamespace(), {}, [], tmp_path)
    one = sup._shim("dashboard:bot", "gh", dict(_STDIO), auto_boot.Subscription("e", {}))
    two = sup._shim("dashboard:bot", "gh", dict(_STDIO), auto_boot.Subscription("e", {"t": 1}))
    assert one.cursors.path != two.cursors.path


def test_status_reports_the_mcp_events_switch_at_start(monkeypatch: Any) -> None:
    from kiro_crew.dashboard import handlers_system

    monkeypatch.setattr(auto_boot, "started_with_preview", True)
    assert handlers_system._mcp_events_at_start() is True


# -- the preview prerequisite: mcp_events, slack_v2 and another dependent -----------

#: Stands in for ``bot_messaging``, which requires ``mcp_events`` too.
STUB = "stub_dependent"


@pytest.fixture
def _with_stub(monkeypatch: Any) -> None:
    # In place: the facade and its owner hold the one dict.
    monkeypatch.setitem(sections_dashboard.FEATURE_PREVIEW_REQUIRES, STUB, ("mcp_events",))


def _cfg(**previews: bool) -> KiroCrewConfig:
    cfg = KiroCrewConfig()
    cfg.dashboard.feature_previews = dict(previews)
    return cfg


def test_slack_v2_declares_mcp_events() -> None:
    assert sections_dashboard.FEATURE_PREVIEW_REQUIRES["slack_v2"] == ("mcp_events",)
    for name, needs in sections_dashboard.FEATURE_PREVIEW_REQUIRES.items():
        assert name in sections_dashboard.FEATURE_PREVIEW_FLAGS
        assert set(needs) <= set(sections_dashboard.FEATURE_PREVIEW_FLAGS)


@pytest.mark.usefixtures("_with_stub")
@pytest.mark.parametrize("base, slack, stub", list(itertools.product([True, False], repeat=3)))
def test_dependent_previews_run_only_with_the_base_and_keep_their_saved_value(
    base: bool, slack: bool, stub: bool
) -> None:
    saved = {"mcp_events": base, "slack_v2": slack, STUB: stub}
    cfg = _cfg(**saved)
    assert edition_locks.preview_on("mcp_events", cfg) is base
    assert edition_locks.preview_on("slack_v2", cfg) is (slack and base)
    assert edition_locks.preview_on(STUB, cfg) is (stub and base)
    assert edition_locks.preview_missing("slack_v2", cfg) == (() if base else ("mcp_events",))
    # Nothing is turned on or off for the person: the stored switches are as saved.
    assert cfg.dashboard.feature_previews == saved


@pytest.mark.asyncio
async def test_slack_v2_without_mcp_events_starts_nothing_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = _cfg(slack_v2=True, mcp_events=False)
    cfg.channel_servers.servers = {
        "slack": {"command": ["/usr/bin/true"], "bots": {"b": {"session": "dashboard:x"}}}
    }
    asked: list[str] = []
    orch = SimpleNamespace(_cfg=cfg, _channel_host_task=None, _auto_events_task=None)
    with caplog.at_level("INFO", logger="kiro_crew.channel_host"):
        await boot.start_channel_host(orch, lambda member: asked.append(member) or True)
        await auto_boot.start_auto_events(orch)
    assert orch._channel_host_task is None and orch._auto_events_task is None and asked == []
    lines = [r.getMessage() for r in caplog.records if "needs mcp_events" in r.getMessage()]
    assert lines == ["feature preview slack_v2 is on but needs mcp_events; not started"]
    assert boot.preview_at_start() is False
    assert cfg.dashboard.feature_previews == {"slack_v2": True, "mcp_events": False}


@pytest.mark.asyncio
async def test_mcp_events_alone_runs_the_auto_shim(monkeypatch: Any) -> None:
    orch = SimpleNamespace(_cfg=_cfg(mcp_events=True), _auto_events_task=None, dashboard_state=None)
    from kiro_crew import pre_exec_stops

    await auto_boot.start_auto_events(orch)
    task = orch._auto_events_task
    assert task is not None
    # An in-place restart stops it too: its server copies must not outlive the exec.
    assert auto_boot.PRE_EXEC_NAME in pre_exec_stops._stops
    await pre_exec_stops._stops[auto_boot.PRE_EXEC_NAME]()
    assert task.done() and auto_boot.PRE_EXEC_NAME not in pre_exec_stops._stops
    await auto_boot.stop_auto_events(orch)


# -- the stdio client against a real child process ---------------------------------

_FAKE_SERVER = r"""
import json, sys

legacy = sys.argv[1] == "legacy"


def say(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    message = json.loads(line)
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        continue  # a notification
    if method == "server/discover" and legacy:
        say({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
    elif method in ("server/discover", "initialize"):
        print("a stray line", flush=True)
        say({"jsonrpc": "2.0", "id": 900, "method": "roots/list"})
        say({"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {"events": {}}}})
    elif method == "events/poll":
        say({"jsonrpc": "2.0", "id": mid, "result": {"events": [], "params": message["params"]}})
    elif method == "exit":
        sys.exit(0)
    else:
        say({"jsonrpc": "2.0", "id": mid, "error": {"code": -1, "message": "bad"}})
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["modern", "legacy"])
async def test_the_stdio_client_speaks_both_handshakes(
    monkeypatch: Any, tmp_path: Path, mode: str
) -> None:
    import sys

    import kiro_crew.sandbox_rlimit as sandbox_rlimit
    import kiro_crew.sandbox_spawn as sandbox_spawn
    from kiro_crew.channel_host import mcp_stdio
    from kiro_crew.testing.wait import default_timeout

    async def wrap(argv: Any, **kw: Any) -> Any:
        return list(argv), dict(kw["env"]), None

    async def spawn(*argv: Any, profile: str = "", **kw: Any) -> Any:
        return await asyncio.create_subprocess_exec(*argv, **kw)

    monkeypatch.setattr(sandbox_spawn, "sandboxed_spawn_argv_async", wrap)
    monkeypatch.setattr(sandbox_rlimit, "create_subprocess_limited", spawn)
    script = tmp_path / "server.py"
    script.write_text(_FAKE_SERVER, encoding="utf-8")
    entry = {"command": sys.executable, "args": [str(script), mode]}
    client = mcp_stdio.McpStdioClient(entry, stderr_path=tmp_path / "logs" / "s.log")
    async with client as live:
        assert live.modern is (mode == "modern")
        assert live.capabilities == {"events": {}}
        got = await live.request("events/poll", {"name": "n"})
        assert got["params"]["name"] == "n"
        assert ("_meta" in got["params"]) is (mode == "modern")
        with pytest.raises(mcp_stdio.ChannelServerError, match="bad"):
            await live.request("other", {})
        with pytest.raises(mcp_stdio.ChannelServerError, match="server exited"):
            await live.request("exit", {}, timeout=default_timeout())
    assert client._proc is None
    with pytest.raises(mcp_stdio.ChannelServerError, match="server exited"):
        await client.request("events/poll", {})
