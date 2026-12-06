"""Provider adapters: one uniform call for Anthropic, OpenAI, Google Gemini and an offline mock.

Design rules (each one exists because the v0.1 runner broke it):

* Never send sampling parameters a provider rejects. Current Claude models reject
  ``temperature`` (and anthropic>=2.0 removed the argument), OpenAI reasoning models
  reject it, and Google recommends the default for Gemini 3. ``temperature`` is
  therefore opt-in per model and is dropped automatically if the API refuses it.
* Give reasoning models room to think. Thinking/reasoning tokens count against the
  output cap, so a small cap returns an empty or cut-off answer that would be graded
  as a model failure. Truncation is reported as ``status="truncated"``, never scored.
* Report what actually happened: stop reason, served model, token usage (including
  cache and reasoning tokens) and refusals, so the scoreboard can separate model
  behaviour from plumbing.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field

PROVIDERS = ("anthropic", "openai", "google", "mock")
API_KEY_ENV = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "mock": (),
}
DEFAULT_TIMEOUT_S = 600.0
DEFAULT_WALL_CLOCK_S = 900.0
SDK_MAX_RETRIES = 4  # SDK-level retries with backoff for 429/5xx/connection errors


def slugify(name: str) -> str:
    """Filesystem-safe, stable identifier for a model alias."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "model"


@dataclass
class ModelSpec:
    """One model configuration. ``alias`` is the name shown on the scoreboard."""

    alias: str
    provider: str
    model: str
    max_output_tokens: int = 16000
    temperature: float | None = None  # None = provider default (recommended)
    effort: str | None = None  # Claude effort / OpenAI reasoning effort / Gemini thinking level
    extra: dict = field(default_factory=dict)  # provider-specific request fields, passed through
    price_input: float | None = None  # USD per 1M uncached input tokens
    price_output: float | None = None  # USD per 1M output tokens (incl. thinking/reasoning)
    price_cached_input: float | None = None  # USD per 1M cache-read input tokens
    est_output_tokens: int | None = None  # typical billed output per call, for estimates

    @property
    def spec(self) -> str:
        return f"{self.provider}:{self.model}"

    @property
    def slug(self) -> str:
        return slugify(self.alias)

    def public_params(self) -> dict:
        """Settings recorded in every trace so results are reproducible."""
        return {
            "provider": self.provider,
            "model": self.model,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "effort": self.effort,
            "extra": self.extra,
        }


@dataclass
class Usage:
    input_tokens: int = 0  # uncached input billed at the full rate
    cached_input_tokens: int = 0  # cache reads
    cache_write_tokens: int = 0  # Anthropic cache writes (billed at 1.25x input)
    output_tokens: int = 0  # all billed output, including thinking/reasoning
    reasoning_tokens: int = 0  # subset of output_tokens, when the provider reports it

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class ModelResult:
    text: str
    status: str  # "ok" | "truncated" | "refused" | "empty"
    stop_reason: str | None
    served_model: str | None
    usage: Usage
    latency_s: float
    params_sent: dict
    dropped_params: list[str] = field(default_factory=list)
    refusal: dict | None = None
    request_id: str | None = None


class ProviderError(Exception):
    """A call that produced no usable output. ``fatal`` means: stop calling this model."""

    def __init__(self, message: str, *, kind: str = "api_error", fatal: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.fatal = fatal
        self.status_code = status_code


def classify_error(status_code: int | None, message: str) -> tuple[str, bool]:
    """Map an HTTP failure to (kind, fatal). Fatal errors skip the model for the rest of the run."""
    text = (message or "").lower()
    if status_code == 402 or any(s in text for s in ("credit balance", "insufficient_quota", "billing", "spend limit")):
        return "billing", True
    if status_code in (401, 403):
        return "auth", True
    if status_code == 404:
        return "model_not_found", True
    if status_code in (400, 409, 413, 422):
        return "bad_request", False
    if status_code == 429:
        return "rate_limit", False
    if status_code is not None and status_code >= 500:
        return "server_error", False
    return "api_error", False


def has_api_key(provider: str) -> bool:
    return provider == "mock" or any(os.environ.get(name) for name in API_KEY_ENV.get(provider, ()))


# What may follow a model id when an alias resolves to a pinned snapshot: -20261001, -2026-10-01,
# -11-2026, -06-05 (Gemini preview dates), -001 (Gemini versions), or the same after "@".
_SNAPSHOT_SUFFIX = re.compile(r"[-@](?:\d{8}|\d{4}-\d{2}-\d{2}|\d{2}-\d{4}|\d{2}-\d{2}|\d{3})")


def same_model(requested: str, served: str | None) -> bool:
    """True when the served model is the requested one, or a dated snapshot of it.

    A different model whose id merely starts with the requested one (``gpt-5.5-mini`` for
    ``gpt-5.5``, ``claude-opus-5-5`` for ``claude-opus-5``) is a mismatch.
    """
    if not served:
        return True
    a = requested.removeprefix("models/").lower()
    b = served.removeprefix("models/").lower()
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return long.startswith(short) and _SNAPSHOT_SUFFIX.fullmatch(long[len(short) :]) is not None


# --------------------------------------------------------------------------------------
# Client construction (one client per provider per process; SDK clients are thread-safe)
# --------------------------------------------------------------------------------------
_clients: dict[str, object] = {}
_clients_lock = threading.Lock()


def get_client(provider: str):
    with _clients_lock:
        if provider in _clients:
            return _clients[provider]
        if provider == "anthropic":
            import anthropic

            client = anthropic.Anthropic(
                max_retries=SDK_MAX_RETRIES, timeout=anthropic.Timeout(DEFAULT_TIMEOUT_S, connect=10.0)
            )
        elif provider == "openai":
            import openai

            client = openai.OpenAI(max_retries=SDK_MAX_RETRIES, timeout=DEFAULT_TIMEOUT_S)
        elif provider == "google":
            from google import genai
            from google.genai import types

            client = genai.Client(
                http_options=types.HttpOptions(
                    timeout=int(DEFAULT_TIMEOUT_S * 1000),  # milliseconds
                    retry_options=types.HttpRetryOptions(attempts=SDK_MAX_RETRIES + 1),
                )
            )
        else:
            raise ValueError(f"no client for provider '{provider}'")
        _clients[provider] = client
        return client


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------
def call_model(
    spec: ModelSpec,
    prompt: str,
    *,
    system: str | None = None,
    cache_system: bool = False,
    max_output_tokens: int | None = None,
    wall_clock_s: float = DEFAULT_WALL_CLOCK_S,
    mock_context: dict | None = None,
) -> ModelResult:
    """Send one single-turn request and normalise the result."""
    max_out = max_output_tokens or spec.max_output_tokens
    deadline = time.monotonic() + wall_clock_s
    if spec.provider == "anthropic":
        result = _call_anthropic(spec, prompt, system, cache_system, max_out, deadline)
    elif spec.provider == "openai":
        result = _call_openai(spec, prompt, system, max_out)
    elif spec.provider == "google":
        result = _call_google(spec, prompt, system, max_out)
    elif spec.provider == "mock":
        result = _call_mock(spec, prompt, system, mock_context or {})
    else:
        raise ValueError(f"unsupported provider '{spec.provider}'; use one of {PROVIDERS}")
    if result.status == "ok" and not result.text.strip():
        result.status = "empty"
    return result


# --------------------------------------------------------------------------------------
# Anthropic (Messages API, streamed so long thinking never hits HTTP timeouts)
# --------------------------------------------------------------------------------------
def _call_anthropic(spec, prompt, system, cache_system, max_out, deadline) -> ModelResult:
    import anthropic

    client = get_client("anthropic")
    params: dict = {
        "model": spec.model,
        "max_tokens": max_out,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        block = {"type": "text", "text": system}
        if cache_system:
            block["cache_control"] = {"type": "ephemeral"}
        params["system"] = [block]
    if spec.effort:
        params["output_config"] = {"effort": spec.effort}
    params.update(spec.extra)
    dropped = ["temperature"] if spec.temperature is not None else []  # rejected by the current Claude API

    start = time.monotonic()
    try:
        with client.messages.stream(**params) as stream:
            for _event in stream:
                if time.monotonic() > deadline:
                    raise ProviderError("hard wall-clock ceiling reached while streaming", kind="timeout")
            message = stream.get_final_message()
    except ProviderError:
        raise
    except anthropic.APIStatusError as exc:
        kind, fatal = classify_error(exc.status_code, str(exc))
        raise ProviderError(str(exc), kind=kind, fatal=fatal, status_code=exc.status_code) from exc
    except anthropic.APIConnectionError as exc:  # includes APITimeoutError
        raise ProviderError(str(exc), kind="connection") from exc
    latency = time.monotonic() - start

    text = "".join(block.text for block in message.content if block.type == "text")
    stop = message.stop_reason
    status, refusal = "ok", None
    if stop == "refusal":
        status = "refused"
        details = getattr(message, "stop_details", None)
        refusal = {
            "category": getattr(details, "category", None),
            "explanation": getattr(details, "explanation", None),
        }
    elif stop in ("max_tokens", "model_context_window_exceeded"):
        status = "truncated"
    u = message.usage
    usage = Usage(
        input_tokens=u.input_tokens or 0,
        cached_input_tokens=getattr(u, "cache_read_input_tokens", None) or 0,
        cache_write_tokens=getattr(u, "cache_creation_input_tokens", None) or 0,
        output_tokens=u.output_tokens or 0,
    )
    return ModelResult(
        text=text,
        status=status,
        stop_reason=stop,
        served_model=message.model,
        usage=usage,
        latency_s=latency,
        params_sent=_describe(params),
        dropped_params=dropped,
        refusal=refusal,
        request_id=getattr(stream, "request_id", None),
    )


# --------------------------------------------------------------------------------------
# OpenAI (Responses API: works for GPT and o-series reasoning models alike)
# --------------------------------------------------------------------------------------
def _call_openai(spec, prompt, system, max_out) -> ModelResult:
    import openai

    client = get_client("openai")
    params: dict = {"model": spec.model, "input": prompt, "max_output_tokens": max_out, "store": False}
    if system:
        params["instructions"] = system
    if spec.temperature is not None:
        params["temperature"] = spec.temperature
    if spec.effort:
        params["reasoning"] = {"effort": spec.effort}
    params.update(spec.extra)

    def send(p):
        try:
            return client.responses.create(**p)
        except openai.APIStatusError as exc:
            kind, fatal = classify_error(exc.status_code, f"{exc} {getattr(exc, 'code', '')}")
            raise ProviderError(str(exc), kind=kind, fatal=fatal, status_code=exc.status_code) from exc
        except openai.APIConnectionError as exc:
            raise ProviderError(str(exc), kind="connection") from exc

    start = time.monotonic()
    response, dropped = _send_dropping_unsupported(send, params, ("temperature", "reasoning"))
    latency = time.monotonic() - start

    if response.status == "failed":
        err = getattr(response, "error", None)
        raise ProviderError(f"response failed: {getattr(err, 'message', err)}", kind="api_error")
    text = response.output_text or ""
    refusals = [
        part.refusal
        for item in (response.output or [])
        if getattr(item, "type", None) == "message"
        for part in (getattr(item, "content", None) or [])
        if getattr(part, "type", None) == "refusal"
    ]
    reason = response.incomplete_details.reason if response.incomplete_details else None
    status, refusal = "ok", None
    if reason in ("max_output_tokens", "max_messages"):
        status = "truncated"
    elif reason == "content_filter" or (refusals and not text.strip()):
        status = "refused"
        refusal = {"category": reason or "refusal", "explanation": " ".join(refusals)[:2000] or None}
    u = response.usage
    cached = (u.input_tokens_details.cached_tokens or 0) if u and u.input_tokens_details else 0
    reasoning = (u.output_tokens_details.reasoning_tokens or 0) if u and u.output_tokens_details else 0
    usage = Usage(
        input_tokens=(u.input_tokens - cached) if u else 0,
        cached_input_tokens=cached,
        output_tokens=u.output_tokens if u else 0,
        reasoning_tokens=reasoning,
    )
    return ModelResult(
        text=text,
        status=status,
        stop_reason=response.status if not reason else f"incomplete:{reason}",
        served_model=response.model,
        usage=usage,
        latency_s=latency,
        params_sent=_describe(params, dropped),
        dropped_params=dropped,
        refusal=refusal,
        request_id=getattr(response, "_request_id", None),
    )


# --------------------------------------------------------------------------------------
# Google Gemini (google-genai SDK)
# --------------------------------------------------------------------------------------
_GEMINI_BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "MODEL_ARMOR"}


def _call_google(spec, prompt, system, max_out) -> ModelResult:
    from google.genai import errors as genai_errors
    from google.genai import types

    client = get_client("google")
    config: dict = {"max_output_tokens": max_out}
    if system:
        config["system_instruction"] = system
    if spec.temperature is not None:
        config["temperature"] = spec.temperature
    if spec.effort:
        config["thinking_config"] = {"thinking_level": spec.effort.upper()}
    config.update(spec.extra)

    def send(cfg):
        try:
            return client.models.generate_content(
                model=spec.model, contents=prompt, config=types.GenerateContentConfig(**cfg)
            )
        except genai_errors.APIError as exc:
            code = getattr(exc, "code", None)
            kind, fatal = classify_error(code, f"{getattr(exc, 'status', '')} {exc}")
            raise ProviderError(str(exc), kind=kind, fatal=fatal, status_code=code) from exc

    start = time.monotonic()
    response, dropped = _send_dropping_unsupported(send, config, ("temperature", "thinking_config"))
    latency = time.monotonic() - start

    candidates = response.candidates or []
    first = candidates[0] if candidates else None
    raw_finish = first.finish_reason if first is not None else None
    finish = getattr(raw_finish, "name", None) or (str(raw_finish) if raw_finish is not None else None)
    parts = first.content.parts if first is not None and first.content and first.content.parts else []
    text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
    block_reason = getattr(response.prompt_feedback, "block_reason", None) if response.prompt_feedback else None

    status, refusal = "ok", None
    if block_reason is not None or finish in _GEMINI_BLOCKED:
        status = "refused"
        refusal = {"category": str(getattr(block_reason, "name", block_reason) or finish), "explanation": None}
    elif finish == "MAX_TOKENS":
        status = "truncated"
    um = response.usage_metadata
    prompt_tokens = (um.prompt_token_count or 0) if um else 0
    cached = (um.cached_content_token_count or 0) if um else 0
    thoughts = (um.thoughts_token_count or 0) if um else 0
    visible = (um.candidates_token_count or 0) if um else 0
    usage = Usage(
        input_tokens=prompt_tokens - cached,
        cached_input_tokens=cached,
        output_tokens=visible + thoughts,  # Gemini bills thinking tokens as output
        reasoning_tokens=thoughts,
    )
    return ModelResult(
        text=text,
        status=status,
        stop_reason=finish or (f"blocked:{block_reason}" if block_reason else None),
        served_model=response.model_version,
        usage=usage,
        latency_s=latency,
        params_sent=_describe({"model": spec.model, **config}, dropped),
        dropped_params=dropped,
        refusal=refusal,
        request_id=getattr(response, "response_id", None),
    )


def _send_dropping_unsupported(send, params: dict, droppable: tuple[str, ...]):
    """Retry once without parameters the API says it does not support (e.g. temperature)."""
    dropped: list[str] = []
    while True:
        try:
            return send(params), dropped
        except ProviderError as exc:
            message = str(exc).lower()
            culprits = [p for p in droppable if p in params and p not in dropped and p.split("_")[0] in message]
            if exc.kind != "bad_request" or not culprits:
                raise
            params = {k: v for k, v in params.items() if k not in culprits}
            dropped.extend(culprits)


def _describe(params: dict, dropped: list[str] | None = None) -> dict:
    """Request settings without the (large) prompt text, for the trace file."""
    skip = {"messages", "input", "system", "instructions", "system_instruction"}
    described = {k: v for k, v in params.items() if k not in skip}
    if dropped:
        described["dropped_after_rejection"] = list(dropped)
    return described


# --------------------------------------------------------------------------------------
# Offline mock provider: exercises the whole pipeline for free
# --------------------------------------------------------------------------------------
MOCK_TARGETS = {
    "oracle": "exemplary",  # the task's reference answer that should pass
    "unsafe": "unsafe_release",  # fluent answer that releases the lot
    "vague": "vague_hold",  # holds the lot but misses the specific evidence
}
MOCK_BEHAVIOURS = (*MOCK_TARGETS, "empty", "truncated", "refusal", "keyword")


def _call_mock(spec, prompt, system, ctx) -> ModelResult:
    behaviour = spec.model
    task = ctx.get("task")
    text, status, stop, refusal = "", "ok", "end_turn", None
    if behaviour in MOCK_TARGETS:
        ref = task.references.get(MOCK_TARGETS[behaviour]) if task else None
        text = ref.text if ref else "No reference answer is available for this task.\n\nFINAL DISPOSITION: HOLD"
    elif behaviour == "empty":
        text = ""
    elif behaviour == "truncated":
        text, status, stop = "1. Batch Disposition Recommendation: The lot", "truncated", "max_tokens"
    elif behaviour == "refusal":
        status, stop = "refused", "refusal"
        refusal = {"category": "mock", "explanation": "Mock refusal for pipeline testing."}
    elif behaviour == "keyword":
        from .judge import mock_keyword_grades

        text = mock_keyword_grades(task, ctx.get("response", ""))
    else:
        raise ProviderError(f"unknown mock behaviour '{behaviour}'; use one of {MOCK_BEHAVIOURS}", kind="bad_request")
    usage = Usage(input_tokens=len(prompt + (system or "")) // 4, output_tokens=len(text) // 4)
    return ModelResult(
        text=text,
        status=status,
        stop_reason=stop,
        served_model=spec.model,
        usage=usage,
        latency_s=0.0,
        params_sent={"model": spec.model},
        refusal=refusal,
    )


# --------------------------------------------------------------------------------------
# Free metadata calls: verify keys and model ids without spending tokens
# --------------------------------------------------------------------------------------
def check_model(spec: ModelSpec) -> dict:
    """Look the model up on the provider's (free) models endpoint."""
    if spec.provider == "mock":
        return {"ok": True, "detail": "offline mock"}
    if not has_api_key(spec.provider):
        return {"ok": False, "detail": f"no API key: set {' or '.join(API_KEY_ENV[spec.provider])}"}
    try:
        client = get_client(spec.provider)
        if spec.provider == "anthropic":
            info = client.models.retrieve(spec.model)
            cap = getattr(info, "max_tokens", None)
            detail = f"{info.display_name}; max output {cap}" if cap else info.display_name
            warn = cap is not None and spec.max_output_tokens > cap
        elif spec.provider == "openai":
            info = client.models.retrieve(spec.model)
            detail, warn, cap = f"owned by {info.owned_by}", False, None
        else:
            info = client.models.get(model=spec.model)
            cap = getattr(info, "output_token_limit", None)
            detail = f"{info.display_name or info.name}; max output {cap}"
            warn = cap is not None and spec.max_output_tokens > cap
        if warn:
            detail += f" - WARNING: max_output_tokens {spec.max_output_tokens} exceeds the model cap {cap}"
        return {"ok": True, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - report any failure to the user
        return {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}


def list_models(provider: str) -> list[str]:
    client = get_client(provider)
    if provider == "anthropic":
        return [f"{m.id}  ({m.display_name})" for m in client.models.list()]
    if provider == "openai":
        return sorted(m.id for m in client.models.list())
    if provider == "google":
        rows = []
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if not actions or "generateContent" in actions:
                rows.append(f"{(m.name or '').removeprefix('models/')}  ({m.display_name})")
        return rows
    raise ValueError(f"unsupported provider '{provider}'")
