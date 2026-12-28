"""Users who keep asking. Prints which version answered. Needs only Python: stop it with Ctrl+C."""

import json
import os
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

API = os.environ.get("AGENT_RUNS_URL", "http://localhost:8000").rstrip("/")
KEY = os.environ.get("AGENT_RUNS_KEY", "replace-me")
NOTES = Path(__file__).parents[2] / "evals" / "files" / "meeting-notes.txt"


def call(method: str, path: str, data: bytes | None = None, **headers: str) -> dict:
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json", **headers}
    request = urllib.request.Request(API + "/v1" + path, data, headers, method=method)
    with urllib.request.urlopen(request) as response:
        return json.load(response)


def ask(_: int) -> dict:
    session = call("POST", "/sessions")["id"]
    boundary = uuid4().hex
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{NOTES.name}"'
    form = f"{head}\r\n\r\n".encode() + NOTES.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    kind = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    call("POST", f"/sessions/{session}/files", form, **kind)
    question = json.dumps({"input": "When is the data migration?"}).encode()
    key = {"Idempotency-Key": "demo"}
    run = call("POST", f"/sessions/{session}/runs", question, **key)
    while run["status"] in ("queued", "running"):
        time.sleep(0.1)
        run = call("GET", f"/runs/{run['id']}")
    return run


def wait_for_api() -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            with urllib.request.urlopen(API + "/health", timeout=2) as response:
                if json.load(response) != {"status": "ok"}:
                    raise SystemExit("Unexpected response from /health")
                return
        except urllib.error.HTTPError as error:
            if error.code < 500:
                raise
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        if time.monotonic() >= deadline:
            raise SystemExit("API not ready after 30 seconds. Check docker compose logs api")
        time.sleep(0.5)


def main() -> None:
    wait_for_api()
    answered: Counter[str] = Counter()
    with ThreadPoolExecutor(4) as users:
        while True:
            for run in users.map(ask, range(20)):
                answered[f"{run['version'] or 'default'} {run['status']}"] += 1
            print(", ".join(f"{name}: {n}" for name, n in sorted(answered.items())), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
