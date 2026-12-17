"""A hand-damaged memory row is skipped by the startup reconcile, so the store still opens.

The reconcile hashes and journals every content column of a row. A BLOB where
text belongs could not be hashed ("Object of type bytes is not JSON
serializable") and a value nested past the interpreter's limit could not be
searched for email addresses, and either one failed the open of Global memory,
so every new chat failed.
"""

from __future__ import annotations

import logging

import pytest

from kiro_crew import memory_reconcile_child as child
from kiro_crew import memory_record_metadata as meta
from kiro_crew._sqlite_compat import sqlite3
from kiro_crew.vector_memory import VectorMemoryStore

GOOD = "Always run the formatter before you commit"
BAD = "Never force push to a shared branch"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "memory.db"


@pytest.fixture
def in_process(monkeypatch):
    """Run the full pass in this process, so caplog sees its warnings."""
    monkeypatch.setattr(child, "run_full_pass_in_child", lambda *_a, **_k: False)


def _raw(path, *statements):
    db = sqlite3.connect(path)
    try:
        for sql, params in statements:
            db.execute(sql, params)
        db.commit()
    finally:
        db.close()


def _seed_lessons(path) -> str:
    """Two lessons; returns the key of the one the test damages."""
    store = VectorMemoryStore(db_path=path)
    store.init()
    try:
        store.write_lesson(GOOD)
        store.write_lesson(BAD)
        return next(r["key"] for r in store.get_lessons() if BAD in r["value_json"])
    finally:
        store.close()


def _force_full_pass():
    return ("DELETE FROM memory_reconcile_state", ())


def _reconcile_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == meta.__name__ and "Memory reconcile skipped" in r.getMessage()
    ]


@pytest.mark.parametrize("full", [False, True], ids=["noted-row", "full-pass"])
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("value_json", b"\xff\xfe not text"),
        ("value_json", b'"Keep lessons in sync."'),
        ("source", b"\xff"),
    ],
    ids=["value-not-utf8", "value-json-bytes", "other-column"],
)
def test_a_binary_lesson_column_is_skipped_and_the_store_opens(
    path, caplog, in_process, full, column, value
):
    bad_key = _seed_lessons(path)
    damage = (f"UPDATE semantic_memory SET {column} = ? WHERE key = ?", (value, bad_key))
    _raw(path, damage, *([_force_full_pass()] if full else []))

    store = VectorMemoryStore(db_path=path)
    with caplog.at_level(logging.WARNING, logger=meta.__name__):
        store.init()  # raised TypeError: Object of type bytes is not JSON serializable
    try:
        assert GOOD in store.get_lessons_context()
        assert GOOD in store.get_lessons_context(background=True)
    finally:
        store.close()

    warnings = _reconcile_warnings(caplog)
    assert len(warnings) == 1
    assert bad_key in warnings[0] and f"its {column} column holds binary data" in warnings[0]
    assert "\\xff" not in warnings[0]  # names the row, never echoes its content
    db = sqlite3.connect(path)
    try:  # left exactly where it was, for the user to repair
        kind = db.execute(
            f"SELECT typeof({column}) FROM semantic_memory WHERE key = ?", (bad_key,)
        ).fetchone()
    finally:
        db.close()
    assert kind == ("blob",)


def test_a_binary_episode_is_skipped_and_the_store_opens(path, caplog, in_process):
    _seed_lessons(path)
    insert = (
        "INSERT INTO episodic_memories (id, text, created_at) VALUES ('e1', ?, '2026-01-01')",
        (b"\xff\x00",),
    )
    _raw(path, insert, _force_full_pass())

    store = VectorMemoryStore(db_path=path)
    with caplog.at_level(logging.WARNING, logger=meta.__name__):
        store.init()
    try:
        assert GOOD in store.get_lessons_context()
    finally:
        store.close()
    assert _reconcile_warnings(caplog) == [
        "Memory reconcile skipped episodic_memories row 'e1': its text column holds binary "
        "data, not text. Rewrite or delete that row to repair it."
    ]


@pytest.mark.parametrize("full", [False, True], ids=["noted-row", "full-pass"])
def test_a_lesson_value_nested_past_the_limit_does_not_stop_the_open(path, in_process, full):
    bad_key = _seed_lessons(path)
    deep = "[" * 100_000 + "]" * 100_000
    damage = ("UPDATE semantic_memory SET value_json = ? WHERE key = ?", (deep, bad_key))
    _raw(path, damage, *([_force_full_pass()] if full else []))

    store = VectorMemoryStore(db_path=path)
    store.init()  # raised RecursionError while searching the value for email addresses
    try:
        assert GOOD in store.get_lessons_context()
    finally:
        store.close()


def test_the_child_pass_skips_a_binary_row_and_relays_its_warning(path, caplog):
    bad_key = _seed_lessons(path)
    _raw(
        path,
        ("UPDATE semantic_memory SET value_json = ? WHERE key = ?", (b"\xff", bad_key)),
        _force_full_pass(),
    )
    with caplog.at_level(logging.WARNING, logger=meta.__name__):
        assert child.run_full_pass_in_child(str(path)) is True  # exited 1 before
    assert f"skipped semantic_memory row {bad_key!r}" in caplog.text
