"""Two requests, one lost reply. Only the payment ledger survives on the simple side."""

import argparse
import asyncio
import json
import multiprocessing
import os
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_runs.db import Action, ActionStatus, Base, Event, Run, Session
from agent_runs.queue import ApprovalNeeded, RunQueue, decide

REQUEST = "Please refund $100 on order A."
CRASH = 42


class CRM:
    """One $300 order. Partial refunds are allowed up to the remaining balance."""

    def __init__(self, ledger: Path):
        self.ledger = ledger
        ledger.touch(exist_ok=True)

    def paid(self) -> int:
        return sum(map(int, self.ledger.read_text().splitlines()))

    def refund(self, order: str, dollars: int) -> None:
        if order != "A" or not 0 < dollars <= 300 - self.paid():
            raise ValueError("Invalid refund")
        with self.ledger.open("a") as payments:
            print(dollars, file=payments)


def propose(request: str) -> dict[str, Any]:
    """Same scripted tool call on both sides, including the second request."""
    if request != REQUEST:
        raise ValueError(request)
    return {"order": "A", "dollars": 100}


def approve(crm: CRM, args: dict[str, Any], previous: list[dict[str, Any]]) -> bool:
    # Stand in for a reviewer who checks the CRM when shown a matching attempt.
    for action in previous:
        if action["tool"] == "refund" and action["arguments"] == args:
            paid = crm.paid()
            decision = "declines" if paid else "approves"
            print(
                "agent-runs: reviewer sees an earlier attempt, checks the ledger "
                f"(${paid} paid) and {decision}."
            )
            return paid == 0
    return True


def simple_agent(crm: CRM, request: str) -> None:
    args = propose(request)
    # A typical chat saves the completed turn after the tool returns.
    history = crm.ledger.with_suffix(".json")
    previous = json.loads(history.read_text()) if history.exists() else []
    if approve(crm, args, previous):
        crm.refund(**args)
        previous.append({"tool": "refund", "arguments": args})
        history.write_text(json.dumps(previous))


def review(crm: CRM, event: dict[str, Any]) -> bool:
    for action in event["previous_actions"]:
        print(f"Earlier attempt: {action['tool']} {action['arguments']} ({action['status']})")
    print(f"Requested: {event['tool']} {event['arguments']}")
    print(f"Payment ledger: ${crm.paid()} paid on order A.")
    while True:
        answer = input("Approve this refund? [y/n] ").strip().lower()
        if answer in ("y", "n"):
            return answer == "y"


async def durable_agent(crm: CRM, url: str, session_id: UUID, *, interactive: bool = False) -> None:
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    queue = RunQueue(db, lease_seconds=1, max_attempts=1)
    try:
        async with db.begin() as tx:
            run = Run(session_id=session_id, input=REQUEST, idempotency_key=str(uuid4()))
            tx.add(run)
        claim = await queue.claim()
        assert claim and claim.run_id == run.id
        args = propose(claim.input)
        try:
            await queue.start_action(claim, 1, "refund", args, [])
        except ApprovalNeeded:
            async with db.begin() as tx:
                event = await tx.scalar(
                    select(Event).where(Event.run_id == run.id, Event.type == "approval_needed")
                )
                data = event.data
            approved = (
                review(crm, data) if interactive else approve(crm, args, data["previous_actions"])
            )
            async with db.begin() as tx:
                action = await tx.get_one(Action, UUID(data["action_id"]))
                await decide(tx, action, approved)
        claim = await queue.claim()
        assert claim and claim.run_id == run.id
        status = await queue.start_action(claim, 1, "refund", args, [])
        if status == ActionStatus.APPROVED:
            crm.refund(**args)
            await queue.finish_action(claim, 1)
        elif status != ActionStatus.DECLINED:
            raise RuntimeError(status)
        await queue.succeed(claim, status.value, [])
    finally:
        await engine.dispose()


class CrashingCRM(CRM):
    def __init__(self, ledger: Path, before_payment: bool):
        super().__init__(ledger)
        self.before_payment = before_payment

    def refund(self, order: str, dollars: int) -> None:
        if not self.before_payment:
            super().refund(order, dollars)
        os._exit(CRASH)  # no reply, no cleanup, no opportunity to mark the action finished


def first_request(path: Path, url: str | None, session_id: UUID, before_payment: bool) -> None:
    crm = CrashingCRM(path, before_payment)
    if url is None:
        simple_agent(crm, REQUEST)
    else:
        asyncio.run(durable_agent(crm, url, session_id))


async def compare(
    root: Path, url: str, *, before_payment: bool, interactive: bool = False
) -> tuple[int, int]:
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    session_id = uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.begin() as tx:
        tx.add(Session(id=session_id, owner="demo"))

    left, right = CRM(root / "simple"), CRM(root / "durable")
    for crm, database in [(left, None), (right, url)]:
        process = multiprocessing.get_context("spawn").Process(
            target=first_request, args=(crm.ledger, database, session_id, before_payment)
        )
        process.start()
        process.join()
        if process.exitcode != CRASH or crm.paid() != (0 if before_payment else 100):
            raise RuntimeError(f"Unexpected exit {process.exitcode} with ${crm.paid()} paid")

    # Let the dead worker's lease expire. The next poll closes the failed run.
    await asyncio.sleep(1.1)
    queue = RunQueue(db, lease_seconds=1, max_attempts=1)
    if await queue.claim() is not None:
        raise RuntimeError("Unexpected queued run")
    await engine.dispose()

    simple_agent(left, REQUEST)
    await durable_agent(right, url, session_id, interactive=interactive)
    return left.paid(), right.paid()


@contextmanager
def postgres(root: Path) -> Iterator[str]:
    """Private disposable cluster. Never use the caller's application database."""
    data = root / "pg"
    data.mkdir()
    password = secrets.token_hex(16)
    pwfile = root / "password"
    pwfile.write_text(password)
    init = subprocess.run(
        [
            "initdb",
            "-D",
            data,
            "-U",
            "demo",
            "-A",
            "scram-sha-256",
            f"--pwfile={pwfile}",
            "--no-locale",
            "-E",
            "UTF8",
        ],
        capture_output=True,
    )
    if init.returncode:
        raise RuntimeError(init.stderr.decode(errors="replace"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with (data / "postgresql.conf").open("a") as config:
        print("unix_socket_directories = ''", file=config)
    with (
        (root / "postgres.log").open("w") as log,
        subprocess.Popen(
            ["postgres", "-D", data, "-h", "127.0.0.1", "-p", str(port)],
            stdout=log,
            stderr=log,
        ) as server,
    ):
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError((root / "postgres.log").read_text(errors="replace"))
                probe_cmd = ["pg_isready", "-q", "-h", "127.0.0.1", "-p", str(port)]
                ready = subprocess.run([*probe_cmd, "-U", "demo", "-d", "postgres"], check=False)
                if ready.returncode == 0:
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError("PostgreSQL did not start")
            yield f"postgresql+asyncpg://demo:{password}@127.0.0.1:{port}/postgres"
        finally:
            if server.poll() is None:
                subprocess.run(["pg_ctl", "-D", data, "-s", "-w", "stop", "-m", "fast"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--interactive", action="store_true", help="Review the repeat requests yourself"
    )
    interactive = parser.parse_args().interactive
    print(f'Customer: "{REQUEST}"')
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with postgres(root) as url:
            for when in ("after", "before"):
                case = root / when
                case.mkdir()
                timing = "" if interactive else f" {when} payment"
                print(f"\nBoth agents crash{timing}. The customer asks again.")
                left, right = asyncio.run(
                    compare(case, url, before_payment=when == "before", interactive=interactive)
                )
                print(f"Total paid: simple agent ${left} | agent-runs ${right}")
