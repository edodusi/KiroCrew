"""The summary a background compaction writes (``rfc-background-compaction.md``).

One tool-free call on the background session (``run_bg_oneliner``), on the chat's
own model as a hard requirement, charged to the chat it summarizes. Its input is
every user, assistant and inject row since the summary that seeded the chat's
current session (tool I/O is left out), whole, with that summary ahead of it. It runs at background start priority, outside any turn: the chat keeps working
while it runs. The bookkeeping around it lives in
``dashboard/chat_turn/background_compaction.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

#: How long the summary call may run, in seconds.
SUMMARY_TIMEOUT_SECS = 900.0
#: UTF-8 bytes per char the output cap allows: a CJK char is three bytes.
_BYTES_PER_CHAR = 3
#: The text the summary reads, in chars at a 1M window (scaled to the chat's
#: window). At ~1.6 chars per token this is about half of the window.
SUMMARY_INPUT_CHARS = 800_000

#: The instruction the summary call reads before the transcript.
SUMMARY_PROMPT = (
    "You are writing the summary that replaces the earlier part of a long chat "
    "between a person and an AI agent, so the agent can carry on in a fresh "
    "session with no other memory of it. Write it in the chat's own language. "
    "Keep: the person's goals and requests, every decision and the reason for it, "
    "the current state of the work, open tasks and next steps, names of files, "
    "paths, branches, pull requests, commands and ids that are still in use, and "
    "the person's stated preferences. Drop greetings and anything finished that "
    "nothing depends on. Write plain text with short headings. Do not add a "
    "preamble or address the reader. The transcript follows; tool calls and their "
    "output are not in it.\n\n"
)


class SummaryInputTooLarge(ValueError):
    """The rows to summarize are over the input budget: no lossless summary fits."""


def input_budget_chars(window: int | None) -> int:
    """The summary call's input budget in chars: ``SUMMARY_INPUT_CHARS`` at a 1M window."""
    if not window or window <= 0:
        return 0
    return int(SUMMARY_INPUT_CHARS * window / 1_000_000)


def summary_input(
    conversation_log: Any,
    session_key: str,
    *,
    pending: list[dict],
    window: int | None,
    previous: str = "",
    previous_at: float | None = None,
    max_chars: int = 0,
) -> str:
    """The summary call's prompt: the instruction, *previous*, then the transcript.

    The transcript is every row since *previous_at* (the snapshot *previous* covers;
    since the last ``/clear`` with none), whole: a row left out here is gone after the
    switch. ``""`` with no rows and no *previous*. Raises :class:`SummaryInputTooLarge` when those rows
    are over the input budget.
    """
    from kiro_crew.context import build_session_delta

    budget = input_budget_chars(window)
    transcript = build_session_delta(
        conversation_log,
        session_key,
        after=previous_at,
        pending_messages=pending,
        max_chars=max(0, budget - len(previous)),
    )
    if transcript is None:
        raise SummaryInputTooLarge("the rows to summarize are over the input budget")
    if not transcript and not previous:
        return ""
    head = SUMMARY_PROMPT
    if max_chars:
        head += f"Keep the summary under {max_chars} characters.\n\n"
    if previous:
        head += (
            "The summary written at the previous compaction, which the transcript "
            "below continues:\n\n" + previous + "\n\nThe transcript since then:\n\n"
        )
    return head + transcript


async def write_summary(
    sessions: Any,
    conversation_log: Any,
    session_key: str,
    *,
    pending: list[dict],
    model: str,
    window: int | None,
    previous: str = "",
    previous_at: float | None = None,
    max_chars: int,
) -> str:
    """Write the chat's summary on the background session; raises when there is none.

    *max_chars* is its share of the seed budget; a longer summary raises, since the
    seed it would make is over the cap. The answer only ever reaches the chat's
    next prompt, as its session start's history, which redacts it there.
    """
    if max_chars <= 0:
        raise ValueError("the window is unknown, so no summary fits the seed")
    from kiro_crew.llm_helpers import run_bg_oneliner

    prompt = await asyncio.to_thread(
        summary_input,
        conversation_log,
        session_key,
        pending=pending,
        window=window,
        previous=previous,
        previous_at=previous_at,
        max_chars=max_chars,
    )
    if not prompt:
        raise ValueError("the transcript has no rows to summarize")
    text = await run_bg_oneliner(
        sessions,
        prompt,
        model=model,
        strict_model=True,
        sel_source="background_compaction",
        timeout=SUMMARY_TIMEOUT_SECS,
        crew_log_kind="summary",
        crew_log_session_key=session_key,
        max_output_bytes=max_chars * _BYTES_PER_CHAR,
    )
    summary = (text or "").strip()
    if not summary:
        raise ValueError("the summary came back empty")
    if len(summary) > max_chars:
        raise ValueError("the summary is over its share of the seed")
    return summary
