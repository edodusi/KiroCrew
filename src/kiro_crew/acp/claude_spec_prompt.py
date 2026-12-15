"""A named agent's own spec prompt on the claude harness's ``_meta.systemPrompt``.

KAS ships a custom agent's ``prompt`` over the wire and kiro-cli reads it from the
agent file, so the model has it whoever drives the session. Claude Code reads no
Crew spec, so on that harness the prompt reached the model only through the
context builder's ``[AGENT SYSTEM PROMPT]`` block, and a caller that streams a
provider directly (an app's own agent runner) ran its agent with no prompt at all.

The envelope carries the resolved prompt: in place of Claude Code's coding
preset for a session with no tools, appended to it otherwise (claude-agent-acp
reads a string as the whole system prompt and an object as preset options). The
text is recorded as the session's native ``template://<agent>#prompt`` document,
the record the context builder already reads to leave out a block the harness
holds, so a chat on the same agent does not get it twice.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def native_prompt_key(agent: str) -> str:
    """The native-document key a harness-held agent prompt is recorded under."""
    return f"template://{agent}#prompt"


def claude_spec_prompt(agent: object, spec: object, session_key: str, project: str | None) -> str:
    """*agent*'s own resolved spec prompt for a claude envelope, or ``""``.

    ``""`` for no agent or the shipped default (the context builder sends Crew's
    persona there), a prompt-less spec, the managed contract pointer, and a Bot's
    session (its essentials carry the prompt the record names), and a prompt whose
    placeholders only the context block fills (:func:`_renders_as_written`). A ``file://``
    prompt is read through the context builder's own reader (:func:`_contained_file_prompt`)
    with *project* as the session's project. A ``None`` *spec* (a withheld MCP array) is
    read again by name, as the session's allowlists are.
    """
    # call-time: these load the agent and config stacks above the acp layer.
    from kiro_crew.acp.spec_tools_allowlists import session_allowlist_spec
    from kiro_crew.agent import is_managed_prompt
    from kiro_crew.agent_files import is_kirocrew_default_agent
    from kiro_crew.agent_sdk import agent_specs
    from kiro_crew.execution_context import read_session_execution

    if not isinstance(agent, str) or not agent or is_kirocrew_default_agent(agent):
        return ""
    if spec is None:
        # A withheld MCP array carries no spec, but the prompt is not what it
        # withholds: read the spec again through the session's own resolution.
        spec = session_allowlist_spec(agent, project)
    if not isinstance(spec, dict):
        return ""
    raw = agent_specs.spec_prompt(spec)
    if not isinstance(raw, str) or not raw.strip() or is_managed_prompt(raw):
        return ""
    try:
        execution = read_session_execution(session_key) if session_key else None
    except Exception:  # noqa: BLE001 - an unreadable record is not a Bot's
        execution = None
    if execution is not None and execution.member_id is not None:
        return ""
    text = (_contained_file_prompt(agent, project) if raw.startswith("file://") else raw).strip()
    if not text:
        return ""
    return text if _renders_as_written(agent, text, session_key) else ""


def _contained_file_prompt(agent: str, project: str | None) -> str:
    """*agent*'s ``file://`` prompt as the ``[AGENT SYSTEM PROMPT]`` block reads it, or ``""``.

    The spec is resolved by name, project checkout first, and its file is read under
    the block's containment: a checkout's spec reads only inside its project root,
    with symlinks followed, and no spec reads a credential or pseudo-filesystem path.
    A file the reader refuses or cannot read is left out, logged once here.
    """
    # call-time: the context stack sits above the acp layer.
    from kiro_crew.context import ContextBuilder

    unread: list[Path] = []
    try:
        text = ContextBuilder._load_agent_prompt(agent, project, unread_out=unread)
    except Exception:  # noqa: BLE001 - the block reports its own read failures
        logger.warning("agent %s prompt not resolved; the session runs without it", agent)
        return ""
    if unread:
        logger.warning(
            "agent %s prompt file %s not used; the session runs without it", agent, unread[0]
        )
    return text if isinstance(text, str) else ""


def _renders_as_written(agent: str, text: str, session_key: str) -> bool:
    """Whether the context block would render *text* unchanged, so it may travel raw.

    A prompt carrying Crew's placeholders (``{bot_name}``, the sub-agent cap and the
    rest) is filled only by the block's render, so it is left to the block: sent raw
    it would reach the model unfilled. Text the render only appends to (a
    conductor's sections) still counts as written, as on KAS. A render that fails
    leaves the prompt to the block too.
    """
    from kiro_crew.acp.types import PROVIDER_LABEL_CLAUDE
    from kiro_crew.context_assembly import agent_spec

    try:
        rendered = agent_spec.render_live_contract(agent, text, session_key, PROVIDER_LABEL_CLAUDE)
    except Exception:  # noqa: BLE001 - the block renders it on its own path
        logger.warning("agent %s prompt not rendered for %s", agent, session_key, exc_info=True)
        return False
    if not rendered.startswith(text):
        return False
    rest = rendered[len(text) :]
    return not rest or rest.startswith("\n")


def system_prompt_meta(prompt: str, *, zero_tools: bool) -> str | dict[str, Any]:
    """The ``_meta.systemPrompt`` value carrying *prompt*.

    A session with no tools replaces Claude Code's coding preset, which tells the
    model to read files and run commands it does not have; any other keeps the
    preset and appends the prompt.
    """
    return prompt if zero_tools else {"append": prompt}
