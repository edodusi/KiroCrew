"""One run of a Crew API schedule: a ``POST /v1/responses`` turn that no request waits on.

A schedule (``crew_api_schedules``) is a job in the gateway's cron store whose
``created_by`` is :func:`owner_tag` of its caller. The cron service fires it like any
job, and the gateway's cron callback hands it to :func:`fire` (``cron_fire``), after
the fire-time governance gate and the paused-Bot skip every job passes. No second
scheduler: the cron store keeps when it runs, its pause, its history and its timeout.

What a run is:

* **Judged again.** The caller is the one the schedule was made for, read from
  ``created_by``. For an app its grant must still work, hold ``schedules:manage`` and
  ``schedules.manage``, and the model must still be a Bot the grant may run a turn with
  (``LocalAuthorization.bots_a_turn_may_run``). A paused grant skips the run, as a
  paused Bot's job does: no failure is counted and the last run stands. Any other
  refusal fails the run as a policy denial, which the auto-pause count does not see.
  The owner's model must still be one ``GET /v1/models`` lists.
* **A Crew API turn.** It runs as ``POST /v1/responses`` runs a turn for the same
  caller (``crew_api_responses._run``): a session of its own, a grant's session for an
  app (every tool call waits for the owner, the Bot's memory as the grant's setting
  says), the reply read by ``_answer``, the ``Response`` kept under its caller, and the
  turn listed in its conversation: the schedule's own, or a new one for each run. While
  it runs it is in ``ResponseStore.live``, so ``POST /v1/responses/{id}/cancel`` stops it
  and a pause or revoke of the grant stops it as it stops the grant's other turns.
* **Its id.** ``POST /v1/crew/schedules/{id}/run`` names the ``resp_`` id before the run
  starts (:meth:`ScheduleRuns.expect`); a scheduled run draws its own. The id is the
  schedule's ``last_run.response`` (``CronJob.crew_api_response``). A run refused before
  its turn starts keeps a ``failed`` ``Response`` under that id, so the id reads why.

shortcut: no ``X-Crew-Quota-*`` and no ``skipped_quota``: per-grant quota is not built.
Add the quota check before the turn starts once it is.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Final

from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard import local_authorization
from kiro_crew.dashboard.chat_runner import _run_chat
from kiro_crew.dashboard.chat_utils import TEXT_INJECTED_META_KEY, _sync_dashboard_slots
from kiro_crew.dashboard.crew_api_app_turn import GRANT_SLOT_PREFIX, session_memory_mode
from kiro_crew.dashboard.crew_api_bots import _bot_identities
from kiro_crew.dashboard.crew_api_conversations import OWNER, Caller, ConversationStore
from kiro_crew.dashboard.crew_api_grant_turn import GrantTurn
from kiro_crew.dashboard.crew_api_models import usable_models_off_loop
from kiro_crew.dashboard.crew_api_response_records import (
    MAX_REQUEST_BYTES,
    ResponseStore,
    request_bytes,
)
from kiro_crew.dashboard.crew_api_responses import (
    _GRANT_ROW_MARKS,
    ParsedRequest,
    Refusal,
    _answer,
    _Answering,
    _continued,
    _input_items,
    _note_turn,
    _record,
    _TurnStream,
    _unkeep,
    parse_request,
)
from kiro_crew.dashboard.state import MAX_LIVE_SLOTS
from kiro_crew.dashboard.turn_dispatch import spawn_guarded_turn
from kiro_crew.shared_crew.admission_gate import AUTOMATION_PRINCIPAL
from kiro_crew.shared_crew.turn_gate import initiated_by

logger = logging.getLogger(__name__)

#: ``CronJob.created_by`` of a schedule made through the Crew API.
TAG_PREFIX: Final = "crew-api:"
OWNER_TAG: Final = TAG_PREFIX + "owner"
SCOPE: Final = "schedules:manage"
ENTITLEMENT: Final = "schedules.manage"
OPERATION: Final = "crew_api.schedules.fire"

#: What a run's summary says when the run was skipped for a paused grant.
GRANT_PAUSED_SKIP: Final = "Skipped: the app's access is paused."
#: Why a manual run's Response failed when a gate refused the run before its turn.
NOT_STARTED: Final = "the run was not started"
#: The refusal code of a run whose grant changed after its judgement: a policy denial.
GRANT_CHANGED: Final = "grant_paused"
#: Why a run's Response failed when the cron service ended the run mid-turn.
STOPPED: Final = "the run was stopped before its turn ended"
#: How long the removal of an ended grant's schedule waits for its run to end.
REMOVE_WAIT_SECS: Final = 120.0


def owner_tag(grant_id: str | None) -> str:
    """``CronJob.created_by`` of a schedule of *grant_id* (``None``: the owner)."""
    return OWNER_TAG if grant_id is None else TAG_PREFIX + grant_id


def grant_of_tag(tag: str) -> str | None:
    """The grant a schedule's ``created_by`` names; ``None`` for the owner's."""
    return None if tag == OWNER_TAG else tag[len(TAG_PREFIX) :]


def is_schedule_job(job: Any) -> bool:
    """Whether *job* is a schedule of this API: an agent message, never a script or a
    command (the contract opens neither)."""
    tag = getattr(job, "created_by", "")
    return (
        isinstance(tag, str)
        and tag.startswith(TAG_PREFIX)
        and len(tag) > len(TAG_PREFIX)
        and not getattr(job, "script", "")
        and not getattr(job, "command", "")
    )


@dataclass
class ScheduleRuns:
    """The gateway's stores for schedule runs, and the ids a manual run was promised."""

    store: ResponseStore
    conversations: ConversationStore
    #: The ``resp_`` id ``POST .../run`` answered, by cron job id, until its run takes it.
    promised: dict[str, str] = field(default_factory=dict)
    #: Held from a grant's count of its schedules to the write of its new one, so two
    #: creates at once cannot both take the last place.
    create_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def expect(self, job_id: str) -> str | None:
        """Draw the id the next run of *job_id* is kept under, and keep it for that run;
        ``None`` while an earlier promise for *job_id* is not yet taken."""
        if job_id in self.promised:
            return None
        response_id = "resp_" + uuid.uuid4().hex
        self.promised[job_id] = response_id
        return response_id

    def forget(self, job_id: str, response_id: str) -> None:
        """Drop the promise of *response_id* when no run of *job_id* took it."""
        if self.promised.get(job_id) == response_id:
            del self.promised[job_id]

    def settle(
        self, job_id: str, response_id: str, caller: Caller, model: str, message: str
    ) -> None:
        """A manual run of *job_id* ended. When it never took *response_id* (a gate
        refused it before :func:`fire`), keep a ``failed`` Response under that id, so the
        id the caller was answered reads why nothing ran. Loop only."""
        if self.promised.get(job_id) != response_id:
            return
        del self.promised[job_id]
        task = asyncio.get_running_loop().create_task(
            self._keep_unstarted(response_id, caller, model, message)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _keep_unstarted(
        self, response_id: str, caller: Caller, model: str, message: str, reason: str = NOT_STARTED
    ) -> None:
        try:
            parsed = parse_request({"model": model, "input": message})
        except Refusal:
            parsed = ParsedRequest(model=model, prompt="")
        answering = _Answering(response_id, int(time.time()), parsed)
        items = await asyncio.to_thread(_input_items, parsed) if parsed.items else []
        await _keep_refused(self, answering, items, caller, reason)


RUNS_ATTR: Final = "_crew_api_schedule_runs"


def runs_of(state: Any) -> ScheduleRuns | None:
    """The :class:`ScheduleRuns` the Crew API routes put on *state*, else ``None``."""
    runs = getattr(state, RUNS_ATTR, None)
    return runs if isinstance(runs, ScheduleRuns) else None


class _Skip(Exception):
    """The run is skipped, as a paused Bot's job is."""


class _Denied(Exception):
    """The run is refused: why, in words the owner reads on the Schedule page."""


class _Ended(_Denied):
    """The grant has ended: its schedule is removed."""


def _judge_grant(grant_id: str, model: str) -> GrantTurn:
    """What *grant_id*'s run with *model* runs under now. Blocks: it reads the grant
    record and the Bot roster. Raises :class:`_Skip` or :class:`_Denied`."""
    store = local_authorization.gateway_local_authorization()
    grant = store.grant(grant_id)
    if grant is None:
        raise _Ended("the app's access has ended")
    if grant.get("status") != local_authorization.ACTIVE:
        raise _Skip
    if SCOPE not in grant.get("scopes", ()) or ENTITLEMENT not in grant.get("entitlements", ()):
        raise _Denied("the app may no longer manage schedules")
    now_is = _bot_identities(KiroCrewConfig.load())
    if model not in store.bots_a_turn_may_run(grant_id, now_is):
        raise _Denied("the app may no longer run this Bot")
    member_id = now_is.get(model) or ""
    return GrantTurn(grant_id, member_id, store.memory_setting(grant_id))


async def _judge(job: Any) -> GrantTurn | None:
    """The grant turn of *job*'s run, ``None`` for the owner's. Raises :class:`_Skip`
    or :class:`_Denied`."""
    grant_id = grant_of_tag(job.created_by)
    model = job.agent_id
    if grant_id is None:
        if model not in {row["id"] for row in await usable_models_off_loop()}:
            raise _Denied("the model is no longer available")
        return None
    try:
        return await asyncio.to_thread(_judge_grant, grant_id, model)
    except (_Skip, _Denied):  # _Ended is a _Denied
        raise
    except Exception as exc:  # noqa: BLE001 - a record that cannot be read runs nothing
        logger.warning("Crew API schedule %s not judged: %s", job.id, type(exc).__name__)
        raise _Denied("the app's access could not be read") from None


async def _audit(
    job: Any, response_id: str, slot_key: str, grant: GrantTurn | None, error: str = ""
) -> None:
    """The row that says a scheduled turn was let in, or with *error* why it was
    refused. Never the message."""
    from kiro_crew.sel import sel

    resources = f"schedule=sch_{job.id} response={response_id} slot={slot_key} model={job.agent_id}"
    if grant is not None:
        resources += f" grant={grant.grant_id} member={grant.member_id}"

    def write() -> None:
        sel().log_api_access(
            caller=job.created_by,
            operation=OPERATION,
            outcome="denied" if error else "allowed",
            source="crew_api",
            resources=resources,
            error=error,
        )

    try:
        await asyncio.to_thread(write)
    except Exception:  # the audit row must never change the outcome
        logger.warning("No audit row written for %s %s", OPERATION, response_id)


async def _keep_refused(
    runs: ScheduleRuns,
    answering: _Answering,
    items: list[dict[str, Any]],
    caller: Caller,
    reason: str,
) -> bool:
    """Keep a run refused before its turn started as a ``failed`` ``Response``."""
    return await _record(
        runs.store, answering.response("failed", error=reason), items, None, caller
    )


async def _turn(
    state: Any,
    runs: ScheduleRuns,
    job: Any,
    answering: _Answering,
    parsed: ParsedRequest,
    items: list[dict[str, Any]],
    grant: GrantTurn | None,
    caller: Caller,
) -> tuple[dict[str, Any], bool, bool]:
    """Run the schedule's turn and keep it; its ``Response``, whether a read finds it,
    and whether its dispatch ended without starting the turn.

    The same steps as ``crew_api_responses._run`` with no request: the session, the
    audit row, the conversation, the running entry, the turn, its record."""
    store, conversations = runs.store, runs.conversations
    response_id = answering.response_id
    named = job.crew_api_conversation or None
    conversation_id: str | None = None
    if named is not None:
        if not conversations.claim(named):
            raise Refusal(409, "response_in_progress", "the conversation has a turn running")
        conversation_id = named
    slot = None
    task: asyncio.Task[Any] | None = None
    stream_of_turn: _TurnStream | None = None
    try:
        prompt = parsed.prompt
        if conversation_id is not None:
            try:
                prompt = await asyncio.to_thread(
                    _continued, parsed, conversation_id, conversations, store, caller
                )
            except OSError:
                raise Refusal(503, "instance_unavailable", "the records cannot be read") from None
        if state.live_slot_count() >= MAX_LIVE_SLOTS:
            raise Refusal(429, "concurrency_limit", "too many sessions are live")
        suffix = response_id.removeprefix("resp_")
        if grant is None:
            slot = state.get_or_create_slot("resp-" + suffix)
        else:
            slot = state.get_or_create_slot(
                GRANT_SLOT_PREFIX + suffix,
                app=grant.claim,
                memory_mode=session_memory_mode(grant.memory),
            )
        # One run's session, removed when it ends: nobody views its card.
        slot._dashboard_card_exempt = True
        slot.agent = parsed.model
        await _audit(job, response_id, slot.key, grant)
        if conversation_id is None:
            new_id = "conv_" + uuid.uuid4().hex
            if conversations.claim(new_id):
                try:
                    await asyncio.to_thread(
                        conversations.create, {}, caller, conversation_id=new_id
                    )
                except Exception as exc:  # the record must never change the turn
                    conversations.release(new_id)
                    logger.warning(
                        "Crew API schedule run in no conversation: %s", type(exc).__name__
                    )
                else:
                    conversation_id = new_id
        # Every Response of the run names the conversation it ran in.
        answering = _Answering(response_id, answering.created_at, parsed, conversation_id)
        if state._slots.get(slot.key) is not slot or slot.is_closing:
            raise Refusal(500, "internal_error", "the turn could not be run")
        # The gateway wrote the prompt and no person typed it. A grant's row is a
        # card's too (no auto-approval), with commands and mentions off.
        meta = (
            dict.fromkeys(_GRANT_ROW_MARKS, True)
            if grant is not None
            else {TEXT_INJECTED_META_KEY: True}
        )
        slot.append("user", prompt, "msg msg-u", meta=meta)
        store.live[response_id] = {
            "response": answering.response("in_progress"),
            "input": items,
            "slot": slot,
            "ended": asyncio.get_running_loop().create_future(),
            "stream": None,
        }
        if grant is not None and not await asyncio.to_thread(
            _still_runs, grant.grant_id, parsed.model
        ):
            # A pause or revoke between the judgement and the registration above
            # did not see this turn to stop it: it runs none.
            changed = Refusal(403, GRANT_CHANGED, "the app's access changed before the run")
            await _audit(job, response_id, slot.key, grant, changed.message)
            raise changed
        if conversation_id is not None:
            stream_of_turn = _TurnStream(conversations.events, conversation_id, response_id)
            store.live[response_id]["stream"] = stream_of_turn
            await asyncio.shield(stream_of_turn.started())
        with slot.pending_consumer():
            with initiated_by(AUTOMATION_PRINCIPAL.id):
                task = spawn_guarded_turn(
                    state,
                    slot,
                    _run_chat(
                        state, slot, prompt, _directive_user_origin=False, _message_is_typed=False
                    ),
                )
            slot.task = task
            # An unstarted dispatch's queue hand-off publishes a later generation.
            generation = getattr(slot, "_turn_generation", None)
            with state.suspend_slots_push():
                state.push_slots_update()
            try:
                final = await _answer(None, state, slot, task, answering, None, stream_of_turn)
            except Refusal as refusal:
                final = answering.response("failed", error=refusal.message)

        async def keep_and_list() -> bool:
            kept = await _record(store, final, items, None, caller)
            if conversation_id is not None:
                noted = await _note_turn(conversations, store, conversation_id, final, kept, caller)
                if kept and not noted:
                    await _unkeep(store, response_id)
                    kept = False
                listed = [*items, *final["output"]] if kept and noted else []
                if stream_of_turn is not None:
                    await stream_of_turn.ended_with(
                        [item["id"] for item in listed], final["status"]
                    )
            return kept

        keeping = asyncio.create_task(keep_and_list())
        try:
            kept = await asyncio.shield(keeping)
        except asyncio.CancelledError:
            await asyncio.wait({keeping})
            raise
        never_started = (
            isinstance(generation, int)
            and getattr(slot, "_unstarted_generation", None) == generation
        )
        return final, kept, never_started
    finally:
        if conversation_id is not None:
            conversations.release(conversation_id)
        running = store.live.pop(response_id, None)
        if running is not None and not running["ended"].done():
            running["ended"].set_result(None)
        if stream_of_turn is not None and not stream_of_turn.ended:
            try:
                stream_of_turn.ended_with([], "failed")
            except RuntimeError as exc:
                logger.warning(
                    "Crew API schedule run %s ended unwritten: %s", response_id, type(exc).__name__
                )
        if slot is not None:
            task = slot.task or task
            if task is not None and not task.done():
                task.cancel()
            if state._slots.pop(slot.key, None) is not None:
                _sync_dashboard_slots(state)


def _still_runs(grant_id: str, model: str) -> bool:
    """Whether *grant_id* may still run *model*. Blocks; any failure runs nothing."""
    try:
        _judge_grant(grant_id, model)
    except Exception:  # noqa: BLE001 - _Skip, _Denied and an unreadable record alike
        return False
    return True


def _summary(final: dict[str, Any]) -> str:
    """The run's line on the Schedule page: the reply, or why there is none."""
    if final["status"] == "completed":
        texts = [part["text"] for item in final["output"] for part in item["content"]]
        return "\n".join(texts) or "(no reply)"
    error = final.get("error") or {}
    return f"{final['status']}: {error.get('message') or final['status']}"


async def fire(state: Any, job: Any) -> str | None:
    """Run *job*, a schedule of this API, once; its summary. Sets the job's outcome.

    A run whose turn did not complete is ``last_status`` ``error`` and counts one
    failure (``CronJob.record_failure``) unless a person stopped it; a run refused for
    its grant is a policy denial (``fire_time_denied``) and counts none; a skipped one
    leaves the last run's outcome as it was (``run_skipped``). A run the cron service
    cancels keeps a ``failed`` Response under its id and re-raises the cancel."""
    runs = runs_of(state)
    promised = runs.promised.pop(job.id, None) if runs is not None else None
    if runs is None:
        job.crew_api_response = ""
        job.crew_api_run_at = time.time()
        job.last_status = "error"
        job.last_error = "the Crew API is not running on this gateway"
        job.fire_time_denied = True
        return None
    grant_id = grant_of_tag(job.created_by)
    caller = OWNER if grant_id is None else Caller(grant_id)
    response_id = promised or "resp_" + uuid.uuid4().hex

    async def run() -> str | None:
        try:
            parsed = parse_request({"model": job.agent_id, "input": job.message})
        except Refusal as refusal:
            # Changed elsewhere into a message no turn takes: the id still reads why.
            unparsed = ParsedRequest(model=job.agent_id, prompt="")
            kept = await _keep_refused(
                runs,
                _Answering(response_id, int(time.time()), unparsed),
                [],
                caller,
                refusal.message,
            )
            job.crew_api_response = response_id if kept else ""
            job.crew_api_run_at = time.time()
            job.last_status = "error"
            job.last_error = refusal.message
            job.fire_time_denied = True
            return None
        answering = _Answering(response_id, int(time.time()), parsed)
        items: list[dict[str, Any]] = []
        sent = [text for _role, text in parsed.items]
        if request_bytes(sent, parsed.ignored) <= MAX_REQUEST_BYTES:
            items = await asyncio.to_thread(_input_items, parsed)
        try:
            grant = await _judge(job)
        except _Skip:
            job.fire_time_denied = True
            job.run_skipped = True
            job.set_run_result(GRANT_PAUSED_SKIP)
            if promised is not None:
                # The promised id explains the skip without replacing the last outcome.
                await _keep_refused(runs, answering, items, caller, GRANT_PAUSED_SKIP)
            return GRANT_PAUSED_SKIP
        except _Denied as denied:
            reason = str(denied)
            await _audit(job, response_id, "-", None, reason)
            kept = await _keep_refused(runs, answering, items, caller, reason)
            job.crew_api_response = response_id if kept else ""
            job.crew_api_run_at = time.time()
            if isinstance(denied, _Ended):
                # A grant ended by any path (revoke, the app's own revoke, expiry, an
                # uninstall) leaves its schedules here: each is removed at its next run.
                _remove_after_run(state, runs, job.id)
            job.last_status = "error"
            job.last_error = reason
            job.fire_time_denied = True
            return None
        denied_late = never_started = False
        try:
            final, kept, never_started = await _turn(
                state, runs, job, answering, parsed, items, grant, caller
            )
        except Refusal as refusal:
            denied_late = refusal.code == GRANT_CHANGED
            # A turn still running in its conversation, or no free session: nothing ran.
            never_started = refusal.status in (409, 429)
            final = answering.response("failed", error=refusal.message)
            kept = await _keep_refused(runs, answering, items, caller, refusal.message)
        # Never the previous run's id beside this run's outcome.
        job.crew_api_response = response_id if kept else ""
        job.crew_api_run_at = time.time()
        if final["status"] != "completed":
            job.last_status = "error"
            job.last_error = _summary(final)
            if denied_late:
                job.fire_time_denied = True
            elif never_started:
                job.run_never_started = True
            elif final["status"] != "cancelled":
                # The turn ran and failed: one failure toward auto-pause and backoff. A
                # stop a person asked for is not the schedule's failure.
                job.record_failure()
            return None
        summary = _summary(final)
        job.set_run_result(summary)
        return summary

    try:
        return await run()
    except asyncio.CancelledError:

        async def keep_stopped() -> None:
            kept = (
                await asyncio.to_thread(
                    runs.conversations.kept_turn, runs.store, response_id, caller
                )
                is not None
            )
            try:
                if not kept:
                    await runs._keep_unstarted(
                        response_id, caller, job.agent_id, job.message, STOPPED
                    )
                    kept = (
                        await asyncio.to_thread(
                            runs.conversations.kept_turn, runs.store, response_id, caller
                        )
                        is not None
                    )
            finally:
                job.crew_api_response = response_id if kept else ""
                job.crew_api_run_at = time.time()

        try:
            await asyncio.shield(keep_stopped())
        except Exception as exc:  # noqa: BLE001 - the cancel is what propagates
            logger.warning("Crew API schedule run %s not kept: %s", response_id, type(exc).__name__)
        raise
    except Exception:
        job.crew_api_response = ""
        job.crew_api_run_at = time.time()
        raise


def _remove_after_run(state: Any, runs: ScheduleRuns, job_id: str) -> None:
    """Remove the schedule *job_id* once its run has ended. Loop only."""
    crons = getattr(state, "crons", None)
    if crons is None:
        return

    async def remove() -> None:
        deadline = time.monotonic() + REMOVE_WAIT_SECS
        # shortcut: polls the claim once a second; hook the run's end if this shows up.
        while crons.is_running(job_id) and time.monotonic() < deadline:
            await asyncio.sleep(1.0)
        try:
            await crons.remove_job_async(job_id, actor=OPERATION, source="crew_api")
        except Exception as exc:  # noqa: BLE001 - the next run tries again
            logger.warning("Crew API schedule %s not removed: %s", job_id, type(exc).__name__)

    task = asyncio.get_running_loop().create_task(remove())
    runs._tasks.add(task)
    task.add_done_callback(runs._tasks.discard)
