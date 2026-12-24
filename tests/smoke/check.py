"""One run through the containers: a refund is approved, the worker is stopped before the answer."""

import json
import subprocess
import time
import urllib.request

API = "http://localhost:8000/v1"
COMPOSE = ["docker", "compose"]  # COMPOSE_FILE names both files


def call(method, path, body=None, **headers):
    headers |= {"Authorization": "Bearer replace-me", "Content-Type": "application/json"}
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(API + path, data, headers, method=method)
    with urllib.request.urlopen(request) as response:
        return json.load(response)


def wait_for(path, reached):
    for _ in range(120):
        result = call("GET", path)
        if reached(result):
            return result
        time.sleep(0.25)
    raise SystemExit(f"Still waiting: {result}")


def main():
    session = call("POST", "/sessions")["id"]
    key = {"Idempotency-Key": "smoke"}
    run = call("POST", f"/sessions/{session}/runs", {"input": "Refund 20 EUR of A-1001."}, **key)
    path = f"/runs/{run['id']}"
    wait_for(path, lambda run: run["status"] == "waiting")
    (action,) = call("GET", f"{path}/actions")
    call("POST", f"/actions/{action['id']}/decision", {"approved": True})
    wait_for(f"{path}/actions", lambda actions: actions[0]["status"] == "finished")

    subprocess.run([*COMPOSE, "stop", "worker"], check=True)
    run = call("GET", path)
    assert (run["status"], run["output"]) == ("succeeded", "Refunded."), run
    logs = subprocess.run([*COMPOSE, "logs", "crm"], check=True, capture_output=True, text=True)
    assert logs.stdout.count("refunded 20 EUR of A-1001") == 1, logs.stdout
    print("The refund was made once, and the stopped worker finished its run")


if __name__ == "__main__":
    main()
