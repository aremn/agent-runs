"""The real OpenAI client. Only its HTTP request is answered here."""

import json

import httpx
import pytest
from openai import AsyncOpenAI

from agent_runs.agent import OpenAIModel
from agent_runs.tools import AgentError

TOOLS = [{"type": "function", "function": {"name": "list_files", "parameters": {}}}]
QUESTION = [{"role": "user", "content": "Which files are there?"}]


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


async def test_an_answer_that_was_cut_off_is_an_error():
    message = {"role": "assistant", "content": "There are"}
    with pytest.raises(AgentError, match="length"):
        await model([], message, "length").reply(QUESTION, TOOLS)
