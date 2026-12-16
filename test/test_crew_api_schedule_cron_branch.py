"""The gateway's cron callback hands a Crew API schedule to its own run path.

The callback is the real one ``_init_cron`` builds, through the harness of
``test_cron_host_sign_in_hold``: only the fire-time gate's pool and the generic turn
(session acquire, stream) are stand-ins. ``crew_api_schedule_runs.fire`` is replaced, so
these tests show which jobs reach it and which gates run first; what a run does is
``test_crew_api_schedules``'s.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from cron_gateway_integration_helpers import _make_gw_for_llm, _make_llm_job
from test_cron_host_sign_in_hold import (  # noqa: F401
    _EXPIRED,
    _fire,
    _gateway_callback,
    _Identity,
    install_identity,
)

from kiro_crew.cron import CronService
from kiro_crew.dashboard import crew_api_schedule_runs as runs
from kiro_crew.dashboard.crew_api_schedules import served
from kiro_crew.slack import gateway


async def _execute(gw, job, tmp_path) -> None:
    service = CronService(base_dir=tmp_path)
    async with _gateway_callback(gw) as (on_job, _stream, _command):
        service._on_job = on_job
        await service._execute(job)


@pytest.mark.asyncio
async def test_a_schedule_of_the_crew_api_runs_as_its_own_turn() -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag("grt_0123456789abcdef")
    fire = AsyncMock(return_value="Done.")
    with patch.object(runs, "fire", fire):
        result, stream, _ = await _fire(gw, job)
    assert result == "Done."
    fire.assert_awaited_once_with(gw.dashboard_state, job)
    # The generic cron turn did not run.
    gw.sessions.get_or_create.assert_not_awaited()
    stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_any_other_job_keeps_the_generic_turn() -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = "app:notely"
    fire = AsyncMock(return_value="Done.")
    with patch.object(runs, "fire", fire):
        await _fire(gw, job)
    fire.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_expired_host_sign_in_holds_a_schedule_too(
    install_identity, tmp_path  # noqa: F811
) -> None:
    install_identity(_Identity(_EXPIRED))
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag(None)
    job.crew_api_response = "resp_old"
    job.crew_api_run_at = 1234.0
    job.last_status = "ok"
    previous = served(job)["last_run"]
    fire = AsyncMock(return_value="Done.")
    with patch.object(runs, "fire", fire):
        await _execute(gw, job, tmp_path)
    fire.assert_not_awaited()
    assert served(job)["last_run"] == previous


@pytest.mark.asyncio
async def test_a_fire_time_refusal_clears_the_previous_response(tmp_path) -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag(None)
    job.crew_api_response = "resp_old"
    job.crew_api_run_at = 1234.0
    job.last_status = "ok"
    previous = served(job)["last_run"]
    fire = AsyncMock(return_value="Done.")
    with (
        patch.object(runs, "fire", fire),
        patch(
            "kiro_crew.slack.gateway._await_cron_fire_time_gate",
            AsyncMock(return_value=("refused", False)),
        ),
    ):
        await _execute(gw, job, tmp_path)
    fire.assert_not_awaited()
    assert job.crew_api_response == ""
    assert job.crew_api_run_at > previous["at"]
    assert served(job)["last_run"] == {"at": int(job.crew_api_run_at), "status": "error"}


@pytest.mark.asyncio
async def test_a_fire_time_refusal_writes_a_denied_audit_row(tmp_path) -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag(None)
    service = CronService(base_dir=tmp_path)
    with (
        patch.object(runs, "fire", AsyncMock(return_value="Done.")),
        patch(
            "kiro_crew.slack.gateway._await_cron_fire_time_gate",
            AsyncMock(return_value=("refused", False)),
        ),
    ):
        async with _gateway_callback(gw) as (on_job, _stream, _command):
            # The harness stands in the gateway's SEL; this test reads what it got.
            audit = gateway.sel.return_value
            service._on_job = on_job
            await service._execute(job)
    denied = [
        c.kwargs
        for c in audit.log_tool_invocation.call_args_list
        if c.kwargs.get("tool_name") == "cron_message_dispatch"
    ]
    assert denied == [
        {
            "session_key": f"cron:{job.id}",
            "tool_name": "cron_message_dispatch",
            "tool_kind": "cron_message",
            "outcome": "denied",
        }
    ]


@pytest.mark.asyncio
async def test_a_paused_bot_preserves_the_last_completed_run(tmp_path) -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag(None)
    job.crew_api_response = "resp_old"
    job.crew_api_run_at = 1234.0
    job.last_status = "ok"
    previous = served(job)["last_run"]
    fire = AsyncMock(return_value="Done.")
    with (
        patch.object(runs, "fire", fire),
        patch(
            "kiro_crew.slack.gateway._skips_for_paused_bot",
            AsyncMock(return_value=True),
        ),
    ):
        await _execute(gw, job, tmp_path)
    fire.assert_not_awaited()
    assert job.run_skipped
    assert served(job)["last_run"] == previous


@pytest.mark.asyncio
async def test_a_starved_gate_preserves_the_last_completed_run(tmp_path) -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.created_by = runs.owner_tag(None)
    job.crew_api_response = "resp_old"
    job.crew_api_run_at = 1234.0
    job.last_status = "ok"
    previous = served(job)["last_run"]

    async def starved(job, **_kwargs):
        job.last_status = "error"
        job.run_never_started = True
        return None, True

    fire = AsyncMock(return_value="Done.")
    with (
        patch.object(runs, "fire", fire),
        patch("kiro_crew.slack.gateway._await_cron_fire_time_gate", starved),
    ):
        await _execute(gw, job, tmp_path)
    fire.assert_not_awaited()
    assert served(job)["last_run"] == previous
