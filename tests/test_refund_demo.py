from pathlib import Path

import pytest


@pytest.mark.usefixtures("db")
async def test_refund_after_crash(database_url: str, tmp_path: Path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.refund_demo import compare

    assert await compare(tmp_path, database_url) == (200, 100)
