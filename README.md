# agent-runs

[![CI](https://github.com/aremn/agent-runs/actions/workflows/ci.yml/badge.svg)](https://github.com/aremn/agent-runs/actions/workflows/ci.yml)

A FastAPI service that runs an LLM agent in the background and keeps the result when things go
wrong: a client retries, a worker dies, or a user cancels halfway.

An agent run takes seconds or minutes, which is too long for one HTTP request. The API only
queues the run. A separate worker executes it, and the client follows progress over server-sent
events. PostgreSQL is both the storage and the queue, so there is no broker to operate.

```mermaid
flowchart LR
    Client -->|POST run| API
    API -->|queue| DB[(PostgreSQL)]
    Worker -->|claim, renew lease| DB
    Worker --> Model[Model API]
    Worker -->|events, answer| DB
    DB -->|SSE| API --> Client
```

## What can go wrong, and what happens

| Situation | Behaviour |
| --- | --- |
| The client retries a request | The same `Idempotency-Key` returns the original run. |
| Two runs start in one session | A partial unique index allows one active run. The second gets 409. |
| A worker dies | Its lease expires and another worker claims the run, up to `MAX_ATTEMPTS`. |
| A slow worker returns after losing its lease | Its attempt number is stale, so its writes are rejected. |
| A run fails halfway | The answer and the messages are saved in one transaction, or not at all. |
| The client disconnects | It reconnects with `Last-Event-ID` and gets the events it missed. |
| A user cancels | The worker notices at its next heartbeat or write and stops the model call. |
| A caller guesses another owner's id | Every lookup is scoped to the API key's owner and returns 404. |

The queue is in [`queue.py`](src/agent_runs/queue.py), the agent loop in
[`agent.py`](src/agent_runs/agent.py).

## Run it

```bash
cp .env.example .env    # set API_KEYS, OPENAI_API_KEY and OPENAI_MODEL
docker compose up --build
```

```bash
AUTH="Authorization: Bearer replace-me"
SESSION=$(curl -s -X POST localhost:8000/v1/sessions -H "$AUTH" | jq -r .id)
curl -X POST localhost:8000/v1/sessions/$SESSION/files -H "$AUTH" -F file=@notes.txt
RUN=$(curl -s -X POST localhost:8000/v1/sessions/$SESSION/runs -H "$AUTH" \
  -H "Idempotency-Key: first" -H "Content-Type: application/json" \
  -d '{"input": "What do my notes say about the deadline?"}' | jq -r .id)
curl -N localhost:8000/v1/runs/$RUN/events -H "$AUTH"
```

API documentation is at `localhost:8000/docs`.

## Tests

The tests use a real PostgreSQL, because the guarantees above come from its locks and
constraints. The model is scripted, so no API key is needed.

```bash
export TEST_DATABASE_URL=postgresql+asyncpg://agent:agent@localhost:5432/agent_test
uv run pytest
```

The tests delete all rows in that database.

## Limits

- **At least once, not exactly once.** A run can call the model again after a worker dies. This
  is safe here because the tools only read. A tool with side effects needs its own idempotency key.
- **Events are polled** from the database every 0.3 seconds per connected client. `LISTEN/NOTIFY`
  would be the next step for many clients.
- **The full history goes to the model.** Long sessions will reach the context limit.
- **Text files only**, up to 1 MB each, stored in PostgreSQL.
- **One run at a time per worker.** Start more workers for more throughput.
