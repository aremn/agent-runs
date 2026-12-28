import io
from pathlib import Path
from urllib.error import URLError

import pytest


@pytest.fixture
def traffic(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    from examples.rollout import traffic

    monkeypatch.setattr(traffic.time, "sleep", lambda _: None)
    return traffic


async def test_traffic_waits_for_api_before_creating_sessions(traffic, monkeypatch, client):
    health = await client.get("/health", headers={"Authorization": ""})
    health.raise_for_status()
    requests = []

    def respond(request, **kwargs):
        if isinstance(request, str):
            requests.append(request)
            if len(requests) == 1:
                raise URLError(ConnectionRefusedError())
            assert request == traffic.API + "/health"
            return io.BytesIO(health.content)
        assert requests == [traffic.API + "/health"] * 2
        assert request.full_url == traffic.API + "/v1/sessions"
        raise RuntimeError("first session")

    monkeypatch.setattr(traffic.urllib.request, "urlopen", respond)
    with pytest.raises(RuntimeError, match="first session"):
        traffic.main()


def test_traffic_stops_if_api_never_starts(traffic, monkeypatch):
    def refused(url, **kwargs):
        raise URLError(ConnectionRefusedError())

    clock = iter([0, 30])
    monkeypatch.setattr(traffic.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(traffic.urllib.request, "urlopen", refused)
    with pytest.raises(SystemExit, match="API not ready"):
        traffic.wait_for_api()
