"""Background compaction for KAS dashboard chats (``rfc-background-compaction.md``).

Behind the ``background_compaction`` Feature Preview (``background_compaction_scope``),
a KAS dashboard chat that is not a cron chat is compacted in two steps, neither of
which stops a turn:

1. At a turn end whose reading is at or over the start line, the summary is written
   on the background session (``run_bg_oneliner``) on the chat's own model, while the
   chat keeps working. It covers the transcript up to that moment (the snapshot).
2. At a later turn start, before the turn claims its session, whose reading is at or
   over the switch line, the chat's KAS conversation ends through the context cap's
   discard-and-seed path, and the session the turn starts is seeded with the summary
   plus every transcript row written after the snapshot. This runs on a warm cache
   too, and only ever between two turns.

The switch line is the chat's autocompact setting held at or under KAS's own 80%; the
start line is ten points below it. A summary whose session was replaced, or whose
session KAS compacted on its own meanwhile, is dropped: KAS's own summary then bounds
the chat as before. Crew's own threshold compaction does not run on these chats
(``session_compaction._gate_rung``). Everything is in memory: a restart drops a
summary in flight, and the chat carries on as before.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kiro_crew.dashboard.chat_runner import (
        DashboardState,
        _ChatSlot,
        logger,
        subagents_attached_async,
    )
    from kiro_crew.dashboard.chat_turn.context_cap import (
        _context_cap_discard,
        _context_cap_seed_head,
    )

#: The cold start's delta bound, in chars. The switch already held the delta to the
#: seed budget, and the cold start's rows are those less its own message, so this
#: only stops a runaway read; the delta is never cut to fit.
_BG_COMPACT_DELTA_BUILD_CHARS = 4_000_000
#: After a failed or refused summary, that session gets today's compaction back for
#: this long (``background_compaction_scope.fall_back``), so its threshold still acts.
BG_COMPACT_COOLDOWN_SECS = 600.0

#: Opens a switched session's replay: what the model needs to know about the switch.
BG_COMPACT_NOTE = (
    "[Context compacted: this chat moved to a new session between two turns, to keep "
    "its context small. Below is a summary Kiro Crew wrote of the conversation up to "
    "a point, then the messages since that point as text. Tool calls, their output "
    "and the older messages themselves are not in this context. To use an old tool "
    "result, re-read a file you need (it may have changed since), and for any other "
    "output call get_chat_session with this chat's session_key and that call's "
    "tool_call_id from the list below. Older messages: search_chat_history and "
    "get_chat_session.]"
)
BG_COMPACT_SUMMARY_OPEN = "[Summary of the earlier conversation, written by Kiro Crew]"
BG_COMPACT_SUMMARY_CLOSE = "[End of summary]"
BG_COMPACT_DELTA_OPEN = "[Messages since the summary]"


@dataclass
class _BgCompactSummary:
    """One chat's background summary, for the session it was started on."""

    sid: str
    #: Epoch seconds when the summary's input was read: rows stamped later are the delta.
    snapshot_at: float
    summary: str = ""
    ready: bool = False
    task: asyncio.Task | None = field(default=None, repr=False)
    #: For the attempt's log line: when it started (monotonic), the reading then in
    #: percent and tokens, and how long the summary took once it finished.
    started_mono: float = 0.0
    pct_start: float = 0.0
    tokens_start: int | None = None
    summary_secs: float | None = None
    #: The provider's own session id, which the fallback is keyed on.
    acp_sid: str = ""


@dataclass
class _BgCompactSeed:
    """A switch's seed, waiting for the cold start that carries it."""

    summary: str
    snapshot_at: float
    #: A replay was built from it. Spent once a provider is known to hold it, so a cold
    #: start that fails first is rebuilt from the same seed.
    seeded: bool = False


#: Session key -> the summary being written or ready for that chat's live session.
_BG_COMPACT_SUMMARIES: dict[str, _BgCompactSummary] = {}
#: Session key -> the seed the next cold start carries.
_BG_COMPACT_SEEDS: dict[str, _BgCompactSeed] = {}
#: Session key -> (summary, snapshot) that seeded the chat's session. The next summary
#: reads it ahead of the rows after that snapshot, so what it covered is not lost.
_BG_COMPACT_LAST_SUMMARY: dict[str, tuple[str, float]] = {}
#: Session key -> (sid, first reading) of the session a switch started; a new summary
#: needs the reading to grow ``GAP_PCT`` past it, so a high landing cannot
#: start one on every turn.
_BG_COMPACT_LANDINGS: dict[str, tuple[str, float]] = {}
#: Session key -> the log fields of an attempt that switched, logged once the new
#: session's first reading gives its tokens after.
_BG_COMPACT_SWITCHED: dict[str, dict[str, Any]] = {}

#: The attempt outcomes the log line names.
BG_COMPACT_SWITCHED = "switched"
BG_COMPACT_DROPPED_KAS_FIRST = "dropped_kas_compacted_first"
BG_COMPACT_FAILED = "failed"
BG_COMPACT_TIMEOUT = "timeout"


def _bg_compact_put(table: dict, key: str, value: Any) -> None:
    from kiro_crew.background_compaction_scope import MAX_KEYS

    table.pop(key, None)
    while len(table) >= MAX_KEYS:
        table.pop(next(iter(table)))
    table[key] = value


def _bg_compact_reading(provider: Any) -> float | None:
    """The provider's confirmed context reading in percent, or ``None`` when unknown."""
    from kiro_crew.session_parts.provider_probes import _context_pct_is_unknown

    if _context_pct_is_unknown(provider):
        return None
    pct = provider.context_usage_pct()
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct):
        return None
    return float(pct) if pct > 0 else None


def _bg_compact_setting(state: DashboardState, session_key: str) -> float:
    """The chat's effective autocompact setting: session, then agent, then global."""
    return float(state.sessions.effective_autocompact_pct(session_key))


def _bg_compact_lines(state: DashboardState, session_key: str) -> tuple[float, float]:
    from kiro_crew import background_compaction_scope

    return background_compaction_scope.lines(_bg_compact_setting(state, session_key))


def _bg_compact_tokens(pct: float | None, window: int | None) -> int | None:
    if pct is None or not window:
        return None
    return int(pct * window / 100)


def _log_background_attempt(session_key: str, outcome: str, **fields: Any) -> None:
    """One structured line per attempt: its outcome, the summary's duration, the
    readings at start and at switch, and the tokens before and after."""
    record: dict[str, Any] = {"session_key": session_key, "outcome": outcome}
    for name in (
        "summary_secs",
        "pct_start",
        "pct_switch",
        "tokens_before",
        "tokens_after",
    ):
        value = fields.get(name)
        record[name] = round(value, 1) if isinstance(value, float) else value
    logger.info("Background compaction attempt: %s", json.dumps(record, sort_keys=True))


def _attempt_fields(record: _BgCompactSummary) -> dict[str, Any]:
    return {
        "summary_secs": record.summary_secs,
        "pct_start": record.pct_start,
        "tokens_before": record.tokens_start,
    }


def _drop_background_summary(session_key: str, why: str) -> None:
    """Forget *session_key*'s summary; a summary still being written finishes unused.

    *why* is the outcome slug the attempt's log line names after ``dropped_``.
    """
    record = _BG_COMPACT_SUMMARIES.pop(session_key, None)
    if record is not None:
        _log_background_attempt(session_key, f"dropped_{why}", **_attempt_fields(record))


def _land_background_switch(session_key: str, pct: float | None, window: int | None) -> None:
    """The first reading of a switched session: log its attempt with the tokens after."""
    fields = _BG_COMPACT_SWITCHED.pop(session_key, None)
    if fields is not None:
        _log_background_attempt(
            session_key,
            BG_COMPACT_SWITCHED,
            **fields,
            tokens_after=_bg_compact_tokens(pct, window),
        )


def _start_background_summary(
    state: DashboardState, slot: _ChatSlot, session_key: str, client: Any
) -> str:
    """At a turn end, start the chat's background summary when its reading is past the start line.

    Returns what it decided; logs a line only when it starts one. Never raises.
    """
    try:
        return _bg_compact_start(state, slot, session_key, client)
    except Exception:
        logger.warning("Background compaction: %s: start failed", session_key, exc_info=True)
        return "error"


def _bg_compact_start(state: DashboardState, slot: _ChatSlot, session_key: str, client: Any) -> str:
    from kiro_crew import background_compaction_scope

    if not background_compaction_scope.applies(
        session_key, client, _bg_compact_setting(state, session_key)
    ):
        return "out_of_scope"
    pct = _bg_compact_reading(client)
    if pct is None:
        return "unknown_reading"
    from kiro_crew.context import window_for_provider_client  # circular: context -> chat

    window = window_for_provider_client(client)
    sid = state.sessions.mapped_sid(session_key)
    if not isinstance(sid, str) or not sid:
        return "no_session"
    landing = _BG_COMPACT_LANDINGS.get(session_key)
    if landing is not None and not landing[0]:
        # The first reading of the session a switch started.
        _land_background_switch(session_key, pct, window)
        landing = (sid, pct)
        _BG_COMPACT_LANDINGS[session_key] = landing
    elif landing is not None and landing[0] != sid:
        _BG_COMPACT_LANDINGS.pop(session_key, None)
        landing = None
    start, switch = _bg_compact_lines(state, session_key)
    if pct < start:
        return "below_start"
    if landing is not None and pct < landing[1] + background_compaction_scope.GAP_PCT:
        return "damped"
    record = _BG_COMPACT_SUMMARIES.get(session_key)
    if record is not None:
        if record.sid == sid:
            return "summary_pending" if not record.ready else "summary_ready"
        _drop_background_summary(session_key, "session_changed")
    model = str(getattr(client, "served_model", "") or "").strip()
    if not model:
        # The summary runs on the chat's own model, so with that unknown it is not written.
        return "unknown_model"
    record = _BgCompactSummary(
        sid=sid,
        snapshot_at=time.time(),
        started_mono=time.monotonic(),
        pct_start=pct,
        tokens_start=_bg_compact_tokens(pct, window),
        acp_sid=str(getattr(client, "session_id", "") or ""),
    )
    _bg_compact_put(_BG_COMPACT_SUMMARIES, session_key, record)
    record.task = asyncio.create_task(
        _bg_compact_write(
            state,
            session_key,
            record,
            pending=list(slot.messages),
            model=model,
            window=window,
            max_chars=background_compaction_scope.seed_budget_chars(switch, window) // 2,
        )
    )
    logger.info(
        "Background compaction: %s: summary started at %.0f%% (start %.0f%%, model %s)",
        session_key,
        pct,
        start,
        model,
    )
    return "started"


async def _bg_compact_write(
    state: DashboardState,
    session_key: str,
    record: _BgCompactSummary,
    *,
    pending: list[dict],
    model: str,
    window: int | None,
    max_chars: int,
) -> None:
    """Write *record*'s summary on the background session; a failure drops it and cools down.

    *max_chars* is half the seed budget, so the summary leaves the other half to the
    rows written after its snapshot.
    """
    from kiro_crew import background_compaction_scope
    from kiro_crew.dashboard.background_compaction_summary import (
        SummaryInputTooLarge,
        write_summary,
    )

    started = time.monotonic()
    previous, previous_at = _BG_COMPACT_LAST_SUMMARY.get(session_key, ("", None))
    try:
        summary = await write_summary(
            state.sessions,
            getattr(state, "conversation_log", None),
            session_key,
            pending=pending,
            model=model,
            window=window,
            previous=previous,
            previous_at=previous_at,
            max_chars=max_chars,
        )
    except asyncio.CancelledError:
        if _BG_COMPACT_SUMMARIES.get(session_key) is record:
            _BG_COMPACT_SUMMARIES.pop(session_key, None)
        raise
    except SummaryInputTooLarge:
        # No summary can cover every row, so this session keeps today's compaction.
        if _BG_COMPACT_SUMMARIES.get(session_key) is record:
            _BG_COMPACT_SUMMARIES.pop(session_key, None)
        background_compaction_scope.fall_back(session_key, record.acp_sid)
        _log_background_attempt(session_key, "dropped_input_too_large", **_attempt_fields(record))
        return
    except Exception as exc:
        if _BG_COMPACT_SUMMARIES.get(session_key) is record:
            _BG_COMPACT_SUMMARIES.pop(session_key, None)
        record.summary_secs = time.monotonic() - started
        _log_background_attempt(
            session_key,
            BG_COMPACT_TIMEOUT if isinstance(exc, asyncio.TimeoutError) else BG_COMPACT_FAILED,
            **_attempt_fields(record),
        )
        background_compaction_scope.fall_back(
            session_key, record.acp_sid, secs=BG_COMPACT_COOLDOWN_SECS
        )
        logger.warning(
            "Background compaction: %s: summary failed after %.0f s (%s); "
            "compaction stays as before",
            session_key,
            time.monotonic() - started,
            type(exc).__name__,
        )
        return
    if _BG_COMPACT_SUMMARIES.get(session_key) is not record:
        logger.info(
            "Background compaction: %s: summary finished after it was dropped; unused",
            session_key,
        )
        return
    record.summary, record.ready = summary, True
    record.summary_secs = time.monotonic() - started
    logger.info(
        "Background compaction: %s: summary ready after %.0f s (%d chars)",
        session_key,
        time.monotonic() - started,
        len(summary),
    )


def _bg_compact_delta(
    conversation_log: Any,
    session_key: str,
    *,
    after: float,
    pending: list[dict],
    current: dict | None = None,
    exclude: list[dict] | None = None,
    max_chars: int = _BG_COMPACT_DELTA_BUILD_CHARS,
) -> str | None:
    """Every transcript row stamped after *after*, whole; ``None`` over *max_chars*."""
    from kiro_crew.context import build_session_delta  # circular: context -> chat

    return build_session_delta(
        conversation_log,
        session_key,
        after=after,
        pending_messages=pending,
        current_message=current,
        exclude_messages=exclude,
        max_chars=max_chars,
    )


async def _switch_background_compaction(
    state: DashboardState, slot: _ChatSlot, session_key: str, *, is_slash: bool
) -> str:
    """At a turn start, switch the chat to a session seeded with its ready summary.

    Runs before the turn claims its session, after the context cap. Returns what it
    decided, logging one line when the chat has a summary. Never raises: a failure
    costs the switch, never the turn.
    """
    _settle_background_seed(state, session_key)
    if session_key not in _BG_COMPACT_SUMMARIES:
        return "no_summary"
    try:
        result = await _bg_compact_switch(state, slot, session_key, is_slash=is_slash)
    except Exception:
        logger.warning(
            "Background compaction: %s: switch check failed; the turn keeps its session",
            session_key,
            exc_info=True,
        )
        return "error"
    logger.info("Background compaction: %s: %s", session_key, result)
    return result


async def _bg_compact_switch(
    state: DashboardState, slot: _ChatSlot, session_key: str, *, is_slash: bool
) -> str:
    from kiro_crew import background_compaction_scope
    from kiro_crew.context import window_for_provider_client  # circular: context -> chat
    from kiro_crew.dashboard.session_directive_apply import _slot_has_pending_interaction

    record = _BG_COMPACT_SUMMARIES[session_key]
    provider = state.sessions.get_provider(session_key)
    if provider is None:
        # The session is gone; its successor is not the one the summary covers.
        _drop_background_summary(session_key, "no_session")
        return "no_session"
    if not background_compaction_scope.applies(
        session_key, provider, _bg_compact_setting(state, session_key)
    ):
        _drop_background_summary(session_key, "out_of_scope")
        return "out_of_scope"
    if state.sessions.mapped_sid(session_key) != record.sid:
        _drop_background_summary(session_key, "session_changed")
        return "session_changed"
    if not record.ready:
        return "summary_pending"
    if is_slash:
        return "slash_command"
    pct = _bg_compact_reading(provider)
    if pct is None:
        return "unknown_reading"
    _start, switch = _bg_compact_lines(state, session_key)
    if pct < switch:
        return "below_switch"
    if slot._pending_discard_conversation_key:
        return "reset_queued"
    if _slot_has_pending_interaction(state, slot):
        return "interaction_pending"
    if await subagents_attached_async(state, slot, session_key, "background_compaction"):
        return "subagents_attached"
    # Measured with the turn's own message still in the window, so the seed the cold
    # start builds (which leaves it out) is never larger than what was measured.
    window = window_for_provider_client(provider)
    budget = background_compaction_scope.seed_budget_chars(switch, window)
    delta = await asyncio.to_thread(
        _bg_compact_delta,
        getattr(state, "conversation_log", None),
        session_key,
        after=record.snapshot_at,
        pending=list(slot.messages),
        max_chars=budget,
    )
    if delta is None:
        # The rows after the snapshot alone outgrow the seed: no summary can fit, so
        # this session leaves the background path and today's compaction runs on it.
        background_compaction_scope.fall_back(
            session_key, str(getattr(provider, "session_id", "") or "")
        )
        _drop_background_summary(session_key, "delta_too_large")
        return "fell_back"
    if len(delta) + len(record.summary) > budget:
        # A new summary starts at this turn's end, from the current row.
        _drop_background_summary(session_key, "seed_too_large")
        return "seed_too_large"
    if not await _context_cap_discard(state, slot, session_key):
        return "busy"
    _BG_COMPACT_SUMMARIES.pop(session_key, None)
    _bg_compact_put(
        _BG_COMPACT_SEEDS,
        session_key,
        _BgCompactSeed(summary=record.summary, snapshot_at=record.snapshot_at),
    )
    _bg_compact_put(_BG_COMPACT_LAST_SUMMARY, session_key, (record.summary, record.snapshot_at))
    _bg_compact_put(_BG_COMPACT_LANDINGS, session_key, ("", 0.0))
    _bg_compact_put(
        _BG_COMPACT_SWITCHED,
        session_key,
        {
            **_attempt_fields(record),
            "pct_switch": pct,
            "tokens_before": _bg_compact_tokens(pct, window),
        },
    )
    return "switched"


def _take_background_seed(session_key: str) -> _BgCompactSeed | None:
    """The seed this cold start's replay is built from, or ``None``."""
    seed = _BG_COMPACT_SEEDS.get(session_key)
    if seed is not None:
        seed.seeded = True
    return seed


def _spend_background_seed(session_key: str) -> None:
    """The turn that built a switch's seed delivered it: spend the seed."""
    seed = _BG_COMPACT_SEEDS.get(session_key)
    if seed is not None and seed.seeded:
        _BG_COMPACT_SEEDS.pop(session_key, None)


def _settle_background_seed(state: DashboardState, session_key: str) -> None:
    """Spend a seed once a live session is seen holding it: built, and not owed."""
    seed = _BG_COMPACT_SEEDS.get(session_key)
    if (
        seed is not None
        and seed.seeded
        and state.sessions.get_provider(session_key) is not None
        and state.sessions.first_turn_history_owed_pending(session_key) is not True
    ):
        _BG_COMPACT_SEEDS.pop(session_key, None)


def _drop_background_seed(session_key: str) -> None:
    """A reset or a ``/clear`` drops the seed, the summaries and the landing: nothing
    the forgotten turns produced may reach a later session."""
    _BG_COMPACT_SEEDS.pop(session_key, None)
    _BG_COMPACT_LAST_SUMMARY.pop(session_key, None)
    _BG_COMPACT_LANDINGS.pop(session_key, None)
    # A reset dropped the session the switch seeded before it read: no tokens after.
    _land_background_switch(session_key, None, None)
    _drop_background_summary(session_key, "conversation_reset")


async def _background_seed_replay(
    session_key: str, conversation_log: Any, seed: _BgCompactSeed, delta: str
) -> str:
    """The switched session's replay: the note, the snapshot and pointers, the summary, the delta."""
    head = await _context_cap_seed_head(session_key, conversation_log, note=BG_COMPACT_NOTE)
    text = head + BG_COMPACT_SUMMARY_OPEN + "\n" + seed.summary + "\n" + BG_COMPACT_SUMMARY_CLOSE
    if delta:
        text += "\n\n" + BG_COMPACT_DELTA_OPEN + "\n" + delta
    return text
