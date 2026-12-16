"""``POST /v1/crew/memory/recall``: the owner recalls; an app needs both memory entitlements.

The suite's app is a local grant given no entitlement, so it is refused before the
handler runs, naming the first entitlement it lacks. For the owner's case one Global
memory fact holding a credential is written first into the booted gateway's own
Global store (its ``memory.db``, the file recall reads), so the case checks that the
fact comes back with the credential redacted and with only its kind as ``source``.
The dashboard's memory write is not used: it needs a recognised chat session.
"""

from __future__ import annotations

import json
from typing import Any

from e2e.crew_api_contract_spec import APP, OWNER, Case

from kiro_crew.testing.synthetic_credentials import github_classic
from kiro_crew.vector_memory import VectorMemoryStore

#: A generated token of a credential's shape, so the source holds no such literal.
SECRET = github_classic(seed=61)
KEY = "user.contract_recall_editor"
SOURCE = "dashboard:chat-contract-recall"


def _write_fact(gateway: Any) -> None:
    store = VectorMemoryStore(db_path=gateway.home / "memory.db")
    store.init()
    try:
        value = f"The user edits with zeppelinvim; the deploy key is {SECRET}"
        assert store.set_semantic(KEY, value, 1, SOURCE) is None
    finally:
        store.close()


def _the_fact_comes_back_redacted(body: dict) -> None:
    rows = body["results"]
    assert rows, "the fact written before the call was not recalled"
    for row in rows:
        assert set(row) == {"text", "source", "score"}
        assert row["source"] in {"fact", "episode"}
    (fact,) = [row for row in rows if "zeppelinvim" in row["text"]]
    assert fact["source"] == "fact"
    text = json.dumps(body)
    assert SECRET not in text and "[REDACTED" in fact["text"]
    assert SOURCE not in text and "chat-contract-recall" not in text


CASES = [
    Case(
        "an app without the entitlements is refused",
        APP,
        403,
        "entitlement_required",
        json={"query": "zeppelinvim editor"},
    ),
    Case(
        "the owner recalls a Global memory fact, redacted, with its kind as source",
        OWNER,
        200,
        json={"query": "zeppelinvim editor"},
        before=_write_fact,
        check=_the_fact_comes_back_redacted,
    ),
    Case(
        "a body with a field the request does not name is refused",
        OWNER,
        400,
        "invalid_request",
        json={"query": "zeppelinvim editor", "store": "alice"},
    ),
]
