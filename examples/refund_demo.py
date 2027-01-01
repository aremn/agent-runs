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
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_runs.agent import UNKNOWN, run_agent
from agent_runs.db import Action, Base, Database, Event, Run, RunStatus, Session
from agent_runs.queue import ApprovalNeeded, RunQueue, StaleReview, decide
from agent_runs.tools import Tools

REQUEST = "Please refund $100 on order A."
CRASH = 42
Timing = Literal["before", "after", "saved"]


class CRM:
    """One $300 order. Partial refunds are allowed up to the remaining balance."""

    def __init__(self, ledger: Path, crash_at: Timing | None = None):
        self.ledger = ledger
        self.crash_at = crash_at
        ledger.touch(exist_ok=True)

    def crash_if(self, point: Timing) -> None:
        if self.crash_at == point:
            os._exit(CRASH)  # No cleanup or opportunity to write anything else.

    def paid(self) -> int:
        return sum(map(int, self.ledger.read_text().splitlines()))

    def refund(self, order: str, dollars: int) -> str:
        if order != "A" or not 0 < dollars <= 300 - self.paid():
            raise ValueError("Invalid refund")
        self.crash_if("before")
        with self.ledger.open("a") as payments:
            print(dollars, file=payments)
        self.crash_if("after")
        return f"Refunded ${dollars} on order {order}."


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
            source = " in another chat" if action.get("other_session") else ""
            print(
                f"agent-runs: reviewer sees an earlier attempt{source} ({action['status']}), "
                f"checks the ledger (${paid} paid) and {decision}."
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
        crm.crash_if("saved")  # This agent has no checkpoint before the final reply.
        previous.append({"tool": "refund", "arguments": args, "status": "finished"})
        history.write_text(json.dumps(previous))


def review(crm: CRM, event: dict[str, Any]) -> bool:
    for action in event["previous_actions"]:
        source = " in another chat" if action.get("other_session") else ""
        print(
            f"Earlier attempt{source}: {action['tool']} {action['arguments']} ({action['status']})"
        )
    print(f"Requested: {event['tool']} {event['arguments']}")
    print(f"Payment ledger: ${crm.paid()} paid on order A.")
    while True:
        answer = input("Approve this refund? [y/n] ").strip().lower()
        if answer in ("y", "n"):
            return answer == "y"


class RefundModel:
    async def reply(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        last = messages[-1]
        if last["role"] == "tool":
            result = json.loads(last["content"])
            return {"role": "assistant", "content": result.get("error") or result["content"]}
        function = {"name": "refund", "arguments": json.dumps(propose(last["content"]))}
        return {"role": "assistant", "tool_calls": [{"id": "refund_1", "function": function}]}


class RefundTools(Tools):
    def __init__(self, db: Database, session_id: UUID, crm: CRM) -> None:
        super().__init__(db, session_id, {})
        self.crm = crm

    def error_in(self, name: str, arguments: str) -> str | None:
        return None if name == "refund" else f"Unknown tool: {name}"

    async def call(self, name: str, arguments: str) -> dict[str, Any]:
        return {"content": self.crm.refund(**json.loads(arguments))}


async def request_refund(db: Database, queue: RunQueue, crm: CRM, session_id: UUID) -> Event:
    async with db.begin() as tx:
        run = Run(session_id=session_id, input=REQUEST, idempotency_key=str(uuid4()))
        tx.add(run)
    claim = await queue.claim()
    assert claim and claim.run_id == run.id
    try:
        await run_agent(RefundModel(), RefundTools(db, session_id, crm), queue, claim, [])
        raise RuntimeError("Expected a refund approval request")
    except ApprovalNeeded:
        async with db() as tx:
            return (
                await tx.scalars(
                    select(Event).where(Event.run_id == run.id, Event.type == "approval_needed")
                )
            ).one()


async def record_decision(db: Database, data: dict[str, Any], approved: bool) -> None:
    async with db.begin() as tx:
        action = await tx.get_one(Action, UUID(data["action_id"]))
        await decide(tx, action, approved, data["previous_actions"])


async def finish_refund(db: Database, queue: RunQueue, crm: CRM, run_id: UUID) -> None:
    claim = await queue.claim()
    assert claim and claim.run_id == run_id
    tools = RefundTools(db, claim.session_id, crm)
    answer, messages = await run_agent(RefundModel(), tools, queue, claim, [])
    crm.crash_if("saved")
    await queue.succeed(claim, answer, messages)


async def durable_agent(crm: CRM, url: str, session_id: UUID, *, interactive: bool = False) -> None:
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    queue = RunQueue(db, lease_seconds=1, max_attempts=1)
    try:
        event = await request_refund(db, queue, crm, session_id)
        data = event.data
        approved = (
            review(crm, data)
            if interactive
            else approve(crm, data["arguments"], data["previous_actions"])
        )
        await record_decision(db, data, approved)
        await finish_refund(db, queue, crm, event.run_id)
    finally:
        await engine.dispose()


async def queued_refund(root: Path, url: str, *, interactive: bool) -> int:
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    queue = RunQueue(db, lease_seconds=10, max_attempts=1)
    crm = CRM(root / "queued")
    owner, first, second = str(uuid4()), uuid4(), uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with db.begin() as tx:
            tx.add_all([Session(id=first, owner=owner), Session(id=second, owner=owner)])
        one = await request_refund(db, queue, crm, first)
        two = await request_refund(db, queue, crm, second)
        print(f"Chat 2 when opened: {len(two.data['previous_actions'])} earlier attempts.")
        if interactive:
            approved = review(crm, two.data)
        else:
            print(f"Payment ledger: ${crm.paid()} paid on order A.")
            print("The reviewer in chat 2 clicks approve.")
            approved = True

        # Chat 1 wins the race while chat 2's decision is in flight.
        await record_decision(db, one.data, True)
        print("The approval from chat 1 arrives first.")
        try:
            await record_decision(db, two.data, approved)
        except StaleReview as conflict:
            data = {**two.data, "previous_actions": conflict.previous_actions}
            print("Chat 2 approval blocked. Chat 1 can now send $100. Review again.")
            if interactive:
                approved = review(crm, data)
            else:
                print("The reviewer declines the second refund.")
                approved = False
            await record_decision(db, data, approved)
        await finish_refund(db, queue, crm, one.run_id)
        await finish_refund(db, queue, crm, two.run_id)
        return crm.paid()
    finally:
        await engine.dispose()


def first_request(path: Path, url: str | None, session_id: UUID, timing: Timing) -> None:
    crm = CRM(path, timing)
    if url is None:
        simple_agent(crm, REQUEST)
    else:
        asyncio.run(durable_agent(crm, url, session_id))


async def compare(
    root: Path,
    url: str,
    *,
    timing: Timing,
    interactive: bool = False,
    resume: bool = False,
    new_chat: bool = False,
) -> tuple[int, int]:
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    session_id = uuid4()
    owner = str(uuid4())  # Each scenario has its own payment ledger.
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.begin() as tx:
        tx.add(Session(id=session_id, owner=owner))

    detail = ""
    if not interactive:
        detail = (
            " after the payment reply, before answering the customer"
            if timing == "saved"
            else f" {timing} payment"
        )
    repeat = "" if resume or new_chat else " The customer asks again."
    print(f"\nBoth agents crash{detail}.{repeat}")

    left, right = CRM(root / "simple"), CRM(root / "durable")
    for crm, database in [(left, None), (right, url)]:
        process = multiprocessing.get_context("spawn").Process(
            target=first_request, args=(crm.ledger, database, session_id, timing)
        )
        process.start()
        process.join()
        if process.exitcode != CRASH or crm.paid() != (0 if timing == "before" else 100):
            raise RuntimeError(f"Unexpected exit {process.exitcode} with ${crm.paid()} paid")

    queue = RunQueue(db, lease_seconds=1, max_attempts=2 if resume else 1)
    try:
        async with db() as tx:
            run_id = (await tx.scalars(select(Run.id).where(Run.session_id == session_id))).one()
        # An empty poll can mean either a live lease or an exhausted retry budget.
        async with asyncio.timeout(10):
            while (claim := await queue.claim()) is None:
                async with db() as tx:
                    status = (await tx.get_one(Run, run_id)).status
                if status != RunStatus.RUNNING:
                    break
                await asyncio.sleep(0.05)
        if resume:
            if claim is None or claim.run_id != run_id:
                raise RuntimeError("Expected to reclaim the interrupted run")
            paid = right.paid()
            tools = RefundTools(db, session_id, right)
            answer, messages = await run_agent(RefundModel(), tools, queue, claim, [])
            expected_reply = "Refunded $100 on order A." if timing == "saved" else UNKNOWN["error"]
            if answer != expected_reply or right.paid() != paid:
                raise RuntimeError(f"Unexpected recovery: {answer}, ${right.paid()} paid")
            await queue.succeed(claim, answer, messages)
            print(f"Recovered run: {answer}")
            print(f"Before the customer asks again: ${paid} paid.")
        elif claim is not None:
            raise RuntimeError("Unexpected queued run")
        async with db() as tx:
            status = (await tx.get_one(Run, run_id)).status
        expected = RunStatus.SUCCEEDED if resume else RunStatus.FAILED
        if status != expected:
            raise RuntimeError(f"Interrupted run ended as {status}, expected {expected}")
        if new_chat:
            session_id = uuid4()
            async with db.begin() as tx:
                tx.add(Session(id=session_id, owner=owner))
    finally:
        await engine.dispose()

    if new_chat:
        print("The customer opens a new chat about the same order.")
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
    parser.add_argument("--resume", action="store_true", help="Resume the interrupted run first")
    parser.add_argument("--new-chat", action="store_true", help="Retry in a new conversation")
    parser.add_argument("--queued", action="store_true", help="Review two chats before payment")
    options = parser.parse_args()
    if options.queued and (options.resume or options.new_chat):
        parser.error("--queued is a separate scenario. It only accepts --interactive.")
    interactive = options.interactive
    print(f'Customer: "{REQUEST}"')
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with postgres(root) as url:
            if options.queued:
                paid = asyncio.run(queued_refund(root, url, interactive=interactive))
                print(f"Total paid after both chats finish: ${paid}")
                raise SystemExit
            cases: list[Timing] = ["after", "before"]
            if options.resume:
                cases.append("saved")
            for when in cases:
                case = root / when
                case.mkdir()
                left, right = asyncio.run(
                    compare(
                        case,
                        url,
                        timing=when,
                        interactive=interactive,
                        resume=options.resume,
                        new_chat=options.new_chat,
                    )
                )
                print(f"Total paid: simple agent ${left} | agent-runs ${right}")
                if right > 100:
                    print("Duplicate refund: the customer received $100 twice.")
