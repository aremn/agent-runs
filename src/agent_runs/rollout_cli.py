"""Commands for the operator: agent-runs-rollout start | watch | status | promote | stop."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

from evalgate.judge import JudgeError, judge
from evalgate.suite import Check, Reply, Strict, load_yaml
from pydantic import Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_runs import rollout
from agent_runs.db import Database, Event, RolloutStatus, Run, RunStatus, Version
from agent_runs.settings import DatabaseSettings


class Checks(Strict):
    """What must be true for every answer, whatever the user asked. The syntax is evalgate's."""

    checks: list[Check] = []
    judged: list[str] = []
    judge: list[str] = Field(default=[], description="A command")
    judge_timeout_seconds: float = 60

    @model_validator(mode="after")
    def is_complete(self) -> "Checks":
        if not self.checks and not self.judged:
            raise ValueError("no checks and no questions for the judge")
        if self.judged and not self.judge:
            raise ValueError("questions for a judge but no judge command")
        return self

    async def failure(self, question: str, reply: Reply) -> str | None:
        for check in self.checks:
            if failure := check.failure(reply):
                return failure
        for judged in self.judged:
            opinion = await judge(
                self.judge,
                question=judged,
                input=question,
                output=reply.output,
                timeout_seconds=self.judge_timeout_seconds,
            )
            if not opinion.passed:
                return f"{judged} {opinion.reason}"
        return None


async def grade(db: Database, checks: Checks, run_id: UUID) -> tuple[Run, str | None]:
    async with db() as tx:
        run = await tx.get_one(Run, run_id)
        calls = await tx.scalars(
            select(Event.data)
            .where(Event.run_id == run_id, Event.type == "tool_call")
            .order_by(Event.id)
        )
        tool_calls = [
            {"name": call["name"], "arguments": _arguments(call["arguments"])} for call in calls
        ]
    if run.status == RunStatus.FAILED:
        failure = f"the run failed: {run.error}"
    else:
        reply = Reply.model_validate({"output": run.output, "tool_calls": tool_calls})
        failure = await checks.failure(run.input, reply)
    async with db.begin() as tx:
        await rollout.record(tx, run, failure)
    return run, failure


def _arguments(text: str) -> dict:
    """The service returns broken arguments to the model as an error, so the run goes on."""
    try:
        arguments = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return arguments if isinstance(arguments, dict) else {}


async def watch(db: Database, checks: Checks, poll_seconds: float) -> None:
    """Keep these checks on the rollout that was current when watch started."""
    async with db() as tx:
        current = await rollout.latest(tx)
        if current is None:
            raise rollout.RolloutError("Nothing has been rolled out yet")
    while True:
        async with db() as tx:
            waiting = await rollout.not_graded(tx, current.id)
        for run_id in waiting:
            run, failure = await grade(db, checks, run_id)
            if failure:
                print(f"{run.version or 'default'}  {run.id}  {failure}", flush=True)
        async with db() as tx:
            now = await rollout.progress(tx, current.id)
        if now.rollout.status != RolloutStatus.RUNNING:
            print(describe(now))
            return
        await asyncio.sleep(poll_seconds)


def describe(now: rollout.Progress) -> str:
    def passed(is_new: bool) -> str:
        good, bad = now.verdicts[is_new, True], now.verdicts[is_new, False]
        rate = f" ({good / (good + bad):.1%})" if good + bad else ""
        return f"{good} of {good + bad} passed{rate}"

    current = now.rollout
    return (
        f"{current.candidate}: {current.status.replace('_', ' ')}, {current.share:.0%} of runs\n"
        f"  new  {current.candidate}: {passed(True)}\n"
        f"  old  {current.stable or 'default'}: {passed(False)}\n"
        f"  evidence that the new one is worse: {now.evidence:.2f}, rolled back at {rollout.ENOUGH}"
    )


async def execute(args: argparse.Namespace) -> None:
    engine = create_async_engine(DatabaseSettings().database_url)
    db: Database = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if args.command == "watch":
            checks = Checks.model_validate(load_yaml(args.checks))
            return await watch(db, checks, args.poll_seconds)
        async with db.begin() as tx:
            if args.command == "start":
                version = Version(
                    name=args.version,
                    model=args.model,
                    instructions=args.instructions.read_text(encoding="utf-8"),
                )
                await rollout.start(tx, version, args.share)
            elif args.command == "promote":
                await rollout.finish(tx, RolloutStatus.PROMOTED)
            elif args.command == "stop":
                await rollout.finish(tx, RolloutStatus.ROLLED_BACK)
            print(describe(await rollout.progress(tx)))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent-runs-rollout", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="give a share of the new runs to a new version")
    start.add_argument("version", help="a new name, for example v2")
    start.add_argument("--model", required=True)
    start.add_argument("--instructions", required=True, type=Path, help="a text file")
    start.add_argument("--share", type=float, default=0.1)
    watching = commands.add_parser("watch", help="grade the answers, roll back if they are worse")
    watching.add_argument("checks", type=Path, help="a YAML file")
    watching.add_argument("--poll-seconds", type=float, default=2)
    commands.add_parser("status")
    commands.add_parser("promote", help="give all new runs to the new version")
    commands.add_parser("stop", help="give all new runs to the old version")
    try:
        asyncio.run(execute(parser.parse_args()))
    except (rollout.RolloutError, JudgeError, ValidationError, OSError) as error:
        sys.exit(f"agent-runs-rollout: {error}")


if __name__ == "__main__":
    main()
