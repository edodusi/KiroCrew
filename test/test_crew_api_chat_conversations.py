"""``crew.chat`` on ``POST /v1/conversations`` and ``POST .../archive``: an app opens a
chat the owner sees in the sidebar, drives it one turn at a time, and closes it.

The routes run on ``test_crew_api_grant_turn``'s harness, whose middleware sets what
token auth sets for a verified credential and whose stand-in for ``_run_chat`` writes
rows to the slot a turn runs in.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock

import pytest
from test_crew_api_approvals import _native
from test_crew_api_grant_turn import (  # noqa: F401 -- the autouse fixture registers by import
    AS_OWNER,
    BOT,
    GRANT,
    OTHER_GRANT,
    _as_grant,
    _contract_error,
    _hermetic_home,
)
from test_crew_api_grant_turn import client as _grant_turn_client
from test_crew_api_grant_turn import grants as _grants_fixture
from test_crew_api_response_cancel_app import _Held
from test_slot_metadata_codec import _read_back, _slot_folds, _state

from kiro_crew.dashboard import chat_tag_grants, create_rate_limit
from kiro_crew.dashboard import crew_api_chat_conversations as work_chats
from kiro_crew.dashboard import crew_api_conversations
from kiro_crew.dashboard import crew_api_response_cancel as cancel
from kiro_crew.dashboard import crew_api_responses as responses
from kiro_crew.dashboard.chat_turn.queue_drain import _mark_turn_end
from kiro_crew.dashboard.chat_utils import TURN_END_WIRE_CLS
from kiro_crew.dashboard.crew_api_approvals import _records, gateway_approval_index
from kiro_crew.dashboard.crew_api_conversations import CONVERSATIONS_KEY, Caller
from kiro_crew.dashboard.slot_buffers import drain_stale_pending
from kiro_crew.dashboard.slot_persistence import metadata_codec as codec
from kiro_crew.dashboard.state_parts import slot_directory
from kiro_crew.testing.wait import async_wait_until, await_until

client = _grant_turn_client
_base_grants = _grants_fixture

WRITE = "responses:write bots:chat chats:write"
CLAIM = f"local-grant:{GRANT}"
PATH = "/v1/conversations"


@pytest.fixture
def grants(_base_grants) -> Mock:
    """The harness's grant store, which also answers :meth:`grant` for the label."""
    store = _base_grants
    store.grant = Mock(side_effect=lambda grant_id: {"grant_id": grant_id, "client_name": "Notely"})
    return store


@pytest.fixture(autouse=True)
def _preview_on(_floor_monkeypatch):
    _floor_monkeypatch.setattr(work_chats, "_preview_on", lambda: True)
    _floor_monkeypatch.setattr(create_rate_limit, "allow_create", lambda verb, key: True)


async def _open(client, chat: Any, scopes: str = WRITE, grant: str = GRANT, **extra: Any):
    body = {"metadata": {}, "crew": {"chat": chat}, **extra}
    response = await client.post(PATH, json=body, headers=_as_grant(grant, scopes))
    return response, await response.json()


async def _turn(client, conversation: str, text: str = "hello", model: str = BOT):
    response = await client.post(
        "/v1/responses",
        json={"model": model, "input": text, "conversation": conversation},
        headers=_as_grant(scopes=WRITE),
    )
    return response, await response.json()


def _slot_of(client, conversation: str) -> Any:
    return client.state._slots.get("resp-g-c-" + conversation.removeprefix("conv_"))


@pytest.mark.asyncio
async def test_an_app_opens_a_chat_its_grant_owns_with_its_name(client) -> None:
    # The store a boot seeds; with none on disk every agent tag write is refused.
    assert chat_tag_grants.seed_default_grants([])
    client.state._tags = [{"id": "tag1", "name": "needs-review"}]
    response, body = await _open(
        client, {"title": "  Fix issue 123 ", "folder": "Issue bot", "tags": ["Needs-Review"]}
    )

    assert response.status == 200, body
    assert body["crew"]["chat"] == {
        "title": "Fix issue 123",
        "folder": "Issue bot",
        "tags": ["Needs-Review"],
        "state": "open",
    }
    slot = _slot_of(client, body["id"])
    assert slot is not None
    assert (slot._app, slot.title, slot.tags) == (CLAIM, "Fix issue 123", ["tag1"])
    assert slot._crew_chat_app == {"id": GRANT, "name": "Notely"}
    assert slot.memory_mode == "incognito"
    # Shown in the sidebar: not a request's own session that nobody views.
    assert not getattr(slot, "_dashboard_card_exempt", False)
    (folder,) = [f for f in client.state._folders if f["id"] == slot.folder_id]
    assert (folder["name"], folder["owner_app"]) == ("Issue bot", CLAIM)
    record = client.app[CONVERSATIONS_KEY].load(body["id"], Caller(GRANT))
    assert record["chat"]["slot"] == slot.key
    assert slot.to_dict()["crew_chat_app"] == {"id": GRANT, "name": "Notely"}


@pytest.mark.asyncio
async def test_a_second_chat_uses_the_grants_folder_and_never_the_owners(client) -> None:
    client.state._folders.append({"id": "own1", "name": "Issue bot", "parent_id": ""})
    _r, first = await _open(client, {"folder": "Issue bot"})
    _r, second = await _open(client, {"folder": "issue BOT"})

    one, two = _slot_of(client, first["id"]), _slot_of(client, second["id"])
    assert one.folder_id == two.folder_id != "own1"
    assert [f["id"] for f in client.state._folders if f["name"].casefold() == "issue bot"] == [
        "own1",
        one.folder_id,
    ]


@pytest.mark.asyncio
async def test_parallel_opens_naming_one_new_folder_make_it_once(client, monkeypatch) -> None:
    client.state._folders.append({"id": "own1", "name": "Issue bot", "parent_id": ""})
    both_checked = asyncio.Event()
    arrivals = 0

    async def _tags(state, names):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_checked.set()
        await both_checked.wait()
        return []

    # Both opens reach the folder step before either has made the folder.
    monkeypatch.setattr(work_chats, "_tag_ids", _tags)
    results = await await_until(
        asyncio.gather(
            _open(client, {"folder": "Issue bot"}), _open(client, {"folder": "issue BOT"})
        ),
        what="the parallel chat opens",
    )

    assert [response.status for response, _body in results] == [200, 200]
    one, two = (_slot_of(client, body["id"]) for _response, body in results)
    assert one.folder_id == two.folder_id != "own1"
    named = [f for f in client.state._folders if f["name"].casefold() == "issue bot"]
    assert [f["id"] for f in named] == ["own1", one.folder_id]
    assert "owner_app" not in named[0]


@pytest.mark.asyncio
async def test_a_chat_that_is_not_saved_is_refused_and_leaves_nothing(client, monkeypatch) -> None:
    from kiro_crew.dashboard import crew_api_conversations

    audit = Mock(spec=["log_api_access"])
    monkeypatch.setattr(crew_api_conversations, "sel", lambda: audit)

    async def _not_saved(state, slot):
        return False

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers._persist_birth_line", _not_saved)
    slots, folders = set(client.state._slots), list(client.state._folders)

    response, body = await _open(client, {"title": "x", "folder": "Issue bot"})

    _contract_error(response, body, 503, "instance_unavailable")
    audit.log_api_access.assert_any_call(
        caller=f"app:{GRANT}",
        operation=crew_api_conversations.CREATE_OPERATION,
        outcome="denied",
        source="crew_api",
        resources="status=503",
        error="instance_unavailable",
    )
    assert body["error"]["message"] == "the chat could not be saved"
    assert set(client.state._slots) == slots
    assert client.state._folders == folders
    assert client.app[CONVERSATIONS_KEY].listed(Caller(GRANT)) == []


@pytest.mark.asyncio
async def test_a_folder_another_chat_uses_stays_when_an_open_is_not_saved(
    client, monkeypatch
) -> None:
    _r, first = await _open(client, {"folder": "Issue bot"})
    folders = list(client.state._folders)

    async def _not_saved(state, slot):
        return False

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers._persist_birth_line", _not_saved)
    response, body = await _open(client, {"folder": "Issue bot"})

    _contract_error(response, body, 503, "instance_unavailable")
    assert client.state._folders == folders
    assert _slot_of(client, first["id"]).folder_id in {f["id"] for f in folders}


@pytest.mark.asyncio
async def test_tags_that_differ_only_in_case_are_one_tag(client) -> None:
    assert chat_tag_grants.seed_default_grants([])
    client.state._tags = [{"id": "tag1", "name": "urgent"}]

    response, body = await _open(client, {"tags": ["urgent", "Urgent"]})

    assert response.status == 200, body
    assert body["crew"]["chat"]["tags"] == ["urgent"]
    assert _slot_of(client, body["id"]).tags == ["tag1"]
    record = client.app[CONVERSATIONS_KEY].load(body["id"], Caller(GRANT))
    assert record["chat"]["tags"] == ["urgent"]


@pytest.mark.asyncio
async def test_with_the_preview_off_crew_chat_is_ignored(client, monkeypatch) -> None:
    monkeypatch.setattr(work_chats, "_preview_on", lambda: False)
    response, body = await _open(client, {"title": "x"})

    assert response.status == 200, body
    assert "chat" not in body["crew"]
    assert _slot_of(client, body["id"]) is None
    assert "chat" not in client.app[CONVERSATIONS_KEY].load(body["id"], Caller(GRANT))


@pytest.mark.parametrize(
    ("chat", "scopes", "status", "code"),
    [
        ({"title": "x"}, "responses:write bots:chat", 403, "insufficient_scope"),
        ("x", WRITE, 400, "invalid_request"),
        ({"title": "x", "model": "y"}, WRITE, 400, "invalid_request"),
        ({"title": "x" * 81}, WRITE, 400, "invalid_request"),
        ({"folder": "a/b"}, WRITE, 400, "invalid_request"),
        ({"folder": ".hidden"}, WRITE, 400, "invalid_request"),
        ({"folder": "a\x07b"}, WRITE, 400, "invalid_request"),
        ({"tags": "x"}, WRITE, 400, "invalid_request"),
        ({"tags": ["nobody-has-this"]}, WRITE, 400, "invalid_request"),
    ],
)
@pytest.mark.asyncio
async def test_a_chat_that_is_refused_leaves_nothing(
    client, monkeypatch, chat, scopes, status, code
) -> None:
    audit = Mock(spec=["log_api_access"])
    monkeypatch.setattr(crew_api_conversations, "sel", lambda: audit)
    before = set(client.state._slots)
    response, body = await _open(client, chat, scopes=scopes)

    _contract_error(response, body, status, code)
    audit.log_api_access.assert_called_once_with(
        caller=f"app:{GRANT}",
        operation=crew_api_conversations.CREATE_OPERATION,
        outcome="denied",
        source="crew_api",
        resources=f"status={status}",
        error=code,
    )
    assert set(client.state._slots) == before
    assert client.app[CONVERSATIONS_KEY].listed(Caller(GRANT)) == []


@pytest.mark.asyncio
async def test_a_reserved_tag_is_refused_when_the_grants_cache_is_cold(client, monkeypatch) -> None:
    # After a restart the store holds the owner's row but nothing has read it yet.
    chat_tag_grants.mint_grant("mine", policy="none", status=False)
    monkeypatch.setattr(chat_tag_grants, "_cache", None)
    client.state._tags = [{"id": "mine", "name": "owner-only"}]
    before = set(client.state._slots)

    response, body = await _open(client, {"tags": ["owner-only"]})

    _contract_error(response, body, 400, "invalid_request")
    assert "tag rules" in body["error"]["message"]
    assert set(client.state._slots) == before


@pytest.mark.asyncio
async def test_the_owner_has_the_dashboard_and_is_refused_crew_chat(client) -> None:
    response = await client.post(PATH, json={"crew": {"chat": {}}}, headers=AS_OWNER)
    _contract_error(response, await response.json(), 400, "invalid_request")


@pytest.mark.asyncio
async def test_opening_chats_is_charged_to_the_grants_session_budget(client, monkeypatch) -> None:
    asked: list[tuple[str, str]] = []

    def _over(verb: str, key: str) -> bool:
        asked.append((verb, key))
        return False

    monkeypatch.setattr(create_rate_limit, "allow_create", _over)
    response, body = await _open(client, {"title": "x"})

    _contract_error(response, body, 429, "rate_limited")
    assert asked == [(create_rate_limit.SESSION_CREATE, CLAIM)]
    assert client.app[CONVERSATIONS_KEY].listed(Caller(GRANT)) == []


@pytest.mark.asyncio
async def test_an_app_past_the_per_creator_cap_is_429_and_opens_nothing(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(slot_directory, "max_slots_per_creator", lambda: 1)
    first, opened = await _open(client, {"title": "One"})
    assert first.status == 200, opened
    # The chat is charged to the grant, though it names no parent session.
    assert client.state.creator_slot_count(CLAIM) == 1
    assert not getattr(_slot_of(client, opened["id"]), "_created_by", "")
    slots, folders = set(client.state._slots), list(client.state._folders)

    response, body = await _open(client, {"title": "Two", "folder": "Issue bot"})

    _contract_error(response, body, 429, "concurrency_limit")
    assert CLAIM in body["error"]["message"]
    assert set(client.state._slots) == slots
    assert client.state._folders == folders
    assert [c["id"] for c in client.app[CONVERSATIONS_KEY].listed(Caller(GRANT))] == [opened["id"]]


@pytest.mark.parametrize("ceiling", ["creator", "global"])
@pytest.mark.asyncio
async def test_concurrent_opens_compete_for_the_last_slot(client, monkeypatch, ceiling) -> None:
    before = set(client.state._slots)
    if ceiling == "creator":
        monkeypatch.setattr(slot_directory, "max_slots_per_creator", lambda: 1)
    else:
        monkeypatch.setattr(responses, "MAX_LIVE_SLOTS", client.state.live_slot_count() + 1)
    both_checked = asyncio.Event()
    arrivals = 0

    async def _tags(state, names):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_checked.set()
        await both_checked.wait()
        return []

    # Both requests pass the early checks before either can allocate a slot.
    monkeypatch.setattr(work_chats, "_tag_ids", _tags)
    results = await await_until(
        asyncio.gather(_open(client, {"title": "One"}), _open(client, {"title": "Two"})),
        what="the competing chat opens",
    )
    assert sorted(response.status for response, _body in results) == [200, 429]
    (opened,) = [body for response, body in results if response.status == 200]
    (refusal,) = [(response, body) for response, body in results if response.status == 429]
    _contract_error(*refusal, 429, "concurrency_limit")
    assert set(client.state._slots) == before | {_slot_of(client, opened["id"]).key}
    assert [c["id"] for c in client.app[CONVERSATIONS_KEY].listed(Caller(GRANT))] == [opened["id"]]
    early_response, early_body = await _open(client, {"title": "Three"})
    _contract_error(early_response, early_body, 429, "concurrency_limit")
    assert refusal[1]["error"]["message"] == early_body["error"]["message"]
    assert arrivals == 2


@pytest.mark.asyncio
async def test_each_turn_runs_in_the_chat_with_only_its_own_input(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])

    first, one = await _turn(client, opened["id"], "first question")
    second, two = await _turn(client, opened["id"], "second question")

    assert (first.status, second.status) == (200, 200), (one, two)
    assert [entry["slot"] for entry in client.turn.entered] == [slot, slot]
    # The session holds what came before: no earlier turn is replayed into the prompt.
    assert "first question" not in client.turn.entered[1]["message"]
    assert "second question" in client.turn.entered[1]["message"]
    assert _slot_of(client, opened["id"]) is slot
    record = client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT))
    assert record["turns"] == [one["id"], two["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("in_chat", [True, False])
async def test_only_chat_prompts_reach_the_owners_live_sse_reader(client, in_chat) -> None:
    if in_chat:
        opened_response, opened = await _open(client, {"title": "Work"})
    else:
        opened_response = await client.post(PATH, json={}, headers=_as_grant(scopes=WRITE))
        opened = await opened_response.json()
    assert opened_response.status == 200, opened
    queue = client.state.register_sse()
    try:
        response, body = await _turn(client, opened["id"], "live app question")
        assert response.status == 200, body
        frames = []
        while not queue.empty():
            frame = queue.get_nowait()
            if frame.get("_type") == "chat_message" and frame.get("role") == "user":
                frames.append(frame)
        if in_chat:
            (frame,) = frames
            slot = _slot_of(client, opened["id"])
            assert frame["slot"] == slot.key
            assert frame["content"] == "live app question"
            assert frame["meta"] == next(
                row["meta"] for row in slot.messages if row["role"] == "user"
            )
        else:
            # A request's private session still emits no live user row.
            assert frames == []
    finally:
        client.state.unregister_sse(queue)


@pytest.mark.asyncio
async def test_a_turn_while_the_chat_runs_one_is_409_and_nothing_queues(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    slot._turn_admission_reserved = True  # the owner typed a message and its turn runs

    response, body = await _turn(client, opened["id"])

    _contract_error(response, body, 409, "response_in_progress")
    assert client.turn.entered == []


@pytest.mark.asyncio
async def test_the_chat_is_held_from_its_check_so_no_other_turn_starts_meanwhile(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    held: list[bool] = []

    async def _check(_request, _state, checked):
        # The engine check awaits: an owner's send landing here must find the chat busy.
        held.append(checked.running)
        return None

    monkeypatch.setattr(responses, "_engine_refusal", _check)
    response, body = await _turn(client, opened["id"])

    assert response.status == 200, body
    assert held == [True]
    # Released once the turn's task holds the chat, and after it ends.
    assert slot._turn_admission_reserved is False


@pytest.mark.asyncio
async def test_a_refused_turn_releases_the_chat(client, monkeypatch) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])

    async def _refuse(*_args):
        return responses.Refusal(503, "instance_unavailable", "sign in first")

    monkeypatch.setattr(responses, "_engine_refusal", _refuse)
    response, body = await _turn(client, opened["id"])

    _contract_error(response, body, 503, "instance_unavailable")
    assert (slot._turn_admission_reserved, slot.running) == (False, False)
    assert _slot_of(client, opened["id"]) is slot


@pytest.mark.asyncio
async def test_the_answer_ends_at_its_own_turn_and_spares_the_turn_queued_after_it(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    successor: list[asyncio.Task] = []

    async def _with_successor(state, turn_slot, message, **kwargs):
        # The owner typed during the app's turn: at its end the session's queue
        # marks the boundary and starts the owner's turn before the cycle's done row.
        turn_slot.append("chunk", "Mine.", "chunk")
        turn_slot.append(TURN_END_WIRE_CLS, "", TURN_END_WIRE_CLS)
        owners = asyncio.ensure_future(asyncio.Event().wait())
        successor.append(owners)
        turn_slot.task = owners
        turn_slot.append("chunk", "The owner's reply.", "chunk")

    monkeypatch.setattr(responses, "_run_chat", _with_successor)
    response, body = await _turn(client, opened["id"])

    assert response.status == 200, body
    assert body["output"][0]["content"][0]["text"] == "Mine."
    (owners,) = successor
    assert not owners.cancelled() and not owners.done()
    assert slot.task is owners
    owners.cancel()


def _owner_takes_over(successor: list[asyncio.Task], *, direct: bool):
    """A stand-in turn: the app's reply, its end, then the owner's turn in the session.

    *direct*: the owner's send found the session idle and ran at once, as
    ``chat_send`` does (a new epoch), instead of waiting in the session's queue.
    """

    async def _turn_then_owner(state, turn_slot, message, **kwargs):
        turn_slot.append("chunk", "Mine.", "chunk")
        turn_slot.append(TURN_END_WIRE_CLS, "", TURN_END_WIRE_CLS)
        if direct:
            turn_slot.append("done", "", "done")
            drain_stale_pending(turn_slot)
            turn_slot.append("user", "the owner's words", "msg msg-u")
        owners = asyncio.ensure_future(asyncio.Event().wait())
        successor.append(owners)
        turn_slot.task = owners
        turn_slot.append("chunk", "The owner's reply.", "chunk")

    return _turn_then_owner


@pytest.mark.parametrize("stop", ["cancel", "grant"])
@pytest.mark.asyncio
async def test_cancel_during_persistence_spares_the_owners_next_turn(
    client, monkeypatch, stop
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    successor: list[asyncio.Task] = []
    monkeypatch.setattr(responses, "_run_chat", _owner_takes_over(successor, direct=True))
    persisting, release = asyncio.Event(), asyncio.Event()
    record = responses._record

    async def _held_record(*args, **kwargs):
        persisting.set()
        await release.wait()
        return await record(*args, **kwargs)

    stopped: list[str] = []

    async def _stop(key, **kwargs):
        stopped.append(key)
        slot.task.cancel()
        return "soft"

    monkeypatch.setattr(responses, "_record", _held_record)
    monkeypatch.setattr(  # flake-ok: no wait is the case; the turn ends only when released
        cancel, "native_cancel_ack_timeout_secs", lambda: 0
    )
    client.state.sessions.stop_turn = _stop
    client.state.sessions.compaction_in_flight = lambda _key: False
    asking = asyncio.ensure_future(_turn(client, opened["id"]))
    approval = None
    try:
        await await_until(persisting, what="the app response waiting for persistence")
        (owners,) = successor
        approval = _native(client.state, "owners-next-approval", slot_key=slot.key)
        store = client.app[responses.STORE_KEY]
        (response_id,) = store.live
        if stop == "cancel":
            reply = await client.post(
                f"/v1/responses/{response_id}/cancel", headers=_as_grant(scopes=WRITE)
            )
            assert reply.status == 200
            assert (await reply.json())["status"] == "in_progress"
        else:
            assert await cancel._stop_turns_of_grant(client.state, store, GRANT) == 1
        assert stopped == []
        assert not owners.done() and slot.task is owners
        assert not approval.done()
        release.set()
        response, body = await await_until(asking, what="the persisted app response")
        assert response.status == 200 and body["status"] == "completed"
        reply = await client.post(
            f"/v1/responses/{response_id}/cancel", headers=_as_grant(scopes=WRITE)
        )
        assert reply.status == 200 and await reply.json() == body
        assert stopped == [] and not owners.done() and not approval.done()
    finally:
        release.set()
        asking.cancel()
        for task in successor:
            task.cancel()
        if approval is not None and not approval.done():
            approval.cancel()
        await asyncio.gather(asking, *successor, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_owners_direct_send_after_the_turn_never_feeds_its_answer(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    successor: list[asyncio.Task] = []
    monkeypatch.setattr(responses, "_run_chat", _owner_takes_over(successor, direct=True))

    response, body = await _turn(client, opened["id"])

    assert response.status == 200, body
    assert (body["status"], body["output"][0]["content"][0]["text"]) == ("completed", "Mine.")
    (owners,) = successor
    assert not owners.done()
    owners.cancel()


@pytest.mark.asyncio
async def test_a_streamed_turn_whose_reader_leaves_at_the_end_stops_no_owner_turn(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    successor: list[asyncio.Task] = []
    stopped: list[str] = []
    monkeypatch.setattr(responses, "_run_chat", _owner_takes_over(successor, direct=False))
    sent = responses.write_sse_or_abort

    async def _leaves_at_the_end(request, resp, chunk):
        if b"response.completed" in chunk:
            raise ConnectionResetError
        return await sent(request, resp, chunk)

    async def _stop(state, slot, **kwargs):
        stopped.append(slot.key)

    monkeypatch.setattr(responses, "write_sse_or_abort", _leaves_at_the_end)
    monkeypatch.setattr(responses, "stop_slot_turn", _stop)
    response = await client.post(
        "/v1/responses",
        json={"model": BOT, "input": "hi", "conversation": opened["id"], "stream": True},
        headers=_as_grant(scopes=WRITE),
    )
    await response.read()

    (owners,) = successor
    assert stopped == [] and not owners.done()
    owners.cancel()


def _recover(slot: Any, task: asyncio.Task) -> None:
    """Hand *slot* to *task* as the queue drain hands a turn to its own retry."""
    lineage = slot._turn_lineage_generation()
    slot.task = task
    slot._turn_lineage = (slot._turn_generation, lineage)


def _recovers(recovered: list[asyncio.Task]):
    """A stand-in turn that hands itself to its own recovery, which runs until stopped."""

    async def _turn_then_recovery(state, turn_slot, message, **kwargs):
        turn_slot.append("chunk", "Retrying. ", "chunk")

        async def _recovery() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # a turn absorbs its stop and ends its cycle
            turn_slot.append("done", "", "done")

        recovery = asyncio.ensure_future(_recovery())
        recovered.append(recovery)
        _recover(turn_slot, recovery)

    return _turn_then_recovery


@pytest.mark.parametrize("stop", ["cancel", "grant"])
@pytest.mark.asyncio
async def test_a_chat_turn_its_own_recovery_took_over_is_still_stopped(
    client, monkeypatch, stop
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    recovered: list[asyncio.Task] = []
    stopped: list[str] = []

    async def _stop(key, **kwargs):
        stopped.append(key)
        slot.task.cancel()
        return "soft"

    monkeypatch.setattr(responses, "_run_chat", _recovers(recovered))
    monkeypatch.setattr(  # flake-ok: no wait is the case; the stop is checked, not its end
        cancel, "native_cancel_ack_timeout_secs", lambda: 0
    )
    client.state.sessions.stop_turn = _stop
    client.state.sessions.compaction_in_flight = lambda _key: False
    asking = asyncio.ensure_future(_turn(client, opened["id"]))
    approval = None
    try:
        await async_wait_until(lambda: bool(recovered), describe=lambda: "no recovery yet")
        (recovery,) = recovered
        approval = _native(client.state, "recovery-approval", slot_key=slot.key)
        store = client.app[responses.STORE_KEY]
        (response_id,) = store.live
        if stop == "cancel":
            reply = await client.post(
                f"/v1/responses/{response_id}/cancel", headers=_as_grant(scopes=WRITE)
            )
            assert reply.status == 200
        else:
            assert await cancel._stop_turns_of_grant(client.state, store, GRANT) == 1
        assert len(stopped) == 1
        assert approval.done()
        response, body = await await_until(asking, what="the stopped turn's answer")
        assert response.status == 200, body
        assert recovery.done()
    finally:
        asking.cancel()
        for task in recovered:
            task.cancel()
        if approval is not None and not approval.done():
            approval.cancel()
        await asyncio.gather(asking, *recovered, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_cancel_spares_the_owners_turn_that_took_the_chat_meanwhile(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    held = _Held(client)
    running = await held.start(
        _as_grant(scopes=WRITE), {"model": BOT, "input": "hi", "conversation": opened["id"]}
    )
    slot = held.live[running]["slot"]
    original = slot.task
    owners = asyncio.ensure_future(asyncio.Event().wait())
    approval = _native(client.state, "owners-approval", slot_key=slot.key)
    index = gateway_approval_index(client.state)
    load = index.load

    async def _load_then_owner():
        await load()
        slot.task = owners  # the owner's turn is a turn of its own, not a recovery

    monkeypatch.setattr(index, "load", _load_then_owner)
    monkeypatch.setattr(  # flake-ok: no wait is the case; the stop is refused before any wait
        cancel, "native_cancel_ack_timeout_secs", lambda: 0
    )
    try:
        reply = await client.post(
            f"/v1/responses/{running}/cancel", headers=_as_grant(scopes=WRITE)
        )
        assert reply.status == 200
        assert held.stops == []
        assert not approval.done() and not owners.done()
    finally:
        slot.task = original
        approval.cancel()
        owners.cancel()
        await asyncio.gather(owners, return_exceptions=True)
        await held.end()


@pytest.mark.asyncio
async def test_a_streamed_chat_turn_whose_reader_leaves_stops_its_recovery(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    recovered: list[asyncio.Task] = []
    stopped: list[str] = []
    monkeypatch.setattr(responses, "_run_chat", _recovers(recovered))
    sent = responses.write_sse_or_abort

    async def _leaves_after_the_recovery(request, resp, chunk):
        if b"Retrying." in chunk:
            raise ConnectionResetError
        return await sent(request, resp, chunk)

    async def _stop(state, slot, **kwargs):
        stopped.append(slot.key)
        slot.task.cancel()

    monkeypatch.setattr(responses, "write_sse_or_abort", _leaves_after_the_recovery)
    monkeypatch.setattr(responses, "stop_slot_turn", _stop)
    try:
        response = await client.post(
            "/v1/responses",
            json={"model": BOT, "input": "hi", "conversation": opened["id"], "stream": True},
            headers=_as_grant(scopes=WRITE),
        )
        await response.read()
        (recovery,) = recovered
        assert stopped == [_slot_of(client, opened["id"]).key]
        assert recovery.done()
    finally:
        for task in recovered:
            task.cancel()
        await asyncio.gather(*recovered, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_owners_approval_while_the_app_turn_is_kept_is_not_listed_as_its(
    client, monkeypatch
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    successor: list[asyncio.Task] = []
    monkeypatch.setattr(responses, "_run_chat", _owner_takes_over(successor, direct=True))
    persisting, release = asyncio.Event(), asyncio.Event()
    record = responses._record

    async def _held_record(*args, **kwargs):
        persisting.set()
        await release.wait()
        return await record(*args, **kwargs)

    monkeypatch.setattr(responses, "_record", _held_record)
    reader = _as_grant(scopes=WRITE + " conversations:read")
    asking = asyncio.ensure_future(_turn(client, opened["id"]))
    approval = None
    try:
        await await_until(persisting, what="the app response waiting for persistence")
        assert len(client.app[responses.STORE_KEY].live) == 1
        approval = _native(client.state, "owners-approval", slot_key=slot.key)
        listed = await client.get("/v1/crew/approvals", headers=reader)
        assert listed.status == 200
        assert (await listed.json())["data"] == []
    finally:
        release.set()
        if approval is not None:
            approval.cancel()
        await asyncio.gather(asking, return_exceptions=True)
        for task in successor:
            task.cancel()
        await asyncio.gather(*successor, return_exceptions=True)


@pytest.mark.asyncio
async def test_what_an_earlier_turn_left_pending_is_not_read_as_this_turns(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    # An owner's turn that ended while nobody read its rows.
    slot.append("chunk", "old", "chunk")
    slot.append("done", "", "done")

    response, body = await _turn(client, opened["id"])

    assert response.status == 200, body
    assert (body["status"], body["output"][0]["content"][0]["text"]) == ("completed", "Done.")


@pytest.mark.asyncio
async def test_a_turn_that_names_another_bot_than_the_chat_ran_is_409(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    await _turn(client, opened["id"])
    client.grants.bots_a_turn_may_run.side_effect = lambda grant_id, now_is: [BOT, "writer"]

    response, body = await _turn(client, opened["id"], model="writer")

    _contract_error(response, body, 409, "chat_bot_fixed")


@pytest.mark.asyncio
async def test_after_the_owner_closed_the_chat_a_turn_is_409_and_it_reads_closed(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    client.state._slots.pop(_slot_of(client, opened["id"]).key)

    response, body = await _turn(client, opened["id"])
    _contract_error(response, body, 409, "chat_closed")
    read = await client.get(
        f"{PATH}/{opened['id']}", headers=_as_grant(scopes=WRITE + " conversations:read")
    )
    assert (await read.json())["crew"]["chat"]["state"] == "closed"


@pytest.mark.asyncio
async def test_archive_closes_the_chat_keeps_the_conversation_and_ends_its_turns(
    client, monkeypatch
) -> None:
    closed: list[str] = []

    async def _close_slot(state, slot, name, **_kwargs) -> None:
        closed.append(name)
        state._slots.pop(name, None)

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.close_slot", _close_slot)
    _r, opened = await _open(client, {"title": "Work"})
    key = _slot_of(client, opened["id"]).key

    response = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))
    body = await response.json()

    assert response.status == 200, body
    assert (closed, body["crew"]["chat"]["state"]) == ([key], "archived")
    turn, refused = await _turn(client, opened["id"])
    _contract_error(turn, refused, 409, "chat_archived")
    # Twice is the same answer, and it closes nothing again.
    again = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))
    assert (again.status, closed) == (200, [key])


@pytest.mark.asyncio
async def test_archive_while_a_turn_runs_is_409_and_leaves_the_chat_open(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    _slot_of(client, opened["id"])._turn_admission_reserved = True

    response = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))

    _contract_error(response, await response.json(), 409, "response_in_progress")
    assert _slot_of(client, opened["id"]) is not None
    record = client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT))
    assert record["chat"]["archived"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["count", "record"])
async def test_chat_create_storage_refusals_are_audited_once(client, monkeypatch, stage) -> None:
    audit = Mock(spec=["log_api_access"])
    monkeypatch.setattr(crew_api_conversations, "sel", lambda: audit)
    monkeypatch.setattr(
        crew_api_conversations,
        "_at_limit" if stage == "count" else "_create_within_limit",
        Mock(side_effect=OSError("unavailable")),
    )

    response, body = await _open(client, {"title": "Work"})

    _contract_error(response, body, 503, "instance_unavailable")
    audit.log_api_access.assert_called_once_with(
        caller=f"app:{GRANT}",
        operation=crew_api_conversations.CREATE_OPERATION,
        outcome="denied",
        source="crew_api",
        resources="status=503",
        error="instance_unavailable",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["archive", "delete"])
@pytest.mark.parametrize("stage", ["busy", "busy_read", "close", "close_write", "read", "write"])
async def test_chat_close_refusals_are_audited_once(client, monkeypatch, method, stage) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    store = client.app[CONVERSATIONS_KEY]
    slot = _slot_of(client, opened["id"])
    audit = Mock(spec=["log_api_access"])
    monkeypatch.setattr(crew_api_conversations, "sel", lambda: audit)
    failure = Mock(side_effect=OSError("unavailable"))
    if stage in {"busy", "busy_read"}:
        assert store.claim(opened["id"])
    if stage in {"busy_read", "read"}:
        monkeypatch.setattr(store, "load", failure)
    if stage == "close":
        slot._turn_admission_reserved = True
    if stage == "close_write":
        monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.close_slot", failure)
    if stage == "write":
        monkeypatch.setattr(store, "set_archived" if method == "archive" else "delete", failure)
    status, code = (
        (409, "response_in_progress")
        if stage in {"busy", "close"}
        else (503, "instance_unavailable")
    )
    try:
        path = f"{PATH}/{opened['id']}"
        response = (
            await client.post(f"{path}/archive", headers=_as_grant(scopes=WRITE))
            if method == "archive"
            else await client.delete(path, headers=_as_grant(scopes=WRITE))
        )
        _contract_error(response, await response.json(), status, code)
        audit.log_api_access.assert_called_once_with(
            caller=f"app:{GRANT}",
            operation=(
                crew_api_conversations.ARCHIVE_OPERATION
                if method == "archive"
                else crew_api_conversations.DELETE_OPERATION
            ),
            outcome="denied",
            source="crew_api",
            resources=f"status={status}",
            error=code,
        )
    finally:
        store.release(opened["id"])


@pytest.mark.asyncio
async def test_archive_is_not_found_for_a_plain_conversation_and_another_grants_chat(
    client,
) -> None:
    plain = await client.post(PATH, json={}, headers=_as_grant(scopes=WRITE))
    _r, theirs = await _open(client, {"title": "x"}, grant=OTHER_GRANT)
    for conversation in ((await plain.json())["id"], theirs["id"]):
        response = await client.post(
            f"{PATH}/{conversation}/archive", headers=_as_grant(scopes=WRITE)
        )
        _contract_error(response, await response.json(), 404, "not_found")
    assert _slot_of(client, theirs["id"]) is not None


@pytest.mark.asyncio
async def test_archive_needs_chats_write(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    response = await client.post(
        f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes="responses:write bots:chat")
    )
    _contract_error(response, await response.json(), 403, "insufficient_scope")
    assert _slot_of(client, opened["id"]) is not None


@pytest.mark.asyncio
async def test_delete_closes_the_chat_before_the_records_go(client, monkeypatch) -> None:
    closed: list[str] = []

    async def _close_slot(state, slot, name, **_kwargs) -> None:
        closed.append(name)
        state._slots.pop(name, None)

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.close_slot", _close_slot)
    _r, opened = await _open(client, {"title": "Work"})
    key = _slot_of(client, opened["id"]).key

    response = await client.delete(f"{PATH}/{opened['id']}", headers=_as_grant(scopes=WRITE))

    assert response.status == 200, await response.json()
    assert closed == [key]
    assert client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT)) is None


@pytest.mark.asyncio
async def test_a_conversation_record_without_a_chat_still_reads(client) -> None:
    response = await client.post(PATH, json={}, headers=_as_grant(scopes=WRITE))
    body = await response.json()
    assert response.status == 200 and "chat" not in body["crew"]
    store = client.app[CONVERSATIONS_KEY]
    assert "chat" not in await asyncio.to_thread(store.load, body["id"], Caller(GRANT))


@pytest.mark.asyncio
async def test_an_app_reads_the_approval_its_chat_turn_waits_on_and_cannot_answer_it(
    client,
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    held = _Held(client)
    reader = _as_grant(scopes=WRITE + " conversations:read")
    running = await held.start(
        reader, {"model": BOT, "input": "run a tool", "conversation": opened["id"]}
    )
    slot = held.live[running]["slot"]
    assert slot is _slot_of(client, opened["id"])
    _native(client.state, "rid-" + running, slot_key=slot.key)

    listed = await client.get("/v1/crew/approvals", headers=reader)
    (row,) = (await listed.json())["data"]
    assert (row["response"], row["conversation"], row["state"]) == (
        running,
        opened["id"],
        "pending",
    )
    assert row["answerable_by_you"] is False
    answered = await client.post(
        f"/v1/crew/owner/approvals/{row['id']}/decision", json={"decision": "allow"}, headers=reader
    )
    _contract_error(answered, await answered.json(), 403, "owner_only")
    await held.end()


@pytest.mark.asyncio
async def test_an_approval_from_before_the_running_chat_turn_is_not_listed_as_its(
    client,
) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    held = _Held(client)
    reader = _as_grant(scopes=WRITE + " conversations:read")
    running = await held.start(
        reader, {"model": BOT, "input": "run a tool", "conversation": opened["id"]}
    )
    slot = held.live[running]["slot"]
    earlier = _native(client.state, "rid-earlier", slot_key=slot.key)
    _native(client.state, "rid-now", slot_key=slot.key)
    _index, records = _records(client.state)
    started = held.live[running]["response"]["created_at"]
    (old,) = [r for r in records.values() if r["request_id"] == "rid-earlier"]
    # Raised and answered in an earlier turn of the chat, the owner's for one.
    old["created_at"] = started - 5
    earlier.set_result(True)
    _records(client.state)

    pending = await client.get("/v1/crew/approvals", headers=reader)
    (row,) = (await pending.json())["data"]
    assert (row["response"], row["conversation"]) == (running, opened["id"])
    assert row["id"] != old["id"]
    answered = await client.get(
        "/v1/crew/approvals", params={"state": old["state"]}, headers=reader
    )
    assert old["state"] != "pending"
    assert (await answered.json())["data"] == []
    one = await client.get(f"/v1/crew/approvals/{old['id']}", headers=reader)
    _contract_error(one, await one.json(), 404, "not_found")
    await held.end()


# ── the label on the metadata line ──────────────────────────────────────────

LABEL = {"id": GRANT, "name": "Notely"}


@pytest.mark.parametrize("purpose", sorted(codec.PURPOSES))
def test_the_label_is_saved_and_read_back_and_a_resume_keeps_the_chat_the_grants(
    purpose, tmp_path, monkeypatch
) -> None:
    state = _state(tmp_path, monkeypatch)
    source = state.get_or_create_slot("resp-g-c-0123", app=CLAIM)
    source._crew_chat_app = dict(LABEL)
    meta = json.loads(json.dumps(codec.encode(source, folds=_slot_folds(source))))
    assert meta["crew_chat_app"] == LABEL
    state._slots.pop(source.key)

    fresh, _applied, _baseline = _read_back(state, meta, purpose, name="resp-g-c-0123")

    assert fresh._crew_chat_app == LABEL
    # A History resume takes no app from the line, except this one: the chat stays
    # the grant's, so its tool calls still wait for the owner.
    assert fresh._app == CLAIM


@pytest.mark.parametrize(
    "line",
    [
        {"app": "", "crew_chat_app": LABEL},
        {"app": f"local-grant:{OTHER_GRANT}", "crew_chat_app": LABEL},
        {"app": CLAIM, "crew_chat_app": {"id": GRANT}},
        {"app": CLAIM, "crew_chat_app": {"id": GRANT, "name": 7}},
        {"app": CLAIM, "crew_chat_app": "Notely"},
    ],
)
def test_a_label_the_gateway_did_not_write_is_not_taken(line, tmp_path, monkeypatch) -> None:
    state = _state(tmp_path, monkeypatch)
    meta = {"_type": "metadata", "created_at": "2026-01-01T00:00:00", **line}

    fresh, _applied, _baseline = _read_back(state, meta, codec.RESUME, name="resp-g-c-0456")

    assert fresh._crew_chat_app is None
    assert fresh._app == ""


async def _chat_response(client, conversation: str, stream: bool):
    response = await client.post(
        "/v1/responses",
        json={"model": BOT, "input": "hello", "conversation": conversation, "stream": stream},
        headers=_as_grant(scopes=WRITE),
    )
    if stream:
        events = [
            json.loads(line.removeprefix("data: "))
            for line in (await response.text()).splitlines()
            if line.startswith("data: ")
        ]
        return response, events[-1]["response"]
    return response, await response.json()


@pytest.mark.parametrize("hold", ["_engine_refusal", "_audit"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_stop_during_chat_reservation_prevents_dispatch(client, monkeypatch, hold, stream):
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    resumed = []

    async def _stop_idle(*_args, **_kwargs):
        return "idle"

    async def _held(*_args):
        assert slot._turn_admission_reserved and slot.task is None
        before = slot._stop_generation
        await responses.stop_slot_turn(client.state, slot)
        assert slot._stop_generation != before
        assert slot._stop_state == "idle"

    def _resume(state, released):
        resumed.append((released, released._turn_admission_reserved))

    client.state.sessions.stop_turn = _stop_idle
    client.state.sessions.compaction_in_flight = lambda _key: False
    monkeypatch.setattr(responses, hold, _held)
    monkeypatch.setattr(responses, "_resume_queue", _resume)
    spawn = Mock(wraps=responses.spawn_guarded_turn)
    monkeypatch.setattr(responses, "spawn_guarded_turn", spawn)

    response, body = await _chat_response(client, opened["id"], stream)

    assert (response.status, body["status"], body["output"]) == (200, "cancelled", [])
    spawn.assert_not_called()
    assert client.turn.entered == []
    assert slot.task is None and not slot._turn_admission_reserved
    assert resumed == [(slot, False)]
    kept = await client.get(f"/v1/responses/{body['id']}", headers=_as_grant(scopes=WRITE))
    assert kept.status == 200
    assert (await kept.json())["status"] == "cancelled"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("handoff", ["before_read", "new_epoch", "during_settle"])
@pytest.mark.parametrize(
    ("reason", "card", "expected"),
    [
        ("end_turn", None, "completed"),
        ("end_turn", "stopped", "completed"),
        ("", None, "completed"),
        ("", "stop_declined_compacting", "completed"),
        ("", "stopped", "cancelled"),
        ("cancelled", None, "cancelled"),
    ],
)
@pytest.mark.asyncio
async def test_chat_answer_uses_its_boundary_stop_evidence(
    client, monkeypatch, stream, handoff, reason, card, expected
):
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    # A prior turn's Stop must not enter this turn's evidence either.
    old_card = json.dumps({"kind": "stop_event", "id": "prior", "state": "stopped"})
    slot.append("system", old_card, old_card)
    owners = []

    async def _owner_stopped():
        started = asyncio.Event()

        async def _owner():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                slot._last_stop_reason = "cancelled"

        owner = asyncio.create_task(_owner())
        owners.append(owner)
        slot.task = owner
        slot.append("user", "Owner's next turn", "msg msg-u")
        await await_until(started, what="the owner's successor turn to start")

        async def _stop(*_args, **_kwargs):
            owner.cancel()
            return "soft"

        client.state.sessions.stop_turn = _stop
        client.state.sessions.compaction_in_flight = lambda _key: False
        await responses.stop_slot_turn(client.state, slot)
        await await_until(owner, what="the owner's successor turn to stop")

    async def _app_turn(_state, running, _prompt, **_kwargs):
        running.append("chunk", "App's answer.", "chunk")
        if card is not None:
            own_card = json.dumps({"kind": "stop_event", "id": "app", "state": card})
            running.append("system", own_card, own_card)
        running._last_stop_reason = reason
        _mark_turn_end(running)
        if handoff != "during_settle":
            if handoff == "new_epoch":
                running.append("done", "", "done")
                drain_stale_pending(running)
            # No yield between the boundary and overwriting the shared reason.
            # The owner is now free to start while the response reader is delayed.
            running._last_stop_reason = "cancelled"
            await _owner_stopped()

    settled = responses._settled

    async def _settle(task):
        if handoff == "during_settle":
            await _owner_stopped()
        return await settled(task)

    monkeypatch.setattr(responses, "_run_chat", _app_turn)
    monkeypatch.setattr(responses, "_settled", _settle)
    try:
        response, body = await _chat_response(client, opened["id"], stream)
        assert (response.status, body["status"]) == (200, expected)
        assert body["output"][0]["content"][0]["text"] == "App's answer."
        assert slot._last_stop_reason == "cancelled"
        assert owners and all(owner.done() for owner in owners)
    finally:
        for owner in owners:
            owner.cancel()
        await asyncio.gather(*owners, return_exceptions=True)


@pytest.mark.asyncio
async def test_reserved_cancelled_stream_disconnect_does_not_take_an_owner_task(
    client, monkeypatch
):
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    owners = []

    async def _stop_before_dispatch(*_args):
        slot._stop_generation += 1

    async def _disconnect(*_args):
        assert not client.app[responses.STORE_KEY].live
        owner = asyncio.create_task(asyncio.Event().wait())
        owners.append(owner)
        slot.task = owner
        raise ConnectionResetError

    stop = Mock()
    monkeypatch.setattr(responses, "_audit", _stop_before_dispatch)
    monkeypatch.setattr(responses, "write_sse_or_abort", _disconnect)
    monkeypatch.setattr(responses, "stop_slot_turn", stop)
    monkeypatch.setattr(responses, "_resume_queue", Mock())
    try:
        response = await client.post(
            "/v1/responses",
            json={"model": BOT, "input": "hello", "conversation": opened["id"], "stream": True},
            headers=_as_grant(scopes=WRITE),
        )
        await response.read()
        stop.assert_not_called()
        assert len(owners) == 1 and not owners[0].done()
    finally:
        for owner in owners:
            owner.cancel()
        await asyncio.gather(*owners, return_exceptions=True)
