"""What the auto events shim decides on: does the harness, and does the server, speak MCP Events.

Three pure answers and one cache, so each is tested alone:

* :func:`harness_mcp_events`: whether a Bot's harness subscribes to MCP events
  itself. The signal is the running engine's own ``initialize`` answer: KAS lists
  :data:`EVENTS_EXTENSION_METHOD` in ``agentCapabilities._meta.kiro.extensionMethods``
  when it serves MCP events (kiro-cli's relay forwards the list). Only when the
  answer carries no such list does a KAS engine's version count, from
  :data:`~kiro_crew.acp.kas_engine_features.MCP_EVENTS_MIN_ENGINE_VERSION` on. The
  version is the one the session runs (the bundle's or the relay extract's), never
  the version Crew pins for its bundle. KAS 0.66.168, the engine kiro-cli 3.11.0
  bundles, answers no; so do the kiro-cli Rust harness and every other backend.
* :func:`probe_server_events`: whether one kit server advertises
  ``io.modelcontextprotocol/events`` (in ``server/discover``, else in a 2025
  ``initialize``) and which event names its ``events/list`` offers. Cached per
  server entry, so a server is started once to find out.
* :func:`wants_shim`: the decision table.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from kiro_crew.channel_host.mcp_stdio import EVENTS_EXTENSION, McpStdioClient

logger = logging.getLogger(__name__)

#: How long a failed probe is believed before the server is started again.
PROBE_FAILURE_TTL_SECS = 300.0


#: The ACP extension method a harness lists when it serves MCP events itself.
EVENTS_EXTENSION_METHOD = "_kiro/events/unsubscribe"


@dataclass(frozen=True)
class HarnessEvents:
    native: bool
    why: str


def harness_mcp_events(
    backend: str, engine_version: str | None, initialize_result: object = None
) -> HarnessEvents:
    """Whether a harness on *backend* (an ``ACP_BACKEND_*`` value) subscribes to MCP
    events itself.

    *initialize_result* is the running harness's ``initialize`` answer: a listed
    :data:`EVENTS_EXTENSION_METHOD` says yes, a method list without it says no,
    whatever the version. With no list, *engine_version* (the running KAS engine's,
    the bundle's or kiro-cli's relay extract's) decides for KAS; other backends
    answer no.
    """
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS
    from kiro_crew.agent_sdk.kas_engine import engine_speaks_mcp_events, mcp_events_floor
    from kiro_crew.kas_workflows.wire import extension_methods

    init = initialize_result if isinstance(initialize_result, dict) else {}
    # The one parser of the list, shared with Kiro Agent's workflow verbs.
    methods = extension_methods(init.get("agentCapabilities"))
    if methods is not None:
        if EVENTS_EXTENSION_METHOD in methods:
            return HarnessEvents(True, f"harness lists {EVENTS_EXTENSION_METHOD}")
        return HarnessEvents(False, f"harness lists no {EVENTS_EXTENSION_METHOD}")
    floor = mcp_events_floor()
    if backend == ACP_BACKEND_KAS:  # harness-ok: only KAS has MCP events
        if engine_speaks_mcp_events(engine_version):
            return HarnessEvents(True, f"KAS engine {engine_version} >= {floor}")
        if engine_version:
            return HarnessEvents(False, f"KAS engine {engine_version} < {floor}")
        return HarnessEvents(False, "KAS engine version unknown")
    return HarnessEvents(False, f"harness {backend or 'kiro-cli'} has no MCP events")


def session_harness_events(state: Any, session_key: str) -> HarnessEvents | None:
    """:func:`harness_mcp_events` for the harness *session_key* runs now, or ``None``
    while it runs none (no provider yet: asked again on the next pass).

    Blocking: the relay engine's version is read from its extract on disk.
    """
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS
    from kiro_crew.agent_sdk.capabilities import capabilities_of
    from kiro_crew.agent_sdk.kas_engine import _field

    provider = state.sessions.get_provider(session_key)
    if provider is None:
        return _cold_session_harness(session_key)
    backend = capabilities_of(provider).backend
    version = _field(provider, "kas_bundle_engine_version") or _field(
        provider, "kas_relay_engine_version"
    )
    if backend == ACP_BACKEND_KAS and not version:  # harness-ok: KAS engine version
        from kiro_crew.agent_sdk.kas_engine import relay_engine_version

        version = relay_engine_version()
    init = getattr(provider, "initialize_result", None)
    if not isinstance(init, dict) or not init:
        init = getattr(getattr(provider, "client", None), "initialize_result", None)
    return harness_mcp_events(backend, version, init)


def _cold_session_harness(session_key: str) -> HarnessEvents | None:
    """The harness a session with no provider yet would start on, judged by version.

    After a gateway restart a Bot's harness starts only with its first turn, so its
    wakes must not wait for one. The backend is what provider allocation would pick
    (``members.select_provider_backend`` with the member backend, the configured
    default and the crewmate pin); a KAS engine's version is the relay extract's. On Crew's own KAS bundle route the engine is unknown until it starts,
    so the session waits (``None``) rather than be judged by the relay. No ``initialize`` answer exists yet, so the version decides. ``None``
    when the configuration cannot be read (asked again on the next pass).
    """
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS

    try:
        from kiro_crew.config.loader import KiroCrewConfig
        from kiro_crew.crewmate_harness import crewmate_backend_pin
        from kiro_crew.members import select_provider_backend

        cfg = KiroCrewConfig.load()
        # The one backend-selection gate provider allocation uses, with its inputs.
        backend = select_provider_backend(
            session_key,
            cfg.agent.member_acp_backend,
            cfg.agent.acp_backend,
            crew_backend=crewmate_backend_pin(cfg, session_key),
            required_pick=None,
        )
    except Exception:  # noqa: BLE001 - an unreadable pin waits for the next pass
        return None
    version = ""
    if backend == ACP_BACKEND_KAS:  # harness-ok: KAS engine version
        if getattr(cfg.agent, "kas_bundle", False):
            # Crew's own bundle runs: its engine is known only once it starts, so
            # wait for that rather than judge it by the relay's version.
            return None
        from kiro_crew.agent_sdk.kas_engine import relay_engine_version

        version = relay_engine_version()
    got = harness_mcp_events(backend, version)
    return HarnessEvents(got.native, f"{got.why} (no harness running yet)")


@dataclass(frozen=True)
class ServerEvents:
    events: bool
    names: tuple[str, ...]
    why: str
    at: float = 0.0


def entry_key(entry: dict[str, Any]) -> str:
    """The cache key of one kit server entry: its whole launch, values included."""
    raw = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def advertises_events(capabilities: object) -> bool:
    """SEP-3415: ``capabilities.extensions[<events>]`` is a JSON object."""
    ext = capabilities.get("extensions") if isinstance(capabilities, dict) else None
    return isinstance(ext, dict) and isinstance(ext.get(EVENTS_EXTENSION), dict)


#: Process-wide on purpose: one gateway, one answer per server entry.
_CACHE: dict[str, ServerEvents] = {}


def reset_cache() -> None:
    _CACHE.clear()


async def probe_server_events(
    name: str,
    entry: dict[str, Any],
    *,
    cwd: str | None = None,
    client: type[McpStdioClient] = McpStdioClient,
) -> ServerEvents:
    """Whether kit server *name* (*entry*, run in *cwd*) offers MCP events, cached per
    entry and directory."""
    key = entry_key({"entry": entry, "cwd": cwd})
    held = _CACHE.get(key)
    if held is not None and (held.events or held.names or not held.at):
        return held
    if held is not None and time.monotonic() - held.at < PROBE_FAILURE_TTL_SECS:
        return held
    if not isinstance(entry.get("command"), str):
        # shortcut: a url entry is not probed; reuse McpHttpClient for it when one needs it.
        found = ServerEvents(False, (), "not a stdio server")
    else:
        try:
            async with client(entry, cwd=cwd) as conn:
                if not advertises_events(conn.capabilities):
                    found = ServerEvents(False, (), "no events extension")
                else:
                    listed = await conn.request("events/list", {})
                    names = tuple(
                        str(e["name"])
                        for e in listed.get("events") or []
                        if isinstance(e, dict) and isinstance(e.get("name"), str)
                    )
                    era = "server/discover" if conn.modern else "initialize"
                    found = ServerEvents(True, names, f"events in {era}")
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the pass
            # Recorded as a failed probe, so the entry is retried after the TTL, not
            # on every pass, and the other servers' shims still start and stop.
            found = ServerEvents(
                False, (), f"probe failed ({type(exc).__name__})", at=time.monotonic()
            )
    _CACHE[key] = found
    logger.info(
        "auto events: server %r: %s%s",
        name,
        found.why,
        f", events {list(found.names)}" if found.names else "",
    )
    return found


def wants_shim(preview: bool, harness: HarnessEvents, server: ServerEvents) -> bool:
    """The decision table: a shim runs only with the preview on, a harness without
    MCP events, and a server that has them."""
    return preview and not harness.native and server.events
