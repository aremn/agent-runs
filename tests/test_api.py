import asyncio

import pytest
from conftest import ScriptedModel, say

from agent_runs.worker import Worker

BOB = {"Authorization": "Bearer bob-key"}


async def start(client, session_id, key="k1", text="Hello"):
    return await client.post(
        f"/v1/sessions/{session_id}/runs", json={"input": text}, headers={"Idempotency-Key": key}
    )


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


async def test_wrong_key_is_rejected(client):
    response = await client.post("/v1/sessions", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


async def test_retry_returns_the_same_run(client, session_id):
    first, second = await start(client, session_id), await start(client, session_id)
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]


async def test_same_key_with_another_input_is_rejected(client, session_id):
    await start(client, session_id)
    assert (await start(client, session_id, text="Other")).status_code == 422


async def test_simultaneous_requests_create_one_active_run(client, session_id):
    responses = await asyncio.gather(*(start(client, session_id, f"k{i}") for i in range(5)))
    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409, 409]


async def test_other_owner_sees_nothing(client, session_id):
    run_id = (await start(client, session_id)).json()["id"]
    runs = f"/v1/sessions/{session_id}/runs"
    files = f"/v1/sessions/{session_id}/files"
    responses = [
        await client.get(f"/v1/runs/{run_id}", headers=BOB),
        await client.get(f"/v1/runs/{run_id}/events", headers=BOB),
        await client.post(f"/v1/runs/{run_id}/cancel", headers=BOB),
        await client.post(runs, json={"input": "x"}, headers={**BOB, "Idempotency-Key": "k1"}),
        await client.post(files, files={"file": ("a.txt", b"x")}, headers=BOB),
    ]
    assert [r.status_code for r in responses] == [404] * 5


@pytest.mark.parametrize(
    ("content", "status"), [(b"text", 201), (b"x" * 101, 413), (b"\xff\xfe", 415), (b"a\x00", 415)]
)
async def test_upload_limits(client, session_id, content, status):
    url = f"/v1/sessions/{session_id}/files"
    assert (await client.post(url, files={"file": ("a.txt", content)})).status_code == status


async def test_cancel_frees_the_session(client, session_id):
    run_id = (await start(client, session_id)).json()["id"]
    assert (await client.post(f"/v1/runs/{run_id}/cancel")).json()["status"] == "cancelled"
    assert (await start(client, session_id, "k2")).status_code == 202


async def test_events_resume_after_the_last_seen_one(client, session_id, db, queue):
    run_id = (await start(client, session_id)).json()["id"]
    await Worker(db, queue, ScriptedModel(say("Hi")), lease_seconds=30).run_once()

    full = (await client.get(f"/v1/runs/{run_id}/events")).text
    started, succeeded, end = full.split("\n\n")
    assert "event: started" in started
    assert 'data: {"output": "Hi"}' in succeeded
    assert end == ""

    last_id = started.splitlines()[0].removeprefix("id: ")
    rest = await client.get(f"/v1/runs/{run_id}/events", headers={"Last-Event-ID": last_id})
    assert rest.text == f"{succeeded}\n\n"


async def test_values_postgres_cannot_store_are_rejected(client, session_id):
    assert (await start(client, session_id, text="a\x00b")).status_code == 422
    run = (await start(client, session_id)).json()["id"]
    response = await client.get(f"/v1/runs/{run}/events", headers={"Last-Event-ID": "9" * 20})
    assert response.status_code == 422
