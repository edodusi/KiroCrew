"""On Windows a script block whose braces touch its words is judged like the spaced block.

PowerShell runs ``&{x}`` as it runs ``& { x }``. On Windows the gate judges the command with
such braces spaced, and refuses when that reading refuses; elsewhere, for a brace PowerShell
does not read as a block and for a command a POSIX ``sh`` runs, the command is judged as written.
"""

from __future__ import annotations

import pytest
from denied_commands_security_helpers import _own_address_probe_stays_local  # noqa: F401

import kiro_crew.sel as sel_mod
from kiro_crew import security
from kiro_crew.security.deny_waiver import deny_reason_key

# Built by concatenation so this file never carries a denied command line itself.
_REFUSED = ["git " + "push origin main", "kirocrew " + "stop", "kirocrew " + "token"]
# (glued form, its spaced spelling); CMD stands for the command.
_FORMS = [
    ("&{CMD}", "& { CMD }"),
    ("&{CMD }", "& { CMD }"),
    ("if ($true) {CMD}", "if ($true) { CMD }"),
    ("try {CMD} catch {}", "try { CMD } catch {}"),
    ("1 | %{CMD}", "1 | %{ CMD }"),
    ("Invoke-Command -ScriptBlock {CMD}", "Invoke-Command -ScriptBlock { CMD }"),
    ('Write-Output "$(&{CMD})"', 'Write-Output "$(& { CMD })"'),
    ("# it's\n&{CMD}", "# it's\n& { CMD }"),
    ("<# it's #> &{CMD}", "<# it's #> & { CMD }"),
    ("$s = @'\nit's\n'@\n&{CMD}", "$s = @'\nit's\n'@\n& { CMD }"),
    ("echo a@'b'; &{CMD}", "echo a@'b'; & { CMD }"),
    ("$a=<# it's #> &{CMD}", "$a=<# it's #> & { CMD }"),
    ("$s = @'\f\nit's\n'@\n&{CMD}", "$s = @'\f\nit's\n'@\n& { CMD }"),
    ("echo a`\n# it's\n&{CMD}", "echo a`\n# it's\n& { CMD }"),
    ("echo a ` #it's\n&{CMD}", "echo a ` #it's\n& { CMD }"),
    ("$s = @'\rit's\n'@\n&{CMD}", "$s = @'\rit's\n'@\n& { CMD }"),
    ("echo “it's”; &{CMD}", "echo “it's”; & { CMD }"),
    ("Write-Output “$(&{CMD})”", "Write-Output “$(& { CMD })”"),
    ("Write-Output “it's $(&{CMD})”", "Write-Output “it's $(& { CMD })”"),
    ("$s = @‘\nit's\n’@\n&{CMD}", "$s = @‘\nit's\n’@\n& { CMD }"),
]
# Braces PowerShell reads as text, an empty block or a variable: judged as written.
_AS_WRITTEN = [
    "echo '&{CMD}'",
    'Write-Output "&{CMD}"',
    "echo `{CMD}",
    "find . -name CMD -exec ls {} +",
    "echo ${env:CMD}",
    "echo x #{CMD}",
    "$s = @'\n&{CMD}\n'@",
    "$a=<# &{CMD} #>1",
    "Write-Output “&{CMD}”",
    "echo ‘&{CMD}’",
    "echo ‘&{CMD}'",
    "echo ‘it’’s &{CMD}’",
    "$s = @“\n&{CMD}\n”@",
]
_CASES = (
    [(True, glued, spaced) for glued, spaced in _FORMS]
    + [(False, glued, None) for glued, _ in _FORMS]
    + [(True, text, None) for text in _AS_WRITTEN]
)


def _head(verdict: "str | None") -> str:
    return (verdict or "").split("\n", 1)[0]


@pytest.fixture
def audit_rows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, object, object]]:
    """Each row the deny gate writes: ``event_type``, ``operation``, ``read_as``, ``command``."""
    rows: list[tuple[str, str, object, object]] = []

    class _RecordingLog:
        def log(self, event: sel_mod.SecurityEvent, **_kwargs: object) -> None:
            meta = event.metadata
            rows.append(
                (event.event_type, event.operation, meta.get("read_as"), meta.get("command"))
            )

    monkeypatch.setattr(security, "SecurityEventLog", _RecordingLog)
    return rows


@pytest.mark.parametrize("command", [*_REFUSED, "dir"])
@pytest.mark.parametrize("windows, text, spaced", _CASES)
def test_a_script_block_with_touching_braces_is_judged_like_the_spaced_block(
    windows: bool, text: str, spaced: "str | None", command: str, _floor_monkeypatch
) -> None:
    _floor_monkeypatch.setattr("kiro_crew.platform_compat.IS_WINDOWS", windows)
    verdict = security.is_denied(text.replace("CMD", command))
    if spaced is None:
        assert verdict == security.is_denied.__wrapped__(text.replace("CMD", command))
    else:
        assert _head(verdict) == _head(security.is_denied(spaced.replace("CMD", command)))
        assert (verdict is None) == (command == "dir")


def test_a_script_block_refusal_is_audited_once_under_the_command_as_submitted(
    audit_rows: list[tuple[str, str, object, object]], _floor_monkeypatch
) -> None:
    _floor_monkeypatch.setattr("kiro_crew.platform_compat.IS_WINDOWS", True)
    glued = "&{" + _REFUSED[0] + "}"
    reason = security.would_deny(glued)
    assert reason is not None and audit_rows == []
    assert security.is_denied(glued) == reason
    assert [row[:3] for row in audit_rows] == [("deny_event", glued, "&{ " + _REFUSED[0] + " }")]
    audit_rows.clear()
    assert security.is_denied(glued, waived=frozenset({deny_reason_key(reason)})) is None
    assert [row[:2] for row in audit_rows] == [("deny_exception", glued)]


def test_a_waiver_both_readings_meet_is_audited_once(
    audit_rows: list[tuple[str, str, object, object]], _floor_monkeypatch
) -> None:
    _floor_monkeypatch.setattr("kiro_crew.platform_compat.IS_WINDOWS", True)
    both = "&{" + _REFUSED[0] + "}; " + _REFUSED[0]
    reason = security.would_deny(both)
    assert reason is not None
    assert security.is_denied(both, waived=frozenset({deny_reason_key(reason)})) is None
    assert [row[:2] for row in audit_rows] == [("deny_exception", both)]


def test_a_push_both_readings_allow_is_audited_once_under_the_command_as_submitted(
    audit_rows: list[tuple[str, str, object, object]], _floor_monkeypatch
) -> None:
    _floor_monkeypatch.setattr("kiro_crew.platform_compat.IS_WINDOWS", True)
    owner_rule = [r"rm\s+-rf"]
    command = "git " + "push origin feat; if ($true) {rm" + " -rf build}"
    reason = security.would_deny(command, denied_regexes=owner_rule)
    assert reason is not None
    waived = frozenset({deny_reason_key(reason)})
    assert security.is_denied(command, denied_regexes=owner_rule, waived=waived) is None
    assert [row[3] for row in audit_rows if row[0] == "push_allowed"] == [command]


def test_a_command_a_posix_shell_runs_is_judged_as_written(_floor_monkeypatch) -> None:
    _floor_monkeypatch.setattr("kiro_crew.platform_compat.IS_WINDOWS", True)
    glued = "&{" + _REFUSED[1] + "}"
    as_written = security.is_denied.__wrapped__(glued, posix_shell=True)
    assert security.is_denied(glued) is not None
    assert security.is_denied(glued, posix_shell=True) == as_written
