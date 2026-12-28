from pathlib import Path

import pytest


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("before_payment", "simple_total", "decision"),
    [(False, 200, "($100 paid) and declines"), (True, 100, "($0 paid) and approves")],
)
async def test_refund_after_crash(
    database_url: str, tmp_path: Path, monkeypatch, capsys, before_payment, simple_total, decision
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    totals = await compare(tmp_path, database_url, before_payment=before_payment)
    assert totals == (simple_total, 100)
    assert decision in capsys.readouterr().out
