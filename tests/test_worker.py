import asyncio
import json
import signal

import pytest
from conftest import ScriptedModel, call, say
from opentelemetry.trace import StatusCode
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from agent_runs import telemetry
from agent_runs.agent import SYSTEM_PROMPT
from agent_runs.db import Event, File, Message, Run, RunStatus, Session, Version
from agent_runs.queue import LeaseLost, cancel
from agent_runs.worker import Worker, run_until_sigterm


async def add_run(db, session_id=None, text="Question"):
    async with db.begin() as tx:
        if session_id is None:
            session = Session(owner="alice")
            tx.add(session)
            await tx.flush()
            session_id = session.id
        run = Run(session_id=session_id, idempotency_key=text, input=text)
        tx.add(run)
    return run


async def load(db, run):
    async with db() as tx:
        return await tx.get_one(Run, run.id)


async def expire_lease(db, run):
    async with db.begin() as tx:
        await tx.execute(update(Run).where(Run.id == run.id).values(lease_until=Run.created_at))


async def test_version_cannot_be_changed_after_creation(db):
    async with db.begin() as tx:
        tx.add(Version(name="v2", model="model-2", instructions="Follow v2"))
    with pytest.raises(DBAPIError, match="cannot be updated"):
        async with db.begin() as tx:
            await tx.execute(update(Version).values(model="another"))


async def test_run_reads_a_file_and_keeps_the_conversation(db, queue):
    run = await add_run(db)
    async with db.begin() as tx:
        tx.add(File(session_id=run.session_id, name="a.txt", content="Friday"))
    model = ScriptedModel(call("read_file", '{"name": "a.txt"}'), say("Friday, from a.txt"))
    assert await Worker(db, queue, model, 30).run_once()

    assert model.models == [None, None]
    assert model.requests[0][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert json.loads(model.requests[1][-1]["content"]) == {"content": "Friday"}
    assert (await load(db, run)).output == "Friday, from a.txt"

    await add_run(db, run.session_id, "Follow-up")
    model = ScriptedModel(say("Yes"))
    await Worker(db, queue, model, 30).run_once()
    roles = [message["role"] for message in model.requests[0]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user"]


async def test_the_model_sees_other_alphabets_unescaped(db, queue):
    run = await add_run(db)
    async with db.begin() as tx:
        tx.add(File(session_id=run.session_id, name="lease.txt", content="Договор аренды"))
    model = ScriptedModel(call("read_file", '{"name": "lease.txt"}'), say("Done"))
    await Worker(db, queue, model, 30).run_once()
    assert model.requests[1][-1]["content"] == '{"content": "Договор аренды"}'


async def test_tools_cannot_read_another_session(db, queue):
    other = await add_run(db, text="Other")
    async with db.begin() as tx:
        tx.add(File(session_id=other.session_id, name="secret.txt", content="secret"))
        await cancel(tx, other.id)
    await add_run(db)
    model = ScriptedModel(call("read_file", '{"name": "secret.txt"}'), say("Not found"))
    await Worker(db, queue, model, 30).run_once()
    assert json.loads(model.requests[1][-1]["content"]) == {"error": "No such file: secret.txt"}


async def test_bad_tool_calls_go_back_to_the_model(db, queue):
    run = await add_run(db)
    model = ScriptedModel(call("read_file", '{"path": 1}'), call("delete_file"), say("Done"))
    await Worker(db, queue, model, 30).run_once()
    assert "error" in json.loads(model.requests[1][-1]["content"])
    assert json.loads(model.requests[2][-1]["content"]) == {"error": "Unknown tool: delete_file"}
    assert (await load(db, run)).status == "succeeded"


@pytest.mark.parametrize(
    "error",
    [
        DBAPIError("COMMIT", None, OSError("reset"), connection_invalidated=True),
        ConnectionRefusedError(),
    ],
)
async def test_a_lost_database_connection_does_not_fail_the_run(db, queue, monkeypatch, error):
    async def disconnect(*_):
        raise error

    run = await add_run(db)
    monkeypatch.setattr(queue, "succeed", disconnect)
    with pytest.raises(ExceptionGroup):
        await Worker(db, queue, ScriptedModel(say("Done")), 30).run_once()
    assert (await load(db, run)).status == "running"


async def test_failure_hides_details_and_saves_no_messages(db, queue):
    run = await add_run(db)
    model = ScriptedModel(call("list_files"), RuntimeError("password=123"))
    await Worker(db, queue, model, 30).run_once()
    run = await load(db, run)
    assert (run.status, run.error) == ("failed", "Internal error")
    async with db() as tx:
        assert (await tx.scalars(select(Message))).all() == []


async def test_workers_never_claim_the_same_run(db, queue):
    runs = {(await add_run(db)).id for _ in range(5)}
    claims = await asyncio.gather(*(queue.claim() for _ in range(8)))
    claimed = [claim.run_id for claim in claims if claim]
    assert len(claimed) == len(set(claimed))
    assert set(claimed) == runs


async def test_sigterm_lets_the_current_run_finish(db, queue):
    class StoppedModel(ScriptedModel):
        async def reply(self, messages, tools, *, model):
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(0.05)
            return await super().reply(messages, tools, model=model)

    first, second = await add_run(db), await add_run(db)
    before = signal.getsignal(signal.SIGTERM)
    try:
        worker = Worker(db, queue, StoppedModel(say("Done"), say("Too late")), 30)
        await asyncio.wait_for(run_until_sigterm(worker, 0.01), 10)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert (await load(db, first)).status == RunStatus.SUCCEEDED
    assert (await load(db, second)).status == RunStatus.QUEUED


async def test_late_worker_cannot_overwrite_the_new_owner(db, queue):
    run = await add_run(db)
    late = await queue.claim()
    assert await queue.claim() is None
    await expire_lease(db, run)
    current = await queue.claim()
    assert (late.attempt, current.attempt) == (1, 2)

    for write in (
        queue.renew(late),
        queue.save(late, [say("late")]),
        queue.succeed(late, "late", []),
        queue.fail(late, "late"),
    ):
        with pytest.raises(LeaseLost):
            await write
    await queue.succeed(current, "current", [])
    assert (await load(db, run)).output == "current"


async def test_another_worker_continues_from_the_last_saved_step(db, queue):
    run = await add_run(db)
    claim = await queue.claim()
    question = {"role": "user", "content": "Question"}
    result = {"role": "tool", "tool_call_id": "call_1", "content": "{}"}
    await queue.save(claim, [question, call("list_files"), result])
    await expire_lease(db, run)

    model = ScriptedModel(say("Done"))
    await Worker(db, queue, model, 30).run_once()
    assert [m["role"] for m in model.requests[0]] == ["system", "user", "assistant", "tool"]
    assert (await load(db, run)).output == "Done"


async def test_run_fails_after_the_last_attempt(db, queue):
    run = await add_run(db)
    for _ in range(2):
        assert await queue.claim()
        await expire_lease(db, run)
    assert await queue.claim() is None
    run = await load(db, run)
    assert (run.status, run.error) == ("failed", "Worker stopped on every attempt")


async def test_exhausted_run_does_not_hide_the_next_one(db, queue):
    exhausted = await add_run(db)
    for _ in range(2):
        assert await queue.claim()
        await expire_lease(db, exhausted)
    waiting = await add_run(db)
    assert (await queue.claim()).run_id == waiting.id
    assert (await load(db, exhausted)).status == "failed"


async def test_nul_in_a_file_name_goes_back_to_the_model(db, queue):
    run = await add_run(db)
    model = ScriptedModel(call("read_file", '{"name": "a\\u0000"}'), say("Done"))
    await Worker(db, queue, model, 30).run_once()
    assert "NUL" in json.loads(model.requests[1][-1]["content"])["error"]
    assert (await load(db, run)).status == "succeeded"


async def test_worker_marks_progress_while_idle_and_during_a_model_call(db, queue, tmp_path):
    marker = tmp_path / "heartbeat"

    class SlowModel:
        async def reply(self, messages, tools, *, model):
            marker.unlink()
            while not marker.exists():  # noqa: ASYNC110 - the probe observes a file
                await asyncio.sleep(0.01)
            return say("Done")

    worker = Worker(db, queue, SlowModel(), lease_seconds=0.3, heartbeat_file=marker)
    assert not await worker.run_once()
    assert marker.exists()
    run = await add_run(db)
    async with asyncio.timeout(5):
        assert await worker.run_once()
    assert (await load(db, run)).status == "succeeded"


async def test_cancel_stops_a_model_call_in_progress(db, queue):
    run = await add_run(db)
    started, stopped = asyncio.Event(), asyncio.Event()

    class SlowModel:
        async def reply(self, messages, tools, *, model):
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                stopped.set()

    task = asyncio.create_task(Worker(db, queue, SlowModel(), lease_seconds=0.3).run_once())
    await started.wait()
    async with db.begin() as tx:
        await cancel(tx, run.id)
    async with asyncio.timeout(10):
        assert await task
    assert stopped.is_set()
    assert (await load(db, run)).status == "cancelled"
    async with db() as tx:
        types = await tx.scalars(select(Event.type).order_by(Event.id))
    assert list(types) == ["started", "cancelled"]


async def test_an_answer_that_cannot_be_stored_fails_the_run_and_not_the_worker(db, queue):
    run = await add_run(db)
    await Worker(db, queue, ScriptedModel(say("a\0b")), 30).run_once()
    assert (await load(db, run)).status == RunStatus.FAILED


def test_a_failed_span_does_not_repeat_the_error_message(span_exporter):
    with pytest.raises(ValueError), telemetry.span("chat"):
        raise ValueError("bad request: <the whole prompt>")
    [span] = span_exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["error.type"] == "ValueError"
    assert "prompt" not in span.to_json()
