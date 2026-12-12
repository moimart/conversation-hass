"""Bucket list routes (bucket_list.py).

Apps / hub (Bearer pairing token, LAN-open like /api/notes; a token without
the `bucket` permission — watches — gets 403):
  GET    /api/bucket                 {items, categories, organized_at, summary}
  POST   /api/bucket                 {text} → the item (201)
  PATCH  /api/bucket/{id}            {title?, status?, category?, details?, priority?}
  DELETE /api/bucket/{id}            204 / 404
  POST   /api/bucket/organize        tidy it up now (once a minute) → {report, ...list}

Web chat (its session cookie, same-origin):
  GET/POST /webchat/api/bucket, PATCH/DELETE /webchat/api/bucket/{id}
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

log = logging.getLogger("hal.bucket")
router = APIRouter()

_ID = re.compile(r"^b[0-9a-f]{8}$")


def _state(request: Request):
    from .main import _get_state
    return _get_state(request.app)


def _denied(state, request: Request) -> Response | None:
    from .pairing import extract_bearer, require_token_enabled
    from .routes_http import _scope_forbids
    if _scope_forbids(state, request, "bucket"):
        return Response(status_code=403)
    if require_token_enabled():
        token = extract_bearer(request)
        if not (token and state.pairing and state.pairing.is_valid_token(token)):
            return Response(status_code=401)
    if state.bucket is None:
        return JSONResponse({"error": "the bucket list isn't ready"}, status_code=503)
    return None


def _who(state, request: Request) -> str:
    from .pairing import extract_bearer
    token = extract_bearer(request)
    name = state.pairing.device_name(token) if (token and state.pairing) else None
    return name or "Home network"


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:
        return {}
    return b if isinstance(b, dict) else {}


def _fields(body: dict) -> dict:
    out = {k: body[k] for k in ("title", "category", "details", "status") if k in body}
    if "priority" in body:
        out["priority"] = body["priority"] if body["priority"] in (1, 2, 3) else None
    return out


# ---- shared handlers ------------------------------------------------------------------

async def _list(state):
    return JSONResponse(state.bucket.snapshot())


async def _add(state, request: Request, who: str):
    body = await _body(request)
    try:
        item = await state.bucket.add(str(body.get("text") or ""), added_by=who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(item, status_code=201)


async def _patch(state, request: Request, item_id: str):
    if not _ID.match(item_id):
        return Response(status_code=404)
    item = await state.bucket.update(item_id, **_fields(await _body(request)))
    return JSONResponse(item) if item else Response(status_code=404)


async def _delete(state, item_id: str):
    if not _ID.match(item_id):
        return Response(status_code=404)
    return Response(status_code=204 if await state.bucket.remove(item_id) else 404)


# ---- apps / hub -------------------------------------------------------------------------

@router.get("/api/bucket")
async def get_bucket(request: Request):
    state = _state(request)
    return _denied(state, request) or await _list(state)


@router.post("/api/bucket")
async def post_bucket(request: Request):
    state = _state(request)
    return _denied(state, request) or await _add(state, request, _who(state, request))


@router.patch("/api/bucket/{item_id}")
async def patch_bucket(item_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _patch(state, request, item_id)


@router.delete("/api/bucket/{item_id}")
async def delete_bucket(item_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _delete(state, item_id)


@router.post("/api/bucket/organize")
async def organize_bucket(request: Request):
    state = _state(request)
    denied = _denied(state, request)
    if denied:
        return denied
    return await organize_now(state)


async def organize_now(state):
    from .bucket_list import model_caller
    if not state.bucket_gate.allow():
        return JSONResponse({"error": "It was just tidied. Try again in a minute."}, status_code=429)
    try:
        report = await state.bucket.organize(model_caller(state))
    except Exception as e:
        log.warning(f"[bucket] organize failed: {e}")
        return JSONResponse({"error": "Couldn't tidy it up right now. Try again later."}, status_code=503)
    return JSONResponse({"report": report, **state.bucket.snapshot()})


# ---- web chat -----------------------------------------------------------------------------

def _chat(request: Request, write: bool):
    from .routes_webchat import _same_origin, _session
    state = _state(request)
    if _session(request, state) is None:
        return state, JSONResponse({"error": "signed out"}, status_code=401)
    if write and not _same_origin(request):
        return state, JSONResponse({"error": "forbidden"}, status_code=403)
    if state.bucket is None:
        return state, JSONResponse({"error": "the bucket list isn't ready"}, status_code=503)
    return state, None


@router.get("/webchat/api/bucket")
async def chat_get_bucket(request: Request):
    state, err = _chat(request, False)
    return err or await _list(state)


@router.post("/webchat/api/bucket")
async def chat_post_bucket(request: Request):
    state, err = _chat(request, True)
    return err or await _add(state, request, "Web chat")


@router.patch("/webchat/api/bucket/{item_id}")
async def chat_patch_bucket(item_id: str, request: Request):
    state, err = _chat(request, True)
    return err or await _patch(state, request, item_id)


@router.delete("/webchat/api/bucket/{item_id}")
async def chat_delete_bucket(item_id: str, request: Request):
    state, err = _chat(request, True)
    return err or await _delete(state, item_id)
