"""The real OpenAI client. Only its HTTP request is answered here."""

import json

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from agent_runs import worker
from agent_runs.agent import OpenAIModel
from agent_runs.settings import DatabaseSettings, WorkerSettings
from agent_runs.tools import AgentError

TOOLS = [{"type": "function", "function": {"name": "list_files", "parameters": {}}}]
QUESTION = [{"role": "user", "content": "Which files are there?"}]


@pytest.mark.parametrize("value", ["", '"   "'])
def test_worker_rejects_blank_credentials_in_dotenv(tmp_path, monkeypatch, value):
    config = tmp_path / "worker.env"
    config.write_text(f"OPENAI_API_KEY={value}\nOPENAI_MODEL={value}\n")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    with pytest.raises(ValidationError) as exc:
        WorkerSettings(_env_file=config, database_url="postgresql+asyncpg://localhost/test")
    assert {error["loc"] for error in exc.value.errors()} == {
        ("openai_api_key",),
        ("openai_model",),
    }


@pytest.mark.parametrize("value", ["", "   "])
def test_database_rejects_blank_url(monkeypatch, value):
    monkeypatch.setenv("DATABASE_URL", value)
    with pytest.raises(ValidationError, match="database_url"):
        DatabaseSettings(_env_file=None)


@pytest.mark.parametrize("override", [None, "http://model:8080/v1"])
async def test_worker_uses_base_url_from_dotenv_or_environment(tmp_path, monkeypatch, override):
    url = "https://provider.example/v1"
    config = tmp_path / "worker.env"
    config.write_text(f"OPENAI_BASE_URL={url}\n")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    if override:
        monkeypatch.setenv("OPENAI_BASE_URL", override)

    async def check_client(instance, poll_seconds):
        async with instance._model._client as client:
            assert str(client.base_url) == f"{override or url}/"

    monkeypatch.setattr(worker, "run_until_sigterm", check_client)
    settings = WorkerSettings(
        _env_file=config,
        database_url="postgresql+asyncpg://localhost/test",
        openai_api_key="key",
        openai_model="m",
    )
    await worker.serve(settings)


def model(requests, message, finish_reason):
    def answer(request):
        requests.append(json.loads(request.content))
        choice = {"index": 0, "message": message, "finish_reason": finish_reason}
        usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        body = {"id": "1", "object": "chat.completion", "created": 1, "model": "m"}
        return httpx.Response(200, json={**body, "choices": [choice], "usage": usage})

    model = OpenAIModel("key", "m")
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    model._client = AsyncOpenAI(api_key="key", http_client=client)
    return model


async def test_a_tool_call_is_returned_as_the_message_to_send_back():
    function = {"name": "list_files", "arguments": "{}"}
    call = {"id": "call_1", "type": "function", "function": function}
    message = {"role": "assistant", "content": None, "refusal": None, "tool_calls": [call]}
    requests = []
    reply = await model(requests, message, "tool_calls").reply(QUESTION, TOOLS)
    assert reply == {"role": "assistant", "tool_calls": [call]}
    assert requests == [{"model": "m", "messages": QUESTION, "tools": TOOLS}]


async def test_model_override_only_applies_to_one_reply(span_exporter):
    requests = []
    client = model(requests, {"role": "assistant", "content": "Done"}, "stop")
    await client.reply(QUESTION, TOOLS, model="model-2")
    await client.reply(QUESTION, TOOLS)
    assert [r["model"] for r in requests] == ["model-2", "m"]
    spans = span_exporter.get_finished_spans()
    assert [s.attributes["gen_ai.request.model"] for s in spans] == ["model-2", "m"]


async def test_an_answer_that_was_cut_off_is_an_error():
    message = {"role": "assistant", "content": "There are"}
    with pytest.raises(AgentError, match="length"):
        await model([], message, "length").reply(QUESTION, TOOLS)
