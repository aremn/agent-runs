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

    totals = await compare(tmp_path, database_url, before_payment=before_payment, resume=resume)
    assert totals == (simple_total, 100)
    output = capsys.readouterr().out
    assert decision in output
    if resume:
        assert "Do not repeat it" in output
        assert f"Before the customer asks again: ${0 if before_payment else 100} paid." in output


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(("before_payment", "answer", "total"), [(False, "y", 200), (True, "n", 0)])
async def test_reviewer_can_override_scripted_decision(
    database_url: str, tmp_path: Path, monkeypatch, capsys, before_payment, answer, total
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    answers = iter(["", answer])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    _, paid = await compare(tmp_path, database_url, before_payment=before_payment, interactive=True)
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
        tmp_path, database_url, before_payment=False, new_chat=True, interactive=interactive
    )
    output = capsys.readouterr().out
    assert "attempt in another chat" in output
    assert totals == (200, 100)
    if interactive:
        assert "Payment ledger: $100 paid on order A." in output


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(("answer", "total"), [(None, 100), ("n", 100), ("y", 200)])
async def test_queued_payment_before_second_decision(
    database_url: str, tmp_path: Path, monkeypatch, capsys, answer, total
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import queued_refund

    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    paid = await queued_refund(tmp_path, database_url, interactive=answer is not None)
    output = capsys.readouterr().out
    assert "Chat 2 when opened: 0 earlier attempts" in output
    assert "Chat 2 after refresh: chat 1 is approved" in output
    assert "Payment ledger: $0 paid" in output
    assert paid == total
