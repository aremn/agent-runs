"""Adapter for evalgate: one question through the real API, queue and worker.

Reads {"input": "..."} from stdin and prints {"output": "...", "tool_calls": [...]}.
"""

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx

FILES = Path(__file__).parent / "files"


def main() -> None:
    question = json.load(sys.stdin)["input"]
    headers = {"Authorization": f"Bearer {os.environ['AGENT_RUNS_KEY']}"}
    base_url = os.environ.get("AGENT_RUNS_URL", "http://localhost:8000")
    with httpx.Client(base_url=base_url, headers=headers, timeout=120) as client:
        session = post(client, "/v1/sessions")["id"]
        for path in FILES.iterdir():
            post(client, f"/v1/sessions/{session}/files", files={"file": path.open("rb")})
        run = post(
            client,
            f"/v1/sessions/{session}/runs",
            json={"input": question},
            headers={"Idempotency-Key": str(uuid4())},
        )["id"]
        # The stream ends when the run does.
        calls = []
        with client.stream("GET", f"/v1/runs/{run}/events") as events:
            events.raise_for_status()
            for line in events.iter_lines():
                if line.startswith("data: ") and "arguments" in (data := json.loads(line[6:])):
                    calls.append(data)
        result = client.get(f"/v1/runs/{run}").raise_for_status().json()
    if result["status"] != "succeeded":
        sys.exit(f"run {result['status']}: {result['error']}")
    sys.stdout.reconfigure(encoding="utf-8")
    tool_calls = [{"name": c["name"], "arguments": arguments(c["arguments"])} for c in calls]
    print(json.dumps({"output": result["output"], "tool_calls": tool_calls}, ensure_ascii=False))


def arguments(text: str) -> dict:
    """The service returns broken JSON to the model as an error, so it is not a failed run."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def post(client: httpx.Client, url: str, **kwargs) -> dict:
    return client.post(url, **kwargs).raise_for_status().json()


if __name__ == "__main__":
    main()
