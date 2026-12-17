"""A claude session's settings reach the Claude CLI over stdin, or in its ``--settings`` flag.

claude-agent-acp picks how its SDK hands a session's settings to the CLI and spreads
the client's options after its pick, so a ``settingsDelivery`` the client sends wins
(``dist/v1/acp-agent.js`` and ``dist/v2/agent.js``). From 0.114.0 the adapter's own
pick is the SDK's initialize request over stdin, which starts the CLI with
``--initialize-fields=settings`` and has no argument-length limit, so an envelope
leaves the key out. Claude Code refuses that start beside a ``--settings`` flag a
launcher that ``CLAUDE_CODE_EXECUTABLE`` names adds, and below 2.1.328 it has no such
option. After either refusal the gateway sends ``argv``, within the argv budget.

``_delivery_on_0114`` is the adapter's pick as its source states it for that release. It
is a model of the adapter, not the adapter.
"""

from __future__ import annotations

import asyncio

import pytest

from kiro_crew.acp import client_claude_session
from kiro_crew.acp.client import AcpClient, AcpError
from kiro_crew.acp.harness import claude as claude_mod
from kiro_crew.acp.types import ACP_BACKEND_CLAUDE
from kiro_crew.agent_sdk import project_mcp_holds as holds
from kiro_crew.project_mcp_approvals import FolderCheck, ProjectServer
from kiro_crew.project_mcp_files import CLAUDE_PROJECT_MCP_FILE

_SCHEDULER_ASKS = ["CronCreate", "CronDelete", "ScheduleWakeup"]
#: The shell, file-write and web-fetch asks every session that did not request
#: Claude's ``auto`` mode carries after them (``_CLAUDE_GATE_ASK_RULES``).
_GATE_ASKS = ["Bash", "Edit", "MultiEdit", "NotebookEdit", "Write", "WebFetch"]
_CREW_ASKS = [*_SCHEDULER_ASKS, *_GATE_ASKS]


def _delivery_on_0114(options: dict) -> str:
    """claude-agent-acp 0.114.0: ``{...cliDelivery(options.extraArgs), ...options}``.

    ``cliDelivery`` (``dist/claude-cli.js``) answers ``argv`` only when the client's
    ``extraArgs`` hold ``settings`` or name ``sdk-url``, else ``initialize``.
    """
    extra = options.get("extraArgs") or {}
    remote = any(name == "sdk-url" or name.startswith("sdk-url=") for name in extra)
    picked = "argv" if "settings" in extra or remote else "initialize"
    return options.get("settingsDelivery", picked)


def _cli_refuses_to_start(delivery: str, launcher_adds_settings: bool) -> bool:
    """Claude Code 2.1.333: "--initialize-fields=settings cannot be used with
    --settings." """
    return delivery == "initialize" and launcher_adds_settings


def _plain(tmp_path, version: str = "0.114.0") -> AcpClient:
    """A session whose adapter launch read *version* off disk."""
    client = AcpClient(work_dir=tmp_path, agent="kirocrew", acp_backend=ACP_BACKEND_CLAUDE)
    client._claude_adapter_disk_version = version
    return client


def _zero_tools(tmp_path) -> AcpClient:
    client = _plain(tmp_path)
    client._spec_zero_tools = True
    return client


def _side_chat(tmp_path) -> AcpClient:
    client = AcpClient(
        work_dir=tmp_path, agent="kirocrew", acp_backend=ACP_BACKEND_CLAUDE, side_read_only=True
    )
    client._claude_adapter_disk_version = "0.115.0"
    client._claude_side_read_denies = ("Read(//etc/shadow)",)
    return client


def _incognito(tmp_path) -> AcpClient:
    client = _plain(tmp_path)
    client.memory_mode = "incognito"
    return client


_SHAPES = [_plain, _zero_tools, _side_chat, _incognito]


def _options(client: AcpClient) -> dict:
    return client._claude_session_meta()["claudeCode"]["options"]


@pytest.fixture
def settings_in_flag(monkeypatch):
    """A gateway whose ``claude`` refused settings over stdin."""
    monkeypatch.setattr(claude_mod, "_settings_in_flag", True, raising=False)


@pytest.mark.parametrize("build", _SHAPES)
def test_every_envelope_sends_its_settings_over_stdin(tmp_path, build):
    options = _options(build(tmp_path))
    assert "settingsDelivery" not in options
    assert _delivery_on_0114(options) == "initialize"


@pytest.mark.usefixtures("settings_in_flag")
@pytest.mark.parametrize("build", _SHAPES)
def test_after_a_refusal_every_envelope_starts_behind_a_launcher_that_adds_settings(
    tmp_path, build
):
    options = _options(build(tmp_path))
    assert not _cli_refuses_to_start(_delivery_on_0114(options), launcher_adds_settings=True)
    assert options["settingsDelivery"] == claude_mod.CLAUDE_SETTINGS_FLAG_DELIVERY == "argv"


def test_the_adapter_default_on_0114_is_what_the_cli_refuses():
    """What an envelope without the key meets, so the test above cannot pass by a
    model that never refuses."""
    carried = {"settings": {"permissions": {"ask": _CREW_ASKS}}}
    assert _cli_refuses_to_start(_delivery_on_0114(carried), launcher_adds_settings=True)
    assert not _cli_refuses_to_start(_delivery_on_0114(carried), launcher_adds_settings=False)


@pytest.mark.parametrize("build", _SHAPES)
def test_no_envelope_adds_a_second_settings_carrier(tmp_path, build):
    """An ``extraArgs`` ``settings`` would make the adapter pick ``argv`` itself
    (``cliDelivery``) and put a second copy of that argument beside the flag."""
    assert "extraArgs" not in _options(build(tmp_path))


def test_a_plain_session_sends_its_unchanged_settings_without_the_key(tmp_path):
    assert _options(_plain(tmp_path)) == {
        "settings": {"permissions": {"ask": _CREW_ASKS}, "idleCompaction": False},
    }


@pytest.mark.parametrize("version", ["0.113.0", "0.107.0", "", "wrapper"])
def test_an_adapter_below_the_stdin_floor_or_unknown_keeps_the_flag(tmp_path, version):
    """0.113.0 sends settings in the flag to a CLI ``CLAUDE_CODE_EXECUTABLE`` names
    whatever the client asks, so its settings stay within the argv budget."""
    client = _plain(tmp_path, version)
    assert _options(client)["settingsDelivery"] == "argv"
    assert not client_claude_session._claude_settings_fit(client, {"x": "y" * 200_000})


def test_the_handshake_version_wins_over_the_one_on_disk(tmp_path):
    client = _plain(tmp_path, "0.113.0")
    client._agent_version, client._agent_version_read = "0.115.0", True
    assert "settingsDelivery" not in _options(client)


def test_settings_over_stdin_meet_no_argv_budget(tmp_path, monkeypatch):
    """Over stdin nothing is cut to fit one argument (``_claude_settings_fit``)."""
    monkeypatch.setattr(client_claude_session, "_CLAUDE_CREDENTIAL_ASK_ARGV_BUDGET", 20)
    assert client_claude_session._claude_settings_fit(_plain(tmp_path), {"x": "y" * 40})


@pytest.mark.usefixtures("settings_in_flag")
def test_settings_past_the_argv_budget_keep_the_adapters_own_delivery(tmp_path, monkeypatch):
    """One argument that long can fail the spawn with ``E2BIG``, so even after a
    refusal such settings go over stdin."""
    monkeypatch.setattr(client_claude_session, "_CLAUDE_CREDENTIAL_ASK_ARGV_BUDGET", 20)
    options = _options(_plain(tmp_path))
    assert options["settings"] == {
        "permissions": {"ask": _CREW_ASKS},
        "idleCompaction": False,
    }
    assert "settingsDelivery" not in options
    assert _delivery_on_0114(options) == "initialize"


def test_naming_the_delivery_takes_a_stale_key_out(monkeypatch):
    options = {"settingsDelivery": "argv", "settings": {"permissions": {"ask": ["x"]}}}
    claude_mod.name_settings_delivery(options, over_stdin=True)
    assert "settingsDelivery" not in options
    monkeypatch.setattr(client_claude_session, "_CLAUDE_CREDENTIAL_ASK_ARGV_BUDGET", 20)
    grown = {"settingsDelivery": "argv", "settings": {"permissions": {"ask": ["x" * 40]}}}
    claude_mod.name_settings_delivery(grown, over_stdin=False)
    assert "settingsDelivery" not in grown


@pytest.mark.asyncio
async def test_a_probe_whose_hold_sends_settings_names_their_delivery(tmp_path, monkeypatch):
    """A model probe or a parking load builds no session envelope: the hold's
    ``disabledMcpjsonServers`` are the only settings it sends, and they go in the
    flag, as on every release before. A session's hold follows its envelope."""
    pending = ProjectServer(
        folder=str(tmp_path), file=CLAUDE_PROJECT_MCP_FILE, name="held", entry={}, fingerprint="f"
    )
    monkeypatch.setattr(holds, "project_hold", lambda *_a, **_kw: FolderCheck(pending=(pending,)))
    monkeypatch.setattr(holds, "unsendable_project_server", lambda *_a, **_kw: "")
    params = {"cwd": str(tmp_path), "mcpServers": []}
    result = await holds.hold_session_params(ACP_BACKEND_CLAUDE, "worker", params)
    options = result["_meta"]["claudeCode"]["options"]
    assert options == {
        "settings": {"disabledMcpjsonServers": ["held"]},
        "settingsDelivery": "argv",
    }
    assert not _cli_refuses_to_start(_delivery_on_0114(options), launcher_adds_settings=True)
    assert "_meta" not in params
    session = await holds.hold_session_params(
        ACP_BACKEND_CLAUDE, "worker", params, agent_version="0.115.0", settings_over_stdin=True
    )
    assert session["_meta"]["claudeCode"]["options"] == {
        "settings": {"disabledMcpjsonServers": ["held"]},
    }


#: claude-agent-acp 0.114.0 behind a launcher that adds ``--settings``
_FLAG_CONFLICT = (
    "JSON-RPC error: {'code': -32603, 'message': 'Internal error: Error: "
    "--initialize-fields=settings cannot be used with --settings.', 'data': "
    "{'startupFailureReason': 'initialize_fields_not_delivered'}}"
)
#: claude-agent-acp 0.115.0 (``outdatedCliError``) over a Claude Code below 2.1.328,
#: the CLI's own text in ``details``.
_OLD_CLI = (
    "JSON-RPC error: {'code': -32603, 'message': 'Internal error: The Claude Code that "
    "CLAUDE_CODE_EXECUTABLE names (/usr/bin/claude) is too old: it cannot take a "
    "session's MCP servers and settings over stdin. Update it to 2.1.328 or newer.', "
    "'data': {'details': \"error: unknown option '--initialize-fields=settings'\"}}"
)


def _start_with(client, monkeypatch, failures, *, before_refusal=None) -> list[bool]:
    """Run the Claude client's ``ensure_ready`` over a start that fails *failures* first;
    each start builds its envelope and records whether it named the flag.
    *before_refusal* runs after the first envelope, before its refusal."""
    from kiro_crew.acp import client_claude_mode_seams

    starts: list[bool] = []

    async def _start(_client):
        starts.append(_options(_client).get("settingsDelivery") == "argv")
        if before_refusal is not None and len(starts) == 1:
            before_refusal()
        if failures:
            raise failures.pop(0)

    monkeypatch.setattr(client_claude_mode_seams._client_start, "ensure_ready", _start)
    monkeypatch.setattr(client, "_restore_claude_asking_mode_if_due", lambda: asyncio.sleep(0))
    asyncio.run(client_claude_mode_seams.ensure_ready(client))
    return starts


class TestSettingsFlagFallback:
    @pytest.mark.parametrize("refusal", [_FLAG_CONFLICT, _OLD_CLI], ids=["launcher", "old-cli"])
    def test_a_refused_start_starts_again_with_settings_in_the_flag(
        self, tmp_path, monkeypatch, refusal
    ):
        client = _plain(tmp_path)
        starts = _start_with(client, monkeypatch, [AcpError(refusal)])
        assert starts == [False, True]
        assert not claude_mod.settings_go_over_stdin("0.115.0")
        assert client._claude_stdin_settings_refused is False

    def test_the_next_session_starts_with_settings_in_the_flag(self, tmp_path, monkeypatch):
        _start_with(_plain(tmp_path), monkeypatch, [AcpError(_FLAG_CONFLICT)])
        assert _options(_plain(tmp_path))["settingsDelivery"] == "argv"
        assert _start_with(_plain(tmp_path), monkeypatch, []) == [True]

    def test_a_session_refused_while_another_ones_refusal_was_recorded_starts_again(
        self, tmp_path, monkeypatch
    ):
        """What this start sent decides, not the gateway's preference when it is read."""
        client = _plain(tmp_path)

        def other_session_refused() -> None:
            assert claude_mod.record_stdin_settings_refusal(AcpError(_FLAG_CONFLICT))

        starts = _start_with(
            client, monkeypatch, [AcpError(_FLAG_CONFLICT)], before_refusal=other_session_refused
        )
        assert starts == [False, True]

    def test_a_shared_runtime_session_names_the_flag(self, tmp_path):
        """The shared runtime does not start a refused session again."""
        from kiro_crew.acp.claude_shared_session import ClaudeSharedSession

        shared = ClaudeSharedSession(
            work_dir=tmp_path, model="", agent=None, session_key="dashboard:s", channel_id=""
        )
        shared._agent_version, shared._agent_version_read = "0.115.0", True
        assert not client_claude_session._claude_settings_over_stdin(shared)
        assert client_claude_session._claude_settings_over_stdin(_plain(tmp_path))

    def test_another_failure_is_raised_as_it_is(self, tmp_path, monkeypatch):
        with pytest.raises(AcpError, match="the cli did not start"):
            _start_with(_plain(tmp_path), monkeypatch, [AcpError("the cli did not start")])
        assert claude_mod.settings_go_over_stdin("0.115.0")

    def test_a_refusal_in_the_flag_within_the_budget_is_raised_as_it_is(
        self, tmp_path, monkeypatch
    ):
        """A second refusal, in the flag, is not the stdin delivery's: no third start."""
        client = _plain(tmp_path)
        with pytest.raises(AcpError, match="initialize-fields"):
            _start_with(client, monkeypatch, [AcpError(_FLAG_CONFLICT), AcpError(_FLAG_CONFLICT)])
        assert client._claude_stdin_settings_refused is False
