"""Per-chat YOLO (``dashboard.chat_yolo``) and the one mode resolver (``effective_mode``).

Pins the rules: YOLO per chat reaches only its own chat
(its sub-agents and background turns too, never a cron or a channel), each chat
has its own timer from ``agent.yolo_duration``, the policy masks every grant, a resolved
policy deny ends them, a
restart keeps them with their wall-clock expiry, a stop the user chose clears
them, and an old picker YOLO becomes Trust on all chats.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kiro_crew import kept_grants, kept_yolo
from kiro_crew import safety_override as so
from kiro_crew.dashboard import chat_yolo, effective_mode, token_secret, yolo_migration
from kiro_crew.dashboard.state_parts import dashboard_services
from kiro_crew.testing.clock import ManualClock
from kiro_crew.testing.wait import await_until

SESSION = "dashboard:chat-1-a"
OTHER = "dashboard:chat-2-b"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    monkeypatch.setattr(token_secret, "_SECRET", None)
    monkeypatch.setattr(token_secret, "_EPHEMERAL_SECRET", None)
    monkeypatch.setattr(so, "_breadcrumb_path", lambda: tmp_path / "last_grant.json")
    monkeypatch.setattr(so, "_enqueue_job", lambda job: job())
    monkeypatch.setattr(so, "sel", MagicMock())
    monkeypatch.setattr(so, "resolve_configured_duration", lambda: (3600, False))
    _new_process()
    yield tmp_path
    _new_process()


def _new_process() -> None:
    kept_grants._reset_for_tests()
    kept_yolo._reset_for_tests()
    chat_yolo._reset_for_tests()
    yolo_migration._reset_for_tests()
    so.reset_singleton()


def _boot() -> int:
    return chat_yolo.restore_at_boot()


def _slot(session_key: str, **flags) -> SimpleNamespace:
    """A chat the owner drives, addressed by *session_key*."""
    base = dict(
        key=session_key.split(":", 1)[1],
        linked_session_key="",
        running=False,
        _app="",
        _origin="",
        _slack_linked=False,
        _trust=False,
        _trust_reads=False,
        _trust_scope="",
        _trust_owner_set=False,
        _mode_own_pick=False,
    )
    base.update(flags)
    return SimpleNamespace(**base)


@pytest.fixture
def sessions_of(monkeypatch: pytest.MonkeyPatch) -> None:
    from kiro_crew.dashboard import chat_utils

    monkeypatch.setattr(chat_utils, "effective_session_key", lambda slot: f"dashboard:{slot.key}")


class TestPerChatYolo:
    def test_nothing_arms_until_settings_offers_it(self, home: Path) -> None:
        _boot()
        assert chat_yolo.scope() == chat_yolo.SCOPE_OFF
        assert chat_yolo.arm(SESSION, "chat-1-a") is False
        chat_yolo.set_available(True)
        assert chat_yolo.scope() == chat_yolo.SCOPE_CHAT
        assert chat_yolo.arm(SESSION, "chat-1-a") is True
        assert chat_yolo.live(SESSION) and not chat_yolo.live(OTHER)

    def test_each_chat_has_its_own_timer(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _boot()
        chat_yolo.set_available(True)
        now = [1_000_000.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        now[0] += 1800
        assert chat_yolo.arm(OTHER, "chat-2-b")
        now[0] += 1801  # the first chat's hour is over, the second's is not
        assert not chat_yolo.live(SESSION)
        assert chat_yolo.live(OTHER)

    def test_a_wall_clock_moved_back_does_not_extend_a_grant(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        wall, mono = [1_000_000.0], [50.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        # An hour passes, and the wall clock is set back by a day meanwhile.
        mono[0] += 3601
        wall[0] -= 86400
        assert not chat_yolo.live(SESSION)

    @pytest.mark.asyncio
    async def test_a_sub_agent_takes_no_inherited_auto_once_the_grant_lapsed(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.tool_permission import ParentPolicyAuto

        _boot()
        chat_yolo.set_available(True)
        wall, mono = [1_000_000.0], [50.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        grant = ParentPolicyAuto("auto", None, trust_gated=True, session=SESSION)
        assert await grant.offer(MagicMock()) is not None
        # The hour ends before any sweep or re-derive: the stored "auto" is stale.
        mono[0] += 3601
        assert await grant.offer(MagicMock()) is None
        # Once the session policies are re-derived, the stored policy decides again.
        chat_yolo.mark_synced(chat_yolo.take_unsynced())
        assert chat_yolo.ended_unsynced(SESSION) is False

    @pytest.mark.asyncio
    async def test_the_sub_agent_tools_setting_is_not_ended_by_a_lapsed_grant(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.tool_permission import ParentPolicyAuto

        _boot()
        chat_yolo.set_available(True)
        mono = [50.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: 1_000_000.0, monotonic=lambda: mono[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        mono[0] += 3601
        # ``auto_approve_subagent_tools`` (not trust-gated) is its own grant.
        grant = ParentPolicyAuto("auto", None, trust_gated=False, session=SESSION)
        assert await grant.offer(MagicMock()) is not None

    def test_a_restore_counts_the_time_earlier_rows_took(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mono = [50.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: mono[0])
        )
        row = chat_yolo.ChatGrant(SESSION, "chat-1-a", 900.0, 1005.0)
        kept = chat_yolo._restored(row, 1000.0, 50.0)
        assert kept is not None
        # Ten seconds pass after the restore sampled its clocks: the 5 s left are gone.
        mono[0] += 10
        assert chat_yolo._now_for(kept) >= kept.expires_at

    def test_a_policy_deny_masks_every_grant(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        monkeypatch.setattr(so, "yolo_policy_permits", lambda: False)
        assert not chat_yolo.live(SESSION)
        assert chat_yolo.scope() == chat_yolo.SCOPE_OFF

    def test_turning_it_off_in_settings_ends_every_chat(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        chat_yolo.set_available(False)
        assert not chat_yolo.live(SESSION)

    def test_the_gateway_grant_outranks_it(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert so.safety_override().activate("dashboard").active
        assert chat_yolo.scope() == chat_yolo.SCOPE_GATEWAY
        assert chat_yolo.arm(SESSION, "chat-1-a") is False


class TestARestartKeepsIt:
    def test_a_restart_keeps_each_chat_with_its_expiry(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        left = chat_yolo.remaining_secs(SESSION)

        _new_process()
        assert _boot() == 1
        assert chat_yolo.scope() == chat_yolo.SCOPE_CHAT
        assert chat_yolo.live(SESSION)
        # Never longer than it had: the same wall-clock deadline.
        assert chat_yolo.remaining_secs(SESSION) <= left

    def test_a_user_stop_clears_it(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        assert kept_grants.mark_user_stop("cli")

        _new_process()
        assert _boot() == 0
        assert chat_yolo.scope() == chat_yolo.SCOPE_OFF
        assert not chat_yolo.live(SESSION)

    def test_an_expired_grant_does_not_come_back(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        later = chat_yolo.grants()[0].expires_at + 1
        _new_process()
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: later, monotonic=lambda: later)
        )
        assert _boot() == 0
        # Per chat stays offered; only the chat's grant is gone.
        assert chat_yolo.scope() == chat_yolo.SCOPE_CHAT


@pytest.mark.usefixtures("sessions_of")
class TestItReachesOnlyItsChat:
    def _state(self) -> SimpleNamespace:
        state = SimpleNamespace()
        state.is_yolo_active = lambda: dashboard_services.is_yolo_active(state)
        state.yolo_reaches = lambda slot, channel_origin=False: dashboard_services.yolo_reaches(
            state, slot, channel_origin=channel_origin
        )
        return state

    def test_its_own_chat_and_no_other(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        state = self._state()
        assert state.is_yolo_active()
        assert state.yolo_reaches(_slot(SESSION))
        assert not state.yolo_reaches(_slot(OTHER))

    @pytest.mark.parametrize(
        "flags",
        [
            {"_origin": "cron"},
            {"_app": "some-app"},
            {"_slack_linked": True},
            {"linked_session_key": "slack:C1:123"},
            {"_turn_channel_origin": True},
        ],
    )
    def test_never_a_cron_app_or_channel_turn(self, home: Path, flags: dict) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        assert not self._state().yolo_reaches(_slot(SESSION, **flags))

    def test_a_cron_delivery_into_the_chat_keeps_asking(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        # A running turn the owner did not send and whose opener does not follow
        # the chat's mode (a cron delivery): no reach.
        slot = _slot(SESSION, running=True, _turn_owner_sent=False, _turn_mode_opener=False)
        assert not self._state().yolo_reaches(slot)
        # A background turn that follows the chat's mode (a loop, a sub-agent
        # completion) is reached.
        slot = _slot(SESSION, running=True, _turn_owner_sent=False, _turn_mode_opener=True)
        assert self._state().yolo_reaches(slot)


@pytest.mark.usefixtures("sessions_of")
class TestTheResolver:
    def _state(self) -> SimpleNamespace:
        state = SimpleNamespace(_slots={}, sessions=None)
        state.is_yolo_active = lambda: dashboard_services.is_yolo_active(state)
        state.yolo_reaches = lambda slot, channel_origin=False: dashboard_services.yolo_reaches(
            state, slot, channel_origin=channel_origin
        )
        return state

    def test_the_order_is_yolo_trust_reads_normal(self, home: Path) -> None:
        _boot()
        state = self._state()
        slot = _slot(SESSION, _trust=True, _trust_owner_set=True, _mode_own_pick=True)
        mode = effective_mode.effective_chat_mode(state, slot)
        assert mode == effective_mode.EffectiveMode("trust", owner_set=True, own_pick=True)
        chat_yolo.set_available(True)
        chat_yolo.arm(SESSION, "chat-1-a")
        mode = effective_mode.effective_chat_mode(state, slot)
        assert (mode.mode, mode.yolo_scope) == ("yolo", "chat")
        reads = _slot(OTHER, _trust_reads=True)
        assert effective_mode.effective_chat_mode(state, reads).mode == "trust_reads"
        assert effective_mode.effective_chat_mode(state, _slot(OTHER)).mode == "normal"

    def test_the_gateway_grant_is_gateway_yolo(self, home: Path) -> None:
        _boot()
        assert so.safety_override().activate("dashboard").active
        mode = effective_mode.effective_chat_mode(self._state(), _slot(SESSION))
        assert (mode.mode, mode.yolo_scope) == ("yolo", "gateway")


class TestTheOldYoloMoves:
    def test_an_old_picker_record_moves_to_trust_on_all_chats(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = ManualClock(start=1_000_000.0, monotonic_start=500.0)
        clock.install(monkeypatch, kept_yolo)
        kept_yolo.restore_at_boot()
        now = clock.time()
        # The record an earlier release wrote: no ``scope``.
        body = {
            "source": "dashboard",
            "permanent": False,
            "expires_at": now + 600,
            "activated_at": now,
        }
        kept_grants.write_record(kept_grants.YOLO_RECORD, "yolo", body)

        _new_process()
        assert kept_yolo.restore_at_boot() is None
        assert not so.safety_override().is_active()
        assert yolo_migration.pending() and yolo_migration.notice_pending()

    def test_a_record_of_this_release_comes_back_as_gateway_yolo(self, home: Path) -> None:
        kept_yolo.restore_at_boot()
        assert so.safety_override().activate("dashboard").active
        _new_process()
        assert kept_yolo.restore_at_boot() is not None
        assert so.safety_override().is_active()
        assert not yolo_migration.pending()

    def test_dismissing_the_notice_keeps_it_closed(self, home: Path) -> None:
        yolo_migration.mark("dashboard")
        yolo_migration.dismiss()
        yolo_migration._reset_for_tests()
        assert not yolo_migration.notice_pending()


class TestAnEndReachesTheStoredPolicy:
    """The ``"auto"`` a chat's sub-agents inherit follows its own YOLO's end (r7)."""

    def test_a_tightened_cap_ends_a_running_grant(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        now = [1_000_000.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        now[0] += 120
        monkeypatch.setattr(so, "yolo_ttl_cap", lambda: 60)
        assert not chat_yolo.live(SESSION)

    def test_the_sweep_ends_a_lapsed_grant_nobody_read(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        now = [1_000_000.0]
        monkeypatch.setattr(
            chat_yolo, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        calls: list[int] = []
        chat_yolo.set_change_callback(lambda: calls.append(1))
        now[0] += 3601
        chat_yolo.sweep()
        assert calls and SESSION not in chat_yolo._store.grants

    def test_the_sweep_reports_a_policy_mask_and_its_lift(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        calls: list[int] = []
        chat_yolo.set_change_callback(lambda: calls.append(1))
        # A ceiling install holds this mask while it resolves: nothing ends.
        monkeypatch.setattr(so, "yolo_policy_permits", lambda: False)
        chat_yolo.sweep()
        chat_yolo.sweep()
        assert len(calls) == 1  # once per move, not once per tick
        monkeypatch.setattr(so, "yolo_policy_permits", lambda: True)
        chat_yolo.sweep()
        assert len(calls) == 2 and chat_yolo.live(SESSION)

    def test_a_resolved_policy_deny_ends_every_grant_and_a_lift_brings_none_back(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import safety_override_grant as sog

        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        assert chat_yolo.arm(OTHER, "chat-2-b")
        monkeypatch.setattr(so, "approval_mode_permitted", lambda _m: False)
        # Held here (re-entrant), so no worker thread can do the end meanwhile: it is
        # out of memory before the deny returns, and a permit right after finds none.
        with chat_yolo._store.lock:
            sog._push_yolo_policy()
            assert chat_yolo._store.grants == {}
            # Nor is it on disk: a crash before the rewrite restores nothing.
            assert kept_grants.read_record(kept_grants.CHAT_YOLO_RECORD, "chat_yolo") is None

        monkeypatch.setattr(so, "approval_mode_permitted", lambda _m: True)
        sog._push_yolo_policy()
        assert not chat_yolo.live(SESSION) and not chat_yolo.live(OTHER)
        # The deferred rewrite writes what memory holds, so no grant, whenever it runs.
        chat_yolo._flush()
        body = kept_grants.read_record(kept_grants.CHAT_YOLO_RECORD, "chat_yolo")
        assert body is not None and body["chats"] == []

    def test_a_ceiling_that_still_permits_ends_nothing(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import safety_override_grant as sog

        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        monkeypatch.setattr(so, "approval_mode_permitted", lambda _m: True)
        sog._on_ceiling_invalidating()
        assert not chat_yolo.live(SESSION)  # masked while the install resolves
        sog._push_yolo_policy()
        assert chat_yolo.live(SESSION)

    def test_a_foreign_steer_drops_the_stored_auto_at_once(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import chat_handlers, deny_override

        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        monkeypatch.setattr(deny_override, "_crew_is_owners_alone", lambda: True)
        synced: list[object] = []
        monkeypatch.setattr(chat_handlers, "sync_session_policies", synced.append)
        state = SimpleNamespace()
        slot = _slot(SESSION, running=True)
        deny_override.note_steer(slot, loop_wake=False, state=state)
        assert slot._turn_foreign_steered is True
        assert synced == [state]
        # Another chat's steer with no YOLO of its own re-derives nothing.
        deny_override.note_steer(_slot(OTHER, running=True), loop_wake=False, state=state)
        assert synced == [state]

    def test_a_mode_picked_for_every_chat_ends_every_chats_own(self, home: Path) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        assert chat_yolo.arm(OTHER, "chat-2-b")
        assert chat_yolo.end_all(reason="picked") == 2
        assert not chat_yolo.live(SESSION) and not chat_yolo.live(OTHER)
        assert chat_yolo.scope() == chat_yolo.SCOPE_CHAT  # YOLO per chat stays on
        assert chat_yolo.end_all(reason="picked") == 0

    def test_trust_denied_keeps_auto_for_the_chat_with_its_own_yolo(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import approval_mode_policy

        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        monkeypatch.setattr(approval_mode_policy, "session_mode_permitted", lambda _m: False)
        assert approval_mode_policy.stored_auto_permitted(SESSION)
        assert not approval_mode_policy.stored_auto_permitted(OTHER)
        assert not approval_mode_policy.stored_auto_permitted()

    @pytest.mark.usefixtures("sessions_of")
    def test_the_resync_drops_auto_once_the_chat_yolo_ends(self, home: Path) -> None:
        from kiro_crew.dashboard.chat_api.slot_approval import sync_session_policies

        _boot()
        chat_yolo.set_available(True)
        slot = _slot(SESSION)
        written: dict[str, str] = {}
        state = SimpleNamespace(
            _slots={slot.key: slot},
            sessions=SimpleNamespace(set_approval_policy=written.__setitem__),
        )
        state.is_yolo_active = lambda: dashboard_services.is_yolo_active(state)
        state.yolo_reaches = lambda s, channel_origin=False: dashboard_services.yolo_reaches(
            state, s, channel_origin=channel_origin
        )
        assert chat_yolo.arm(SESSION, "chat-1-a")
        sync_session_policies(state)
        assert written[SESSION] == "auto"
        chat_yolo.end(SESSION)
        sync_session_policies(state)
        assert written[SESSION] == ""


class TestASlackChannelYolo:
    def test_each_request_reads_it_live(self, home: Path) -> None:
        from kiro_crew.slack import channel_yolo

        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(chat_yolo.slack_channel_key("C1"), "slack:C1")
        assert channel_yolo.live("C1")
        assert not channel_yolo.live("C2") and not channel_yolo.live("")
        chat_yolo.end(chat_yolo.slack_channel_key("C1"))
        assert not channel_yolo.live("C1")

    @pytest.mark.asyncio
    async def test_off_under_a_policy_deny_ends_the_masked_grant(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.slack import channel_yolo

        _boot()
        chat_yolo.set_available(True)
        key = chat_yolo.slack_channel_key("C1")
        assert chat_yolo.arm(key, "slack:C1")
        monkeypatch.setattr(so, "yolo_policy_permits", lambda: False)
        assert channel_yolo.applies()
        await channel_yolo.run("off", "C1", "slack:U1", "/yolo")
        monkeypatch.setattr(so, "yolo_policy_permits", lambda: True)
        assert not chat_yolo.live(key)


@pytest.mark.usefixtures("sessions_of")
class TestTurningItOnAnswersItsSubAgentCards:
    def test_only_the_cards_of_its_own_chat(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import child_deny_override, interaction_coordinator

        mine, theirs = _slot(SESSION), _slot(OTHER)
        futures = {"a1": MagicMock(done=lambda: False), "a2": MagicMock(done=lambda: False)}
        state = SimpleNamespace(
            _approval_futures=futures,
            _pending_approvals={"a1": {"slot": mine.key}, "a2": {"slot": theirs.key}},
            get_slot={mine.key: mine, theirs.key: theirs}.get,
        )
        monkeypatch.setattr(interaction_coordinator, "is_override_record", lambda r: True)
        monkeypatch.setattr(child_deny_override, "yolo_would_pass", lambda s, r: True)
        answered: list[str] = []
        monkeypatch.setattr(
            interaction_coordinator.ApprovalCoordinator,
            "resolve_state_override",
            staticmethod(lambda s, aid, action, by="person": answered.append(aid) or True),
        )
        audited: list[str] = []
        child_deny_override.sweep_yolo_override_cards(state, audited.append, session=SESSION)
        assert answered == ["a1"] and audited == ["a1"]


class TestAnEndHoldsOnDisk:
    """r9: the audit fails closed, a failed rewrite drops the record, a boot read
    never undoes an end it raced."""

    def test_the_arm_audit_is_critical(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _boot()
        chat_yolo.set_available(True)
        calls: list[dict] = []
        audit = MagicMock()
        audit.log_api_access.side_effect = lambda **kw: calls.append(kw)
        monkeypatch.setattr(so, "sel", lambda: audit)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        assert [c.get("critical") for c in calls if c["outcome"] == "enabled"] == [True]

    def test_a_restore_whose_audit_fails_restores_nothing(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        _new_process()

        def _refuse(**kw):
            if kw.get("critical"):
                raise OSError("audit sink down")

        audit = MagicMock()
        audit.log_api_access.side_effect = _refuse
        monkeypatch.setattr(so, "sel", lambda: audit)
        assert _boot() == 0
        assert not chat_yolo.live(SESSION)

    def test_a_failed_rewrite_drops_the_kept_record(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        assert chat_yolo.arm(OTHER, "chat-2-b")
        with monkeypatch.context() as m:
            m.setattr(kept_grants, "write_record", lambda *a, **k: False)
            assert chat_yolo.end(SESSION)
        _new_process()
        assert _boot() == 0
        assert not chat_yolo.live(SESSION)

    def test_an_off_during_the_boot_read_is_not_undone(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        _new_process()
        real_read = kept_grants.read_record

        def _read_then_off(*a, **k):
            body = real_read(*a, **k)
            chat_yolo.set_available(False, reason="scope_off")
            return body

        monkeypatch.setattr(kept_grants, "read_record", _read_then_off)
        assert _boot() == 0
        assert chat_yolo.scope() == chat_yolo.SCOPE_OFF
        assert not chat_yolo.live(SESSION)


class TestAllChatsYieldsToANewerPick:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["started", "finished"])
    async def test_a_pick_made_while_all_chats_runs_wins(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        from aiohttp import web

        from kiro_crew.dashboard import chat_handlers, chat_trust_restart, deny_override, mode_scope

        a, b = _slot(SESSION), _slot(OTHER)
        state = SimpleNamespace(_slots={a.key: a, b.key: b}, push_slots_update=lambda: None)
        written: list[str] = []

        async def _apply(state, *, mode, slot, still_live=None, **_kw):
            if slot is a:
                # The owner picks Normal in B meanwhile: still writing, or done.
                mode_scope.begin_pick(state, b)
                b._mode_own_pick = stage == "finished"
            if still_live is not None and not still_live():
                return web.json_response({"ok": False}, status=409)
            written.append(slot.key)
            return web.json_response({"ok": True})

        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_yolo, "end", lambda *_a, **_k: False)
        assert await mode_scope.apply_all_chats(state, "trust", pressed=a) == 1
        assert written == [a.key]

    @pytest.mark.asyncio
    async def test_approve_for_me_on_all_chats_keeps_a_chat_already_on_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import (
            approve_for_me,
            chat_handlers,
            chat_trust_restart,
            deny_override,
            mode_scope,
        )

        a = _slot(SESSION, running=True)
        state = SimpleNamespace(_slots={a.key: a}, push_slots_update=lambda: None)
        keys = {SESSION}
        written: list[str] = []

        async def _apply(state, *, mode, slot, **_kw):
            written.append(mode)
            keys.discard(SESSION)  # the Normal write ends Approve for me
            return chat_handlers.web.json_response({"ok": True})

        monkeypatch.setattr(approve_for_me, "approve_for_me_keys", lambda _s: keys)
        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_trust_restart, "_profile_modes", lambda _s: {})
        monkeypatch.setattr(mode_scope, "record_or_notify", AsyncMock())
        assert await mode_scope.apply_all_chats(state, "approve_for_me", pressed=a) == 1
        assert written == [] and keys == {SESSION}
        # A Trust a card turned on as well outranks it: the press writes, as for any chat.
        a._trust = True
        monkeypatch.setattr(mode_scope, "approve_for_me_on", AsyncMock(return_value=False))
        await mode_scope.apply_all_chats(state, "approve_for_me", pressed=a)
        assert written == ["normal"]

    @pytest.mark.asyncio
    async def test_a_restored_crewmate_chat_its_profile_has_not_seeded_is_skipped(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aiohttp import web

        from kiro_crew.dashboard import chat_handlers, chat_trust_restart, deny_override, mode_scope

        a, b = _slot(SESSION), _slot(OTHER)
        state = SimpleNamespace(_slots={a.key: a, b.key: b}, push_slots_update=lambda: None)
        written: list[str] = []

        async def _apply(state, *, mode, slot, **_kw):
            written.append(slot.key)
            return web.json_response({"ok": True})

        asked: list[list[str]] = []

        def _profiles(slots):
            asked.append([s.key for s in slots])
            # B is a crewmate's conductor chat whose Profile says Normal.
            return {b.key: "normal"}

        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_trust_restart, "_profile_modes", _profiles)
        monkeypatch.setattr(chat_yolo, "end", lambda *_a, **_k: False)
        assert await mode_scope.apply_all_chats(state, "trust", pressed=a) == 1
        assert written == [a.key]
        assert asked == [[a.key, b.key]]

    @pytest.mark.asyncio
    async def test_a_newer_pick_in_the_pressed_chat_keeps_its_own_pick(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aiohttp import web

        from kiro_crew.dashboard import chat_handlers, chat_trust_restart, deny_override, mode_scope

        a, b = _slot(SESSION, _mode_own_pick=True), _slot(OTHER)
        state = SimpleNamespace(_slots={a.key: a, b.key: b}, push_slots_update=lambda: None)

        async def _apply(state, *, mode, slot, still_live=None, **_kw):
            if slot is b:
                # The owner picks Normal in the pressed chat A meanwhile.
                mode_scope.begin_pick(state, a)
                a._mode_own_pick = True
            return web.json_response({"ok": True})

        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_yolo, "end", lambda *_a, **_k: False)
        await mode_scope.apply_all_chats(state, "trust", pressed=a)
        assert a._mode_own_pick is True

    @pytest.mark.asyncio
    async def test_approve_for_me_waits_for_its_fence_before_the_write(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock

        from kiro_crew.agent_sdk import kas_approve_for_me
        from kiro_crew.dashboard import approve_for_me, chat_handlers, mode_scope

        slot = _slot(SESSION)
        state = SimpleNamespace(sessions=SimpleNamespace(get_provider=lambda _k: None))
        monkeypatch.setattr(approve_for_me, "offered_on", lambda _s: True)
        monkeypatch.setattr(approve_for_me, "approve_for_me_permitted", lambda: True)
        monkeypatch.setattr(approve_for_me, "profile_binds", lambda *_a: False)
        monkeypatch.setattr(kas_approve_for_me, "engine_supported", lambda: True)
        backend = next(iter(chat_handlers.ACP_BACKENDS_APPROVE_FOR_ME))
        monkeypatch.setattr(
            chat_handlers, "_configured_backend_for_slot", AsyncMock(return_value=backend)
        )
        monkeypatch.setattr(chat_handlers, "_switch_target_busy", lambda *_a: False)
        monkeypatch.setattr(
            chat_handlers, "_restart_for_approve_for_me", AsyncMock(return_value=True)
        )
        assert not await mode_scope.approve_for_me_on(state, slot, lambda: False)
        assert approve_for_me.approve_for_me_keys(state) == set()
        # The same call with its fence holding writes the key: the fence was the stop.
        assert await mode_scope.approve_for_me_on(state, slot, lambda: True)
        assert approve_for_me.approve_for_me_keys(state) == {SESSION}

    @pytest.mark.asyncio
    async def test_an_owner_pick_still_writing_when_the_press_reads_its_targets_wins(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aiohttp import web

        from kiro_crew.dashboard import chat_handlers, chat_trust_restart, deny_override, mode_scope

        a, b = _slot(SESSION), _slot(OTHER)
        state = SimpleNamespace(_slots={a.key: a, b.key: b}, push_slots_update=lambda: None)
        written: list[str] = []

        async def _apply(state, *, mode, slot, still_live=None, **_kw):
            if still_live is not None and not still_live():
                return web.json_response({"ok": False}, status=409)
            written.append(slot.key)
            return web.json_response({"ok": True})

        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_yolo, "end", lambda *_a, **_k: False)
        undo = mode_scope.begin_pick(state, b, own=True)  # B's Normal has not written yet
        assert await mode_scope.apply_all_chats(state, "trust", pressed=a) == 1
        assert written == [a.key]
        # A refused pick puts the mark back, so B follows All chats again.
        undo()
        assert b._mode_own_pick is False

    @pytest.mark.asyncio
    async def test_a_newer_all_chats_press_waits_for_the_older_one(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from kiro_crew.dashboard import chat_handlers, mode_scope

        state = SimpleNamespace(_slots={})
        order: list[str] = []
        release = asyncio.Event()

        async def _apply_all(state, mode, pressed=None, pressed_seen=None):
            order.append(f"{mode}:start")
            if mode == "trust":
                await await_until(release, what="the test's release")
            order.append(f"{mode}:end")
            return 0

        async def _body(request):
            return request.body, None

        async def _noop(_mode):
            return None

        monkeypatch.setattr(mode_scope, "_owner_only", lambda *_a: None)
        monkeypatch.setattr(chat_handlers, "read_bounded_json", _body)
        monkeypatch.setattr(mode_scope, "_write_default", _noop)
        monkeypatch.setattr(mode_scope, "apply_all_chats", _apply_all)
        monkeypatch.setattr(chat_yolo, "scope", lambda: chat_yolo.SCOPE_OFF)

        def _req(mode: str) -> SimpleNamespace:
            return SimpleNamespace(app={"state": state}, body={"mode": mode})

        older = asyncio.ensure_future(mode_scope.api_all_chats_mode(_req("trust")))
        while "trust:start" not in order:
            await asyncio.sleep(0)
        newer = asyncio.ensure_future(mode_scope.api_all_chats_mode(_req("normal")))
        for _ in range(20):
            await asyncio.sleep(0)
        assert "normal:start" not in order  # the newer press waits its turn
        release.set()
        await await_until(asyncio.gather(older, newer), what="both presses")
        assert order == ["trust:start", "trust:end", "normal:start", "normal:end"]

    @pytest.mark.asyncio
    async def test_a_pick_in_the_pressed_chat_while_the_press_waits_wins(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aiohttp import web

        from kiro_crew.dashboard import chat_handlers, chat_trust_restart, deny_override, mode_scope

        b = _slot(OTHER)
        state = SimpleNamespace(_slots={b.key: b}, push_slots_update=lambda: None)
        seen = mode_scope._pick_gens(state).get(f"dashboard:{b.key}", 0)  # the press arrives
        mode_scope.begin_pick(state, b, own=True)  # Normal picked in B while it waits
        written: list[str] = []

        async def _apply(state, *, mode, slot, still_live=None, **_kw):
            if still_live is not None and not still_live():
                return web.json_response({"ok": False}, status=409)
            written.append(slot.key)
            return web.json_response({"ok": True})

        monkeypatch.setattr(chat_handlers, "apply_approval_mode", _apply)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(chat_yolo, "end", lambda *_a, **_k: False)
        assert await mode_scope.apply_all_chats(state, "trust", pressed=b, pressed_seen=seen) == 0
        assert written == [] and b._mode_own_pick is True


class TestTheMoveRunsOnce:
    def test_a_failed_done_write_does_not_run_the_move_again(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        yolo_migration.mark("dashboard")
        assert yolo_migration.pending()
        with monkeypatch.context() as m:
            m.setattr(kept_grants, "write_record", lambda *a, **k: False)
            yolo_migration._write(False, True)  # the move ran; its done write fails
        _new_process()
        assert not yolo_migration.pending()


class TestAnArmYieldsToANewerEnd:
    def test_an_end_while_the_arm_audits_wins(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        real = chat_yolo._audit

        def _audit_then_end(operation, outcome, resources, *, critical=False):
            real(operation, outcome, resources, critical=critical)
            if outcome == "enabled":
                chat_yolo.end(SESSION)  # Normal picked while the arm audits

        monkeypatch.setattr(chat_yolo, "_audit", _audit_then_end)
        assert chat_yolo.arm(SESSION, "chat-1-a") is False
        assert not chat_yolo.live(SESSION)

    def test_an_end_in_another_chat_does_not_refuse_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        real = chat_yolo._audit

        def _audit_then_end_other(operation, outcome, resources, *, critical=False):
            real(operation, outcome, resources, critical=critical)
            if outcome == "enabled":
                chat_yolo.end(OTHER)

        monkeypatch.setattr(chat_yolo, "_audit", _audit_then_end_other)
        assert chat_yolo.arm(SESSION, "chat-1-a") is True


class TestAPickNeverEndsANewerOne:
    @pytest.mark.asyncio
    async def test_an_older_pick_leaves_the_yolo_a_newer_pick_armed(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart, mode_scope

        _boot()
        chat_yolo.set_available(True)
        a = _slot(SESSION)
        state = SimpleNamespace(_slots={a.key: a}, push_slots_update=lambda: None)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(mode_scope, "record_or_notify", AsyncMock())
        older = mode_scope.begin_pick(state, a)  # Normal, still writing
        yolo = mode_scope.begin_pick(state, a)  # then YOLO, which arms first
        assert chat_yolo.arm(SESSION, a.key, pick=yolo.gen or 0, current=yolo.is_newest)
        await mode_scope.after_pick(state, a, owner_set=False, pick=older)
        assert chat_yolo.live(SESSION)
        # The newest pick in the chat still ends it.
        newest = mode_scope.begin_pick(state, a)
        await mode_scope.after_pick(state, a, owner_set=False, pick=newest)
        assert not chat_yolo.live(SESSION)

    @pytest.mark.asyncio
    async def test_a_newer_pick_that_armed_nothing_does_not_keep_the_yolo(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import chat_trust_restart, mode_scope

        _boot()
        chat_yolo.set_available(True)
        a = _slot(SESSION)
        state = SimpleNamespace(_slots={a.key: a}, push_slots_update=lambda: None)
        monkeypatch.setattr(chat_trust_restart, "note_trust_changed", lambda: None)
        monkeypatch.setattr(mode_scope, "record_or_notify", AsyncMock())
        armed = mode_scope.begin_pick(state, a)
        assert chat_yolo.arm(SESSION, a.key, pick=armed.gen or 0, current=armed.is_newest)
        normal = mode_scope.begin_pick(state, a)
        refused = mode_scope.begin_pick(state, a)  # a later pick the route refused
        refused()
        await mode_scope.after_pick(state, a, owner_set=False, pick=normal)
        assert not chat_yolo.live(SESSION)

    def test_an_older_yolo_request_never_arms_over_a_newer_pick(self, home: Path) -> None:
        from kiro_crew.dashboard import mode_scope

        _boot()
        chat_yolo.set_available(True)
        a = _slot(SESSION)
        state = SimpleNamespace(_slots={a.key: a})
        yolo = mode_scope.begin_pick(state, a)
        mode_scope.begin_pick(state, a)  # Normal, picked and ended while YOLO audited
        assert not chat_yolo.arm(SESSION, a.key, pick=yolo.gen or 0, current=yolo.is_newest)
        assert not chat_yolo.live(SESSION)

    @pytest.mark.asyncio
    async def test_a_yolo_request_a_newer_pick_overtook_leaves_its_approve_for_me(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import chat_handlers, deny_override, mode_scope

        _boot()
        chat_yolo.set_available(True)
        a = _slot(SESSION)
        state = SimpleNamespace(_slots={a.key: a}, push_slots_update=lambda: None)
        monkeypatch.setattr(deny_override, "slot_is_owners", lambda _s: True)
        ended: list[object] = []
        monkeypatch.setattr(
            chat_handlers, "end_approve_for_me", AsyncMock(side_effect=lambda *a: ended.append(a))
        )
        yolo = mode_scope.begin_pick(state, a)
        real_arm = chat_yolo.arm

        def _arm_then_overtaken(*args, **kwargs):
            armed = real_arm(*args, **kwargs)
            mode_scope.begin_pick(state, a)  # Approve for me, picked while this armed
            return armed

        monkeypatch.setattr(chat_yolo, "arm", _arm_then_overtaken)
        answer = await mode_scope.chat_yolo_pick(
            state, a, owner_set=True, audit_caller=lambda label: label, pick=yolo
        )
        assert answer.status == 409
        assert ended == [] and a._mode_own_pick is False
        assert not chat_yolo.live(SESSION)


class TestTheRecordWrite:
    def test_the_write_runs_with_the_store_lock_free(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        _boot()
        free: list[bool] = []
        real = kept_grants.write_record

        def _write(*args, **kwargs):
            def _probe() -> None:
                got = chat_yolo._store.lock.acquire(blocking=False)
                free.append(got)
                if got:
                    chat_yolo._store.lock.release()

            probe = threading.Thread(target=_probe)
            probe.start()
            probe.join(timeout=10)
            return real(*args, **kwargs)

        monkeypatch.setattr(kept_grants, "write_record", _write)
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        assert free and all(free)

    def test_a_refused_record_delete_is_not_reported_saved(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.last_write_saved()
        monkeypatch.setattr(kept_grants, "remove_record", lambda *_a, **_k: None)
        chat_yolo.set_available(False)  # nothing left to keep: the record should go
        assert not chat_yolo.last_write_saved()

    def test_a_revoke_survives_a_crash_right_after_it_returns(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only what a directory sync made durable is left after the crash."""
        record = kept_grants.kept_dir() / kept_grants.CHAT_YOLO_RECORD
        durable: list[bytes | None] = []
        real_sync = kept_grants._sync_dir

        def _sync(directory, **kwargs):
            real_sync(directory, **kwargs)
            durable.append(record.read_bytes() if record.exists() else None)

        monkeypatch.setattr(kept_grants, "_sync_dir", _sync)
        _boot()
        chat_yolo.set_available(True)
        assert chat_yolo.arm(SESSION, "chat-1-a")
        _sync(record.parent)  # the disk caught up with the arm
        assert chat_yolo.end(SESSION)
        # The crash: every change no sync covered is lost.
        last = durable[-1]
        if last is None:
            record.unlink(missing_ok=True)
        else:
            record.write_bytes(last)
        _new_process()
        _boot()
        assert not chat_yolo.live(SESSION)
