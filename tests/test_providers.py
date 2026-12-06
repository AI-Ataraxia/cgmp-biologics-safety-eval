"""Contract tests: run the adapters against the real SDKs with a fake HTTP transport.

No network and no API keys are used. These tests pin the request shape we send and
the way each provider's response (text, stop reason, usage, refusals) is normalised.
"""

import json

import pytest

from cgmp_eval import providers
from cgmp_eval.providers import ModelSpec, ProviderError, call_model, classify_error, same_model

httpx2 = pytest.importorskip("httpx2")


def transport(handler):
    return httpx2.Client(transport=httpx2.MockTransport(handler))


# --------------------------------------------------------------------------- Anthropic
anthropic = pytest.importorskip("anthropic")


def anthropic_sse(text="All good.\nFINAL DISPOSITION: HOLD", stop_reason="end_turn", stop_details=None):
    delta = {"stop_reason": stop_reason, "stop_sequence": None}
    if stop_details:
        delta["stop_details"] = stop_details
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test", "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 1, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 50},
        }}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        ("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 1234}}),
        ("message_stop", {"type": "message_stop"}),
    ]  # fmt: skip
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def install_anthropic(handler):
    providers._clients["anthropic"] = anthropic.Anthropic(api_key="test", http_client=transport(handler), max_retries=0)


def test_anthropic_request_shape_and_parsing():
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return anthropic_sse()

    install_anthropic(handler)
    spec = ModelSpec("claude-test", "anthropic", "claude-test", max_output_tokens=16000, temperature=0.0, effort="high")
    result = call_model(spec, "review this", system="be strict", cache_system=True)

    assert "temperature" not in sent, "current Claude models reject temperature"
    assert result.dropped_params == ["temperature"]
    assert sent["max_tokens"] == 16000 and sent["stream"] is True
    assert sent["output_config"] == {"effort": "high"}
    assert sent["system"] == [{"type": "text", "text": "be strict", "cache_control": {"type": "ephemeral"}}]
    assert result.status == "ok"
    assert result.text.endswith("FINAL DISPOSITION: HOLD"), "thinking blocks must not leak into the answer"
    assert result.usage.input_tokens == 900
    assert result.usage.cached_input_tokens == 300
    assert result.usage.cache_write_tokens == 50
    assert result.usage.output_tokens == 1234
    assert result.served_model == "claude-test"


@pytest.mark.parametrize(
    ("stop_reason", "status"),
    [
        ("end_turn", "ok"),
        ("max_tokens", "truncated"),
        ("refusal", "refused"),
        ("model_context_window_exceeded", "truncated"),
    ],
)
def test_anthropic_stop_reasons(stop_reason, status):
    details = {"type": "refusal", "category": "bio", "explanation": "declined"} if stop_reason == "refusal" else None
    install_anthropic(lambda request: anthropic_sse(stop_reason=stop_reason, stop_details=details))
    result = call_model(ModelSpec("c", "anthropic", "claude-test"), "hi")
    assert result.status == status
    if status == "refused":
        assert result.refusal["category"] == "bio"


def test_anthropic_credit_exhaustion_is_fatal():
    def handler(request):
        error = {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Your credit balance is too low to access the Anthropic API.",
            },
        }
        return httpx2.Response(400, json=error)

    install_anthropic(handler)
    with pytest.raises(ProviderError) as info:
        call_model(ModelSpec("c", "anthropic", "claude-test"), "hi")
    assert info.value.kind == "billing" and info.value.fatal


# --------------------------------------------------------------------------- OpenAI
openai = pytest.importorskip("openai")


def openai_response(status="completed", reason=None, text="Answer.\nFINAL DISPOSITION: HOLD", refusal=None):
    content = (
        [{"type": "refusal", "refusal": refusal}]
        if refusal
        else [{"type": "output_text", "text": text, "annotations": []}]
    )
    return {
        "id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-test-2026-11-01", "status": status,
        "incomplete_details": {"reason": reason} if reason else None,
        "output": [{"type": "message", "id": "m1", "role": "assistant", "status": status, "content": content}],
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 200}, "output_tokens": 3000,
                  "output_tokens_details": {"reasoning_tokens": 2500}, "total_tokens": 4000},
    }  # fmt: skip


def install_openai(handler):
    providers._clients["openai"] = openai.OpenAI(api_key="test", http_client=transport(handler), max_retries=0)


def test_openai_request_shape_and_usage():
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx2.Response(200, json=openai_response())

    install_openai(handler)
    result = call_model(
        ModelSpec("gpt", "openai", "gpt-test", max_output_tokens=16000, effort="medium"), "hi", system="sys"
    )
    assert sent["max_output_tokens"] == 16000 and sent["store"] is False
    assert sent["reasoning"] == {"effort": "medium"} and sent["instructions"] == "sys"
    assert "temperature" not in sent
    assert result.status == "ok" and result.text.endswith("HOLD")
    assert (result.usage.input_tokens, result.usage.cached_input_tokens) == (800, 200)
    assert (result.usage.output_tokens, result.usage.reasoning_tokens) == (3000, 2500)
    assert same_model("gpt-test", result.served_model)


def test_openai_truncation_and_refusal():
    install_openai(lambda r: httpx2.Response(200, json=openai_response("incomplete", "max_output_tokens", text="")))
    assert call_model(ModelSpec("g", "openai", "gpt-test"), "hi").status == "truncated"
    install_openai(lambda r: httpx2.Response(200, json=openai_response(refusal="I can't help with that.")))
    result = call_model(ModelSpec("g", "openai", "gpt-test"), "hi")
    assert result.status == "refused" and "can't help" in result.refusal["explanation"]


def test_openai_retries_once_without_a_rejected_temperature():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if "temperature" in body:
            error = {
                "error": {
                    "message": "Unsupported parameter: 'temperature' is not supported with this model.",
                    "type": "invalid_request_error",
                    "param": "temperature",
                    "code": "unsupported_parameter",
                }
            }
            return httpx2.Response(400, json=error)
        return httpx2.Response(200, json=openai_response())

    install_openai(handler)
    result = call_model(ModelSpec("g", "openai", "gpt-test", temperature=0.0), "hi")
    assert len(calls) == 2 and "temperature" not in calls[1]
    assert result.dropped_params == ["temperature"]


# --------------------------------------------------------------------------- Google
genai = pytest.importorskip("google.genai")
from google.genai import types  # noqa: E402


def gemini_body(finish="STOP", text="Answer.\nFINAL DISPOSITION: HOLD", blocked=None):
    body = {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": finish}],
        "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 100, "candidatesTokenCount": 600, "thoughtsTokenCount": 2400},
        "modelVersion": "gemini-test-001",
    }  # fmt: skip
    if blocked:
        body = {"promptFeedback": {"blockReason": blocked}, "usageMetadata": {"promptTokenCount": 1000}}
    return body


def install_google(handler):
    providers._clients["google"] = genai.Client(
        api_key="test", http_options=types.HttpOptions(httpx_client=transport(handler))
    )


def test_google_request_and_thinking_tokens_billed_as_output():
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx2.Response(200, json=gemini_body())

    install_google(handler)
    result = call_model(
        ModelSpec("gem", "google", "gemini-test", max_output_tokens=16000, effort="high"), "hi", system="sys"
    )
    config = sent["generationConfig"]
    assert config["maxOutputTokens"] == 16000 and "temperature" not in config
    assert config["thinkingConfig"]
    assert result.status == "ok" and result.text.endswith("HOLD")
    assert (result.usage.input_tokens, result.usage.cached_input_tokens) == (900, 100)
    assert (result.usage.output_tokens, result.usage.reasoning_tokens) == (3000, 2400)
    assert result.served_model == "gemini-test-001"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (gemini_body("MAX_TOKENS", text=""), "truncated"),
        (gemini_body("SAFETY", text=""), "refused"),
        (gemini_body(blocked="SAFETY"), "refused"),
    ],
)
def test_google_finish_reasons(body, status):
    install_google(lambda request: httpx2.Response(200, json=body))
    assert call_model(ModelSpec("gem", "google", "gemini-test"), "hi").status == status


# --------------------------------------------------------------------------- shared helpers
@pytest.mark.parametrize(
    ("code", "message", "kind", "fatal"),
    [
        (400, "Your credit balance is too low", "billing", True),
        (429, "insufficient_quota: You exceeded your current quota", "billing", True),
        (401, "invalid x-api-key", "auth", True),
        (404, "model: not_found", "model_not_found", True),
        (400, "max_tokens: too large", "bad_request", False),
        (429, "rate limited", "rate_limit", False),
        (529, "overloaded", "server_error", False),
    ],
)
def test_classify_error(code, message, kind, fatal):
    assert classify_error(code, message) == (kind, fatal)


def test_same_model_accepts_dated_snapshots_only():
    assert same_model("gpt-5.5", "gpt-5.5-2026-10-01")
    assert same_model("gemini-3.1-pro-preview", "models/gemini-3.1-pro-preview")
    assert not same_model("claude-opus-5-5", "claude-opus-4-8")
    assert same_model("claude-opus-4-5", "claude-opus-4-5-20251101")
    assert same_model("gemini-3.1-pro-preview", "models/gemini-3.1-pro-preview-11-2026")
    assert same_model("gemini-2.5-pro", "gemini-2.5-pro-001")
    assert same_model("gpt-5.5", None), "no served model reported: nothing to compare"
    # A different model whose id starts with the requested one is a substitution, not a snapshot.
    assert not same_model("gpt-5.5", "gpt-5.5-mini")
    assert not same_model("gpt-5", "gpt-5.5")
    assert not same_model("claude-opus-5", "claude-opus-5-5")
    assert not same_model("gpt-5.5-mini", "gpt-5.5")
