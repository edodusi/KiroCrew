"""Chats an app opens in the owner's sidebar: ``crew.chat`` on ``POST /v1/conversations``,
and ``POST /v1/conversations/{conversation_id}/archive``.

A conversation an app's grant creates with ``crew.chat`` is also one chat in the
owner's dashboard. The chat is a slot of its own, opened when the conversation is
made, under the key ``resp-g-c-<conversation hex>`` (``crew_api_work_chat_terms``). It
belongs to the grant: its ``app`` is the grant's claim, so every tool call in it waits
for the owner as in any turn of a grant, whoever typed the message. Its row in the
sidebar carries the app's name (``crew_chat_app`` on the slot and its metadata line).

* Who: an app credential whose grant holds ``chats:write`` (403 ``insufficient_scope``
  otherwise) while the ``installed_app_crew_api`` feature preview is on. With the
  preview off, ``crew.chat`` is ignored as any unknown key is, and the answer carries
  no ``crew.chat``. The machine owner has the dashboard and is answered 400.
* ``crew.chat`` holds ``title`` (at most 80 characters), ``folder`` (a name, at most
  100) and ``tags`` (names in the owner's tag list). The folder is the one this grant
  made under that name, made when there is none; the owner's own folders are never
  used. A tag the owner's list does not hold, or that the owner's tag rules keep
  from an app, is 400 ``invalid_request``.
* A chat whose slot could not be saved is 503 ``instance_unavailable`` and leaves no
  slot, no record and no folder it made.
* Each turn of the conversation runs in that slot (``crew_api_responses``), one at a
  time: a turn while one runs, the owner's included, is 409 ``response_in_progress``.
  A turn after the owner closed the chat is 409 ``chat_closed``, after an archive 409
  ``chat_archived``, and one that names another Bot than the chat's last turn 409
  ``chat_bot_fixed``.
* Archive closes the slot as the tab's close button does (``close_slot``): the
  owner's History keeps the transcript. The conversation stays readable with
  ``crew.chat.state`` ``archived``. ``DELETE`` archives first.

Opening a chat is charged to the grant's session-create budget
(``create_rate_limit.SESSION_CREATE``): past it, 429 ``rate_limited``. Its live
slots count against ``session.max_per_creator`` as a session creator's do
(``creator_slot_cap_refusal``): past it, 429 ``concurrency_limit``.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Final

from aiohttp import web

from kiro_crew.dashboard import crew_api_work_chat_terms as terms
from kiro_crew.dashboard.crew_api_app_turn import LOCAL_GRANT_APP_PREFIX, session_memory_mode
from kiro_crew.dashboard.crew_api_scopes import CREDENTIAL_KEY

logger = logging.getLogger(__name__)

#: A chat's ``state``: open in the sidebar, archived by its app, or closed by the owner.
OPEN: Final = "open"
ARCHIVED: Final = "archived"
CLOSED: Final = "closed"
_FIELDS: Final = frozenset({"slot", "title", "folder", "tags", "archived"})


class ChatRefused(Exception):
    """Why a chat is not opened, driven or archived: the status, code and message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ChatAsk:
    """What ``crew.chat`` asked for, checked."""

    title: str
    folder: str
    tags: tuple[str, ...]


def _preview_on() -> bool:
    from kiro_crew import edition_locks
    from kiro_crew.apps.crew_api_grant import PREVIEW_NAME

    return bool(edition_locks.preview_on(PREVIEW_NAME))


def _text(given: Any, name: str, most: int) -> str:
    if given is None:
        return ""
    if not isinstance(given, str) or len(given.strip()) > most:
        raise ChatRefused(400, "invalid_request", f"crew.chat.{name} is a string of at most {most}")
    text = given.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ChatRefused(400, "invalid_request", f"crew.chat.{name} holds a control character")
    return text


def asked(request: web.Request, body: dict[str, Any]) -> ChatAsk | None:
    """The chat *body* asks for, ``None`` when it asks for none or the preview is off.

    Raises :class:`ChatRefused` for a caller that may not open one and for a
    ``crew.chat`` of the wrong shape. Reads the live config.
    """
    crew = body.get("crew")
    if crew is None or (isinstance(crew, dict) and "chat" not in crew):
        return None
    if not _preview_on():
        return None
    if not isinstance(crew, dict) or not isinstance(crew["chat"], dict):
        raise ChatRefused(400, "invalid_request", "crew.chat must be an object")
    chat = crew["chat"]
    if set(chat) - {"title", "folder", "tags"}:
        raise ChatRefused(400, "invalid_request", "crew.chat holds title, folder and tags only")
    credential = request.get(CREDENTIAL_KEY)
    if credential is None:
        raise ChatRefused(
            400, "invalid_request", "crew.chat opens a chat for an app; the owner has the dashboard"
        )
    if not credential.allows(terms.SCOPE):
        raise ChatRefused(403, "insufficient_scope", f"needs {terms.SCOPE}")
    folder = _text(chat.get("folder"), "folder", terms.FOLDER_MAX)
    if folder.startswith(".") or "/" in folder or "\\" in folder:
        raise ChatRefused(400, "invalid_request", "crew.chat.folder is a name, not a path")
    tags = chat.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
        raise ChatRefused(400, "invalid_request", "crew.chat.tags is a list of tag names")
    # One name per tag, its first spelling kept: tag names match case-insensitively.
    firsts: dict[str, str] = {}
    for tag in tags:
        firsts.setdefault(tag.strip().casefold(), tag.strip())
    return ChatAsk(
        title=_text(chat.get("title"), "title", terms.TITLE_MAX),
        folder=folder,
        tags=tuple(firsts.values()),
    )


def slot_key(conversation_id: str) -> str:
    return terms.SLOT_PREFIX + conversation_id.removeprefix("conv_")


def checked(raw: Any, conversation_id: str) -> bool:
    """Whether *raw* is a stored ``chat`` field of conversation *conversation_id*."""
    return (
        isinstance(raw, dict)
        and set(raw) == _FIELDS
        and raw["slot"] == slot_key(conversation_id)
        and isinstance(raw["title"], str)
        and isinstance(raw["folder"], str)
        and isinstance(raw["tags"], list)
        and all(isinstance(tag, str) for tag in raw["tags"])
        and isinstance(raw["archived"], bool)
    )


def record_of(ask: ChatAsk, conversation_id: str) -> dict[str, Any]:
    """The ``chat`` field a conversation record keeps of *ask*."""
    return {
        "slot": slot_key(conversation_id),
        "title": ask.title,
        "folder": ask.folder,
        "tags": list(ask.tags),
        "archived": False,
    }


def chat_state(chat: dict[str, Any], slots: Any) -> str:
    """:data:`ARCHIVED`, :data:`OPEN` while its slot is live, else :data:`CLOSED`."""
    if chat["archived"]:
        return ARCHIVED
    return OPEN if slots is not None and chat["slot"] in slots else CLOSED


def served(chat: dict[str, Any], slots: Any) -> dict[str, Any]:
    """The ``crew.chat`` of a Conversation."""
    return {
        "title": chat["title"],
        "folder": chat["folder"] or None,
        "tags": list(chat["tags"]),
        "state": chat_state(chat, slots),
    }


async def _folder_id(state: Any, name: str, claim: str) -> tuple[str, bool]:
    """The id of the top-level folder *claim* made under *name*, and whether this call made it.

    Looked up and made under the folders lock, so parallel opens naming one absent
    folder make it once.
    """
    from kiro_crew.dashboard.chat_folders_records import FolderCapError, create_folder_record

    try:
        made = await create_folder_record(state, name=name, request_app=claim, reuse_own_name=True)
    except FolderCapError:
        raise ChatRefused(
            403, "folder_limit_reached", "the sidebar holds the most folders it can"
        ) from None
    return str(made["id"]), not made.get("reused")


async def _drop_unused_folder(state: Any, folder_id: str) -> None:
    """Remove folder *folder_id*, which this open made, while no slot or folder uses it."""

    def _drop(folders: list[dict[str, Any]]) -> tuple[bool, None]:
        in_use = any(getattr(slot, "folder_id", "") == folder_id for slot in state._slots.values())
        if in_use or any(str(f.get("parent_id") or "") == folder_id for f in folders):
            return False, None
        before = len(folders)
        folders[:] = [f for f in folders if str(f.get("id") or "") != folder_id]
        return len(folders) != before, None

    try:
        await state.mutate_folders(_drop)
    except Exception:  # noqa: BLE001 - the refusal it follows is the answer
        logger.warning("Crew API chat folder %s was not removed", folder_id, exc_info=True)


async def _tag_ids(state: Any, names: tuple[str, ...]) -> list[str]:
    """The ids of the owner's tags *names*, judged as an app's tag write is."""
    from kiro_crew.dashboard.chat_tag_grants import capture_grants_snapshot, refresh_cache
    from kiro_crew.dashboard.chat_tags_policy import agent_slot_tags_refusal

    if not names:
        return []
    by_name = {str(tag.get("name") or "").lower(): tag.get("id") for tag in state._tags}
    ids: list[str] = []
    for name in names:
        tag_id = by_name.get(name.lower())
        if not isinstance(tag_id, str):
            raise ChatRefused(
                400,
                "invalid_request",
                "crew.chat.tags names a tag the owner's tag list does not hold",
            )
        if tag_id not in ids:
            ids.append(tag_id)
    # Read the store first, as every agent tag write does: the snapshot only
    # serves the installed cache, which is empty until something reads the store.
    await asyncio.to_thread(refresh_cache)
    snapshot = await asyncio.to_thread(capture_grants_snapshot)
    if agent_slot_tags_refusal(state, [], ids, snapshot) is not None:
        raise ChatRefused(
            400, "invalid_request", "the owner's tag rules keep a tag of crew.chat.tags from an app"
        )
    return ids


@asynccontextmanager
async def open_chat(request: web.Request, conversation_id: str, ask: ChatAsk) -> AsyncIterator[Any]:
    """Keep a newborn unpublished until the caller writes its conversation record.

    Every failure unwinds inside the push suspension, before any sidebar frame.
    """
    from kiro_crew.dashboard import local_authorization
    from kiro_crew.dashboard.chat_handlers import (
        _persist_birth_line,
        _retract_failed_newborn,
        drained_to_thread,
        slot_history_key,
    )
    from kiro_crew.dashboard.create_rate_limit import SESSION_CREATE, allow_create
    from kiro_crew.dashboard.crew_api_responses import MAX_LIVE_SLOTS
    from kiro_crew.dashboard.state import creator_slot_cap_refusal

    state = request.app["state"]
    credential = request[CREDENTIAL_KEY]
    claim = LOCAL_GRANT_APP_PREFIX + credential.grant_id
    if state.live_slot_count() >= MAX_LIVE_SLOTS:
        raise ChatRefused(429, "concurrency_limit", "too many sessions are live")
    # The per-creator cap the session-control verbs use: the grant is charged the
    # slots whose app it is (``creator_slot_count``), so one app cannot fill the table.
    if (cap_reason := creator_slot_cap_refusal(state, claim)) is not None:
        raise ChatRefused(429, "concurrency_limit", cap_reason)
    if not allow_create(SESSION_CREATE, claim):
        raise ChatRefused(429, "rate_limited", "this app opened too many chats just now")
    try:
        authorization = local_authorization.gateway_local_authorization()
        grant = await asyncio.to_thread(authorization.grant, credential.grant_id)
        memory = await asyncio.to_thread(authorization.memory_setting, credential.grant_id)
    except Exception:  # noqa: BLE001 - no record text is kept
        raise ChatRefused(503, "instance_unavailable", "the grant record is unavailable") from None
    if grant is None:
        raise ChatRefused(403, "grant_paused", "the grant does not work now")
    # Finish all read-only checks before creating a slot or a folder.
    tag_ids = await _tag_ids(state, ask.tags)
    key = slot_key(conversation_id)
    if state.get_slot(key) is not None:
        raise ChatRefused(500, "internal_error", "the chat could not be opened")
    # Grant and tag reads yield. Reserve the last place before the folder step,
    # with no await between these checks and the slot allocation.
    if state.live_slot_count() >= MAX_LIVE_SLOTS:
        raise ChatRefused(429, "concurrency_limit", "too many sessions are live")
    if (cap_reason := creator_slot_cap_refusal(state, claim)) is not None:
        raise ChatRefused(429, "concurrency_limit", cap_reason)
    with state.suspend_slots_push():
        slot = state.get_or_create_slot(key, app=claim, memory_mode=session_memory_mode(memory))
        # Push suspension alone does not hide the slot from direct snapshot readers.
        state.begin_slot_construction(key)
        folder_id, folder_made = "", False
        saved = committed = False
        try:
            if ask.folder:
                folder_id, folder_made = await _folder_id(state, ask.folder, claim)
            setattr(
                slot,
                terms.LABEL_ATTR,
                {"id": credential.grant_id, "name": str(grant["client_name"])},
            )
            if ask.title:
                slot.title = ask.title
                slot._titled = True
            slot.folder_id = folder_id
            slot.tags = tag_ids
            slot._dirty = True
            saved = await _persist_birth_line(state, slot)
            if not saved:
                raise ChatRefused(503, "instance_unavailable", "the chat could not be saved")
            # _created writes the record here. Its failure uses this same unwind.
            yield slot
            committed = True
        finally:
            if not committed:
                # A saved birth must stay closed after restart, as the old orphan
                # close did. A failed birth has no History entry to close.
                if saved:
                    try:
                        # close_slot requires a published slot; this newborn must
                        # stay hidden until it is retracted, including during IO.
                        await drained_to_thread(
                            state.conversation_log.update_metadata,
                            slot_history_key(slot),
                            {"closed": True},
                        )
                    except Exception:  # noqa: BLE001 - preserve the create refusal
                        logger.warning("Crew API chat %s could not be closed on disk", key)
                _retract_failed_newborn(state, slot)
                if folder_made:
                    await _drop_unused_folder(state, folder_id)
            state.end_slot_construction(key)
            state.push_slots_update()


def slot_for_turn(state: Any, chat: dict[str, Any], claim: str) -> Any:
    """The live slot a turn of *chat* runs in, or :class:`ChatRefused`."""
    if chat["archived"]:
        raise ChatRefused(409, "chat_archived", "the chat was archived")
    slot = state.get_slot(chat["slot"])
    if slot is None or getattr(slot, "_app", "") != claim or slot.is_closing:
        raise ChatRefused(409, "chat_closed", "the owner closed the chat")
    if slot.running or (slot.task is not None and not slot.task.done()):
        raise ChatRefused(409, "response_in_progress", "a turn is running in the chat")
    return slot


async def close(state: Any, chat: dict[str, Any], claim: str) -> None:
    """Close *chat*'s slot as the tab's close button does; nothing when it is gone.

    Raises :class:`ChatRefused` while a turn runs in it, the owner's included, and
    when the close did not commit.
    """
    from kiro_crew.dashboard.chat_handlers import close_slot

    slot = state.get_slot(chat["slot"])
    if slot is None or getattr(slot, "_app", "") != claim:
        return
    if slot.running or (slot.task is not None and not slot.task.done()):
        raise ChatRefused(409, "response_in_progress", "a turn is running in the chat")
    try:
        await close_slot(state, slot, slot.key)
    except Exception:  # noqa: BLE001 - the gateway put the slot back
        logger.warning("Crew API chat %s did not close", chat["slot"], exc_info=True)
        raise ChatRefused(503, "instance_unavailable", "the chat could not be closed") from None
