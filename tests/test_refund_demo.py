from pathlib import Path

import pytest

from agent_runs.queue import RunQueue


@pytest.fixture
def busy_queue(monkeypatch):
    """The parent polls once while the interrupted run is still unavailable."""
    claim = RunQueue.claim

    async def unavailable_once(self):
        monkeypatch.setattr(RunQueue, "claim", claim)
        return None

    monkeypatch.setattr(RunQueue, "claim", unavailable_once)


@pytest.mark.usefixtures("db", "busy_queue")
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize(
    ("before_payment", "simple_total", "decision"),
    [(False, 200, "($100 paid) and declines"), (True, 100, "($0 paid) and approves")],
)
async def test_refund_after_crash(
    database_url: str,
    tmp_path: Path,
    monkeypatch,
    capsys,
    before_payment,
    simple_total,
    decision,
    resume,
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    timing = "before" if before_payment else "after"
    totals = await compare(tmp_path, database_url, timing=timing, resume=resume)
    assert totals == (simple_total, 100)
    output = capsys.readouterr().out
    assert "earlier attempt (started)" in output
    assert decision in output
    if resume:
        assert "Do not repeat it" in output
        assert f"Before the customer asks again: ${0 if before_payment else 100} paid." in output


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("interactive", [False, True])
async def test_recovery_can_answer_from_the_saved_payment_reply(
    database_url: str, tmp_path: Path, monkeypatch, capsys, interactive
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    if interactive:
        monkeypatch.setattr("builtins.input", lambda prompt: "n")
    totals = await compare(
        tmp_path, database_url, timing="saved", resume=True, interactive=interactive
    )
    output = capsys.readouterr().out
    if interactive:
        assert "Both agents crash." in output.splitlines()
        assert "(finished)" in output
    else:
        assert "Both agents crash after the payment reply, before answering the customer." in output
        assert "earlier attempt (finished)" in output
    assert "Recovered run: Refunded $100 on order A." in output
    assert "Before the customer asks again: $100 paid." in output
    assert totals == (200, 100)


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(("before_payment", "answer", "total"), [(False, "y", 200), (True, "n", 0)])
async def test_reviewer_can_override_scripted_decision(
    database_url: str, tmp_path: Path, monkeypatch, capsys, before_payment, answer, total
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    answers = iter(["", answer])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    timing = "before" if before_payment else "after"
    _, paid = await compare(tmp_path, database_url, timing=timing, interactive=True)
    output = capsys.readouterr().out
    assert "Earlier attempt: refund" in output and "(started)" in output
    assert f"Payment ledger: ${0 if before_payment else 100} paid on order A." in output
    assert paid == total


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("interactive", [False, True])
async def test_same_order_in_new_chat(
    database_url: str, tmp_path: Path, monkeypatch, capsys, interactive
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    totals = await compare(
        tmp_path, database_url, timing="after", new_chat=True, interactive=interactive
    )
    output = capsys.readouterr().out
    assert "attempt in another chat" in output
    assert totals == (200, 100)
    if interactive:
        assert "Payment ledger: $100 paid on order A." in output


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(("answers", "total"), [("", 100), ("n", 100), ("yn", 100), ("yy", 200)])
async def test_queued_refund_requires_a_fresh_review(
    database_url: str, tmp_path: Path, monkeypatch, capsys, answers, total
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import queued_refund

    replies = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    paid = await queued_refund(tmp_path, database_url, interactive=bool(answers))
    assert not list(replies)
    output = capsys.readouterr().out
    assert "Chat 2 when opened: 0 earlier attempts" in output
    assert "Payment ledger: $0 paid" in output
    assert ("Chat 2 approval blocked" in output) == (answers != "n")
    if answers.startswith("y"):
        before, after = output.split("Chat 2 approval blocked")
        assert "Earlier attempt" not in before
        assert "Earlier attempt in another chat" in after and "(approved)" in after
        assert "Payment ledger: $0 paid" in after
    assert paid == total
