"""Tool calls over the real MCP protocol, against a server started for the test."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from conftest import ScriptedModel, call, say
from mcp.server import MCPServer
from opentelemetry.trace import StatusCode
from sqlalchemy import func, select, update

from agent_runs.agent import MAX_STEPS
from agent_runs.db import ActionStatus, Message, Run, Version
from agent_runs.queue import LeaseLost
from agent_runs.settings import McpServer
from agent_runs.worker import Worker

BOB = {"Authorization": "Bearer bob-key"}
REFUND = call("crm__refund", '{"order": "A-1"}')


class Crm:
    """A server with one tool that reads and one that changes something."""

    def __init__(self) -> None:
        self.refunds: list[str] = []
        self.refund_started = asyncio.Event()
        self.hang = asyncio.Event()
        self.hang.set()

    def server(self) -> MCPServer:
        server = MCPServer("crm")

        @server.tool()
        async def find_order(order: str) -> str:
            """Find an order."""
            if order != "A-1":
                raise ValueError("No such order")
            return "A-1: 50 EUR"

        @server.tool()
        async def refund(order: str) -> str:
            """Refund an order."""
            self.refunds.append(order)
            self.refund_started.set()
            await self.hang.wait()
            return "refunded"

        return server


@asynccontextmanager
async def serve(server: MCPServer):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = uvicorn.Config(server.streamable_http_app(), port=port, log_level="error")
    http = uvicorn.Server(config)
    task = asyncio.create_task(http.serve())
    try:
        while not http.started:  # noqa: ASYNC110 - uvicorn has no event for it
            await asyncio.sleep(0.01)
        yield McpServer(url=f"http://127.0.0.1:{port}/mcp", read_only={"find_order"})
    finally:
        http.should_exit = True
        await task


@pytest.fixture
def crm():
    return Crm()


@pytest.fixture
async def servers(crm):
    async with serve(crm.server()) as server:
        try:
            yield {"crm": server}
        finally:
            crm.hang.set()


@pytest.fixture
async def run_id(client, session_id):
    url = f"/v1/sessions/{session_id}/runs"
    response = await client.post(url, json={"input": "Refund"}, headers={"Idempotency-Key": "k"})
    return response.json()["id"]


async def only_action(client, run_id):
    (action,) = (await client.get(f"/v1/runs/{run_id}/actions")).json()
    return action


async def decide(client, action, approved, **kwargs):
    url = f"/v1/actions/{action['id']}/decision"
    body = {"approved": approved}
    if action["previous_actions"]:
        body["previous_actions"] = action["previous_actions"]
    return await client.post(url, json=body, **kwargs)


def tool_result(model, request=-1):
    return json.loads(model.requests[request][-1]["content"])


async def test_corrected_refund_shows_payment_from_another_chat(
    client, db, queue, monkeypatch, run_id
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.crm import ORDERS, server

    order = ORDERS["A-1001"].model_copy()
    monkeypatch.setitem(ORDERS, order.id, order)

    def refund(amount, **extra):
        args = {"order_id": order.id, "amount_eur": amount, **extra}
        return call("crm__refund_order", json.dumps(args))

    async with serve(server) as remote:
        model = ScriptedModel(
            refund(20.0), say("Paid"), refund("20"), refund(20, currency="EUR"), refund(20)
        )
        worker = Worker(db, queue, model, 30, {"crm": remote})
        await worker.run_once()
        first = await only_action(client, run_id)
        assert (await decide(client, first, True)).status_code == 200
        await worker.run_once()
        assert order.refunded_eur == 20

        chat = (await client.post("/v1/sessions")).json()["id"]
        retry = await client.post(
            f"/v1/sessions/{chat}/runs",
            json={"input": "Refund 20 EUR of order A-1001."},
            headers={"Idempotency-Key": "refund"},
        )
        await worker.run_once()
        second = await only_action(client, retry.json()["id"])
        assert second["arguments"] == first["arguments"]
        assert "amount_eur" in tool_result(model, -2)["error"]
        assert "currency" in tool_result(model)["error"]
        (previous,) = second["previous_actions"]
        assert previous["action_id"] == first["id"]
        assert order.refunded_eur == 20


@pytest.mark.parametrize("pause", ["crash", "approval"])
async def test_another_worker_resumes_on_the_pinned_version(
    client, db, queue, servers, run_id, span_exporter, pause
):
    async with db.begin() as tx:
        tx.add(Version(name="v2", model="model-2", instructions="Follow v2"))
        await tx.flush()
        await tx.execute(update(Run).where(Run.id == run_id).values(version="v2"))

    if pause == "crash":
        first = ScriptedModel(call("list_files"), ConnectionResetError())
        with pytest.raises(ExceptionGroup) as exc:
            await Worker(db, queue, first, 30, servers).run_once()
        assert exc.value.subgroup(ConnectionResetError)
        async with db.begin() as tx:
            await tx.execute(update(Run).where(Run.id == run_id).values(lease_until=Run.created_at))
    else:
        first = ScriptedModel(REFUND)
        await Worker(db, queue, first, 30, servers).run_once()
        action = await only_action(client, run_id)
        assert (await decide(client, action, True)).status_code == 200

    second = ScriptedModel(say("Done"))
    assert await Worker(db, queue, second, 30, servers).run_once()
    assert second.requests[0][-1]["role"] == "tool"
    for model in (first, second):
        assert set(model.models) == {"model-2"}
        for request in model.requests:
            assert request[0] == {"role": "system", "content": "Follow v2"}
    run = (await client.get(f"/v1/runs/{run_id}")).json()
    assert (run["version"], run["output"]) == ("v2", "Done")
    spans = [s for s in span_exporter.get_finished_spans() if s.name == "agent run"]
    assert [s.attributes["agent_runs.version"] for s in spans] == ["v2", "v2"]


async def test_reading_needs_no_approval(client, db, queue, servers, run_id):
    model = ScriptedModel(
        call("crm__find_order", '{"order": "A-1"}'),
        call("crm__find_order", '{"order": "B-2"}'),
        say("50 EUR"),
    )
    await Worker(db, queue, model, 30, servers).run_once()
    assert tool_result(model, 1) == {"content": {"result": "A-1: 50 EUR"}}
    assert "error" in tool_result(model, 2)
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "succeeded"
    assert (await client.get(f"/v1/runs/{run_id}/actions")).json() == []


async def test_an_action_waits_for_approval_and_runs_once(client, db, queue, servers, crm, run_id):
    model = ScriptedModel(REFUND, say("Done"))
    worker = Worker(db, queue, model, 30, servers)
    await worker.run_once()
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "waiting"
    assert crm.refunds == []
    assert not await worker.run_once()  # nobody holds a waiting run

    action = await only_action(client, run_id)
    assert (action["tool"], action["arguments"]) == ("crm__refund", {"order": "A-1"})
    assert (await decide(client, action, True, headers=BOB)).status_code == 404
    decisions = await asyncio.gather(*(decide(client, action, True) for _ in range(3)))
    assert sorted(r.status_code for r in decisions) == [200, 409, 409]

    await worker.run_once()
    assert crm.refunds == ["A-1"]
    assert (await only_action(client, run_id))["status"] == "finished"
    assert (await client.get(f"/v1/runs/{run_id}")).json()["output"] == "Done"
    async with db() as tx:
        roles = [m["role"] for m in await tx.scalars(select(Message.body).order_by(Message.id))]
    assert roles == ["user", "assistant", "tool", "assistant"]


@pytest.mark.parametrize("case", ["failed", "cancelled", "unknown"])
async def test_retry_shows_the_previous_refund(
    client, db, queue, servers, crm, session_id, run_id, case
):
    # Cancel at a second approval, or fail with an empty model answer after the refund.
    model = ScriptedModel(REFUND, REFUND if case == "cancelled" else say(""))
    worker = Worker(db, queue, model, 30, servers)
    await worker.run_once()
    first = await only_action(client, run_id)
    await decide(client, first, True)
    if case == "unknown":
        crm.hang.clear()
        dying = asyncio.create_task(worker.run_once())
        async with asyncio.timeout(10):
            await crm.refund_started.wait()
        dying.cancel()
        await asyncio.gather(dying, return_exceptions=True)
        crm.hang.set()
        async with db.begin() as tx:
            await tx.execute(update(Run).values(lease_until=Run.created_at))
    await worker.run_once()
    if case == "cancelled":
        await client.post(f"/v1/runs/{run_id}/cancel")
    run = (await client.get(f"/v1/runs/{run_id}")).json()
    assert run["status"] == ("cancelled" if case == "cancelled" else "failed")
    assert crm.refunds == ["A-1"]

    url = f"/v1/sessions/{session_id}/runs"
    request = "Has my refund for A-1 gone through?"
    retry = await client.post(url, json={"input": request}, headers={"Idempotency-Key": "new"})
    retry_id = retry.json()["id"]
    # Even if the model repeats the call, a person can spot it before approving.
    again = ScriptedModel(REFUND, say("Done"))
    worker = Worker(db, queue, again, 30, servers)
    await worker.run_once()
    action = await only_action(client, retry_id)
    previous = action.get("previous_actions", [])
    await decide(client, action, not previous)
    await worker.run_once()
    assert crm.refunds == ["A-1"], action
    assert previous == [
        {
            "tool": "crm__refund",
            "arguments": {"order": "A-1"},
            "status": "started" if case == "unknown" else "finished",
        }
    ]
    assert json.loads(again.requests[0][-2]["content"]) == {"previous_actions": previous}

    # A reviewer following the event stream must see that the user only asked for a status.
    events = (await client.get(f"/v1/runs/{retry_id}/events")).text
    notice = json.loads(events.split("event: approval_needed\ndata: ")[1].splitlines()[0])
    assert notice["action_id"] == action["id"]
    assert notice["request"] == request
    assert notice["previous_actions"] == previous


@pytest.mark.parametrize("case", ["match", "other_owner", "other_order"])
async def test_other_chat_match_is_only_shown_to_its_reviewer(
    client, db, queue, servers, run_id, case
):
    worker = Worker(db, queue, ScriptedModel(REFUND, say("Done")), 30, servers)
    await worker.run_once()
    first = await only_action(client, run_id)
    await decide(client, first, True)
    await worker.run_once()

    if case == "other_owner":
        client.headers.update(BOB)
    chat = (await client.post("/v1/sessions")).json()["id"]
    retry = await client.post(
        f"/v1/sessions/{chat}/runs", json={"input": "Refund"}, headers={"Idempotency-Key": "k"}
    )
    request = call("crm__refund", '{"order": "B-2"}') if case == "other_order" else REFUND
    model = ScriptedModel(request)
    await Worker(db, queue, model, 30, servers).run_once()
    assert [m["role"] for m in model.requests[0]] == ["system", "user"]
    action = await only_action(client, retry.json()["id"])
    expected = {
        "tool": "crm__refund",
        "arguments": {"order": "A-1"},
        "status": "finished",
        "other_session": True,
        "action_id": first["id"],
    }
    assert action["previous_actions"] == ([expected] if case == "match" else [])


@pytest.mark.parametrize("state", ["approved", "finished", "cancelled"])
async def test_pending_refund_tracks_matching_approval_in_another_chat(
    client, db, queue, servers, crm, run_id, state
):
    chat = (await client.post("/v1/sessions")).json()["id"]
    retry = await client.post(
        f"/v1/sessions/{chat}/runs", json={"input": "Refund"}, headers={"Idempotency-Key": "k"}
    )
    retry_id = retry.json()["id"]
    worker = Worker(db, queue, ScriptedModel(REFUND, REFUND, say("Paid"), say("Done")), 30, servers)
    await worker.run_once()
    await worker.run_once()
    assert (await only_action(client, retry_id))["previous_actions"] == []
    first = await only_action(client, run_id)
    await decide(client, first, True)
    if state == "finished":
        await worker.run_once()
    elif state == "cancelled":
        await client.post(f"/v1/runs/{run_id}/cancel")
    pending = await only_action(client, retry_id)
    previous = pending["previous_actions"]
    decision = await decide(client, pending, not previous)
    if state == "approved":
        await worker.run_once()
    await worker.run_once()
    assert crm.refunds == ["A-1"]
    expected = [
        {
            "tool": "crm__refund",
            "arguments": {"order": "A-1"},
            "status": state,
            "other_session": True,
            "action_id": first["id"],
        }
    ]
    assert previous == ([] if state == "cancelled" else expected)
    assert decision.json()["previous_actions"] == previous
    assert (await only_action(client, retry_id))["previous_actions"] == previous


@pytest.fixture
async def two_reviews(client, db, queue, servers, run_id):
    chat = (await client.post("/v1/sessions")).json()["id"]
    retry = await client.post(
        f"/v1/sessions/{chat}/runs", json={"input": "Refund"}, headers={"Idempotency-Key": "k"}
    )
    worker = Worker(db, queue, ScriptedModel(REFUND, REFUND, say("Paid"), say("Paid")), 30, servers)
    await worker.run_once()
    await worker.run_once()
    return await only_action(client, run_id), await only_action(client, retry.json()["id"]), worker


async def test_stale_approval_requires_review_again(client, two_reviews, crm):
    first, second, worker = two_reviews
    assert (await decide(client, first, True)).status_code == 200
    for status in ("approved", "finished"):
        conflict = await decide(client, second, True)
        assert conflict.status_code == 409
        second = await only_action(client, second["run_id"])
        assert second["status"] == "waiting"
        assert conflict.json()["detail"]["previous_actions"] == second["previous_actions"]
        assert second["previous_actions"][0]["status"] == status
        if status == "approved":
            await worker.run_once()
    assert (await decide(client, second, True)).status_code == 200
    await worker.run_once()
    assert crm.refunds == ["A-1", "A-1"]


async def test_concurrent_approvals_require_one_new_review(client, two_reviews, crm):
    first, second, worker = two_reviews
    actions = [first, second]
    replies = await asyncio.gather(*(decide(client, action, True) for action in actions))
    codes = [reply.status_code for reply in replies]
    assert sorted(codes) == [200, 409]
    stale = actions[codes.index(409)]
    assert (await decide(client, stale, False)).status_code == 200
    await worker.run_once()
    await worker.run_once()
    assert crm.refunds == ["A-1"]


async def test_another_queued_match_invalidates_review(client, two_reviews, db, queue, servers):
    first, second, _ = two_reviews
    chat = (await client.post("/v1/sessions")).json()["id"]
    run = await client.post(
        f"/v1/sessions/{chat}/runs", json={"input": "Refund"}, headers={"Idempotency-Key": "k"}
    )
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    assert (await decide(client, first, True)).status_code == 200
    third = await only_action(client, run.json()["id"])
    second = await only_action(client, second["run_id"])
    assert (await decide(client, second, True)).status_code == 200
    conflict = await decide(client, third, True)
    assert conflict.status_code == 409
    history = conflict.json()["detail"]["previous_actions"]
    assert {entry["action_id"] for entry in history} == {first["id"], second["id"]}


async def test_newer_completed_refund_does_not_hide_queued_payment(
    client, db, queue, servers, crm, run_id
):
    worker = Worker(db, queue, ScriptedModel(REFUND, REFUND, REFUND, say("Paid")), 30, servers)
    await worker.run_once()
    requests = []
    for _ in range(2):
        chat = (await client.post("/v1/sessions")).json()["id"]
        run = await client.post(
            f"/v1/sessions/{chat}/runs", json={"input": "Refund"}, headers={"Idempotency-Key": "k"}
        )
        await worker.run_once()
        requests.append(run.json()["id"])
    second, third = requests
    await decide(client, await only_action(client, second), True)
    await worker.run_once()
    await decide(client, await only_action(client, run_id), True)
    assert crm.refunds == ["A-1"]
    pending = await only_action(client, third)
    history = pending["previous_actions"]
    assert {entry["status"] for entry in history} == {"approved", "finished"}
    decision = await decide(client, pending, False)
    assert decision.json()["previous_actions"] == history


async def test_two_refunds_in_one_reply_can_be_approved_separately(
    client, db, queue, servers, crm, run_id
):
    both = call("crm__refund", '{"order": "A-1"}')
    both["tool_calls"].append({**REFUND["tool_calls"][0], "id": "call_2"})
    worker = Worker(db, queue, ScriptedModel(both, say("Done")), 30, servers)
    await worker.run_once()
    await decide(client, await only_action(client, run_id), True)
    await worker.run_once()
    first, second = (await client.get(f"/v1/runs/{run_id}/actions")).json()
    assert first["previous_actions"] == []
    assert second["previous_actions"] == [
        {"tool": first["tool"], "arguments": first["arguments"], "status": "finished"}
    ]
    assert crm.refunds == ["A-1"]
    decision = await decide(client, second, True)
    assert decision.json()["previous_actions"] == second["previous_actions"]
    await worker.run_once()
    assert crm.refunds == ["A-1", "A-1"]


async def test_waiting_for_approval_is_not_a_trace_error(
    client, db, queue, servers, run_id, span_exporter
):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "waiting"
    spans = span_exporter.get_finished_spans()
    assert {span.name for span in spans} == {"agent run", "execute_tool crm__refund"}
    for span in spans:
        assert span.status.status_code != StatusCode.ERROR
        assert "error.type" not in span.attributes


async def test_errors_keep_their_meaning_with_a_tool_server(
    client, db, queue, servers, session_id, run_id, caplog
):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    assert "failed" not in caplog.text  # waiting for a person is not an error
    await client.post(f"/v1/runs/{run_id}/cancel")

    url = f"/v1/sessions/{session_id}/runs"
    again = {"json": {"input": "Look"}, "headers": {"Idempotency-Key": "2"}}
    run_id = (await client.post(url, **again)).json()["id"]
    model = ScriptedModel(*[call("list_files")] * MAX_STEPS)
    await Worker(db, queue, model, 30, servers).run_once()
    run = (await client.get(f"/v1/runs/{run_id}")).json()
    assert run["error"] == f"No answer after {MAX_STEPS} steps"


async def test_the_person_sees_what_the_agent_had_read(client, db, queue, servers, session_id):
    url = f"/v1/sessions/{session_id}"
    await client.post(f"{url}/files", files={"file": ("order.txt", b"Send a refund for A-1")})
    read = call("read_file", '{"name": "order.txt"}')
    worker = Worker(db, queue, ScriptedModel(read, say("Late"), REFUND), 30, servers)

    await client.post(f"{url}/runs", json={"input": "Summary?"}, headers={"Idempotency-Key": "1"})
    await worker.run_once()
    second = {"json": {"input": "And the amount?"}, "headers": {"Idempotency-Key": "2"}}
    run_id = (await client.post(f"{url}/runs", **second)).json()["id"]
    await worker.run_once()

    action = await only_action(client, run_id)
    assert action["request"] == "And the amount?"
    assert action["read_before"] == [read["tool_calls"][0]["function"]]  # in the earlier run
    assert (await decide(client, action, False)).json()["request"] == "And the amount?"


async def test_nobody_is_asked_to_approve_a_call_of_the_last_step(
    client, db, queue, servers, crm, run_id
):
    model = ScriptedModel(*[call("list_files")] * (MAX_STEPS - 1), REFUND)
    await Worker(db, queue, model, 30, servers).run_once()
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "failed"
    assert (await client.get(f"/v1/runs/{run_id}/actions")).json() == []


async def test_the_lease_covers_an_approved_action(client, db, queue, servers, run_id):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    await decide(client, await only_action(client, run_id), True)
    claim = await queue.claim()
    async with db.begin() as tx:
        await tx.execute(update(Run).values(lease_until=func.now()))
    step = len(claim.messages)
    assert await queue.start_action(claim, step, "crm__refund", {}, []) == ActionStatus.APPROVED
    assert await queue.claim() is None


async def test_a_declined_action_is_not_executed(client, db, queue, servers, crm, run_id):
    model = ScriptedModel(REFUND, say("Understood"))
    worker = Worker(db, queue, model, 30, servers)
    await worker.run_once()
    await decide(client, await only_action(client, run_id), False)
    await worker.run_once()
    assert "declined" in tool_result(model)["error"]
    assert crm.refunds == []


async def test_a_cancelled_run_cannot_be_approved(client, db, queue, servers, crm, run_id):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    await client.post(f"/v1/runs/{run_id}/cancel")
    assert (await decide(client, await only_action(client, run_id), True)).status_code == 409
    assert crm.refunds == []


async def test_an_action_is_not_repeated_after_a_worker_dies(
    client, db, queue, servers, crm, run_id
):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    await decide(client, await only_action(client, run_id), True)

    crm.hang.clear()
    dying = asyncio.create_task(Worker(db, queue, ScriptedModel(), 30, servers).run_once())
    async with asyncio.timeout(10):
        await crm.refund_started.wait()
    dying.cancel()
    await asyncio.gather(dying, return_exceptions=True)
    async with db.begin() as tx:
        await tx.execute(update(Run).values(lease_until=Run.created_at))

    model = ScriptedModel(say("Please check the refund"))
    await Worker(db, queue, model, 30, servers).run_once()
    assert crm.refunds == ["A-1"]
    assert "may have been executed" in tool_result(model)["error"]
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "succeeded"


@pytest.mark.parametrize("committed", [False, True])
async def test_recovery_preserves_the_refund_result_once_finished(
    client, db, queue, servers, crm, run_id, monkeypatch, committed
):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    await decide(client, await only_action(client, run_id), True)

    begin = db.begin

    @asynccontextmanager
    async def interrupt_after_refund():
        # Stop just before or after the first commit following the payment.
        async with begin() as tx:
            yield tx
            if crm.refunds and not committed:
                raise LeaseLost
        if crm.refunds:
            raise LeaseLost

    with monkeypatch.context() as patch:
        patch.setattr(db, "begin", interrupt_after_refund)
        await Worker(db, queue, ScriptedModel(), 30, servers).run_once()
    action = await only_action(client, run_id)
    assert action["status"] == ("finished" if committed else "started")
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "running"
    async with db.begin() as tx:
        await tx.execute(update(Run).values(lease_until=Run.created_at))

    model = ScriptedModel(say("Done"))
    assert await Worker(db, queue, model, 30, servers).run_once()
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "succeeded"
    assert crm.refunds == ["A-1"]
    if committed:
        assert tool_result(model) == {"content": {"result": "refunded"}}
    else:
        assert "may have been executed" in tool_result(model)["error"]


async def test_calls_of_one_reply_did_not_see_each_other(client, db, queue, servers, run_id):
    both = call("list_files")
    both["tool_calls"].append({**REFUND["tool_calls"][0], "id": "call_2"})
    await Worker(db, queue, ScriptedModel(both), 30, servers).run_once()
    assert (await only_action(client, run_id))["read_before"] == []


@pytest.mark.parametrize("value", ["NaN", "1e999", r'"\u0000"', r'"\ud800"'])
async def test_arguments_that_cannot_be_stored_go_back_to_the_model(
    client, db, queue, servers, run_id, value
):
    model = ScriptedModel(call("crm__refund", f'{{"order": {value}}}'), say("Which order?"))
    await Worker(db, queue, model, 30, servers).run_once()
    assert "error" in tool_result(model)
    assert (await client.get(f"/v1/runs/{run_id}")).json()["status"] == "succeeded"


@pytest.mark.parametrize("arguments", ["{", "[]", "{}", '{"order": 1}'])
async def test_a_bad_call_is_returned_before_anyone_is_asked(
    client, db, queue, servers, run_id, arguments
):
    model = ScriptedModel(call("crm__refund", arguments), say("Sorry"))
    await Worker(db, queue, model, 30, servers).run_once()
    assert (await client.get(f"/v1/runs/{run_id}/actions")).json() == []
    assert "error" in tool_result(model)


async def test_an_unavailable_server_fails_the_run(client, db, queue, run_id):
    servers = {"crm": McpServer(url="http://127.0.0.1:9/mcp")}
    await Worker(db, queue, ScriptedModel(), 30, servers).run_once()
    run = (await client.get(f"/v1/runs/{run_id}")).json()
    assert (run["status"], run["error"]) == ("failed", "Tool server is unavailable: crm")


async def test_a_second_unavailable_server_is_named_too(client, db, queue, servers, run_id):
    servers = {**servers, "billing": McpServer(url="http://127.0.0.1:9/mcp")}
    await Worker(db, queue, ScriptedModel(), 30, servers).run_once()
    run = (await client.get(f"/v1/runs/{run_id}")).json()
    assert (run["status"], run["error"]) == ("failed", "Tool server is unavailable: billing")


async def test_a_started_action_stays_unknown_if_its_tool_disappears(
    client, db, queue, servers, crm, run_id
):
    await Worker(db, queue, ScriptedModel(REFUND), 30, servers).run_once()
    await decide(client, await only_action(client, run_id), True)
    claim = await queue.claim()
    await queue.start_action(claim, len(claim.messages), "crm__refund", {}, [])
    async with db.begin() as tx:
        await tx.execute(update(Run).values(lease_until=Run.created_at))

    model = ScriptedModel(say("Please check the refund"))
    await Worker(db, queue, model, 30, {}).run_once()
    assert "may have been executed" in tool_result(model)["error"]
