"""The auto events shim: wake a Bot from any kit server with MCP events.

Behind the ``mcp_events`` Feature Preview (default off; read at start). It is the
base the native MCP integrations (``slack_v2``) require. Off, nothing here runs and
nothing changes.

On, every :data:`RECONCILE_SECS` it looks at each Bot session (the open Bot
threads, plus ``channel_servers.auto_event_sessions``) and, for each server in
that session's kit:

1. asks whether the session's harness speaks MCP events itself
   (:func:`auto_detect.session_harness_events`); a harness that does gets no shim;
2. asks whether the server has them (:func:`auto_detect.probe_server_events`);
3. for each subscription ``channel_servers.auto_event_subscriptions.<server>``
   lists whose event the server offers, runs one :class:`shim.SpecEventsShim` on its
   own copy of the server (:class:`mcp_stdio.McpStdioClient`), delivering through
   :func:`deliver.deliver_to_session`: never steered in, held while the session runs,
   is paused, closed, under YOLO or trusting all tools, and marked untrusted.

A shim whose reason went away (the session's kit or harness changed, the
subscription was removed) is stopped on the next pass.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiro_crew.channel_host import auto_detect

logger = logging.getLogger(__name__)

PREVIEW_NAME = "mcp_events"
#: The switch as this gateway read it at start (``/api/status`` reports it).
#: Process-wide: one gateway, one start.
started_with_preview = False
RECONCILE_SECS = 30.0
AUTO_DIRNAME = "auto-events"
#: The supervisor's name among :mod:`kiro_crew.pre_exec_stops`.
PRE_EXEC_NAME = "auto-events"
_PLAIN = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class Subscription:
    name: str
    arguments: dict[str, Any]

    @property
    def digest(self) -> str:
        raw = json.dumps([self.name, self.arguments], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_subscriptions(raw: object) -> dict[str, tuple[Subscription, ...]]:
    """``{server: [{name, arguments}]}``; a bad item is skipped with a warning."""
    out: dict[str, tuple[Subscription, ...]] = {}
    if not isinstance(raw, dict):
        return out
    for server, items in raw.items():
        subs = []
        for item in items if isinstance(items, list) else []:
            name = item.get("name") if isinstance(item, dict) else None
            args = item.get("arguments", {}) if isinstance(item, dict) else None
            if not isinstance(name, str) or not name or not isinstance(args, dict):
                logger.warning("auto events: skipping a subscription of %r: needs name", server)
                continue
            subs.append(Subscription(name, dict(args)))
        out[str(server)] = tuple(subs)
    return out


def _registry_governed() -> bool:
    """Whether the install is MCP-registry governed. Unreadable reads as governed."""
    try:
        from kiro_crew.agent import _mcp_registry_mode

        return bool(_mcp_registry_mode())
    except Exception:  # noqa: BLE001 - a ceiling that cannot be read holds
        return True


def _member_kit(bindings: Any) -> dict[str, Any] | None:
    """A mate-owned Bot's own file, whose servers its thread runs; ``None`` for
    any other binding (a template, or a member that owns no file)."""
    if getattr(bindings, "selection_kind", "") != "member":
        return None
    member = getattr(bindings, "resolved_alias", "")
    if not isinstance(member, str) or not member:
        return None
    from kiro_crew.mate_worker_kit import WorkerKitError, _owned_file

    try:
        return _owned_file(member)[1]
    except WorkerKitError:
        return None


def kit_servers(
    session_key: str, agent: str | None = None, agent_kind: str = ""
) -> dict[str, dict[str, Any]]:
    """The ``mcpServers`` the session's harness may launch. Blocking.

    A mate-owned Bot's kit is its own file (``mate_worker_kit._owned_file``): its
    thread runs the conductor, which carries the Bot's servers. Any other session's
    kit is the spec its member-aware bindings name (``bindings.kiro_agent``). The
    launch ceilings the harness projection applies are applied here too, before
    anything is started: under an MCP registry ceiling no kit server is launched by
    the shim, and an entry that is disabled or muted in any MCP config scope is
    skipped.
    """
    from kiro_crew import agent_spec_format
    from kiro_crew.agent import session_agent_spec_path
    from kiro_crew.config.loader import KiroCrewConfig, resolve_agent_bindings
    from kiro_crew.mcp_cleanup import mcp_server_muted_in_any_store
    from kiro_crew.session_agent_selection import resolve_session_agent_bindings

    if _registry_governed():
        return {}
    try:
        bindings = resolve_session_agent_bindings(
            resolve_agent_bindings,
            KiroCrewConfig.load(),
            session_key,
            agent or None,
            agent_kind=agent_kind,
        )
        spec = _member_kit(bindings)
        if spec is None:
            name = bindings.kiro_agent
            path = session_agent_spec_path(name) if name else None
            if path is None:
                return {}
            spec = agent_spec_format.parse_agent_spec_bytes(path.read_bytes(), path)
    except (OSError, ValueError):
        return {}
    servers = spec.get("mcpServers") if isinstance(spec, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in servers.items()
        if isinstance(v, dict)
        and v.get("disabled") is not True
        and not mcp_server_muted_in_any_store(str(k), v)
    }


def _work_dir(session_key: str, project: str = "") -> str | None:
    """The session's work dir, where its harness starts its own copy of a kit server:
    the slot's workspace when it has one, else the session's own dir, as provider
    allocation picks it (``cwd=slot.project or None``, then ``_session_work_dir``).
    ``None`` when it cannot be read."""
    if project:
        return project
    try:
        from kiro_crew.config.loader import _session_work_dir

        return str(_session_work_dir(session_key))
    except Exception:  # noqa: BLE001 - the gateway's own directory then
        return None


def bot_sessions(state: Any, configured: list[str]) -> dict[str, tuple[str, str, str]]:
    """The open Bot threads, then the configured session keys: each session key with
    its slot's ``(agent, agent_kind, project)`` (empty when no slot is open for it)."""
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key
    from kiro_crew.dashboard.resource_wakes import slot_key_for
    from kiro_crew.members import is_member_session_key

    out: dict[str, tuple[str, str, str]] = {}
    slots = list((getattr(state, "_slots", None) or {}).values())
    for slot in slots:
        if is_member_session_key(getattr(slot, "key", "")):
            out[effective_session_key(slot)] = _slot_agent(slot)
    for key in configured:
        if key not in out:
            slot = (getattr(state, "_slots", None) or {}).get(slot_key_for(key))
            out[key] = _slot_agent(slot) if slot is not None else ("", "", "")
    return out


def _slot_agent(slot: Any) -> tuple[str, str, str]:
    values = (getattr(slot, name, "") for name in ("agent", "agent_kind", "project"))
    agent, kind, project = (v if isinstance(v, str) else "" for v in values)
    return agent, kind, project


class AutoEvents:
    def __init__(self, orch: Any, subscriptions: object, sessions: object, state_root: Path):
        self.orch = orch
        self.subscriptions = parse_subscriptions(subscriptions)
        raw = sessions if isinstance(sessions, list) else []
        self.sessions = [s for s in raw if isinstance(s, str) and s]
        self.state_root = state_root
        self.tasks: dict[tuple[str, str, str, str], asyncio.Task[None]] = {}
        self._said: dict[str, str] = {}

    def _say(self, key: str, line: str, *args: Any) -> None:
        """Log *line* at INFO once while it stays the same for *key*."""
        text = line % args
        if self._said.get(key) != text:
            self._said[key] = text
            logger.info("%s", text)

    def _shim(
        self,
        session_key: str,
        server: str,
        entry: dict[str, Any],
        sub: Subscription,
        work_dir: str | None = None,
    ) -> Any:
        from kiro_crew.channel_host.deliver import deliver_to_session, mcp_event_text
        from kiro_crew.channel_host.mcp_stdio import McpStdioClient
        from kiro_crew.channel_host.shim import SPEC_CURSOR, CursorStore, SpecEventsShim

        # One checkpoint file per (session, server, subscription): two subscriptions
        # never read-modify-write the same file.
        identity = json.dumps([session_key, server, sub.digest])
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        tag = _PLAIN.sub("_", f"{session_key}.{server}")[:80] + f".{digest}"
        folder = self.state_root / AUTO_DIRNAME
        cursors = CursorStore(folder / f"{tag}.json", pattern=SPEC_CURSOR, default="")

        async def take(event: dict[str, Any]) -> bool:
            return await deliver_to_session(
                lambda: self.orch.dashboard_state, session_key, mcp_event_text(server, event)
            )

        return SpecEventsShim(
            server,
            sub.digest,
            lambda: McpStdioClient(entry, stderr_path=folder / f"{tag}.log", cwd=work_dir),
            sub.name,
            sub.arguments,
            cursors,
            take,
        )

    async def _wanted(self, state: Any) -> dict[tuple[str, str, str, str], Any]:
        wanted: dict[tuple[str, str, str, str], Any] = {}
        for session_key, (agent, agent_kind, project) in bot_sessions(state, self.sessions).items():
            harness = await asyncio.to_thread(
                auto_detect.session_harness_events, state, session_key
            )
            if harness is None:
                self._say(
                    session_key, "auto events: %s: its harness cannot be read yet", session_key
                )
                continue
            self._say(session_key, "auto events: %s harness: %s", session_key, harness.why)
            if harness.native:
                continue
            kit = await asyncio.to_thread(kit_servers, session_key, agent, agent_kind)
            work_dir = await asyncio.to_thread(_work_dir, session_key, project)
            for server, entry in kit.items():
                subs = self.subscriptions.get(server, ())
                if not subs:
                    continue
                try:
                    found = await auto_detect.probe_server_events(server, entry, cwd=work_dir)
                except Exception:  # noqa: BLE001 - one bad entry skips only itself
                    logger.exception("auto events: probing %r failed", server)
                    continue
                if not auto_detect.wants_shim(True, harness, found):
                    continue
                for sub in subs:
                    if sub.name not in found.names:
                        self._say(
                            f"{server}:{sub.name}",
                            "auto events: %r offers no event %r",
                            server,
                            sub.name,
                        )
                        continue
                    # The launch entry is part of the identity: a changed entry
                    # replaces the shim, whose connection holds the old one.
                    launch = auto_detect.entry_key({"entry": entry, "cwd": work_dir})
                    key = (session_key, server, sub.digest, launch)
                    wanted[key] = (entry, sub, work_dir)
        return wanted

    async def reconcile(self) -> None:
        state = getattr(self.orch, "dashboard_state", None)
        if state is None:
            return
        wanted = await self._wanted(state)
        for key in [k for k in self.tasks if k not in wanted or self.tasks[k].done()]:
            task = self.tasks.pop(key)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.info("auto events: stopped the shim for %s on %s", key[0], key[1])
        for key, (entry, sub, work_dir) in wanted.items():
            if key in self.tasks:
                continue
            shim = self._shim(key[0], key[1], entry, sub, work_dir)
            self.tasks[key] = asyncio.create_task(shim.run(), name=f"auto-events-{key[1]}")
            logger.info("auto events: shim on for %s: server %r event %r", key[0], key[1], sub.name)

    async def run(self) -> None:
        try:
            while True:
                try:
                    await self.reconcile()
                except Exception:  # noqa: BLE001 - one bad pass must not stop the loop
                    logger.exception("auto events: a pass failed; retrying")
                await asyncio.sleep(RECONCILE_SECS)
        finally:
            for task in self.tasks.values():
                task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
            self.tasks.clear()


async def start_auto_events(orch: Any) -> None:
    """Start the supervisor as a detached task on *orch*; a no-op with the preview off."""
    task = getattr(orch, "_auto_events_task", None)
    if task is not None and not task.done():
        return
    from kiro_crew.edition_locks import preview_gate

    global started_with_preview
    root = getattr(orch, "_cfg", None)
    started_with_preview = root is not None and preview_gate(PREVIEW_NAME, root, logger)
    if not started_with_preview:
        return
    from kiro_crew.channel_host.boot import STATE_DIRNAME
    from kiro_crew.config.paths import data_home

    cfg = getattr(root, "channel_servers", None)
    supervisor = AutoEvents(
        orch,
        getattr(cfg, "auto_event_subscriptions", None),
        getattr(cfg, "auto_event_sessions", None),
        data_home() / STATE_DIRNAME,
    )
    task = asyncio.create_task(supervisor.run(), name="auto-events")
    orch._auto_events_task = task
    # The in-place restart execs without the exit path's stop: each server copy
    # would outlive it, and the new image would start another beside it.
    from kiro_crew.pre_exec_stops import register_pre_exec_stop

    unregister = register_pre_exec_stop(PRE_EXEC_NAME, lambda: stop_auto_events(orch))
    orch._auto_events_unregister = unregister
    # Nothing left to stop before an exec once the supervisor has ended.
    task.add_done_callback(lambda _done: unregister())
    logger.info("auto events: on")


def preview_at_start() -> bool:
    """Whether this gateway started with the ``mcp_events`` switch on."""
    return started_with_preview


async def stop_auto_events(orch: Any) -> None:
    """Stop the supervisor and its shims; safe to call again (the pre-exec stops may)."""
    task = getattr(orch, "_auto_events_task", None)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    unregister = getattr(orch, "_auto_events_unregister", None)
    if unregister is not None:
        orch._auto_events_unregister = None
        unregister()
