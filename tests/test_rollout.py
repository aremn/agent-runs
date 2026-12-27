import asyncio
import random
import sys
from types import SimpleNamespace

import pytest
from conftest import ScriptedModel, call, say
from sqlalchemy import func, select
from test_worker import add_run, load

from agent_runs import rollout, rollout_cli
from agent_runs.db import Rollout, RolloutStatus, Run, Verdict, Version
from agent_runs.evidence import ENOUGH, evidence
from agent_runs.rollout import RolloutError, choose_version, finish, not_graded, record, start
from agent_runs.rollout_cli import Checks, describe, grade, watch
from agent_runs.worker import Worker

NAMES_A_FILE = Checks.model_validate({"checks": [{"type": "contains", "text": ".txt"}]})


async def roll_out(db, name="v2", share=0.1):
    async with db.begin() as tx:
        version = Version(name=name, model=f"model-{name}", instructions=f"Prompt {name}")
        return await start(tx, version, share)


async def drawn_run(db, rollout_id, version, text="Question"):
    run = await add_run(db, text=text)
    async with db.begin() as tx:
        run = await tx.get_one(Run, run.id)
        run.version, run.rollout_id = version, rollout_id
    return run


async def answer(db, queue, *replies):
    model = ScriptedModel(*replies)
    assert await Worker(db, queue, model, 30).run_once()


def test_evidence_grows_only_when_the_new_version_is_worse():
    old_good, new_good, new_bad = (False, True), (True, True), (True, False)
    assert evidence([], 0.1) == 1
    assert evidence([*[old_good] * 9, new_bad] * 10, 0.1) > ENOUGH
    assert evidence([*[old_good] * 9, new_good] * 100, 0.1) < 1.5
    # One bad answer out of ten good ones is what a 90% agent does anyway.
    assert evidence([*[old_good] * 90, *[new_good] * 9, new_bad], 0.1) < ENOUGH / 4


@pytest.mark.parametrize("share", [0.1, 0.5])
def test_equal_versions_are_rarely_rolled_back(share):
    rng = random.Random(1)
    runs = 300
    alarms = sum(
        evidence(((rng.random() < share, rng.random() < 0.9) for _ in range(1500)), share) >= ENOUGH
        for _ in range(runs)
    )
    assert alarms / runs <= 0.05


async def test_new_runs_are_split_and_a_retry_keeps_its_version(client, db, monkeypatch):
    draws = iter([0.05, 0.5])
    monkeypatch.setattr(rollout.random, "random", lambda: next(draws))
    await roll_out(db)
    versions = []
    for _ in range(2):
        session = (await client.post("/v1/sessions")).json()["id"]
        url, headers = f"/v1/sessions/{session}/runs", {"Idempotency-Key": "k"}
        first = await client.post(url, json={"input": "Hi"}, headers=headers)
        versions.append(first.json()["version"])
        if len(versions) == 1:
            # The next draw would give the old version.
            draws = iter([0.5, 0.5])
            again = await client.post(url, json={"input": "Hi"}, headers=headers)
            assert again.json() == first.json()
    assert versions == ["v2", None]


async def test_bad_answers_roll_the_version_back_and_started_runs_keep_it(db, queue):
    current = await roll_out(db)
    unfinished = await drawn_run(db, current.id, "v2", "Started before the rollback")
    claim = await queue.claim()
    for i in range(80):
        is_new = i % 8 == 7
        run = await drawn_run(db, current.id, "v2" if is_new else None, f"q{i}")
        await answer(db, queue, say("No idea" if is_new else "Friday, see a.txt"))
        await grade(db, NAMES_A_FILE, run.id)
        async with db() as tx:
            if (await rollout.latest(tx)).status != RolloutStatus.RUNNING:
                break
    async with db.begin() as tx:
        now = await rollout.progress(tx)
        assert now.rollout.status == RolloutStatus.ROLLED_BACK
        assert now.evidence >= ENOUGH
        assert "v2: rolled back" in describe(now)
        assert await choose_version(tx) == (None, None)
    assert claim.version.name == "v2"
    await queue.succeed(claim, "Done", [])
    assert (await load(db, unfinished)).version == "v2"


async def test_the_grader_checks_tools_and_counts_failed_runs(db, queue):
    current = await roll_out(db)
    checks = Checks.model_validate(
        {"checks": [{"type": "calls", "tool": "read_file", "arguments": {"name": "a.txt"}}]}
    )
    good = await drawn_run(db, current.id, "v2", "good")
    await answer(db, queue, call("read_file", '{"name": "a.txt"}'), say("Friday"))
    guessed = await drawn_run(db, current.id, "v2", "guessed")
    await answer(db, queue, call("read_file", "not json"), say("Friday"))
    failed = await drawn_run(db, current.id, None, "failed")
    await answer(db, queue, {"role": "assistant", "content": ""})
    async with db() as tx:
        assert await not_graded(tx, current.id) == [good.id, guessed.id, failed.id]
    failures = [(await grade(db, checks, run.id))[1] for run in (good, guessed, failed)]
    assert failures[0] is None
    assert "read_file was not called" in failures[1]
    assert failures[2] == "the run failed: The model returned an empty answer"
    async with db() as tx:
        assert await not_graded(tx, current.id) == []


async def test_a_judge_sees_the_question_and_the_answer(db, queue, tmp_path):
    judge = tmp_path / "judge.py"
    judge.write_text(
        "import json, sys\n"
        "seen = json.load(sys.stdin)\n"
        "good = seen['input'] == 'Refund?' and seen['output'] == 'Yes'\n"
        "print(json.dumps({'passed': good, 'reason': 'because'}))\n"
    )
    checks = Checks.model_validate(
        {"judge": [sys.executable, str(judge)], "judged": ["Is it polite?"]}
    )
    current = await roll_out(db)
    results = []
    for reply in ("Yes", "No"):
        run = await drawn_run(db, current.id, "v2", "Refund?")
        await answer(db, queue, say(reply))
        results.append((await grade(db, checks, run.id))[1])
    assert results == [None, "Is it polite? because"]


async def test_watch_ends_with_the_rollout(db, queue, capsys):
    await roll_out(db)
    watching = asyncio.create_task(watch(db, NAMES_A_FILE, 0.01))
    await asyncio.sleep(0.1)
    async with db.begin() as tx:
        await finish(tx, RolloutStatus.PROMOTED)
    async with asyncio.timeout(5):
        await watching
    assert "v2: promoted" in capsys.readouterr().out


async def test_watch_does_not_apply_old_checks_to_the_next_rollout(db, queue, capsys, monkeypatch):
    await roll_out(db)

    async def between_polls(_seconds):
        async with db.begin() as tx:
            assert (await rollout.latest(tx)).candidate == "v2", "watch followed v3"
            await finish(tx, RolloutStatus.PROMOTED)
        current = await roll_out(db, "v3")
        await drawn_run(db, current.id, "v3")
        await answer(db, queue, say("Friday"))

    monkeypatch.setattr(rollout_cli, "asyncio", SimpleNamespace(sleep=between_polls))
    await watch(db, NAMES_A_FILE, 2)
    assert "v2: promoted" in capsys.readouterr().out
    async with db() as tx:
        assert await tx.scalar(select(func.count()).select_from(Verdict)) == 0


async def test_simultaneous_verdicts_are_all_counted(db, queue):
    current = await roll_out(db)
    runs = [await drawn_run(db, current.id, "v2", f"q{i}") for i in range(8)]

    async def fail(run):
        async with db.begin() as tx:
            await record(tx, run, "bad")

    await asyncio.gather(*(fail(run) for run in runs))
    async with db() as tx:
        assert await tx.scalar(select(func.count()).select_from(Verdict)) == 8
        assert (await tx.get_one(Rollout, current.id)).status == RolloutStatus.ROLLED_BACK


async def test_the_next_rollout_starts_from_the_promoted_version(db):
    await roll_out(db, "v2")
    with pytest.raises(RolloutError, match="still being rolled out"):
        await roll_out(db, "v3")
    async with db.begin() as tx:
        await finish(tx, RolloutStatus.PROMOTED)
    async with db() as tx:
        assert await choose_version(tx) == ("v2", None)
    with pytest.raises(RolloutError, match="Versions never change"):
        await roll_out(db, "v2")
    assert (await roll_out(db, "v3")).stable == "v2"
    async with db.begin() as tx:
        await finish(tx, RolloutStatus.ROLLED_BACK)
    async with db() as tx:
        assert await choose_version(tx) == ("v2", None)
    async with db.begin() as tx:
        with pytest.raises(RolloutError, match="Nothing is being rolled out"):
            await finish(tx, RolloutStatus.PROMOTED)


@pytest.mark.parametrize("share", [0, 1, -0.1, 10])
async def test_the_share_must_leave_runs_for_both(db, share):
    with pytest.raises(RolloutError, match="share"):
        await roll_out(db, share=share)
