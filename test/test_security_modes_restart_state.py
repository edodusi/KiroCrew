"""Every permission state a chat holds is kept across an exit the user did not choose.

The rule: a restart, an
update, a crash, ``kill -9`` and a reboot keep each chat's mode including Approve
for me, the owner's own Trust (so it still answers the cards it answered before),
and whether the chat's mode is its own pick. A stop the user chose clears them.

A restart here is two dashboard states over one data home, as in
``test_chat_trust_restart_notice.py``, whose fixtures this module reuses.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from test_chat_trust_restart_notice import KEY, _boot, _settle, home  # noqa: F401

from kiro_crew import kept_grants
from kiro_crew.dashboard import chat_persistence
from kiro_crew.dashboard.approve_for_me import approve_for_me_keys
from kiro_crew.dashboard.chat_utils_slots import effective_session_key


async def _restart(before, home: Path):  # noqa: F811
    # Every restart path runs this save before the process goes.
    await asyncio.to_thread(chat_persistence.save_all_slots_to_history, before)
    return await _boot(home)


class TestTheOwnersTrustStaysTheOwners:
    @pytest.mark.asyncio
    async def test_an_owner_set_trust_still_answers_cards_after_a_restart(
        self, home: Path  # noqa: F811
    ) -> None:
        before = await _boot(home)
        slot = before.get_slot(KEY)
        slot._trust = True
        slot._trust_owner_set = True

        after = await _restart(before, home)
        try:
            kept = after.get_slot(KEY)
            assert kept._trust is True
            # The marker ``grant_answers.grant_answering`` needs to answer an override
            # card on the owner's turn. Before the redesign the restore cleared it.
            assert kept._trust_owner_set is True
        finally:
            await _settle(after)

    @pytest.mark.asyncio
    async def test_a_trust_no_owner_set_stays_without_the_marker(
        self, home: Path  # noqa: F811
    ) -> None:
        before = await _boot(home)
        before.get_slot(KEY)._trust = True

        after = await _restart(before, home)
        try:
            kept = after.get_slot(KEY)
            assert kept._trust is True
            assert kept._trust_owner_set is False
        finally:
            await _settle(after)


class TestAnOwnPickIsKept:
    @pytest.mark.asyncio
    async def test_a_normal_picked_in_the_chat_stays_its_own(
        self, home: Path  # noqa: F811
    ) -> None:
        before = await _boot(home)
        before.get_slot(KEY)._mode_own_pick = True

        after = await _restart(before, home)
        try:
            kept = after.get_slot(KEY)
            assert kept._mode_own_pick is True
            assert kept._trust is False and kept._trust_reads is False
            # A kept Normal pick posts no note.
            assert [n for n in after._notification_log if n.get("slot") == KEY] == []
        finally:
            await _settle(after)


@pytest.fixture
def afm_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``approval_modes`` policy permits Approve for me, as it does by default."""
    from kiro_crew import approval_mode_policy
    from kiro_crew.dashboard import approve_for_me

    permitted = approval_mode_policy.session_mode_permitted
    monkeypatch.setattr(
        approval_mode_policy,
        "session_mode_permitted",
        lambda mode: mode == "approve_for_me" or permitted(mode),
    )
    monkeypatch.setattr(approve_for_me, "approve_for_me_permitted", lambda: True)


@pytest.mark.usefixtures("afm_permitted")
class TestApproveForMeIsKept:
    @pytest.mark.asyncio
    async def test_the_session_is_back_in_the_keys_before_it_starts(
        self, home: Path  # noqa: F811
    ) -> None:
        before = await _boot(home)
        session = effective_session_key(before.get_slot(KEY))
        approve_for_me_keys(before).add(session)

        after = await _restart(before, home)
        try:
            assert session in approve_for_me_keys(after)
        finally:
            await _settle(after)

    @pytest.mark.asyncio
    async def test_a_user_stop_clears_it(self, home: Path) -> None:  # noqa: F811
        before = await _boot(home)
        slot = before.get_slot(KEY)
        approve_for_me_keys(before).add(effective_session_key(slot))
        slot._trust = False
        slot._mode_own_pick = True
        await asyncio.to_thread(chat_persistence.save_all_slots_to_history, before)
        assert kept_grants.mark_user_stop("cli")

        after = await _boot(home)
        try:
            assert approve_for_me_keys(after) == set()
            assert after.get_slot(KEY)._mode_own_pick is False
        finally:
            await _settle(after)


@pytest.mark.usefixtures("afm_permitted")
class TestAPickIsWrittenBeforeItIsAnswered:
    @pytest.mark.asyncio
    async def test_a_kill_right_after_an_approve_for_me_pick_keeps_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart, mode_scope

        # The settle-delayed rewrite never runs: the process dies first.
        monkeypatch.setattr(
            chat_trust_restart,
            "_PROMPT_WRITE_SETTLE_S",
            3600.0,  # flake-ok: a delay that never elapses, so only the awaited write lands
        )
        before = await _boot(home)
        slot = before.get_slot(KEY)
        session = effective_session_key(slot)
        approve_for_me_keys(before).add(session)
        await mode_scope.after_pick(before, slot, owner_set=True)

        # No save: a ``kill -9`` the moment the pick was answered.
        after = await _boot(home)
        try:
            assert session in approve_for_me_keys(after)
            assert after.get_slot(KEY)._mode_own_pick is True
        finally:
            await _settle(after)

    @pytest.mark.asyncio
    async def test_a_write_another_chats_change_fenced_out_is_written_again(
        self, home: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart, mode_scope

        monkeypatch.setattr(
            chat_trust_restart,
            "_PROMPT_WRITE_SETTLE_S",
            3600.0,  # flake-ok: a delay that never elapses, so only the awaited write lands
        )
        before = await _boot(home)
        slot = before.get_slot(KEY)
        session = effective_session_key(slot)
        approve_for_me_keys(before).add(session)
        writer = getattr(before, chat_trust_restart._WRITER_ATTR)
        real_write = kept_grants.write_record
        fenced: list[bool] = []

        def _write(*args, **kwargs):
            if len(fenced) < 5:
                # Another chat's pick lands while each of the first five writes is
                # on its way.
                fenced.append(True)
                writer.gen += 1
            return real_write(*args, **kwargs)

        monkeypatch.setattr(kept_grants, "write_record", _write)
        await mode_scope.after_pick(before, slot, owner_set=True)
        monkeypatch.setattr(kept_grants, "write_record", real_write)

        after = await _boot(home)
        try:
            assert fenced == [True] * 5
            assert session in approve_for_me_keys(after)
        finally:
            await _settle(after)

    @pytest.mark.asyncio
    async def test_a_write_that_fails_with_no_newer_change_is_tried_once(
        self, home: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart

        before = await _boot(home)
        approve_for_me_keys(before).add(effective_session_key(before.get_slot(KEY)))
        calls: list[int] = []

        def _full_disk(*_args, **_kwargs):
            calls.append(1)
            return False

        monkeypatch.setattr(kept_grants, "write_record", _full_disk)
        try:
            assert chat_trust_restart.record_acknowledged(before) is False
            assert calls == [1]
        finally:
            await _settle(before)

    @pytest.mark.asyncio
    async def test_a_pick_whose_record_is_not_written_raises_the_not_saved_notice(
        self, home: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from kiro_crew.dashboard import mode_scope

        before = await _boot(home)
        slot = before.get_slot(KEY)
        approve_for_me_keys(before).add(effective_session_key(slot))
        monkeypatch.setattr(kept_grants, "write_record", lambda *_a, **_k: False)
        try:
            await mode_scope.after_pick(before, slot, owner_set=True)
            bodies = [n.get("body") for n in before._notification_log]
            assert kept_grants.NOT_SAVED in bodies
        finally:
            await _settle(before)


@pytest.mark.usefixtures("afm_permitted")
class TestAPickBeforeTheRestoreWins:
    @pytest.mark.asyncio
    async def test_approve_for_me_picked_before_the_restore_reaches_it_stays_on(
        self, home: Path  # noqa: F811
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart as ctr

        state = await _boot(home)
        try:
            session = effective_session_key(state.get_slot(KEY))
            # The owner turned Approve for me on before the restore reached this chat.
            approve_for_me_keys(state).add(session)
            setattr(state, ctr._PICKS_ATTR, {session})
            entry = ctr.HeldMode(KEY, "approve_for_me", session, True)
            await ctr._restore_or_report(state, (entry,))
            assert session in approve_for_me_keys(state)
        finally:
            await _settle(state)


class TestALostOwnerMarkerNarrowsTheRecord:
    def test_a_trust_that_loses_its_owner_marker_drops_the_kept_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from kiro_crew.dashboard import chat_trust_restart as ctr

        owned = ctr.HeldMode("chat-1", "trust", "dashboard:chat-1", True, True)
        state = SimpleNamespace()
        writer = ctr._Writer(written=frozenset({owned}))
        setattr(state, ctr._WRITER_ATTR, writer)
        # Same chat, same mode, but a teammate's Trust now: no owner marker.
        monkeypatch.setattr(
            ctr,
            "_held_or_pending",
            lambda _s, _w: frozenset({ctr.HeldMode("chat-1", "trust", "dashboard:chat-1", True)}),
        )
        removed: list[str] = []
        monkeypatch.setattr(
            kept_grants, "remove_record", lambda name, **_k: removed.append(name) or True
        )
        target = SimpleNamespace(state=lambda: state)
        ctr._drop_record_if_narrowed(target)
        assert removed == [kept_grants.CHATS_RECORD]

    def test_a_refused_unlink_is_not_acknowledged_as_saved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from kiro_crew.dashboard import chat_trust_restart as ctr

        owned = ctr.HeldMode("chat-1", "trust", "dashboard:chat-1", True, True)
        state = SimpleNamespace()
        writer = ctr._Writer(written=frozenset({owned}))
        setattr(state, ctr._WRITER_ATTR, writer)
        # All chats: Normal. Nothing is held now, so the record must go.
        monkeypatch.setattr(ctr, "_held_or_pending", lambda _s, _w: frozenset())
        monkeypatch.setattr(kept_grants, "remove_record", lambda *_a, **_k: False)
        ctr._drop_record_if_narrowed(SimpleNamespace(state=lambda: state))
        assert writer.written == frozenset({owned})
        assert ctr.record_acknowledged(state) is False
