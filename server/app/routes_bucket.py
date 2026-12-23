"""Bucket list routes (bucket_list.py).

Apps / hub (Bearer pairing token, LAN-open like /api/notes; a token without
the `bucket` permission — watches — gets 403):
  GET    /api/bucket                 {items, categories, organized_at, summary}
  POST   /api/bucket                 {text} → the item (201)
  PATCH  /api/bucket/{id}            {title?, status?, category?, details?, priority?}
  DELETE /api/bucket/{id}            204 / 404
  POST   /api/bucket/organize        tidy it up now (once a minute) → {report, ...list}
  POST   /api/bucket                 also {url} (or a link inside text) and {media: n}
                                     (photos/videos follow, so text may be empty)
  POST   /api/bucket/{id}/media      raw photo/video body (Content-Type image/* | video/*)
                                     → 202 {item}; videos finish in the background
  DELETE /api/bucket/{id}/media/{aid}
  GET    /api/bucket/media/{name}    the files (Bearer or ?token=, for <img>/<video>)

Web chat (its session cookie, same-origin):
  GET/POST /webchat/api/bucket, PATCH/DELETE /webchat/api/bucket/{id},
  GET /webchat/api/bucket/media/{name}, DELETE /webchat/api/bucket/{id}/media/{aid}
"""
from __future__ import annotations

import logging
import os
import re
import tempfile

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse

log = logging.getLogger("hal.bucket")
router = APIRouter()

_ID = re.compile(r"^b[0-9a-f]{8}$")
_AID = re.compile(r"^a[0-9a-f]{8}$")
MAX_MEDIA_PER_SHARE = 10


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


def _person(state, request: Request, chat: bool = False) -> str | None:
    """Whose view this is: the web chat session's person, or the requesting
    device's (people.py). None = the household."""
    if chat:
        from .routes_webchat import _session
        s = _session(request, state)
        return getattr(s, "person", None) or None
    from .people import person_for_request
    return person_for_request(state, request)


def _fields(body: dict) -> dict:
    out = {k: body[k] for k in ("title", "category", "details", "status") if k in body}
    if isinstance(body.get("private"), bool):
        out["private"] = body["private"]
    if "priority" in body:
        out["priority"] = body["priority"] if body["priority"] in (1, 2, 3) else None
    return out


# ---- shared handlers ------------------------------------------------------------------

async def _list(state, person):
    ppl = getattr(state, "people", None)
    me = {"person": person or "", "name": ppl.name(person) if (ppl is not None and person) else ""}
    return JSONResponse({**state.bucket.snapshot(person), "me": me})


async def _add(state, request: Request, who: str, person):
    from .bucket_media import attach_link
    from .link_preview import Blocked, check_url, find_url
    body = await _body(request)
    text = " ".join(str(body.get("text") or "").split())
    url = str(body.get("url") or "").strip() or find_url(text)
    if url and text.strip() == url:
        text = ""                                    # just a link: titled from its page
    try:
        media = max(0, min(MAX_MEDIA_PER_SHARE, int(body.get("media") or 0)))
    except (TypeError, ValueError):
        media = 0
    if url:
        try:
            check_url(url)
        except Blocked as e:
            return JSONResponse({"error": f"That link can't be added ({e})."}, status_code=400)
    try:
        item = await state.bucket.add(text, added_by=who, shared=bool(url or media),
                                      owner=person, private=body.get("private") is True)
        if url:
            await attach_link(state.bucket, item["id"], url)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(state.bucket.get(item["id"]) or item, status_code=201)


class _TooLarge(Exception):
    pass


async def _save_body(request: Request, folder: str, cap: int) -> str:
    """Stream the request body to a temp file (≤ cap) and return its path."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap:
        raise _TooLarge()
    os.makedirs(folder, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=folder, suffix=".in")
    size = 0
    try:
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > cap:
                    raise _TooLarge()
                f.write(chunk)
    except BaseException:
        os.remove(path)
        raise
    if size == 0:
        os.remove(path)
        raise ValueError("The upload was empty.")
    return path


async def _upload(state, request: Request, item_id: str, person):
    from .bucket_media import MAX_UPLOAD, attach_file
    if not _ID.match(item_id) or state.bucket.get(item_id, person) is None:
        return Response(status_code=404)
    mime = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    from urllib.parse import unquote
    filename = unquote(request.headers.get("x-filename") or request.query_params.get("name") or "")
    try:
        path = await _save_body(request, state.bucket.media_dir, MAX_UPLOAD)
    except _TooLarge:
        return JSONResponse({"error": "That file is too big (300 MB at most)."}, status_code=413)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        att = await attach_file(state.bucket, item_id, path, mime, filename)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if att is None:
        return Response(status_code=404)
    return JSONResponse({"attachment": att, "item": state.bucket.get(item_id)}, status_code=202)


async def _detach(state, item_id: str, att_id: str, person):
    if not (_ID.match(item_id) and _AID.match(att_id)) or state.bucket.get(item_id, person) is None:
        return Response(status_code=404)
    return Response(status_code=204 if await state.bucket.remove_attachment(item_id, att_id) else 404)


def _media(state, name: str, person):
    from .people import visible
    path = state.bucket.media_path(name)
    item = state.bucket.item_with_media(name) if path else None
    if path is None or (item is not None and not visible(item, person)):
        return Response(status_code=404)
    if name.endswith(".dat"):
        # Any other file: always a download, never rendered in PAL's origin.
        from urllib.parse import quote
        att = state.bucket.attachment_with_media(name) or {}
        shown = att.get("name") or "file"
        return FileResponse(path, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(shown)}",
            "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=604800, immutable"})
    return FileResponse(path, media_type="video/mp4" if name.endswith(".mp4") else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=604800, immutable",
                                 "X-Content-Type-Options": "nosniff"})


async def _patch(state, request: Request, item_id: str, person):
    if not _ID.match(item_id):
        return Response(status_code=404)
    try:
        item = await state.bucket.update(item_id, person=person, **_fields(await _body(request)))
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, status_code=403)
    return JSONResponse(item) if item else Response(status_code=404)


async def _delete(state, item_id: str, person):
    if not _ID.match(item_id):
        return Response(status_code=404)
    return Response(status_code=204 if await state.bucket.remove(item_id, person=person) else 404)


# ---- apps / hub -------------------------------------------------------------------------

@router.get("/api/bucket")
async def get_bucket(request: Request):
    state = _state(request)
    return _denied(state, request) or await _list(state, _person(state, request))


@router.post("/api/bucket")
async def post_bucket(request: Request):
    state = _state(request)
    return _denied(state, request) or await _add(state, request, _who(state, request),
                                                 _person(state, request))


@router.patch("/api/bucket/{item_id}")
async def patch_bucket(item_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _patch(state, request, item_id, _person(state, request))


@router.delete("/api/bucket/{item_id}")
async def delete_bucket(item_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _delete(state, item_id, _person(state, request))


@router.post("/api/bucket/{item_id}/media")
async def upload_bucket_media(item_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _upload(state, request, item_id, _person(state, request))


@router.delete("/api/bucket/{item_id}/media/{att_id}")
async def delete_bucket_media(item_id: str, att_id: str, request: Request):
    state = _state(request)
    return _denied(state, request) or await _detach(state, item_id, att_id, _person(state, request))


@router.get("/api/bucket/media/{name}")
async def get_bucket_media(name: str, request: Request):
    """<img>/<video> can't send headers, so ?token= works here too."""
    from .pairing import extract_bearer, require_token_enabled
    state = _state(request)
    token = extract_bearer(request) or (request.query_params.get("token") or "").strip() or None
    pairing = state.pairing
    if token and pairing and pairing.is_valid_token(token) and not pairing.scope_allows(token, "bucket"):
        return Response(status_code=403)
    if require_token_enabled() and not (token and pairing and pairing.is_valid_token(token)):
        return Response(status_code=401)
    if state.bucket is None:
        return Response(status_code=503)
    return _media(state, name, _person(state, request))


@router.post("/api/bucket/organize")
async def organize_bucket(request: Request):
    state = _state(request)
    denied = _denied(state, request)
    if denied:
        return denied
    return await organize_now(state, _person(state, request))


async def organize_now(state, person=None):
    from .bucket_list import model_caller
    if not state.bucket_gate.allow():
        return JSONResponse({"error": "It was just tidied. Try again in a minute."}, status_code=429)
    try:
        report = await state.bucket.organize(model_caller(state))
    except Exception as e:
        log.warning(f"[bucket] organize failed: {e}")
        return JSONResponse({"error": "Couldn't tidy it up right now. Try again later."}, status_code=503)
    return JSONResponse({"report": report, **state.bucket.snapshot(person)})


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
    return err or await _list(state, _person(state, request, True))


@router.post("/webchat/api/bucket")
async def chat_post_bucket(request: Request):
    state, err = _chat(request, True)
    return err or await _add(state, request, "Web chat", _person(state, request, True))


@router.patch("/webchat/api/bucket/{item_id}")
async def chat_patch_bucket(item_id: str, request: Request):
    state, err = _chat(request, True)
    return err or await _patch(state, request, item_id, _person(state, request, True))


@router.delete("/webchat/api/bucket/{item_id}")
async def chat_delete_bucket(item_id: str, request: Request):
    state, err = _chat(request, True)
    return err or await _delete(state, item_id, _person(state, request, True))


@router.get("/webchat/api/bucket/media/{name}")
async def chat_bucket_media(name: str, request: Request):
    state, err = _chat(request, False)
    return err or _media(state, name, _person(state, request, True))


@router.delete("/webchat/api/bucket/{item_id}/media/{att_id}")
async def chat_delete_bucket_media(item_id: str, att_id: str, request: Request):
    state, err = _chat(request, True)
    return err or await _detach(state, item_id, att_id, _person(state, request, True))
