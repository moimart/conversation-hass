"""Links, photos, videos and other files on bucket list items.

- A link is attached at once (status "processing") and its preview — title,
  description, site and a preview image saved on PAL — is fetched in the
  background (link_preview.py); then the item is re-sent to every view.
- A photo is re-encoded right away (JPEG ≤1600 px + a 480 px thumb).
- A video is attached at once as "processing" and transcoded in the background
  (H.264 ≤720 px, ≤3 min, plus a poster thumb), one at a time.
- Once a photo is stored (or a video has its poster frame), PAL's local
  model looks at it in the background and the attachment gets `seen`:
  {description, place, activity, tags, text, wish}. The morning tidy-up and
  the agent read that instead of just "photo", so a picture-only item gets a
  real title, category and details. Nothing leaves the house: it's the same
  local model as the tidy-up. Pictures it never got to (model down, older
  items) are looked at before the next tidy-up.
Files live in runtime/bucket_media/ under random 24-hex names.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import tempfile

log = logging.getLogger("hal.bucket")

MAX_UPLOAD = 300 * 1024 * 1024
VIDEO_MAX_S = 180
_video_slot = asyncio.Semaphore(1)
_look_slot = asyncio.Semaphore(1)
LOOK_TRIES = 3          # a picture the model keeps failing on is left alone
_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


def _name() -> str:
    return secrets.token_hex(12)


def _dims(path: str) -> tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.width, im.height
    except Exception:
        return 0, 0


async def _probe(path: str) -> tuple[float, int, int]:
    from .webchat import _run
    rc, out = await _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height:format=duration",
                          "-of", "json", path], timeout=30, cpu_s=20)
    try:
        d = json.loads(out.decode())
        s = (d.get("streams") or [{}])[0]
        return float(d.get("format", {}).get("duration") or 0), int(s.get("width") or 0), int(s.get("height") or 0)
    except Exception:
        return 0.0, 0, 0


async def _thumb_from_video(src: str, dst: str) -> bool:
    from .webchat import _SCALE, _run
    dur, _w, _h = await _probe(src)
    at = min(1.0, dur / 3) if dur else 0
    rc, _ = await _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{at:.2f}", "-i", src, "-frames:v", "1",
                        "-vf", _SCALE.format(e=480), dst], timeout=30, cpu_s=30)
    return rc == 0 and os.path.isfile(dst)


# ---- links -----------------------------------------------------------------------------

async def attach_link(bucket, item_id: str, url: str, *, wait: bool = False) -> dict | None:
    from .link_preview import check_url
    check_url(url)                                   # raises Blocked for odd links
    host = (url.split("/")[2] if "//" in url else url).removeprefix("www.")
    att = await bucket.add_attachment(item_id, {"kind": "link", "url": url[:2000], "title": "",
                                                 "description": "", "site": host[:80], "image": "",
                                                 "status": "processing"})
    if att is None:
        return None
    task = _spawn(_fill_link(bucket, item_id, att["id"], url))
    if wait:
        try:
            await asyncio.wait_for(asyncio.shield(task), 8)
        except asyncio.TimeoutError:
            pass
    return att


async def _fill_link(bucket, item_id: str, att_id: str, url: str) -> None:
    from .link_preview import preview
    from .webchat import make_image
    info = await preview(url)
    image = ""
    if info.get("image_bytes"):
        os.makedirs(bucket.media_dir, exist_ok=True)
        fd, raw = tempfile.mkstemp(dir=bucket.media_dir, suffix=".in")
        with os.fdopen(fd, "wb") as f:
            f.write(info["image_bytes"])
        name = _name() + ".jpg"
        try:
            if await make_image(raw, os.path.join(bucket.media_dir, name), edge=640):
                image = name
        finally:
            os.remove(raw)
    await bucket.update_attachment(item_id, att_id, title=info["title"], description=info["description"],
                                   site=info["site"], image=image, status="ready")


# ---- photos and videos -------------------------------------------------------------------

def clean_filename(name: str) -> str:
    """A shown / download name: no folders, no control characters, ≤ 120 chars."""
    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = "".join(c for c in name if c.isprintable() and c not in '"<>|:*?')
    return name.strip(" .")[:120] or "file"


async def attach_file(bucket, item_id: str, raw_path: str, mime: str, filename: str = "") -> dict | None:
    """Attach an uploaded file (it's consumed: moved or deleted). A photo or a
    video is processed; anything else is kept as it is, as a file (downloaded,
    never shown inline). Raises ValueError for a photo that can't be read."""
    from .webchat import make_image
    os.makedirs(bucket.media_dir, exist_ok=True)
    mime = (mime or "").lower()
    try:
        if mime.startswith("image/"):
            name = _name()
            file, thumb = name + ".jpg", name + "-t.jpg"
            fpath, tpath = (os.path.join(bucket.media_dir, n) for n in (file, thumb))
            if not await make_image(raw_path, fpath, edge=1600):
                raise ValueError("That picture couldn't be read.")
            await make_image(fpath, tpath, edge=480)
            w, h = _dims(fpath)
            att = await bucket.add_attachment(item_id, {"kind": "image", "file": file, "thumb": thumb,
                                                         "width": w, "height": h, "status": "ready"})
            if att is None:
                for p in (fpath, tpath):
                    os.remove(p)
            else:
                schedule_look(bucket, item_id, att["id"])
            return att
        if mime.startswith("video/"):
            name = _name()
            keep = os.path.join(bucket.media_dir, name + ".in")
            shutil.move(raw_path, keep)
            att = await bucket.add_attachment(item_id, {"kind": "video", "file": "", "thumb": "",
                                                         "duration": 0, "width": 0, "height": 0,
                                                         "status": "processing"})
            if att is None:
                os.remove(keep)
                return None
            _spawn(_finish_video(bucket, item_id, att["id"], keep, name))
            return att
        name = _name() + ".dat"
        dest = os.path.join(bucket.media_dir, name)
        size = os.path.getsize(raw_path)
        shutil.move(raw_path, dest)
        att = await bucket.add_attachment(item_id, {"kind": "file", "file": name, "thumb": "",
                                                     "name": clean_filename(filename),
                                                     "mime": mime or "application/octet-stream",
                                                     "size": size, "status": "ready"})
        if att is None:
            os.remove(dest)
        return att
    finally:
        if os.path.exists(raw_path):
            os.remove(raw_path)


async def _finish_video(bucket, item_id: str, att_id: str, src: str, name: str) -> None:
    from .webchat import make_video
    file, thumb = name + ".mp4", name + "-t.jpg"
    fpath, tpath = (os.path.join(bucket.media_dir, n) for n in (file, thumb))
    try:
        async with _video_slot:
            ok = await make_video(src, fpath, max_s=VIDEO_MAX_S)
        if ok:
            await _thumb_from_video(fpath, tpath)
            dur, w, h = await _probe(fpath)
            done = await bucket.update_attachment(item_id, att_id, file=file,
                                                  thumb=thumb if os.path.isfile(tpath) else "",
                                                  duration=round(dur, 1), width=w, height=h, status="ready")
            if done is None:                         # the item went away meanwhile
                for p in (fpath, tpath):
                    if os.path.exists(p):
                        os.remove(p)
            else:
                schedule_look(bucket, item_id, att_id)
        else:
            await bucket.update_attachment(item_id, att_id, status="failed")
    except Exception as e:
        log.warning(f"[bucket] video failed: {e}")
        await bucket.update_attachment(item_id, att_id, status="failed")
    finally:
        if os.path.exists(src):
            os.remove(src)


async def attach_existing(bucket, item_id: str, path: str, kind: str) -> dict | None:
    """Attach a photo/video PAL already has (e.g. sent in the web chat): copied
    and processed like an upload."""
    os.makedirs(bucket.media_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=bucket.media_dir, suffix=".in")
    os.close(fd)
    shutil.copyfile(path, tmp)
    return await attach_file(bucket, item_id, tmp, "image/jpeg" if kind == "image" else "video/mp4")


# ---- what's in the picture (local model) ---------------------------------------------------

SEEN_VERSION = 2        # bump when the prompt learns something new: older pictures are looked at again

LOOK_PROMPT = """Someone added this picture to their bucket list: things they want to do,
see, learn or try one day, and sometimes things they must not forget. Say what it shows
so the list can be organized. Today is {today}. Return ONLY a JSON object:

{{"description": "one plain sentence: what the picture shows",
 "place": "the named place or landmark, only if you clearly recognize it, else \"\"",
 "activity": "what someone would want to do here, a few words (e.g. hike, see the northern lights, cook this dish), else \"\"",
 "tags": ["2 to 6 short lowercase keywords"],
 "text": "readable text that matters (a sign, a menu, a title, a poster), else \"\"",
 "wish": "a short bucket-list title in the imperative, e.g. \"Visit Lofoten\", \"Cook ramen\", \"See Radiohead live\"",
 "event": null}}

event: ONLY when the picture clearly shows one specific dated event for this person (an
appointment card, a ticket, an invitation, a booking confirmation, a concert or event
poster with a date), give
{{"title": "short calendar title, e.g. \"Dentist (Dr. Pakzad)\"", "date": "YYYY-MM-DD",
  "time": "HH:MM or \"\"", "end_time": "HH:MM or \"\"", "location": "address or venue, or \"\""}}.
When the year isn't printed, use the next such date from today. Write the title in the
language printed on the picture. Otherwise event is null: no guessing dates.

Never guess a name you aren't sure of: describe it instead ("a fjord village", not a town
name). The wish must follow from what is clearly visible."""


def _clip(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def parse_seen(raw: str) -> dict | None:
    """The model's answer → a clean `seen` dict, or None when it isn't usable."""
    from .bucket_list import parse_plan_object
    d = parse_plan_object(raw)
    if not isinstance(d, dict):
        return None
    seen = {"description": _clip(d.get("description"), 300), "place": _clip(d.get("place"), 80),
            "activity": _clip(d.get("activity"), 80), "text": _clip(d.get("text"), 200),
            "wish": _clip(d.get("wish"), 80),
            "tags": [t for t in (_clip(x, 30).lower() for x in (d.get("tags") or [])[:6]
                                 if isinstance(x, str)) if t],
            "v": SEEN_VERSION}
    from .bucket_calendar import clean_event
    ev = clean_event(d.get("event"))
    if ev:
        seen["event"] = ev
    return seen if seen["description"] else None


def vision_caller(state):
    """look(jpeg_path) -> the model's reply text, on PAL's local model."""
    async def look(path: str) -> str:
        from .webchat import data_url
        conv = getattr(state, "conversation", None)
        vllm = getattr(conv, "vllm", None) if conv is not None else None
        if vllm is None:
            raise RuntimeError("the local model isn't available")
        from datetime import datetime
        today = datetime.now().strftime("%A %d %B %Y (%Y-%m-%d)")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": LOOK_PROMPT.format(today=today)},
            {"type": "image_url", "image_url": {"url": data_url(path)}}]}]
        resp, _usage = await vllm.chat(messages, None, max_tokens=500, temperature=0.2)
        return (resp.get("message", {}) or {}).get("content") or ""
    return look


def _picture(bucket, att: dict) -> str | None:
    """The file to show the model: the photo itself, or a video's poster frame."""
    name = att.get("file") if att.get("kind") == "image" else att.get("thumb")
    return bucket.media_path(name or "")


def needs_look(att: dict) -> bool:
    old = "seen" in att and int((att.get("seen") or {}).get("v") or 1) < SEEN_VERSION
    return (att.get("kind") in ("image", "video") and att.get("status") == "ready"
            and ("seen" not in att or old) and int(att.get("look_tries") or 0) < LOOK_TRIES)


async def look_at(bucket, item_id: str, att_id: str) -> bool:
    """Have the local model look at one attachment; True when it got a `seen`."""
    from .webchat import make_image
    looker = getattr(bucket, "looker", None)
    if looker is None:
        return False
    async with _look_slot:
        item = bucket.get(item_id)
        att = next((a for a in (item or {}).get("attachments", []) if a["id"] == att_id), None)
        if att is None or not needs_look(att):
            return False
        src = _picture(bucket, att)
        if not src:
            return False
        fd, small = tempfile.mkstemp(dir=bucket.media_dir, suffix=".jpg")
        os.close(fd)
        try:
            if not await make_image(src, small, edge=1024):
                return False
            raw = await looker(small)
            seen = parse_seen(raw)
        except Exception as e:
            log.info(f"[bucket] couldn't look at {att_id}: {e}")
            seen = None
        finally:
            if os.path.exists(small):
                os.remove(small)
        if seen is None:
            await bucket.update_attachment(item_id, att_id, look_tries=int(att.get("look_tries") or 0) + 1,
                                           quiet=True)
            return False
        await bucket.update_attachment(item_id, att_id, seen=seen)
    hook = getattr(bucket, "on_seen", None)
    if hook is not None:
        try:
            await hook(item_id, att_id)
        except Exception as e:
            log.warning(f"[bucket] after looking at {att_id}: {e}")
    return True


def schedule_look(bucket, item_id: str, att_id: str) -> None:
    if getattr(bucket, "looker", None) is not None:
        _spawn(look_at(bucket, item_id, att_id))


async def look_missing(bucket, limit: int = 30) -> int:
    """Look at pictures that never got a `seen` (before the tidy-up)."""
    todo = [(i["id"], a["id"]) for i in bucket.items() if i["status"] == "open"
            for a in i.get("attachments", []) if needs_look(a)][:limit]
    n = 0
    for item_id, att_id in todo:
        if await look_at(bucket, item_id, att_id):
            n += 1
    return n
