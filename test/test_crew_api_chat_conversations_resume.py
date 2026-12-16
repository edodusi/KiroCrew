"""A chat resumed from History whose metadata line names a grant is still not that
grant's to drive: a grant reaches a chat only through a conversation it created.

The routes run on ``test_crew_api_chat_conversations``'s harness.
"""

from __future__ import annotations

import pytest
from test_crew_api_chat_conversations import (  # noqa: F401 -- fixtures register by import
    CLAIM,
    LABEL,
    PATH,
    WRITE,
    _base_grants,
    _hermetic_home,
    _open,
    _preview_on,
    _turn,
)
from test_crew_api_chat_conversations import client as _chat_client
from test_crew_api_chat_conversations import grants as _grants_fixture
from test_crew_api_grant_turn import _as_grant, _contract_error
from test_slot_metadata_codec import _read_back

from kiro_crew.dashboard import crew_api_chat_conversations as work_chats
from kiro_crew.dashboard.slot_persistence import metadata_codec as codec

client = _chat_client
grants = _grants_fixture

RESUMED = "conv_" + "0123456789abcdef" * 2


@pytest.mark.asyncio
async def test_a_resumed_chat_that_names_a_grant_cannot_be_driven_by_it(client) -> None:
    meta = {
        "_type": "metadata",
        "created_at": "2026-01-01T00:00:00",
        "app": CLAIM,
        "crew_chat_app": dict(LABEL),
    }
    resumed, _applied, _baseline = _read_back(
        client.state, meta, codec.RESUME, name=work_chats.slot_key(RESUMED)
    )
    # The resume keeps the chat the grant's, so its tool calls wait for the owner.
    assert (resumed._app, resumed._crew_chat_app) == (CLAIM, LABEL)
    writer = _as_grant(scopes=WRITE)

    # No conversation of the grant names it: a turn, an archive and a delete are 404.
    response, body = await _turn(client, RESUMED)
    _contract_error(response, body, 404, "not_found")
    archive = await client.post(f"{PATH}/{RESUMED}/archive", headers=writer)
    _contract_error(archive, await archive.json(), 404, "not_found")
    delete = await client.delete(f"{PATH}/{RESUMED}", headers=writer)
    _contract_error(delete, await delete.json(), 404, "not_found")
    assert client.turn.entered == []
    assert client.state.get_slot(resumed.key) is resumed

    # A chat the grant opens is a new one: its turn never lands in the resumed chat.
    _r, opened = await _open(client, {"title": "Mine"})
    turn, answered = await _turn(client, opened["id"])
    assert turn.status == 200, answered
    (entered,) = client.turn.entered
    assert entered["slot"] is not resumed
    assert entered["slot"].key == work_chats.slot_key(opened["id"])
