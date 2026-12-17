"""The directory a ``kirocrew chat`` run works in.

A terminal chat's backend runs in the directory the command was started in, as
``kiro-cli chat`` does: the agent's commands run there, its relative paths resolve
against it, and the harness reads that directory's project agents and workspace
settings. So a file the person asks for "in this project" lands in that project,
and the command a permission prompt shows runs where the person typed
``kirocrew chat``. ``cli_chat_runs`` records the same resolved spelling for the
run, so ``--continue`` reopens a chat in the directory it worked in. ``--resume``
run from another directory works in that one: a recorded entry is agent-writable
data and never chooses where a chat runs.

Three starts fall back to the shared terminal-chat workspace
(``<workspace>/cli_chat``) and say so on stderr:

* a start directory that cannot be read any more (removed under the shell);
* one whose ``.kiro`` is a kiro home (the home directory, for one). A kiro-cli
  session writes Kiro Crew's Tool Search and effort keys into its work dir's
  ``.kiro/settings/cli.json`` (``workspace_cli_settings``), and there that file is
  the person's own kiro-cli defaults, which Kiro Crew never changes;
* one a spawn delegated to kiro-cli's internal sandbox must not be given
  (``sandbox_delegation``: the directory is, holds or sits inside a sealed target).
  The backend refuses such a workspace at start, so without the fallback a chat
  started there could not start at all.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from kiro_crew.cli_chat_run_session import CLI_SESSION_KEY
from kiro_crew.config.loader import _session_work_dir
from kiro_crew.config.paths import kiro_home
from kiro_crew.sandbox_delegation import delegated_workspace_exposes_sealed_target
from kiro_crew.terminal_safe import safe_terminal_line


def chat_work_dir() -> Path:
    """The directory this run's backend works in. Blocking (it stats): run it off the loop."""
    try:
        start = Path.cwd().resolve()
    except OSError as exc:
        return _fall_back(f"The directory this chat was started in cannot be read ({exc}).")
    if _holds_kiro_home(start):
        return _fall_back(
            f"This chat does not work in {start}: its .kiro folder holds your own "
            "kiro-cli settings, which a chat working there would change."
        )
    refusal = delegated_workspace_exposes_sealed_target(start)
    if refusal:
        return _fall_back(f"This chat cannot work in {start}: {refusal}")
    return start


def _holds_kiro_home(start: Path) -> bool:
    """Whether *start*'s ``.kiro`` is Kiro Crew's kiro home or the user's own ``~/.kiro``."""
    found = start / ".kiro"
    for home in (kiro_home(), Path(os.path.expanduser("~")) / ".kiro"):
        try:
            if os.path.samefile(found, home):
                return True
        except OSError:
            continue
    return False


def _fall_back(why: str) -> Path:
    shared = _session_work_dir(CLI_SESSION_KEY)
    print(safe_terminal_line(f"⚠  {why} It works in {shared} instead."), file=sys.stderr)
    return shared
