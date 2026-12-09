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
        log.info(f"[agent-llm] {label} → {resp.status_code} in {time.monotonic() - t0:.2f}s"
                 f"{_usage_note(data)}")
        return Response(data, status_code=resp.status_code,
                        media_type=resp.headers.get("content-type", "application/json"))

    async def relay():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            log.info(f"[agent-llm] {label} stream done in {time.monotonic() - t0:.2f}s")

    return StreamingResponse(relay(), status_code=resp.status_code,
                             media_type=resp.headers.get("content-type", "text/event-stream"))


def _usage_note(data: bytes) -> str:
    try:
        u = json.loads(data).get("usage") or {}
        return f" ({u.get('prompt_tokens', '?')} in / {u.get('completion_tokens', '?')} out)"
    except Exception:
        return ""
