"""The approval-mode scope routes: All chats, the YOLO scope, and a chat's own YOLO.

* ``POST /api/chat/all-chats-mode`` (:func:`api_all_chats_mode`): the picker's
  "All chats" pill. Body ``{"mode": <mode>, "slot": <key>}``. The mode becomes
  ``dashboard.default_approval_mode`` (the one store: the start mode of a new
  plain chat) and is applied to every open chat that has no pick of its own
  (:func:`all_chats_targets`). A chat's own pick wins over it: a chat whose mode
  the owner picked in that chat keeps it, except the chat the pill was pressed
  in, which takes the mode and follows All chats from then on. Approve for me
  goes only to a chat that can hold it (a KAS session the owner drives, permitted
  by policy, idle); every other chat falls back to Normal.
* ``POST /api/chat/yolo-scope`` (:func:`api_yolo_scope`): Settings > Security's
  YOLO card. Body ``{"scope": "off" | "gateway" | "chat"}``. ``gateway`` arms the
  process-wide grant and ends every chat's own YOLO; ``chat`` ends the gateway
  grant and lets each local chat's picker offer YOLO; ``off`` ends both.
* :func:`chat_yolo_pick`: ``POST /api/chat/mode`` with ``yolo`` on a named chat
  while the scope is per chat arms that chat's own YOLO (``chat_yolo``).

All three are the machine owner's own: an app token, an internal caller, a
Shared Crew teammate and a relayed pane are refused.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Callable

from aiohttp import web

from kiro_crew.dashboard import chat_yolo

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState

logger = logging.getLogger(__name__)

#: The modes the All chats pill takes. YOLO is not one: it is set in Settings.
ALL_CHATS_MODES = ("normal", "trust_reads", "approve_for_me", "trust")

_SEL_CALLER = "dashboard:all_chats"


def _owner_only(request: web.Request, code: str) -> web.Response | None:
    """403 unless the machine owner's own dashboard sent *request*."""
    from kiro_crew.dashboard.handlers.source_providers import is_host_owner_dashboard_request
    from kiro_crew.dashboard.instance_pane_marker import relayed_by_pane

    if (
        request.get("app")
        or request.get("internal_auth") is True
        or request.headers.get("X-Internal-Secret") is not None
        or relayed_by_pane(request)
        or not is_host_owner_dashboard_request(request)
    ):
        return web.json_response(
            {"ok": False, "error": "only the machine owner can change this", "code": code},
            status=403,
        )
    return None


_PICK_GEN_ATTR = "_mode_pick_gen"
_ALL_CHATS_LOCK_ATTR = "_all_chats_lock"


def _pick_gens(state: Any) -> dict[str, int]:
    gens = getattr(state, _PICK_GEN_ATTR, None)
    if not isinstance(gens, dict):
        gens = {}
        setattr(state, _PICK_GEN_ATTR, gens)
    return gens


class Pick:
    """A pick :func:`begin_pick` started: call it to undo a refused pick."""

    def __init__(
        self, undo: Callable[[], None], newest: Callable[[], bool], gen: int | None
    ) -> None:
        self._undo = undo
        self.is_newest = newest
        #: This pick's generation in its chat; ``None`` for no pick (:data:`_NO_PICK`).
        self.gen = gen

    def __call__(self) -> None:
        self._undo()


_NO_PICK = Pick(lambda: None, lambda: True, None)


def begin_pick(state: Any, slot: Any, *, own: bool = False) -> Pick:
    """Mark that a mode pick for *slot*'s session started, before its first write.

    An All chats request in flight compares this per-session count with the one
    it read with its targets (:func:`apply_all_chats`), so a pick made in a chat
    after the press read them is newer and wins. *own* (the owner's pick) also
    marks the chat's own pick now, so a press that reads its targets while this
    pick is still writing leaves the chat alone. Returns the undo for a pick that
    is refused: it puts the own-pick mark back unless a newer pick came since, and
    whose ``is_newest()`` says no newer pick in the chat began (:func:`after_pick`).
    """
    if slot is None:
        return _NO_PICK
    gens = _pick_gens(state)
    key = _session_of(slot)
    mine = gens[key] = gens.get(key, 0) + 1
    before = getattr(slot, "_mode_own_pick", False) is True
    if own and not before:
        note_own_pick(state, slot, True)

    def _newest() -> bool:
        return gens.get(key, 0) == mine

    def _undo() -> None:
        if own and not before and _newest():
            note_own_pick(state, slot, False)

    return Pick(_undo, _newest, mine)


def note_own_pick(state: DashboardState, slot: Any, own: bool) -> None:
    """Mark *slot*'s session's mode as its own pick (or as following All chats)."""
    from kiro_crew.dashboard.chat_trust_restart import note_trust_changed
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key

    key = effective_session_key(slot)
    changed = False
    for sharing in list(state._slots.values()):
        if effective_session_key(sharing) == key and sharing._mode_own_pick != own:
            sharing._mode_own_pick = own
            changed = True
    if changed:
        note_trust_changed()


def all_chats_targets(state: DashboardState, pressed: Any = None) -> list[Any]:
    """The open chats All chats reaches: plain chats the owner drives, with no own pick.

    Not an app's chat, a worker that follows its creator, a crewmate chat its
    Profile seeds, a Crew Mode card's scoped trust, or any chat that is not the
    owner's (cron, channel, Slack-linked, unattended: ``slot_is_owners``). The
    *pressed* chat is included whatever its own pick says.
    """
    from kiro_crew.dashboard.deny_override import slot_is_owners

    out = []
    for slot in list(state._slots.values()):
        if not slot_is_owners(slot):
            continue
        if (
            getattr(slot, "_posture_inherited", False)
            or getattr(slot, "_member_approval_seeded", False)
            or getattr(slot, "_trust_card_scoped", False)
        ):
            continue
        if slot is not pressed and getattr(slot, "_mode_own_pick", False) is True:
            continue
        out.append(slot)
    return out


async def _write_default(mode: str) -> None:
    from kiro_crew.config.loader import update_config_locked
    from kiro_crew.dashboard.handlers.agents import _get_config_lock

    def _mutate(data: dict) -> dict:
        section = data.get("dashboard")
        if not isinstance(section, dict):
            section = data["dashboard"] = {}
        section["default_approval_mode"] = mode
        return data

    async with _get_config_lock():
        await asyncio.to_thread(lambda: update_config_locked(mutate=_mutate))


async def approve_for_me_on(
    state: DashboardState, slot: Any, still: Callable[[], bool] | None = None
) -> bool:
    """Turn Approve for me on for *slot* where it can run. Returns whether it did.

    *still* is asked after the backend read and before the write: False (a newer
    pick in the chat) leaves it as it is.
    """
    from kiro_crew.agent_sdk.kas_approve_for_me import engine_supported
    from kiro_crew.dashboard.approve_for_me import (
        approve_for_me_keys,
        approve_for_me_permitted,
        offered_on,
        profile_binds,
    )

    # Imported here: chat_handlers wires the chat_api owners' names at import.
    from kiro_crew.dashboard.chat_handlers import (
        ACP_BACKENDS_APPROVE_FOR_ME,
        AcpProvider,
        _configured_backend_for_slot,
        _restart_for_approve_for_me,
        _switch_target_busy,
    )
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key

    session_key = effective_session_key(slot)
    if not (offered_on(slot) and approve_for_me_permitted() and engine_supported()):
        return False
    if profile_binds(session_key, getattr(slot, "agent", "") or ""):
        return False
    provider = state.sessions.get_provider(session_key)
    if isinstance(provider, AcpProvider):
        backend = provider.capabilities.backend
    else:
        backend = await _configured_backend_for_slot(slot)
    if backend not in ACP_BACKENDS_APPROVE_FOR_ME:
        return False
    if still is not None and not still():
        return False
    if _switch_target_busy(state, slot, session_key, provider):
        return False
    keys = approve_for_me_keys(state)
    if session_key in keys:
        return True
    keys.add(session_key)
    if not await _restart_for_approve_for_me(state, slot, session_key):
        keys.discard(session_key)
        return False
    return True


async def record_or_notify(state: DashboardState) -> None:
    """Write the kept-chats record before a mode pick is answered.

    A write that fails (``record_acknowledged`` False: no signing key, a full
    disk) raises the not-saved safety notice, as a grant write the disk refused
    does (``finish_approval_change``): the mode is on, a restart may not keep it.
    """
    from kiro_crew import kept_grants
    from kiro_crew.dashboard.chat_trust_restart import record_acknowledged

    # The chats record, and the per-chat YOLO record the pick may have written.
    saved = await asyncio.to_thread(record_acknowledged, state)
    if not (saved and chat_yolo.last_write_saved()):
        state.notify(
            "safety", "An approval-mode change may not be saved to disk", kept_grants.NOT_SAVED
        )


async def apply_all_chats(
    state: DashboardState, mode: str, pressed: Any = None, pressed_seen: int | None = None
) -> int:
    """Put every chat All chats reaches on *mode*. Returns how many changed.

    Each chat goes through the picker's own write (``apply_approval_mode``) as an
    owner's press, so its workers, its stored session policy and its waiting
    cards follow exactly as they do for a pick in that chat.
    """
    from kiro_crew.dashboard.approve_for_me import approve_for_me_keys
    from kiro_crew.dashboard.chat_handlers import apply_approval_mode
    from kiro_crew.dashboard.chat_trust_restart import _profile_modes, note_trust_changed

    applied = 0
    gens = _pick_gens(state)
    # The pressed chat's count is the one read when the press arrived
    # (*pressed_seen*): a pick made in it while the press waited is newer.
    targets = [
        (
            slot,
            (
                pressed_seen
                if slot is pressed and pressed_seen is not None
                else gens.get(_session_of(slot), 0)
            ),
        )
        for slot in all_chats_targets(state, pressed)
    ]
    # A crewmate chat its Profile has not seeded yet (a restored one, before its
    # first turn) is still the crewmate's: its Profile, not All chats, sets it.
    crewmates = await asyncio.to_thread(
        _profile_modes,
        [slot for slot, _ in targets if not getattr(slot, "_member_approval_seeded", False)],
    )
    targets = [(slot, seen) for slot, seen in targets if slot.key not in crewmates]
    for slot, seen in targets:
        base = "normal" if mode == "approve_for_me" else mode

        def _still_follows(target: Any = slot, seen: int = seen) -> bool:
            # Asked before each write: a pick that started in this chat since
            # the list was read (``begin_pick``) is newer, and wins.
            return (
                state._slots.get(target.key) is target
                and gens.get(_session_of(target), 0) == seen
                and (target is pressed or getattr(target, "_mode_own_pick", False) is not True)
            )

        if not _still_follows():
            continue
        if (
            mode == "approve_for_me"
            and _session_of(slot) in approve_for_me_keys(state)
            and not _holds_trust(slot)
        ):
            # Already on Approve for me: the Normal write below would end it, and a
            # running turn could not take it back. It counts as applied.
            if slot is pressed:
                note_own_pick(state, pressed, False)
            applied += 1
            continue

        try:
            answer = await apply_approval_mode(
                state,
                mode=base,
                slot=slot,
                slot_key=slot.key,
                request_app="",
                cron_creator="",
                audit_caller=lambda _label: _SEL_CALLER,
                still_live=_still_follows,
                owner_set=True,
            )
        except Exception:
            logger.warning("All chats could not set the mode of %s", slot.key, exc_info=True)
            continue
        if answer.status != 200 or not _still_follows():
            continue
        await asyncio.to_thread(
            chat_yolo.end,
            _session_of(slot),
            reason="all_chats",
            unless=lambda: not _still_follows(),
        )
        if (
            mode == "approve_for_me"
            and _still_follows()
            and not await approve_for_me_on(state, slot, _still_follows)
        ):
            # Falls back to Normal where Approve for me cannot run.
            pass
        if slot is pressed and _still_follows():
            # The pressed chat follows All chats from now on, unless a newer
            # pick in it won meanwhile.
            note_own_pick(state, pressed, False)
        applied += 1
    note_trust_changed()
    # Written before the press is answered, as a pick in one chat is (``after_pick``).
    await record_or_notify(state)
    state.push_slots_update()
    return applied


def _holds_trust(slot: Any) -> bool:
    """Whether *slot* also holds a Trust, a Reads or a scoped trust, which outranks Approve for me."""
    from kiro_crew.dashboard.slot_projection import live_trust_scope

    return (
        getattr(slot, "_trust", False) is True
        or getattr(slot, "_trust_reads", False) is True
        or bool(live_trust_scope(slot))
    )


def _session_of(slot: Any) -> str:
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key

    return effective_session_key(slot)


async def api_all_chats_mode(request: web.Request) -> web.Response:
    """POST /api/chat/all-chats-mode: the picker's All chats pill (module docstring)."""
    from kiro_crew.approval_mode_policy import session_mode_permitted
    from kiro_crew.dashboard.chat_handlers import read_bounded_json

    denied = _owner_only(request, "all_chats_owner_only")
    if denied is not None:
        return denied
    state: DashboardState = request.app["state"]
    body, err = await read_bounded_json(request)
    if err is not None:
        return err
    assert body is not None
    mode = body.get("mode")
    if mode not in ALL_CHATS_MODES:
        return web.json_response(
            {"ok": False, "error": "unknown mode", "code": "unknown_approval_mode"}, status=400
        )
    if mode != "normal" and not session_mode_permitted(mode):
        return web.json_response(
            {"ok": False, "error": "mode disabled by policy", "code": "mode_disabled_by_policy"},
            status=403,
        )
    if chat_yolo.scope() == chat_yolo.SCOPE_GATEWAY:
        # The picker is locked while the gateway is in YOLO: Settings turns it off.
        return web.json_response(
            {"ok": False, "error": "YOLO is on for the whole gateway", "code": "gateway_yolo_on"},
            status=409,
        )
    raw_slot = body.get("slot")
    pressed = state._slots.get(raw_slot) if isinstance(raw_slot, str) and raw_slot else None
    # The pressed chat's pick count now, before the press waits its turn.
    seen = _pick_gens(state).get(_session_of(pressed), 0) if pressed is not None else None
    # One press at a time, saved and applied whole: a newer press never finishes
    # before an older one is still writing its chats.
    async with _all_chats_lock(state):
        return await _press_all_chats(state, mode, pressed, seen)


def _all_chats_lock(state: Any) -> asyncio.Lock:
    lock = getattr(state, _ALL_CHATS_LOCK_ATTR, None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        setattr(state, _ALL_CHATS_LOCK_ATTR, lock)
    return lock


async def _press_all_chats(
    state: DashboardState, mode: str, pressed: Any, pressed_seen: int | None
) -> web.Response:
    from kiro_crew.dashboard import yolo_migration
    from kiro_crew.sel import sel

    try:
        # This press is newer than an old-YOLO move still waiting for the chats.
        if not await asyncio.to_thread(yolo_migration.cancel):
            from kiro_crew import kept_grants

            state.notify(
                "safety", "An approval-mode change may not be saved to disk", kept_grants.NOT_SAVED
            )
        await _write_default(mode)
    except Exception:
        logger.warning("Could not save the All chats mode", exc_info=True)
        return web.json_response(
            {"ok": False, "error": "could not save", "code": "all_chats_write_failed"},
            status=500,
        )
    try:
        sel().log_api_access(
            caller=_SEL_CALLER,
            operation=f"all_chats_mode:{mode}",
            outcome="enabled",
            resources=getattr(pressed, "key", ""),
        )
    except Exception:
        logger.warning("SEL audit failed for the All chats mode", exc_info=True)
    applied = await apply_all_chats(state, mode, pressed, pressed_seen)
    return web.json_response({"ok": True, "mode": mode, "applied": applied})


async def set_yolo_scope(state: DashboardState, scope: str, *, source: str = "dashboard") -> str:
    """Move YOLO to *scope*. Returns ``""`` or an error code. MAY BLOCK briefly."""
    from kiro_crew.dashboard.chat_handlers import apply_approval_mode, finish_approval_change
    from kiro_crew.safety_override import safety_override, yolo_policy_permits

    if scope != chat_yolo.SCOPE_OFF and not yolo_policy_permits():
        return "mode_disabled_by_policy"
    if scope == chat_yolo.SCOPE_GATEWAY:
        # The picker's own all-chats YOLO write: it arms the gateway grant and
        # answers every waiting card a live YOLO would not have drawn. Armed
        # before the chats' own grants end, so no chat drops out of YOLO between.
        answer = await apply_approval_mode(
            state,
            mode="yolo",
            slot=None,
            slot_key=None,
            request_app="",
            cron_creator="",
            audit_caller=lambda _label: f"{source}:yolo_scope",
            owner_set=True,
        )
        if answer.status != 200:
            return "mode_disabled_by_policy" if answer.status == 403 else "activation_refused"
        await asyncio.to_thread(chat_yolo.set_available, False, reason="scope_gateway")
    else:
        if safety_override().has_grant():
            await asyncio.to_thread(safety_override().deactivate, source)
        await asyncio.to_thread(
            chat_yolo.set_available, scope == chat_yolo.SCOPE_CHAT, reason=f"scope_{scope}"
        )
    await finish_approval_change(state)
    if not chat_yolo.last_write_saved():
        from kiro_crew import kept_grants

        # The scope is in force; a restart may not keep it.
        state.notify("safety", "A YOLO setting may not be saved to disk", kept_grants.NOT_SAVED)
    return ""


async def api_yolo_scope(request: web.Request) -> web.Response:
    """POST /api/chat/yolo-scope: Settings > Security's YOLO card (module docstring)."""
    from kiro_crew.dashboard.chat_handlers import read_bounded_json

    denied = _owner_only(request, "yolo_scope_owner_only")
    if denied is not None:
        return denied
    state: DashboardState = request.app["state"]
    body, err = await read_bounded_json(request)
    if err is not None:
        return err
    assert body is not None
    scope = body.get("scope")
    if scope not in chat_yolo.SCOPES:
        return web.json_response(
            {"ok": False, "error": "unknown scope", "code": "unknown_yolo_scope"}, status=400
        )
    code = await set_yolo_scope(state, scope)
    if code:
        return web.json_response(
            {"ok": False, "error": code, "code": code},
            status=403 if code == "mode_disabled_by_policy" else 503,
        )
    return web.json_response({"ok": True, "scope": chat_yolo.scope()})


async def chat_yolo_pick(
    state: DashboardState,
    slot: Any,
    *,
    owner_set: bool,
    audit_caller: Callable[[str], str],
    pick: Pick = _NO_PICK,
) -> web.Response:
    """Turn on *slot*'s own YOLO (the picker's red YOLO item while YOLO is per chat).

    *pick* is this request's :func:`begin_pick`: the grant is refused once a newer
    pick in the chat began, so an older YOLO request never undoes a newer pick.
    """
    from kiro_crew.dashboard.chat_handlers import (
        _audit_yolo_override,
        _sweep_pending_approvals,
        end_approve_for_me,
        finish_approval_change,
    )
    from kiro_crew.dashboard.child_deny_override import sweep_yolo_override_cards
    from kiro_crew.dashboard.deny_override import slot_is_owners
    from kiro_crew.dashboard.kas_workflow_triggers import recheck_step_approvals
    from kiro_crew.safety_override import yolo_policy_permits

    if not owner_set:
        return web.json_response(
            {"ok": False, "error": "only the owner turns on YOLO", "code": "chat_yolo_owner_only"},
            status=403,
        )
    if slot is None or not slot_is_owners(slot):
        return web.json_response(
            {
                "ok": False,
                "error": "YOLO per chat is offered only on a chat you drive here",
                "code": "chat_yolo_not_offered",
            },
            status=409,
        )
    session = _session_of(slot)
    if not await asyncio.to_thread(
        chat_yolo.arm, session, slot.key, pick=pick.gen or 0, current=pick.is_newest
    ):
        if not yolo_policy_permits():
            return web.json_response(
                {"ok": False, "error": "disabled by policy", "code": "mode_disabled_by_policy"},
                status=403,
            )
        return web.json_response(
            {"ok": False, "error": "YOLO could not be turned on", "code": "chat_yolo_refused"},
            status=503,
        )
    if not pick.is_newest():
        # A newer pick in this chat began while this one armed: it decides the mode,
        # so this one touches no own-pick mark and no Approve for me key, and takes
        # back its grant unless a newer pick armed one since.
        await asyncio.to_thread(chat_yolo.end, session, after_pick=pick.gen)
        return web.json_response(
            {"ok": False, "error": "a newer pick ended this YOLO", "code": "chat_yolo_superseded"},
            status=409,
        )
    note_own_pick(state, slot, True)
    sharing = [s for s in list(state._slots.values()) if _session_of(s) == session]
    await end_approve_for_me(state, sharing)
    if not chat_yolo.live(session) or not pick.is_newest():
        # A newer pick in this chat (or a deny) ended the grant while this one
        # awaited: its waiting cards are not YOLO's to answer. No await from this
        # check to the end of the sweeps below, so nothing can end it between.
        return web.json_response(
            {"ok": False, "error": "a newer pick ended this YOLO", "code": "chat_yolo_superseded"},
            status=409,
        )
    swept: set[str] = set()
    for s in sharing:
        _sweep_pending_approvals(state, s, "yolo", audit_caller)
        swept.add(s.key)
    # Its sub-agents' override cards wait in the gateway's coordinator, not the chat.
    sweep_yolo_override_cards(
        state, lambda aid: _audit_yolo_override(audit_caller, aid), session=session
    )
    await finish_approval_change(state)
    # The own-pick mark is in the kept-chats record before the answer, as for any pick.
    await record_or_notify(state)
    await recheck_step_approvals(swept)
    return web.json_response({"ok": True, "mode": "yolo", "scope": chat_yolo.SCOPE_CHAT})


async def before_pick(
    state: DashboardState,
    mode: str,
    slot: Any,
    *,
    owner_set: bool,
    audit_caller: Callable[[str], str],
    pick: Pick = _NO_PICK,
) -> web.Response | None:
    """``POST /api/chat/mode``'s per-chat YOLO: the answer, or ``None`` to go on.

    ``yolo`` while the scope is per chat arms the named chat's own YOLO and never
    the gateway grant; an unnamed chat is refused there.
    """
    if mode != "yolo" or chat_yolo.scope() != chat_yolo.SCOPE_CHAT:
        return None
    if slot is None:
        return web.json_response(
            {"ok": False, "error": "YOLO per chat needs a chat", "code": "slot_required"},
            status=400,
        )
    return await chat_yolo_pick(
        state, slot, owner_set=owner_set, audit_caller=audit_caller, pick=pick
    )


async def after_pick(
    state: DashboardState, slot: Any, *, owner_set: bool, pick: Pick = _NO_PICK
) -> None:
    """After a mode was picked in one chat: end its own YOLO, and mark the pick as its own.

    Only the owner's own pick is the chat's own; any pick in the chat ends its YOLO.
    A pick for every chat (no *slot*) ends every chat's own YOLO, as it ends the
    gateway grant; its policies are re-derived by the change callback. *pick* is
    this pick's :func:`begin_pick`: a grant a newer pick in the chat armed meanwhile
    is left alone, checked under the grant store's lock.
    """
    if slot is None:
        await asyncio.to_thread(chat_yolo.end_all, reason="picked")
        await record_or_notify(state)
        return
    from kiro_crew.dashboard.chat_trust_restart import note_trust_changed

    await asyncio.to_thread(chat_yolo.end, _session_of(slot), after_pick=pick.gen)
    if owner_set:
        note_own_pick(state, slot, True)
    # Approve for me lives in a key set, not a slot flag: record the change now,
    # and write the record before the pick is answered, so a crash right after
    # the answer still restores the mode it acknowledged.
    note_trust_changed()
    await record_or_notify(state)


async def api_yolo_migration_notice_dismiss(request: web.Request) -> web.Response:
    """POST /api/chat/yolo-migration-notice/dismiss: the owner closed the one-time banner."""
    from kiro_crew.dashboard import yolo_migration

    denied = _owner_only(request, "yolo_migration_owner_only")
    if denied is not None:
        return denied
    await asyncio.to_thread(yolo_migration.dismiss)
    request.app["state"].push_slots_update()
    return web.json_response({"ok": True})
