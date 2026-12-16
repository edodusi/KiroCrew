"""A live YOLO from before the security-modes redesign becomes Trust on all chats.

Before the redesign, YOLO was picked in the chat picker and reached every chat.
It is now set in Settings > Security, where it also approves the deny rules the
owner turned on. A grant the earlier release kept for the next boot (a
``kept_grants.YOLO_RECORD`` with no ``scope`` field: ``kept_yolo``) is not put
back as the new YOLO. Instead:

1. ``kept_yolo`` records the move here (:func:`mark`) and restores no grant;
2. once the chats are back (:func:`apply_pending`), All chats is set to Trust
   (``dashboard.default_approval_mode``) and every open chat with no pick of its
   own takes Trust, as a press of the All chats pill would;
3. the dashboard shows a one-time banner (:func:`notice_pending`) until the owner
   closes it (:func:`dismiss`). It says the old YOLO is now Trust on all chats,
   that Trust still shows cards (held rules, irreversible cloud commands, sub-agent
   cards, rules the owner turned on), that Trust has no 6 hour timer, and that
   the YOLO in Settings approves everything. When the installed policy denies
   ``trust`` (an LTS ``approval_modes`` rule), the chats stay on Normal and the
   banner says so instead (:func:`notice_kept_normal`).

A declared YOLO (``agent.dangerously_skip_permissions``, ``gateway --approval
yolo``) was never recorded, is armed again by every boot, and stays the
whole-gateway YOLO: no move, no banner.

The record is signed and lives in the masked kept-grants folder, so no agent can
write one to turn Trust on. A stop the user chose does not clear it: the move
already happened at the boot that read the old grant.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from kiro_crew import kept_grants

logger = logging.getLogger(__name__)

RECORD = "yolo_migration.json"
_KIND = "yolo_migration"

_lock = threading.Lock()
#: ``None`` until read once; then the body this process holds.
_cached: dict[str, Any] | None = None
_STATE_ATTR = "_yolo_migration_lock"


def _read() -> dict[str, Any]:
    global _cached
    with _lock:
        if _cached is None:
            body = kept_grants.read_record(RECORD, _KIND) or {}
            _cached = {
                "apply": body.get("apply") is True,
                "notice": body.get("notice") is True,
                "normal": body.get("normal") is True,
            }
        return dict(_cached)


def _write(apply: bool, notice: bool, normal: bool = False) -> None:
    global _cached
    with _lock:
        _cached = {"apply": apply, "notice": notice, "normal": normal}
        body = {"apply": apply, "notice": notice, "normal": normal}
        if not (apply or notice):
            kept_grants.remove_record(RECORD)
        elif not kept_grants.write_record(RECORD, _KIND, body):
            if not apply:
                # The move is done: an old record left in place would run it again
                # at the next boot, over a mode the owner picked since. Losing the
                # banner is the safe side.
                logger.warning("Could not record the YOLO move as done; dropping the record")
                kept_grants.remove_record(RECORD)


def mark(source: str) -> None:
    """Record that the previous process's YOLO moves to Trust on all chats. Never raises."""
    try:
        _write(True, True)
        from kiro_crew.safety_override import sel

        sel().log_api_access(
            caller="dashboard:yolo_migration",
            operation="mode_change:yolo",
            outcome="disabled",
            resources=f"migrated_to_trust_all_chats, source:{source}",
        )
    except Exception:
        logger.warning("Could not record the YOLO move to Trust on all chats", exc_info=True)


def pending() -> bool:
    """Whether a move is recorded and not yet applied. MAY BLOCK on the first read."""
    return _read()["apply"]


def notice_pending() -> bool:
    """Whether the banner is still owed. A memory read once the record was read."""
    with _lock:
        if _cached is not None:
            return bool(_cached["notice"])
    return _read()["notice"]


def notice_kept_normal() -> bool:
    """Whether the owed banner says the chats stayed on Normal (the policy denies Trust)."""
    with _lock:
        if _cached is not None:
            return bool(_cached["notice"] and _cached["normal"])
    state = _read()
    return state["notice"] and state["normal"]


def dismiss() -> None:
    """The owner closed the banner. MAY BLOCK (one unlink or write)."""
    state = _read()
    _write(state["apply"], False)


async def apply_pending(state: Any) -> bool:
    """Apply a recorded move once the chats are back. Returns whether it ran.

    Runs at most once per record: the first caller after both the YOLO restore
    and the chats restore. Never raises.
    """
    lock = getattr(state, _STATE_ATTR, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(state, _STATE_ATTR, lock)
    async with lock:
        try:
            if not getattr(state, "_chat_trust_restored", False):
                return False
            if not await asyncio.to_thread(pending):
                return False
            from kiro_crew.approval_mode_policy import session_mode_permitted
            from kiro_crew.dashboard.mode_scope import _write_default, apply_all_chats
            from kiro_crew.safety_override import safety_override

            # A live gateway grant (a declared YOLO this start armed) is the one in
            # force; the Trust writes would end it, so the move is dropped, with
            # no banner about a move that did not happen.
            if safety_override().has_grant():
                await asyncio.to_thread(_write, False, False)
                return False
            moved = session_mode_permitted("trust")
            if moved:
                await _write_default("trust")
                await apply_all_chats(state, "trust")
            # The banner says what the old YOLO became: Trust on all chats, or
            # Normal when the policy denies Trust.
            await asyncio.to_thread(_write, False, True, not moved)
            state.push_slots_update()
            return True
        except Exception:
            logger.warning("Could not move the old YOLO to Trust on all chats", exc_info=True)
            return False


def _reset_for_tests() -> None:
    global _cached
    with _lock:
        _cached = None
