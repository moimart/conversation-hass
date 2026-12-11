"""The models the Hermes agent talks to, served by PAL.

Hermes (hermes_agent.py) has ONE OpenAI-compatible provider: this endpoint.
PAL picks the model per turn by name, and this proxy forwards the request:

    pal-local         → local vLLM, thinking off (fast voice answers)
    pal-local-think   → local vLLM, the model's own thinking default
    pal-cloud         → the cloud model chosen in HA's "Cloud Model" select
    cloud:<provider>/<model-id>
                      → that cloud model (provider from cloud_providers.json)

So cloud API keys stay in PAL's hot-reloaded cloud_providers.json (Hermes holds
none), the HA select keeps choosing the cloud model, and a request body passes
through untouched apart from the model name and a few per-backend fields.
Streaming (SSE) is passed through as bytes.

Auth: Bearer HERMES_API_KEY (the same shared secret PAL uses to call Hermes).
Unset → the endpoint is off (503).

    GET  /api/agent-llm/v1/models
    POST /api/agent-llm/v1/chat/completions
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

log = logging.getLogger("hal.agent_llm")
router = APIRouter()

LOCAL = "pal-local"
LOCAL_THINK = "pal-local-think"
CLOUD = "pal-cloud"
CLOUD_PREFIX = "cloud:"
MODELS = (LOCAL, LOCAL_THINK, CLOUD)

# Fields only vLLM understands; dropped before a request goes to a cloud API.
_VLLM_ONLY = ("chat_template_kwargs", "top_k", "min_p", "repetition_penalty",
              "skip_special_tokens", "include_stop_str_in_output")

_http: httpx.AsyncClient | None = None


@dataclass
class Call:
    """One model call made through this proxy (for PAL's per-turn metrics)."""
    label: str
    start: float          # time.monotonic()
    end: float
    ttft_s: float         # time to the first streamed bytes (≈ prompt processing)
    prompt_n: int
    gen_n: int


CALLS: deque[Call] = deque(maxlen=256)


def calls_between(t0: float, t1: float) -> list[Call]:
    """The calls that started and ended within [t0, t1] — one Hermes turn."""
    return [c for c in CALLS if c.start >= t0 and c.end <= t1]


def summarize(calls: list[Call], elapsed_s: float, prev_prompt_n: int = 0) -> dict:
    """Per-turn metrics from a Hermes turn's model calls: rounds, model time,
    tool time (the rest of the turn), tokens and speeds.

    Prompt speed: vLLM's prefix cache already holds everything up to the
    previous call's prompt, so only the growth since then (the new history /
    tool results) is processed, in the time to the first streamed bytes.
    `prev_prompt_n` = the last prompt of the previous turn (0 = unknown, and
    then the turn's first call is skipped)."""
    llm_s = sum(c.end - c.start for c in calls)
    streamed = [c for c in calls if c.ttft_s > 0]
    gen_s = sum(c.end - c.start - c.ttft_s for c in streamed if c.gen_n)
    gen_n = sum(c.gen_n for c in streamed if c.gen_n)
    new_n, ttft_s, prev = 0, 0.0, prev_prompt_n
    for c in calls:
        if c.ttft_s > 0 and prev and c.prompt_n > prev:
            new_n += c.prompt_n - prev
            ttft_s += c.ttft_s
        prev = c.prompt_n or prev
    return {
        "rounds": len(calls),
        "llm_total_s": llm_s,
        "tools_total_s": max(0.0, elapsed_s - llm_s) if calls else 0.0,
        "gen_n": sum(c.gen_n for c in calls),
        "gen_tps": gen_n / gen_s if gen_s > 0 else 0.0,
        "prompt_tps": new_n / ttft_s if ttft_s > 0 else 0.0,
        "last_prompt_n": calls[-1].prompt_n if calls else 0,
    }


def _usage(obj) -> tuple[int, int]:
    u = (obj or {}).get("usage") or {}
    return int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


def stream_usage(tail: bytes) -> tuple[int, int]:
    """(prompt, completion) tokens from the last SSE event that carries usage."""
    for line in reversed(tail.split(b"\n")):
        line = line.strip()
        if not line.startswith(b"data:") or b'"usage"' not in line:
            continue
        try:
            n = _usage(json.loads(line[5:]))
        except Exception:
            continue
        if any(n):
            return n
    return 0, 0


_ctx_cache: tuple[float, int] | None = None


def api_key() -> str:
    return os.environ.get("HERMES_API_KEY", "").strip()


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0))
    return _http


def _vllm_url() -> str:
    return os.environ.get("VLLM_URL", "http://host.docker.internal:8000").rstrip("/")


def _vllm_model(state) -> str:
    conv = getattr(state, "conversation", None)
    v = getattr(conv, "vllm", None) if conv is not None else None
    return (getattr(v, "model", "") or os.environ.get("VLLM_SERVED_NAME", "")
            or "qwen4-35b-a3b")


def authorized(request: Request) -> bool:
    key = api_key()
    if not key:
        return False
    got = request.headers.get("authorization", "")
    if got.lower().startswith("bearer "):
        got = got[7:].strip()
    return hmac.compare_digest(got.encode(), key.encode())


# --- pure request shaping (unit-tested) ---------------------------------------

def resolve(model: str, cloud_model: str) -> tuple[str, str]:
    """("vllm", "") / ("vllm-think", "") / ("cloud", "provider/model-id") for a
    requested model name. Raises ValueError for an unknown name or a cloud
    request with no cloud model chosen."""
    m = (model or "").strip()
    if m in (LOCAL, ""):
        return "vllm", ""
    if m == LOCAL_THINK:
        return "vllm-think", ""
    if m == CLOUD:
        if not cloud_model:
            raise ValueError("no cloud model is chosen (HA \"Cloud Model\")")
        return "cloud", cloud_model
    if m.startswith(CLOUD_PREFIX):
        target = m[len(CLOUD_PREFIX):]
        if "/" not in target:
            raise ValueError("cloud model must be cloud:<provider>/<model-id>")
        return "cloud", target
    raise ValueError(f"unknown model {m!r} (use {', '.join(MODELS)} or cloud:<provider>/<model>)")


def shape_vllm(body: dict, served: str, *, think: bool) -> dict:
    out = dict(body)
    out["model"] = served
    if not think:
        # Voice turns: no hidden chain of thought (latency). Hermes may send
        # its own reasoning_effort; for pal-local it is overridden on purpose.
        out["reasoning_effort"] = "none"
        out["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}),
                                       "enable_thinking": False}
        out.setdefault("top_p", 0.8)
        out.setdefault("top_k", 20)
    return out


def shape_cloud(body: dict, model_id: str) -> dict:
    out = {k: v for k, v in body.items() if k not in _VLLM_ONLY}
    out["model"] = model_id
    return out


def conservative(body: dict) -> dict:
    """The retry shape for providers that reject legacy params (gpt-5 /
    o-series: max_completion_tokens, default temperature only)."""
    out = dict(body)
    out.pop("temperature", None)
    out.pop("top_p", None)
    out.pop("presence_penalty", None)
    out.pop("frequency_penalty", None)
    if "max_tokens" in out:
        out["max_completion_tokens"] = out.pop("max_tokens")
    return out


# --- routes ------------------------------------------------------------------

def _err(status: int, message: str, kind: str = "invalid_request_error") -> Response:
    return JSONResponse({"error": {"message": message, "type": kind}}, status_code=status)


async def _local_context(state) -> int:
    """vLLM's max_model_len (cached 60 s), 0 when unknown."""
    global _ctx_cache
    now = time.monotonic()
    if _ctx_cache and now - _ctx_cache[0] < 60:
        return _ctx_cache[1]
    ctx = 0
    try:
        r = await _client().get(f"{_vllm_url()}/v1/models", timeout=3.0)
        for m in r.json().get("data", []):
            ctx = int(m.get("max_model_len") or 0) or ctx
    except Exception:
        pass
    _ctx_cache = (now, ctx)
    return ctx


@router.get("/api/agent-llm/v1/models")
async def models(request: Request):
    if not api_key():
        return _err(503, "agent LLM endpoint is off (HERMES_API_KEY unset)", "server_error")
    if not authorized(request):
        return _err(401, "unauthorized", "authentication_error")
    from .main import _get_state
    state = _get_state(request.app)
    ctx = await _local_context(state)
    data = []
    for mid in MODELS:
        entry = {"id": mid, "object": "model", "owned_by": "pal"}
        if mid != CLOUD and ctx:
            entry["max_model_len"] = ctx
            entry["context_length"] = ctx
        data.append(entry)
    return {"object": "list", "data": data}


@router.post("/api/agent-llm/v1/chat/completions")
async def chat_completions(request: Request):
    if not api_key():
        return _err(503, "agent LLM endpoint is off (HERMES_API_KEY unset)", "server_error")
    if not authorized(request):
        return _err(401, "unauthorized", "authentication_error")
    from .main import _get_state
    state = _get_state(request.app)
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except Exception:
        return _err(400, "body must be a JSON object")
    names = [((t.get("function") or {}).get("name") or "") for t in (body.get("tools") or [])
             if isinstance(t, dict)]
    log.info(f"[agent-llm] {len(names)} tools offered "
             f"(browser_*: {sum('browser_' in n for n in names)}, first: {names[:3]})")
    try:
        kind, target = resolve(str(body.get("model", "")), getattr(state, "cloud_llm_model", "") or "")
    except ValueError as e:
        return _err(400, str(e))

    if kind.startswith("vllm"):
        url = f"{_vllm_url()}/v1/chat/completions"
        payload = shape_vllm(body, _vllm_model(state), think=(kind == "vllm-think"))
        headers = {}
        retry = None
        label = f"vllm:{payload['model']}"
        if payload.get("stream"):
            # Token counts for PAL's metrics (one extra final SSE event).
            payload["stream_options"] = {**(payload.get("stream_options") or {}),
                                         "include_usage": True}
    else:
        from .round_cloud import _client as cloud_client
        client = cloud_client(state)
        provider_name, _, model_id = target.partition("/")
        p = client.registry.get(provider_name) if client is not None else None
        if p is None:
            return _err(400, f"cloud provider {provider_name!r} is not configured")
        from .cloud_llm import _auth_headers
        url = f"{p.base_url}/chat/completions"
        payload = shape_cloud(body, model_id)
        headers = _auth_headers(p)
        retry = conservative(payload)
        label = f"cloud:{target}"

    stream = bool(payload.get("stream"))
    t0 = time.monotonic()
    http = _client()
    try:
        resp = await http.send(http.build_request("POST", url, json=payload, headers=headers),
                               stream=True)
        if resp.status_code == 400 and retry is not None:
            detail = (await resp.aread())[:200].decode(errors="replace")
            await resp.aclose()
            log.info(f"[agent-llm] 400 from {label} ({detail!r}) — retrying with conservative params")
            resp = await http.send(http.build_request("POST", url, json=retry, headers=headers),
                                   stream=True)
    except httpx.HTTPError as e:
        log.warning(f"[agent-llm] {label} unreachable: {type(e).__name__}")
        return _err(502, f"{label} unreachable: {type(e).__name__}", "server_error")

    if not stream or resp.status_code >= 400:
        data = await resp.aread()
        await resp.aclose()
        t1 = time.monotonic()
        if resp.status_code < 400:
            try:
                p_n, g_n = _usage(json.loads(data))
            except Exception:
                p_n, g_n = 0, 0
            CALLS.append(Call(label, t0, t1, 0.0, p_n, g_n))
        log.info(f"[agent-llm] {label} → {resp.status_code} in {t1 - t0:.2f}s"
                 f"{_usage_note(data)}")
        return Response(data, status_code=resp.status_code,
                        media_type=resp.headers.get("content-type", "application/json"))

    async def relay():
        ttft = 0.0
        tail = b""
        try:
            async for chunk in resp.aiter_raw():
                if not ttft:
                    ttft = time.monotonic() - t0
                tail = (tail + chunk)[-8192:]
                yield chunk
        finally:
            await resp.aclose()
            t1 = time.monotonic()
            p_n, g_n = stream_usage(tail)
            CALLS.append(Call(label, t0, t1, ttft, p_n, g_n))
            log.info(f"[agent-llm] {label} stream done in {t1 - t0:.2f}s "
                     f"(first bytes {ttft:.2f}s, {p_n} in / {g_n} out)")

    return StreamingResponse(relay(), status_code=resp.status_code,
                             media_type=resp.headers.get("content-type", "text/event-stream"))


def _usage_note(data: bytes) -> str:
    try:
        u = json.loads(data).get("usage") or {}
        return f" ({u.get('prompt_tokens', '?')} in / {u.get('completion_tokens', '?')} out)"
    except Exception:
        return ""
