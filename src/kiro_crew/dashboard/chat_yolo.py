"""Per-chat YOLO, and the YOLO scope that Settings > Security picks.

YOLO lives at the bottom of Settings > Security, off by default. Turning it on
asks where it applies:

* **Whole gateway** (``SCOPE_GATEWAY``): the process-wide grant
  (``safety_override``), as before. The chat picker is locked while it is on.
* **Per chat** (``SCOPE_CHAT``): nothing is armed yet. YOLO becomes a fourth item
  in each local chat's picker, and picking it there arms a grant for that chat's
  session only (:func:`arm`). Each chat's grant has its own timer, read from the
  same ``agent.yolo_duration`` and capped by the same policy
  (``yolo_max_seconds``, ``until_shutdown`` governance) as the gateway grant.

A per-chat grant reaches the chat's own turns, its sub-agents' calls and its
background turns (a loop, a nudge, a sub-agent completion): every turn that
follows the chat's mode (``deny_override.turn_follows_chat_mode``). It never
reaches a cron, app, channel-linked or teammate slot (``slot_is_owners``), and a
turn a messaging channel opened or steered keeps asking.

The state (per-chat available, and each live grant with its wall-clock expiry)
is kept across every exit the user did not choose in the signed
``kept_grants.CHAT_YOLO_RECORD``; a stop the user chose clears it, as it clears
the gateway grant. The ``approval_modes`` policy masks every grant on read
while a ceiling resolves, and a resolved deny of ``yolo`` ends all of them, so a
later lift brings none back.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from kiro_crew import kept_grants
from kiro_crew.safety_override import add_policy_deny_listener

logger = logging.getLogger(__name__)

SCOPE_OFF = "off"
SCOPE_GATEWAY = "gateway"
SCOPE_CHAT = "chat"
SCOPES = (SCOPE_OFF, SCOPE_GATEWAY, SCOPE_CHAT)

_RECORD_KIND = "chat_yolo"
#: A session key longer than this is not one Crew mints; a record row past it is dropped.
_MAX_KEY_LEN = 512
#: Most per-chat grants a record may carry. Far above any real dashboard.
_MAX_GRANTS = 1000


@dataclass(frozen=True)
class ChatGrant:
    """One chat's YOLO. *expires_at* is a wall-clock time, 0 for until shutdown.

    The wall-clock times are what the kept record carries. While the process
    runs, time is read from the monotonic clock instead (:func:`_now_for`), as
    the gateway grant reads it: *mono_at* is ``time.monotonic()`` at
    *activated_at*, so a wall clock moved back never extends a grant.
    """

    session: str
    slot: str
    activated_at: float
    expires_at: float
    mono_at: float = 0.0
    #: The generation of the chat pick that armed it (``mode_scope.begin_pick``);
    #: 0 for a grant a boot restored. Not kept in the record.
    pick: int = 0

    @property
    def permanent(self) -> bool:
        return self.expires_at <= 0


class _Store:
    def __init__(self) -> None:
        # Re-entrant: the change callback pushes the slot list, which reads back here.
        self.lock = threading.RLock()
        self.available = False
        self.grants: dict[str, ChatGrant] = {}
        #: False until this boot read the previous record: no write before.
        self.armed = False
        #: Bumped on every change.
        self.gen = 0
        #: Bumped by every end and every Settings off, even one that found nothing
        #: to end: a boot restore read before it commits nothing (``restore_at_boot``).
        self.revoked = 0
        #: Per session, bumped by every end of it: an arm that audited before an
        #: end of its chat commits nothing (:func:`arm`).
        self.ends: dict[str, int] = {}
        #: Bumped by every Settings off.
        self.offs = 0
        self.on_change: Callable[[], None] | None = None
        #: Whether the last record write kept what memory holds.
        self.saved = True
        #: Serialises the record writes, which run outside :attr:`lock` so a slow
        #: disk never holds the lock the tool gate and the watch take on the loop.
        self.write_lock = threading.Lock()
        #: Sessions whose grant ended since the stored session policies were last
        #: re-derived: their stored ``"auto"`` is stale (:func:`ended_unsynced`).
        self.unsynced: set[str] = set()
        #: The policy verdict :func:`sweep` last saw.
        self.permits_seen = True


_store = _Store()


def _audit(operation: str, outcome: str, resources: str, *, critical: bool = False) -> None:
    from kiro_crew.safety_override import sel

    try:
        sel().log_api_access(
            caller="dashboard:chat_yolo",
            operation=operation,
            outcome=outcome,
            resources=resources,
            critical=critical,
        )
    except Exception:
        if critical:
            raise
        logger.warning("SEL audit failed for %s", operation, exc_info=True)


def _policy_permits() -> bool:
    from kiro_crew.safety_override import yolo_policy_permits

    return yolo_policy_permits()


def _gateway_live() -> bool:
    from kiro_crew.safety_override import safety_override

    try:
        return safety_override().is_active() is True
    except Exception:
        return False


def scope() -> str:
    """Where YOLO applies now: the gateway, per chat, or off.

    A live gateway grant (declared or picked) is ``SCOPE_GATEWAY`` whatever else
    holds; otherwise per-chat availability is ``SCOPE_CHAT``. A policy deny of
    ``yolo`` reads as ``SCOPE_OFF``.
    """
    if _gateway_live():
        return SCOPE_GATEWAY
    if _store.available and _policy_permits():
        return SCOPE_CHAT
    return SCOPE_OFF


def per_chat_available() -> bool:
    """Whether per-chat YOLO is turned on in Settings (the picker offers it)."""
    return _store.available and _policy_permits() and not _gateway_live()


def per_chat_selected() -> bool:
    """Whether Settings put YOLO per chat and no gateway grant holds, policy aside.

    The selection a policy deny masks: an explicit ``off`` routes by it, so it
    can still end a grant the mask is hiding.
    """
    from kiro_crew.safety_override import safety_override

    try:
        gateway_held = safety_override().has_grant() is True
    except Exception:
        gateway_held = False
    return _store.available and not gateway_held


def _changed(*, off_thread: bool = False) -> None:
    """Note a change, with the lock held. The caller runs :func:`_flush` once it lets go.

    *off_thread*: an expiry seen on a read (the tool gate, on the loop) or a change
    made on the loop; the rewrite runs on a worker so the caller does no file I/O. A
    crash before it lands restores a grant whose expiry the next boot drops anyway.
    """
    _store.gen += 1
    if off_thread:
        threading.Thread(target=_flush, name="chat-yolo-record", daemon=True).start()
    _notify()


def _notify() -> None:
    for callback in (_store.on_change, *_listeners):
        if callback is not None:
            try:
                callback()
            except Exception:
                logger.debug("per-chat YOLO change callback failed", exc_info=True)


def _deadline(grant: ChatGrant) -> float:
    """When *grant* ends now: its own expiry, held to the policy's cap (0: never).

    Read on every check, so a ``yolo_max_seconds`` tightened after the arm ends
    a grant that already ran past it.
    """
    from kiro_crew.safety_override import yolo_ttl_cap

    cap = yolo_ttl_cap()
    if not cap:
        return grant.expires_at
    limit = grant.activated_at + cap
    return limit if grant.permanent else min(grant.expires_at, limit)


def _now_for(grant: ChatGrant) -> float:
    """The wall-clock time now, as *grant*'s monotonic clock counts it."""
    return grant.activated_at + (time.monotonic() - grant.mono_at)


def _live_grant(session: str) -> ChatGrant | None:
    """The live grant for *session*, expiring a lapsed one. Call with the lock held."""
    grant = _store.grants.get(session)
    if grant is None:
        return None
    deadline = _deadline(grant)
    if deadline <= 0 or _now_for(grant) < deadline:
        return grant
    del _store.grants[session]
    _store.unsynced.add(session)
    _changed(off_thread=True)
    threading.Thread(
        target=_audit,
        args=("mode_change:yolo", "expired", f"{grant.slot}, scope:chat"),
        daemon=True,
    ).start()
    return None


def live(session: str) -> bool:
    """Whether *session* holds a live per-chat YOLO. A memory read; safe on the loop."""
    if not session or not _store.available or not _policy_permits():
        return False
    with _store.lock:
        return _live_grant(session) is not None


def any_live() -> bool:
    """Whether any chat holds a live per-chat YOLO."""
    if not _store.available or not _policy_permits():
        return False
    with _store.lock:
        return any(_live_grant(s) is not None for s in list(_store.grants))


def remaining_secs(session: str) -> int:
    """Seconds left on *session*'s grant: -1 until shutdown, 0 when it has none."""
    if not live(session):
        return 0
    grant = _store.grants.get(session)
    if grant is None:
        return 0
    deadline = _deadline(grant)
    if deadline <= 0:
        return -1
    return max(1, int(deadline - _now_for(grant)))


def _ttl() -> tuple[int, bool]:
    """``(seconds, until_shutdown)`` for a new grant: the gateway grant's own duration."""
    from kiro_crew.safety_override import resolve_configured_duration, safety_override, yolo_ttl_cap

    ttl, until_shutdown = resolve_configured_duration()
    max_ttl = int(getattr(safety_override(), "_MAX_TTL", 24 * 3600))
    cap = yolo_ttl_cap()
    if cap:
        return max(1, min(ttl if not until_shutdown else cap, cap, max_ttl)), False
    if until_shutdown:
        return 0, True
    return max(1, min(ttl, max_ttl)), False


def arm(
    session: str, slot: str, *, pick: int = 0, current: Callable[[], bool] | None = None
) -> bool:
    """Turn on YOLO for *session* only. Returns whether it is on.

    Refused unless per-chat YOLO is available and the policy permits ``yolo``.
    The arm is audited fail-closed before it commits: no grant without a trace.
    *pick* is the generation of the chat pick that asks; *current*, read under the
    lock just before the grant goes in, refuses a pick a newer one replaced.
    MAY BLOCK (the audit and the record write): call it off the event loop.
    """
    if not session or not per_chat_available():
        return False
    ttl, until_shutdown = _ttl()
    with _store.lock:
        fence = (_store.offs, _store.ends.get(session, 0))
    try:
        _audit(
            "mode_change:yolo",
            "enabled",
            f"{slot}, scope:chat, ttl:{'until_shutdown' if until_shutdown else f'{ttl}s'}",
            critical=True,
        )
    except Exception:
        logger.error("SEL audit failed; refusing per-chat YOLO", exc_info=True)
        return False
    now = time.time()
    with _store.lock:
        if not per_chat_available():
            return False
        if (_store.offs, _store.ends.get(session, 0)) != fence or (
            current is not None and not current()
        ):
            # A newer pick ended this chat's YOLO, or began, while this arm audited.
            return False
        _store.grants[session] = ChatGrant(
            session, slot, now, 0.0 if until_shutdown else now + ttl, time.monotonic(), pick
        )
        _changed()
    _flush()
    return True


def end(
    session: str,
    *,
    reason: str = "picked",
    unless: Callable[[], bool] | None = None,
    after_pick: int | None = None,
) -> bool:
    """End *session*'s per-chat YOLO. Returns whether one was live. Never raises.

    Read under the lock, both keep the grant: *unless* when it answers True, and
    *after_pick* (the ending pick's generation) when a newer pick armed the grant.
    """
    with _store.lock:
        if unless is not None and unless():
            return False
        held = _store.grants.get(session)
        if after_pick is not None and held is not None and held.pick > after_pick:
            return False
        _store.revoked += 1
        _store.ends[session] = _store.ends.get(session, 0) + 1
        grant = _store.grants.pop(session, None)
        if grant is None:
            return False
        _store.unsynced.add(session)
        _changed()
    _flush()
    _audit("mode_change:yolo", "disabled", f"{grant.slot}, scope:chat, reason:{reason}")
    return True


def end_all(*, reason: str, off_thread: bool = False) -> int:
    """End every chat's own YOLO and keep YOLO per chat on. Returns how many ended.

    A mode picked for every chat (``/api/chat/mode`` with no chat) ends them, as it
    ends the gateway grant, and a resolved policy deny of ``yolo`` ends them for
    good (:func:`_on_policy_deny`). Each end is audited, and an arm or a boot
    restore read before it commits nothing. *off_thread* moves the record write
    to a worker, for a caller on the event loop. Never raises.
    """
    with _store.lock:
        ended = _clear_all_locked()
        if not ended:
            return 0
        _changed(off_thread=off_thread)
    if not off_thread:
        _flush()
    for grant in ended:
        _audit("mode_change:yolo", "disabled", f"{grant.slot}, scope:chat, reason:{reason}")
    return len(ended)


def _clear_all_locked() -> list[ChatGrant]:
    """Drop every grant from memory and fence what read before. Call with the lock held."""
    ended = list(_store.grants.values())
    _store.revoked += 1
    _store.offs += 1
    for grant in ended:
        _store.ends[grant.session] = _store.ends.get(grant.session, 0) + 1
        _store.unsynced.add(grant.session)
    _store.grants.clear()
    return ended


def _on_policy_deny() -> None:
    """A ceiling that denies ``yolo`` was resolved: end every chat's own YOLO.

    Called by ``safety_override_grant`` once per resolved deny, never for the mask
    an install holds while it resolves, so a ceiling that still permits ``yolo``
    ends nothing and a lifted deny brings nothing back. The grants leave memory
    before this returns, so no later permit can find them; it may run on the
    event loop or the policy refresh thread, so the record write (which writes
    whatever memory holds then) and the audits run on a worker. Never raises.
    """
    try:
        with _store.lock:
            ended = _clear_all_locked()
            if not ended:
                return
            _changed()
        # The kept record goes before this returns (one unlink, off the lock), so a
        # crash before the rewrite cannot bring a revoked grant back at the next boot;
        # the rewrite then runs on a worker, after the unlink.
        kept_grants.remove_record(kept_grants.CHAT_YOLO_RECORD)
        threading.Thread(target=_flush, name="chat-yolo-record", daemon=True).start()
    except Exception:
        logger.warning("Could not end the per-chat YOLO grants on a policy deny", exc_info=True)
        return
    for grant in ended:
        threading.Thread(
            target=_audit,
            args=("mode_change:yolo", "disabled", f"{grant.slot}, scope:chat, reason:policy"),
            daemon=True,
        ).start()


def set_available(on: bool, *, reason: str = "settings") -> None:
    """Turn per-chat YOLO on or off in Settings. Off ends every chat's grant."""
    with _store.lock:
        ended = [] if on else list(_store.grants.values())
        if not on:
            _store.revoked += 1
            _store.offs += 1
            _store.unsynced.update(g.session for g in ended)
            _store.grants.clear()
        if _store.available == on and not ended:
            return
        _store.available = on
        _changed()
    _flush()
    _audit("yolo_scope:chat", "enabled" if on else "disabled", f"reason:{reason}")
    for grant in ended:
        _audit("mode_change:yolo", "disabled", f"{grant.slot}, scope:chat, reason:{reason}")


def grants() -> list[ChatGrant]:
    """The live per-chat grants."""
    if not _store.available or not _policy_permits():
        return []
    with _store.lock:
        return [g for s in list(_store.grants) if (g := _live_grant(s)) is not None]


# ── Kept across an exit the user did not choose ────────────────────────────


def _body() -> dict[str, Any]:
    return {
        "available": _store.available,
        "chats": [
            {
                "session": g.session,
                "slot": g.slot,
                "activated_at": g.activated_at,
                "expires_at": g.expires_at,
            }
            for g in sorted(_store.grants.values(), key=lambda g: g.session)
        ],
    }


def _flush() -> None:
    """Make the record match memory, durably, before the change is reported. Never raises.

    Called with :attr:`_Store.lock` NOT held: the body is read under it, and the
    write and syncs run outside it. A change that leaves nothing to keep removes the
    record; otherwise the record is rewritten (one small signed file, synced, then
    renamed in place only while no later change came, under the lock). The record
    directory is synced either way, so a revoke the caller acknowledges survives a
    power loss; a write or a sync the disk refused leaves :func:`last_write_saved`
    False, which the caller reports as the not-saved notice.
    """
    with _store.write_lock:
        with _store.lock:
            if not _store.armed:
                return
            gen = _store.gen
            body = _body() if (_store.available or _store.grants) else None
        saved = False
        try:
            if body is None:
                saved = kept_grants.remove_record(kept_grants.CHAT_YOLO_RECORD)
            elif not kept_grants.write_record(
                kept_grants.CHAT_YOLO_RECORD,
                _RECORD_KIND,
                body,
                commit=(_store.lock, lambda: _store.gen == gen),  # type: ignore[arg-type]
            ):
                with _store.lock:
                    current = _store.gen == gen
                if not current:
                    return  # a later change is the one to write; its flush follows
                # Fail closed: an old record left in place could bring back a grant
                # this change ended. Dropping it only loses what a restart would keep.
                logger.warning("Could not record per-chat YOLO; dropping the kept record")
                kept_grants.remove_record(kept_grants.CHAT_YOLO_RECORD)
            else:
                saved = True
            kept_grants._sync_dir(kept_grants.kept_dir(), best_effort=False)
        except Exception:
            logger.warning("Could not record per-chat YOLO durably", exc_info=True)
            saved = False
        with _store.lock:
            _store.saved = saved


def ended_unsynced(session: str) -> bool:
    """Whether *session*'s own YOLO ended and its stored ``"auto"`` is not re-derived yet.

    Read on every inherited approval (``ParentPolicyAuto``), so a sub-agent stops
    taking the ``"auto"`` the grant wrote the moment the grant ends, not at the
    next re-derive. A lapsed grant is ended by this read.
    """
    if not session:
        return False
    live(session)
    with _store.lock:
        return session in _store.unsynced


def take_unsynced() -> set[str]:
    """The sessions :func:`ended_unsynced` names now (``sync_session_policies`` reads it)."""
    with _store.lock:
        return set(_store.unsynced)


def mark_synced(sessions: set[str]) -> None:
    """*sessions*' stored policies were re-derived after their grant ended."""
    with _store.lock:
        _store.unsynced -= sessions


def last_write_saved() -> bool:
    """Whether the last record write kept what memory holds (True before boot armed it)."""
    with _store.lock:
        return _store.saved


def _parse(body: dict[str, Any]) -> tuple[bool, list[ChatGrant]]:
    available = body.get("available") is True
    rows = body.get("chats")
    out: list[ChatGrant] = []
    if not isinstance(rows, list):
        return available, out
    for row in rows[:_MAX_GRANTS]:
        if not isinstance(row, dict):
            continue
        session, slot = row.get("session"), row.get("slot")
        activated, expires = row.get("activated_at"), row.get("expires_at")
        if not (isinstance(session, str) and session and len(session) <= _MAX_KEY_LEN):
            continue
        if not isinstance(slot, str) or len(slot) > _MAX_KEY_LEN:
            continue
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in (activated, expires)
        ):
            continue
        out.append(ChatGrant(session, slot, float(activated), float(expires)))  # type: ignore[arg-type]
    return available, out


def _restored(grant: ChatGrant, now: float, mono_now: float) -> ChatGrant | None:
    """*grant* as this boot may keep it, or ``None``: never longer than it had."""
    from kiro_crew.safety_override import safety_override, yolo_ttl_cap

    if now < grant.activated_at:
        return None  # the clock moved back: no remaining time read from it is safe
    expires = grant.expires_at
    if not grant.permanent and expires <= now:
        return None
    cap = yolo_ttl_cap()
    if cap:
        cap = min(cap, int(getattr(safety_override(), "_MAX_TTL", 24 * 3600)))
        limit = grant.activated_at + cap
        if limit <= now:
            return None
        expires = limit if grant.permanent else min(expires, limit)
    elif grant.permanent and not safety_override().current_adhoc_duration()[1]:
        # ``until_shutdown`` is not allowed at this boot: the duration that applies now.
        expires = now + safety_override().current_adhoc_duration()[0]
    # The time already used, as the wall clock saw it across the exit, counts.
    return ChatGrant(
        grant.session,
        grant.slot,
        grant.activated_at,
        expires,
        mono_now - (now - grant.activated_at),
    )


def restore_at_boot() -> int:
    """Put back the previous process's per-chat YOLO, then start recording.

    Nothing comes back after a stop the user chose, or when the policy denies
    ``yolo`` now. Returns how many chat grants came back. Never raises.
    """
    restored = 0
    try:
        with _store.lock:
            revoked = _store.revoked
        if kept_grants.boot_verdict() != kept_grants.VERDICT_KEPT:
            cleared = kept_grants.cleared_record(kept_grants.CHAT_YOLO_RECORD)
            if cleared:
                _audit("yolo_scope:chat", "disabled", "cleared_by_user_stop")
            return 0
        body = kept_grants.read_record(kept_grants.CHAT_YOLO_RECORD, _RECORD_KIND)
        if not body:
            return 0
        available, rows = _parse(body)
        if not _policy_permits():
            if available or rows:
                _audit("yolo_scope:chat", "denied", "kept_after_restart, reason:policy")
            return 0
        # One wall-clock and monotonic pair for the whole restore, so time an
        # earlier row's audit takes counts toward every later row's expiry.
        now, mono_now = time.time(), time.monotonic()
        kept_rows: list[ChatGrant] = []
        for row in rows if available else []:
            kept = _restored(row, now, mono_now)
            if kept is None:
                _audit("mode_change:yolo", "expired", f"{row.slot}, scope:chat, kept_after_restart")
                continue
            try:
                # Fail closed, as an arm is: no grant comes back without a trace.
                _audit(
                    "mode_change:yolo",
                    "enabled",
                    f"{kept.slot}, scope:chat, kept_after_restart",
                    critical=True,
                )
            except Exception:
                logger.error("SEL audit failed; not restoring per-chat YOLO", exc_info=True)
                continue
            kept_rows.append(kept)
        with _store.lock:
            if _store.revoked != revoked:
                # The owner ended YOLO while this read: the old record is not put back.
                revoked_during_read = True
            else:
                revoked_during_read = False
                _store.available = available or _store.available
                for kept in kept_rows:
                    _store.grants[kept.session] = kept
                    restored += 1
        if revoked_during_read and (available or kept_rows):
            _audit("yolo_scope:chat", "disabled", "kept_after_restart, reason:ended_by_owner")
    except Exception:
        logger.warning("Could not restore per-chat YOLO", exc_info=True)
    finally:
        with _store.lock:
            _store.armed = True
        _flush()
    return restored


def slack_channel_key(channel: str) -> str:
    """The grant key of one Slack channel's chat: ``/yolo on`` there while YOLO is per chat."""
    return f"slack-channel:{channel}" if channel else ""


def slack_channel_live(sessions: Any, session_key: str) -> bool:
    """Whether the Slack channel that *session_key* runs in holds its own YOLO. Never raises."""
    try:
        if sessions is None or not session_key:
            return False
        return live(slack_channel_key(sessions.get_channel(session_key) or ""))
    except Exception:
        return False


#: How often :func:`watch` checks the grants: the most an ended grant's stored
#: ``"auto"`` outlives it (a tool call reads :func:`live` itself, at once).
WATCH_SECS = 2.0


def sweep() -> None:
    """End every lapsed grant, and re-derive the stored policy when the policy moves.

    The stored ``"auto"`` a chat's sub-agents inherit is not read through
    :func:`live`, so an expiry, a tightened cap, or a policy mask (an install
    resolving; a resolved deny ends the grants, :func:`_on_policy_deny`) must reach
    the change callback, which re-derives it. Never raises.
    """
    try:
        with _store.lock:
            if not _store.grants:
                return
            permits = _policy_permits()
            moved = permits != _store.permits_seen
            _store.permits_seen = permits
            if permits:
                for session in list(_store.grants):
                    _live_grant(session)
        if moved:
            _notify()
    except Exception:
        logger.debug("per-chat YOLO sweep failed", exc_info=True)


async def watch() -> None:
    """Run :func:`sweep` every :data:`WATCH_SECS` until cancelled (the dashboard's task)."""
    while True:
        await asyncio.sleep(WATCH_SECS)
        sweep()


def set_change_callback(callback: Callable[[], None] | None) -> None:
    """Call *callback* after every change (the dashboard pushes its slot list)."""
    _store.on_change = callback


#: Also called after every change, from any thread and maybe under the lock
#: (``background_tasks`` stops the jobs a chat's ended YOLO approved).
_listeners: list[Callable[[], None]] = []


def add_change_listener(callback: Callable[[], None]) -> Callable[[], None]:
    """Also call *callback* after every change. Returns the call that removes it."""
    _listeners.append(callback)
    return lambda: _listeners.remove(callback) if callback in _listeners else None


def _reset_for_tests() -> None:
    global _store
    _store = _Store()
    _listeners.clear()


add_policy_deny_listener(_on_policy_deny)
