"""Exercise the real Groq adapter against a mocked HTTP service, with no hosted keys."""
import json
import os
import httpx
import pytest
from qa_poc import browser_workflow as workflow
from qa_poc.config import ModelBrowserSettings
from qa_poc.workflow_contracts import BrowserAction


@pytest.mark.parametrize("base_url", ["https://api.groq.com", "https://api.groq.com/openai/v1", ""])
def test_native_groq_sends_single_tool_request_without_langchain_key(monkeypatch, base_url):
    for name in ("LANGCHAIN_API_KEY", "LANGSMITH_API_KEY", "GROQ_API_KEY", "GROQ_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={
            "id": "mock-groq-completion", "object": "chat.completion", "created": 0,
            "model": "qwen/qwen3.8-27b", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{"id": "groq-tool-1", "type": "function",
                    "function": {"name": "BrowserAction", "arguments": json.dumps({"action": "reload"})}}]}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})

    original_factory = workflow.init_chat_model
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        def factory(*args, **kwargs):
            return original_factory(*args, **kwargs, http_client=client)

        monkeypatch.setattr(workflow, "init_chat_model", factory)
        cfg = ModelBrowserSettings(_env_file=None, llm_api_key="mock-groq-key", llm_base_url=base_url,
                                   llm_reasoning_effort="none")
        result = workflow.structured_model(cfg, BrowserAction).invoke("Reload the reviewed page")

    assert len(requests) == 1
    assert requests[0].url.host == "api.groq.com"
    assert requests[0].url.path == "/openai/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer mock-groq-key"
    body = json.loads(requests[0].content)
    assert body["model"] == "qwen/qwen3.8-27b"
    assert body["reasoning_effort"] == "none"
    assert body["reasoning_format"] == "hidden"
    assert [tool["function"]["name"] for tool in body["tools"]] == ["BrowserAction"]
    assert result["parsed"] == BrowserAction(action="reload")
    assert result["raw"].usage_metadata["total_tokens"] == 120
    assert os.environ["LANGSMITH_TRACING"] == "false"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_missing_groq_key_stops_before_model_initialization(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No provider initialization should occur without credentials")

    monkeypatch.setattr(workflow, "init_chat_model", forbidden)
    cfg = ModelBrowserSettings(_env_file=None, llm_api_key="", groq_api_key="")
    with pytest.raises(ValueError, match="credential"):
        workflow.structured_model(cfg, BrowserAction)
