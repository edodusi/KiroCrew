"""Background compaction for KAS dashboard chats (``rfc-background-compaction.md``).

The owner's decisions in section 7 each have a test here: the preview off changes
nothing; a cron chat is never covered; the switch runs on a warm cache, and only at a
turn start, never while a turn holds the session; a session KAS compacted on its own
drops the summary; the lines follow the autocompact setting held at 80%; Crew's own
threshold compaction stays off on a covered chat; a context-cap chat keeps its cap.
The checks run through ``chat_runner``'s names on a real slot and dashboard state,
against a session manager that answers like one live KAS session.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from chat_runner_coverage_helpers import _slot, _state
from member_essential_context_helpers import env  # noqa: F401  (fixture)

from kiro_crew import background_compaction_scope as scope
from kiro_crew.dashboard import chat_runner

KEY = "dashboard:chat-bgc"
SLOT = "chat-bgc"
SUMMARY = "Goal: ship the feature. Decided: keep the cap."


@pytest.fixture(autouse=True)
def _clean_tables():
    tables = [
        chat_runner._BG_COMPACT_SUMMARIES,
        chat_runner._BG_COMPACT_SEEDS,
        chat_runner._BG_COMPACT_LAST_SUMMARY,
        chat_runner._BG_COMPACT_LANDINGS,
        chat_runner._BG_COMPACT_SWITCHED,
        chat_runner._CONTEXT_CAP_TRIMS,
    ]
    for table in tables:
        table.clear()
    yield
    for table in tables:
        table.clear()


@pytest.fixture
def preview(monkeypatch) -> dict[str, bool]:
    """The ``background_compaction`` preview, on unless a test turns it off."""
    flag = {"on": True}
    monkeypatch.setattr(scope, "preview_on", lambda cfg=None: flag["on"])
    return flag


@pytest.fixture
def bg_calls(monkeypatch) -> list[dict[str, Any]]:
    """Stand in for ``run_bg_oneliner``: records each call and answers ``SUMMARY``."""
    from kiro_crew import llm_helpers

    calls: list[dict[str, Any]] = []

    async def _run(sessions, prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        if kwargs.get("model") == "raise":
            raise RuntimeError("background session refused")
        return SUMMARY

    monkeypatch.setattr(llm_helpers, "run_bg_oneliner", _run)
    return calls


class _Provider:
    harness_managed_compaction_backend: Any = "kas"
    served_model = "claude-opus-5.5"

    def __init__(self, pct: float, *, window: int = 1_000_000) -> None:
        self.pct = pct
        self.window = window
        self.session_id = "acp-1"

    def context_usage_pct(self) -> float:
        return self.pct

    def context_usage_unknown(self) -> bool:
        return False

    def context_window_tokens(self) -> int:
        return self.window


class _Sessions:
    """The session-manager calls background compaction makes, for one live session."""

    def __init__(self, pct: float, *, autocompact: float = 90.0, sid: str = "sid-1") -> None:
        self.provider: _Provider | None = _Provider(pct)
        self.sid = sid
        self.autocompact = autocompact
        self.busy = False
        self.history_owed = False
        self.suppressed = False
        self.discards: list[tuple[str, bool, bool]] = []

    def get_provider(self, key: str) -> _Provider | None:
        return self.provider if key == KEY else None

    def mapped_sid(self, key: str) -> str:
        return self.sid

    def effective_autocompact_pct(self, key: str) -> float:
        return self.autocompact

    def first_turn_history_owed_pending(self, key: str) -> bool:
        return self.history_owed

    def consume_replay_suppression(self, key: str) -> bool:
        suppressed, self.suppressed = self.suppressed, False
        return suppressed

    def consume_first_turn_history_owed(self, key: str) -> bool:
        owed, self.history_owed = self.history_owed, False
        return owed

    def restoring_start_in_flight(self, key: str) -> bool:
        return False

    async def discard_conversation(
        self, key: str, *, replay=True, skip_if_busy=False, refuse_if=None, **_
    ) -> bool:
        self.discards.append((key, replay, skip_if_busy))
        if skip_if_busy and self.busy:
            return False
        self.provider, self.sid = None, ""
        return True


def _chat(tmp_path, sessions: _Sessions, *, agent: str = "kirocrew") -> tuple[Any, Any]:
    state, slot = _state(tmp_path), _slot(SLOT)
    state.sessions = sessions
    slot.agent = agent
    slot.append("user", "the opening request", "msg u-0")
    slot.messages[-1]["ts"] = "2026-12-17T00:00:00+00:00"
    return state, slot


async def _start(state, slot, sessions) -> str:
    """A turn end: start the summary, and let it finish."""
    result = chat_runner._start_background_summary(state, slot, KEY, sessions.provider)
    record = chat_runner._BG_COMPACT_SUMMARIES.get(KEY)
    if record is not None and record.task is not None:
        await record.task
    return result


async def _switch(state, slot, *, is_slash: bool = False) -> str:
    return await chat_runner._switch_background_compaction(state, slot, KEY, is_slash=is_slash)


async def _replay(state, slot) -> str:
    return await chat_runner._session_replay_history(
        state,
        SimpleNamespace(conversation_log=state.conversation_log),
        slot,
        _Provider(10.0),
        KEY,
        _context_is_new=True,
        _provider_has_history=False,
        _current_replay_message=None,
    )


# ── the lines (decision 4) ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("setting", "lines"),
    [(50.0, (40.0, 50.0)), (70.0, (60.0, 70.0)), (80.0, (70.0, 80.0)), (85.0, (70.0, 80.0))],
)
def test_the_switch_line_is_the_setting_held_at_80_and_the_start_10_below(setting, lines):
    assert scope.lines(setting) == lines


@pytest.mark.parametrize(("setting", "covered"), [(49.0, False), (50.0, True), (70.0, True)])
@pytest.mark.asyncio
async def test_a_setting_under_50_keeps_todays_compaction(
    tmp_path, preview, bg_calls, setting, covered
):
    sessions = _Sessions(setting, autocompact=setting)
    state, slot = _chat(tmp_path, sessions)

    result = await _start(state, slot, sessions)

    assert result == ("started" if covered else "out_of_scope")
    assert scope.applies(KEY, sessions.provider, setting) is covered


@pytest.mark.parametrize(
    ("window", "covered"), [(200_000, False), (399_999, False), (400_000, True), (1_000_000, True)]
)
@pytest.mark.asyncio
async def test_a_window_under_400k_keeps_todays_compaction(
    tmp_path, preview, bg_calls, window, covered
):
    sessions = _Sessions(75.0, autocompact=70.0)
    sessions.provider.window = window
    state, slot = _chat(tmp_path, sessions)

    assert await _start(state, slot, sessions) == ("started" if covered else "out_of_scope")


def test_an_unknown_window_keeps_todays_compaction(preview):
    provider = _Provider(75.0, window=0)
    provider.served_model = "a-model-no-registry-knows"
    assert scope.window_in_scope(provider) is False
    assert scope.applies(KEY, provider, 70.0) is False


@pytest.mark.asyncio
async def test_a_summary_starts_at_a_turn_end_past_the_start_line(tmp_path, preview, bg_calls):
    sessions = _Sessions(69.9, autocompact=90.0)
    state, slot = _chat(tmp_path, sessions)
    slot.append("user", "hello there", "msg u-1")
    assert await _start(state, slot, sessions) == "below_start"
    assert bg_calls == []

    sessions.provider.pct = 70.0
    assert await _start(state, slot, sessions) == "started"

    record = chat_runner._BG_COMPACT_SUMMARIES[KEY]
    assert record.ready and record.summary == SUMMARY and record.sid == "sid-1"
    (call,) = bg_calls
    # Decision 2: the chat's own model, as a hard requirement, charged to the chat.
    assert call["model"] == "claude-opus-5.5" and call["strict_model"] is True
    assert call["crew_log_session_key"] == KEY and call["crew_log_kind"] == "summary"
    assert "hello there" in call["prompt"]
    # One summary per session: the next turn end does not start another.
    assert await _start(state, slot, sessions) == "summary_ready"
    assert len(bg_calls) == 1


# ── preview off, cron, other harnesses (decision 3) ─────────────────────────


@pytest.mark.asyncio
async def test_with_the_preview_off_nothing_starts_or_switches(tmp_path, preview, bg_calls):
    preview["on"] = False
    sessions = _Sessions(79.0)
    state, slot = _chat(tmp_path, sessions)

    assert await _start(state, slot, sessions) == "out_of_scope"
    assert await _switch(state, slot) == "no_summary"
    assert bg_calls == [] and sessions.discards == []


def test_a_cron_chat_and_a_channel_key_are_never_covered():
    assert scope.key_in_scope(KEY)
    assert not scope.key_in_scope("cron:job-1")
    assert not scope.key_in_scope("slack:123.456")
    assert not scope.key_in_scope("dashboard:cron:job-1")
    assert not scope.key_in_scope("dashboard:cron-job-1")


@pytest.mark.asyncio
async def test_a_cron_chat_never_starts_a_summary(tmp_path, preview, bg_calls):
    sessions = _Sessions(79.0)
    state, slot = _chat(tmp_path, sessions)
    result = chat_runner._start_background_summary(state, slot, "cron:job-1", sessions.provider)
    assert result == "out_of_scope" and bg_calls == []


@pytest.mark.asyncio
async def test_a_non_kas_chat_never_starts_a_summary(tmp_path, preview, bg_calls):
    sessions = _Sessions(79.0)
    sessions.provider.harness_managed_compaction_backend = "claude"
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "out_of_scope" and bg_calls == []


# ── the switch (decision 1) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_warm_chat_past_the_switch_line_switches_at_a_turn_start(
    tmp_path, preview, bg_calls
):
    sessions = _Sessions(72.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot) == "below_switch"
    assert sessions.discards == []

    # The previous turn ended a moment ago: the cache is warm, and the switch runs.
    sessions.provider.pct = 80.0
    assert await _switch(state, slot) == "switched"

    assert sessions.discards == [(KEY, True, True)]
    assert KEY not in chat_runner._BG_COMPACT_SUMMARIES
    assert chat_runner._BG_COMPACT_SEEDS[KEY].summary == SUMMARY


@pytest.mark.asyncio
async def test_no_switch_while_a_turn_holds_the_session(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    sessions.busy = True

    assert await _switch(state, slot) == "busy"

    assert sessions.provider is not None
    assert chat_runner._BG_COMPACT_SUMMARIES[KEY].ready
    assert KEY not in chat_runner._BG_COMPACT_SEEDS


@pytest.mark.asyncio
async def test_a_summary_still_being_written_does_not_switch(tmp_path, preview, monkeypatch):
    from kiro_crew import llm_helpers

    gate = asyncio.Event()

    async def _slow(sessions, prompt, **kwargs):
        await gate.wait()
        return SUMMARY

    monkeypatch.setattr(llm_helpers, "run_bg_oneliner", _slow)
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert chat_runner._start_background_summary(state, slot, KEY, sessions.provider) == "started"

    assert await _switch(state, slot) == "summary_pending"
    assert sessions.discards == []
    gate.set()
    await chat_runner._BG_COMPACT_SUMMARIES[KEY].task
    assert await _switch(state, slot) == "switched"


@pytest.mark.parametrize(
    ("arrange", "hold"),
    [
        (lambda s, slot: setattr(slot, "_pending_discard_conversation_key", KEY), "reset_queued"),
        (
            lambda s, slot: setattr(slot, "_question_pending", {"q-1": object()}),
            "interaction_pending",
        ),
    ],
    ids=["reset_queued", "question_pending"],
)
@pytest.mark.asyncio
async def test_a_hold_keeps_the_session(tmp_path, preview, bg_calls, arrange, hold):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    arrange(sessions, slot)
    assert await _switch(state, slot) == hold
    assert sessions.discards == []


@pytest.mark.asyncio
async def test_a_slash_command_never_switches(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot, is_slash=True) == "slash_command"
    assert sessions.discards == []


# ── dropping the summary ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_session_kas_compacted_on_its_own_drops_the_summary(tmp_path, preview, bg_calls):
    """KAS's ``summarization_completed`` mid-turn: the summary covers a history gone."""
    from kiro_crew.acp.types import EVENT_COMPACTION_STATUS, AcpEvent

    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    turn = MagicMock()
    turn.state, turn.slot, turn.session_key = state, slot, KEY
    turn.client = sessions.provider
    turn.assistant_text = ""
    turn._deferred_cut_text = ""

    await chat_runner._on_compaction_status(
        turn, AcpEvent(kind=EVENT_COMPACTION_STATUS, text="completed", title="KAS summary")
    )

    assert KEY not in chat_runner._BG_COMPACT_SUMMARIES
    assert await _switch(state, slot) == "no_summary"
    assert sessions.discards == []


@pytest.mark.asyncio
async def test_a_replaced_session_drops_the_summary(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    sessions.sid = "sid-2"

    assert await _switch(state, slot) == "session_changed"
    assert KEY not in chat_runner._BG_COMPACT_SUMMARIES and sessions.discards == []


@pytest.mark.asyncio
async def test_a_failed_summary_gives_the_session_todays_compaction_for_the_cooldown(
    tmp_path, preview, bg_calls
):
    sessions = _Sessions(80.0)
    sessions.provider.served_model = "raise"
    state, slot = _chat(tmp_path, sessions)

    assert await _start(state, slot, sessions) == "started"

    assert KEY not in chat_runner._BG_COMPACT_SUMMARIES
    # Crew's threshold gate opens again for this session, and no summary starts.
    assert scope.applies(KEY, sessions.provider, 90.0) is False
    assert await _start(state, slot, sessions) == "out_of_scope"
    assert len(bg_calls) == 1


@pytest.mark.asyncio
async def test_the_cooldown_ends(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    sessions.provider.served_model = "raise"
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    sid, until = scope._FALLBACK[KEY]
    assert until is not None

    # Its deadline passed: the session is covered again.
    scope._FALLBACK[KEY] = (sid, 0.0)
    assert scope.applies(KEY, sessions.provider, 90.0) is True


# ── the seed ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_switched_session_gets_the_summary_and_only_the_rows_after_it(
    tmp_path, preview, bg_calls, monkeypatch
):
    from kiro_crew import session_ledger

    monkeypatch.setattr(session_ledger, "render_snapshot", lambda key: "")
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    slot.messages.clear()
    slot.append("user", "old question", "msg u-1")
    slot.append("assistant", "old answer", "msg a-1")
    for row in slot.messages:
        row["ts"] = "2026-12-17T00:00:00+00:00"
    assert await _start(state, slot, sessions) == "started"
    slot.append("user", "new question", "msg u-2")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"
    assert await _switch(state, slot) == "switched"

    seed = await _replay(state, slot)

    assert seed.startswith(chat_runner.BG_COMPACT_NOTE)
    assert SUMMARY in seed
    assert "new question" in seed
    assert "old question" not in seed and "old answer" not in seed
    # A fresh cold start carries the full start; the switch arms no re-injection.
    assert "[REINJECTED AFTER COMPACTION" not in seed
    # The seed is kept until a first turn delivers it, then spent.
    assert chat_runner._BG_COMPACT_SEEDS[KEY].seeded
    chat_runner._spend_background_seed(KEY)
    assert KEY not in chat_runner._BG_COMPACT_SEEDS
    assert not (await _replay(state, slot)).startswith(chat_runner.BG_COMPACT_NOTE)


def _seed_budget(monkeypatch, chars: int, switch: float = 80.0) -> None:
    """Make the seed budget *chars* for a 1M window at *switch*."""
    ratio = (chars + 0.5) / (1_000_000 * switch / 100 * 0.5)
    monkeypatch.setattr(scope, "SEED_CHARS_PER_TOKEN", ratio)
    assert scope.seed_budget_chars(switch, 1_000_000) == chars


def test_the_seed_budget_is_half_the_switch_line():
    # 80% of 1M is 800K tokens; half is 400K tokens at 1.6 chars each.
    assert scope.seed_budget_chars(80.0, 1_000_000) == 640_000
    assert scope.seed_budget_chars(80.0, None) == 0


@pytest.mark.asyncio
async def test_a_delta_alone_over_the_seed_cap_falls_back_to_todays_compaction(
    tmp_path, preview, bg_calls, monkeypatch
):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    _seed_budget(monkeypatch, 100)
    slot.append("user", "y" * 500, "msg u-2")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"

    assert await _switch(state, slot) == "fell_back"

    assert sessions.discards == [] and KEY not in chat_runner._BG_COMPACT_SUMMARIES
    # This session is back on today's path: no new summary, and the gate lets Crew
    # compact it again.
    assert scope.applies(KEY, sessions.provider, 90.0) is False
    assert await _start(state, slot, sessions) == "out_of_scope"
    # A new session on the chat is covered again.
    sessions.provider.session_id = "acp-2"
    assert scope.applies(KEY, sessions.provider, 90.0) is True


@pytest.mark.asyncio
async def test_a_summary_plus_delta_over_the_seed_cap_drops_the_summary(
    tmp_path, preview, bg_calls, monkeypatch
):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    slot.append("user", "y" * 40, "msg u-2")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"
    _seed_budget(monkeypatch, 60)

    assert await _switch(state, slot) == "seed_too_large"

    assert sessions.discards == [] and KEY not in chat_runner._BG_COMPACT_SUMMARIES
    assert scope.applies(KEY, sessions.provider, 90.0) is True


@pytest.mark.asyncio
async def test_the_summary_is_asked_to_fit_half_the_seed(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    (call,) = bg_calls
    assert "under 320000 characters" in call["prompt"]
    assert call["max_output_bytes"] == 3 * 320_000


@pytest.mark.asyncio
async def test_a_low_setting_does_not_compact_every_turn(tmp_path, preview, bg_calls):
    """At 50%, a switch that lands at 45% (over the 40% start line) starts no new
    summary until the reading grows 10 points past its landing."""
    sessions = _Sessions(50.0, autocompact=50.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot) == "switched"
    chat_runner._spend_background_seed(KEY)
    sessions.provider, sessions.sid = _Provider(45.0), "sid-2"

    results = []
    for pct in (45.0, 48.0, 51.0, 54.9):
        sessions.provider.pct = pct
        results.append(await _start(state, slot, sessions))
        results.append(await _switch(state, slot))
    assert results == ["damped", "no_summary"] * 4
    assert len(bg_calls) == 1

    sessions.provider.pct = 55.0
    assert await _start(state, slot, sessions) == "started"
    assert len(bg_calls) == 2
    # One attempt at a time: a second turn end starts none while it is held.
    assert await _start(state, slot, sessions) == "summary_ready"
    assert len(bg_calls) == 2


@pytest.mark.asyncio
async def test_the_next_summary_reads_the_one_that_seeded_the_session(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    slot.append("user", "first", "msg u-1")
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot) == "switched"
    chat_runner._spend_background_seed(KEY)

    # The new session lands low, then grows past the start line.
    sessions.provider, sessions.sid = _Provider(15.0), "sid-2"
    assert await _start(state, slot, sessions) == "below_start"
    sessions.provider.pct = 71.0
    assert await _start(state, slot, sessions) == "started"

    assert SUMMARY in bg_calls[-1]["prompt"]


# ── Crew's own threshold compaction (decision 4) ────────────────────────────


def _coordinator(explicit: bool):
    from kiro_crew.session_compaction import CompactionCoordinator

    co = CompactionCoordinator.__new__(CompactionCoordinator)
    co._owner = SimpleNamespace(
        _fold_key=lambda key: key,
        _sessions={},
        _cfg=SimpleNamespace(session=SimpleNamespace(autocompact_pct=50.0)),
    )
    co._deps = SimpleNamespace(
        is_cc_managed=lambda provider: False,
        logger=MagicMock(),
        context_pct_is_unknown=lambda provider: False,
        agent_autocompact_pct=lambda session: None,
    )
    co.state = SimpleNamespace(
        pct_overrides={KEY: 50.0, "cron:job-1": 50.0} if explicit else {},
        compacting=set(),
        # Tables of deadlines, empty: no cooldown or backoff is armed.
        **{"cooldown_until": {}, "timeout_backoff": {}},
    )
    return co


class _KasProvider(_Provider):
    harness_compact_verb_advertised = True
    compaction_unmanaged_backend = None


@pytest.mark.parametrize("on", [True, False])
def test_crews_threshold_compaction_stays_off_on_a_covered_chat(preview, on, monkeypatch):
    from kiro_crew import session_compaction

    monkeypatch.setattr(session_compaction, "_compact_unsupported_backend", lambda p: None)
    preview["on"] = on
    co = _coordinator(explicit=True)
    provider = _KasProvider(60.0)

    rung = co._gate_rung(KEY, provider, 60.0, log=True)

    assert rung == ("background_compaction" if on else None)
    # A cron chat keeps Crew's threshold compaction either way.
    assert co._gate_rung("cron:job-1", provider, 60.0, log=True) is None


# ── context-cap chats (decision 3) ──────────────────────────────────────────


@pytest.mark.parametrize(("capped", "checked"), [("out_of_scope", True), ("trimmed", False)])
@pytest.mark.asyncio
async def test_a_turn_start_checks_the_switch_before_its_claim_unless_the_cap_trimmed(
    monkeypatch, capped, checked
):
    """The cap runs first; a chat it just trimmed has no session left to switch."""
    from turn_harness import TurnScript, run_turn

    from kiro_crew.acp.types import (
        EVENT_COMPLETE,
        EVENT_TEXT_CHUNK,
        STOP_REASON_END_TURN,
        AcpEvent,
    )

    seen: list[tuple[str, int]] = []

    async def _cap(state, slot, session_key, cfg, *, is_slash, kiro_agent=None):
        return capped

    async def _bg(state, slot, session_key, *, is_slash):
        seen.append((session_key, state.sessions.get_or_create.call_count))
        return "no_summary"

    monkeypatch.setattr(chat_runner, "_cap_conductor_context", _cap)
    monkeypatch.setattr(chat_runner, "_switch_background_compaction", _bg)
    ended: list[str] = []
    monkeypatch.setattr(
        chat_runner,
        "_start_background_summary",
        lambda state, slot, session_key, client: ended.append(session_key) or "out_of_scope",
    )

    record = await run_turn(
        TurnScript(
            events=[
                AcpEvent(kind=EVENT_TEXT_CHUNK, text="the reply"),
                AcpEvent(kind=EVENT_COMPLETE, stop_reason=STOP_REASON_END_TURN),
            ]
        )
    )

    assert seen == ([("dashboard:chat-1", 0)] if checked else [])
    # The turn end is where a summary starts.
    assert ended == ["dashboard:chat-1"]
    assert record.stop_reason == STOP_REASON_END_TURN


@pytest.mark.asyncio
async def test_a_conductors_cold_trim_still_runs_with_the_preview_on(tmp_path, preview):
    from test_conductor_context_cap import _cfg
    from test_conductor_context_cap import _Provider as _CapProvider
    from test_conductor_context_cap import _Sessions as _CapSessions

    # The stand-in's default clock reads the previous turn an hour ago: a cold cache.
    sessions = _CapSessions(_CapProvider(412_000))
    state, slot = _state(tmp_path), _slot("member-kirocrew-conductor")
    state.sessions = sessions
    slot.agent = "kirocrew-conductor"

    result = await chat_runner._cap_conductor_context(
        state, slot, "dashboard:member-kirocrew-conductor", _cfg(), is_slash=False
    )
    assert result == "trimmed"


# ── the attempt log line ────────────────────────────────────────────────────


def _attempts(caplog) -> list[dict[str, Any]]:
    import json

    prefix = "Background compaction attempt: "
    return [
        json.loads(r.getMessage()[len(prefix) :])
        for r in caplog.records
        if r.getMessage().startswith(prefix)
    ]


@pytest.mark.asyncio
async def test_a_switched_attempt_logs_one_line_with_tokens_before_and_after(
    tmp_path, preview, bg_calls, caplog
):
    caplog.set_level("INFO")
    sessions = _Sessions(72.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    sessions.provider.pct = 81.0
    assert await _switch(state, slot) == "switched"
    assert _attempts(caplog) == []

    # The new session's first turn end gives the tokens after.
    sessions.provider, sessions.sid = _Provider(12.0), "sid-2"
    assert await _start(state, slot, sessions) == "below_start"

    (line,) = _attempts(caplog)
    assert line["outcome"] == "switched"
    assert line["pct_start"] == 72.0 and line["pct_switch"] == 81.0
    assert line["tokens_before"] == 810_000 and line["tokens_after"] == 120_000
    assert isinstance(line["summary_secs"], float)


@pytest.mark.asyncio
async def test_a_kas_compaction_first_logs_its_outcome(tmp_path, preview, bg_calls, caplog):
    caplog.set_level("INFO")
    sessions = _Sessions(75.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"

    chat_runner._drop_background_summary(KEY, "kas_compacted_first")

    (line,) = _attempts(caplog)
    assert line["outcome"] == "dropped_kas_compacted_first"
    assert line["pct_start"] == 75.0 and line["tokens_before"] == 750_000


@pytest.mark.parametrize(
    ("error", "outcome"), [(RuntimeError("refused"), "failed"), (asyncio.TimeoutError(), "timeout")]
)
@pytest.mark.asyncio
async def test_a_failed_or_timed_out_summary_logs_its_outcome(
    tmp_path, preview, monkeypatch, caplog, error, outcome
):
    from kiro_crew import llm_helpers

    async def _raise(sessions, prompt, **kwargs):
        raise error

    monkeypatch.setattr(llm_helpers, "run_bg_oneliner", _raise)
    caplog.set_level("INFO")
    sessions = _Sessions(75.0)
    state, slot = _chat(tmp_path, sessions)

    assert await _start(state, slot, sessions) == "started"

    (line,) = _attempts(caplog)
    assert line["outcome"] == outcome and line["pct_start"] == 75.0


@pytest.mark.asyncio
async def test_the_seed_keeps_every_row_after_the_snapshot_whole(
    tmp_path, preview, bg_calls, monkeypatch
):
    """The replay clips a note to 2,000 chars and keeps 10 notes; the seed keeps all."""
    from kiro_crew import session_ledger

    monkeypatch.setattr(session_ledger, "render_snapshot", lambda key: "")
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    slot.append("inject", "N" * 2_999 + "!", "msg n-0")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"
    for i in range(1, 15):
        slot.append("inject", f"note-{i:02d}", f"msg n-{i}")
        slot.messages[-1]["ts"] = f"2999-01-01T00:00:{i:02d}+00:00"
    assert await _switch(state, slot) == "switched"

    seed = await _replay(state, slot)

    assert "N" * 2_999 + "!" in seed
    assert all(f"note-{i:02d}" in seed for i in range(1, 15))


@pytest.mark.asyncio
async def test_rows_over_the_cap_fall_back_rather_than_be_cut(
    tmp_path, preview, bg_calls, monkeypatch
):
    """Many short rows whose sum is over the cap are not cut down to fit."""
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    _seed_budget(monkeypatch, 1_000)
    for i in range(600):
        slot.append("user", f"row {i:03d}", f"msg r-{i}")
        slot.messages[-1]["ts"] = f"2999-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00"

    assert await _switch(state, slot) == "fell_back"
    assert sessions.discards == []


@pytest.mark.asyncio
async def test_a_large_seed_reaches_the_first_message_head_and_all(
    tmp_path, env, preview, bg_calls, monkeypatch  # noqa: F811
):
    """The session start keeps a seed near the cap whole: its note and summary too."""
    from kiro_crew import session_ledger

    monkeypatch.setattr(session_ledger, "render_snapshot", lambda key: "")
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    slot.append("user", "z" * 500_000 + " NEWEST", "msg u-2")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"
    assert await _switch(state, slot) == "switched"
    seed = await _replay(state, slot)

    message, _ = env.builder.build_message(
        "hello",
        True,
        session_key="dashboard:member-x",
        memory_store=env.store,
        member=env.member,
        project=str(env.project),
        compressed_history=seed,
    )

    assert "[Context compacted:" in message
    assert SUMMARY in message and "NEWEST" in message


# ── the summary's input ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_summary_reads_every_row_whole(tmp_path, preview, bg_calls):
    """The replay keeps 10 notes of 2,000 chars at most; the summary reads them all."""
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    slot.append("inject", "N" * 2_999 + "!", "msg n-0")
    slot.messages[-1]["ts"] = "2026-12-17T00:00:01+00:00"
    for i in range(1, 15):
        slot.append("inject", f"note-{i:02d}", f"msg n-{i}")
        slot.messages[-1]["ts"] = f"2026-12-17T00:00:{i + 1:02d}+00:00"

    assert await _start(state, slot, sessions) == "started"

    prompt = bg_calls[0]["prompt"]
    assert "N" * 2_999 + "!" in prompt
    assert all(f"note-{i:02d}" in prompt for i in range(1, 15))


@pytest.mark.asyncio
async def test_rows_over_the_input_budget_keep_todays_compaction(
    tmp_path, preview, bg_calls, monkeypatch
):
    from kiro_crew.dashboard import background_compaction_summary as summary_mod

    monkeypatch.setattr(summary_mod, "SUMMARY_INPUT_CHARS", 10)
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)

    assert await _start(state, slot, sessions) == "started"

    assert bg_calls == [] and KEY not in chat_runner._BG_COMPACT_SUMMARIES
    assert scope.applies(KEY, sessions.provider, 90.0) is False


@pytest.mark.asyncio
async def test_the_next_summary_reads_only_the_rows_after_the_last_one(tmp_path, preview, bg_calls):
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot) == "switched"
    chat_runner._spend_background_seed(KEY)
    slot.append("user", "after the first summary", "msg u-9")
    slot.messages[-1]["ts"] = "2999-01-01T00:00:00+00:00"
    sessions.provider, sessions.sid = _Provider(15.0), "sid-2"
    assert await _start(state, slot, sessions) == "below_start"
    sessions.provider.pct = 71.0

    assert await _start(state, slot, sessions) == "started"

    prompt = bg_calls[-1]["prompt"]
    assert SUMMARY in prompt and "after the first summary" in prompt
    assert "the opening request" not in prompt


@pytest.mark.asyncio
async def test_a_clear_forgets_every_summary(tmp_path, preview, bg_calls, monkeypatch):
    """After a native ``/clear``, no summary of the cleared turns seeds a session."""
    sessions = _Sessions(80.0)
    state, slot = _chat(tmp_path, sessions)
    assert await _start(state, slot, sessions) == "started"
    assert await _switch(state, slot) == "switched"
    sessions.provider, sessions.sid = _Provider(75.0), "sid-2"
    assert await _start(state, slot, sessions) == "damped"
    sessions.provider.pct = 90.0
    assert await _start(state, slot, sessions) == "started"
    turn = MagicMock()
    turn.state, turn.slot, turn.session_key = state, slot, KEY
    turn._replay_pending = turn._replay_accepted_this_turn = False
    state.sessions.consume_first_turn_history_owed = lambda key: False
    monkeypatch.setattr(chat_runner, "_foreign_shared_clear", lambda turn, event: False)

    assert await chat_runner._on_clear_status(turn, MagicMock()) is True

    for table in (
        chat_runner._BG_COMPACT_SUMMARIES,
        chat_runner._BG_COMPACT_SEEDS,
        chat_runner._BG_COMPACT_LAST_SUMMARY,
    ):
        assert KEY not in table
