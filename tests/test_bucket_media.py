"""Links, photos and videos on bucket list items; the safe link fetcher."""
import asyncio
import io
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from server.app import bucket_list as bl
from server.app import bucket_media as bm
from server.app import link_preview as lp


@pytest.fixture
def store(tmp_path):
    return bl.BucketList(str(tmp_path / "bucket.json"))


async def _drain():
    for _ in range(200):
        if not bm._tasks:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("background work didn't finish")


# ---- link fetcher safety -------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "ftp://example.com/x", "http://user:pw@example.com/", "https://example.com:8443/",
    "javascript:alert(1)", "http:///nohost",
])
def test_odd_links_are_refused(url):
    with pytest.raises(lp.Blocked):
        lp.check_url(url)


@pytest.mark.parametrize("ip,ok", [
    ("8.8.8.8", True), ("10.20.30.80", False), ("127.0.0.1", False), ("169.254.169.254", False),
    ("192.168.1.1", False), ("::1", False), ("::ffff:10.0.0.1", False), ("100.94.251.43", False),
    ("2606:4700::1111", True), ("0.0.0.0", False), ("224.0.0.1", False),
])
def test_public_ip(ip, ok):
    assert lp.public_ip(ip) is ok


@pytest.mark.asyncio
async def test_private_hosts_are_never_fetched():
    with pytest.raises(lp.Blocked):
        await lp.resolve_public("10.20.30.80", 80)
    with pytest.raises(lp.Blocked):
        await lp.resolve_public("localhost", 80)
    out = await lp.preview("http://127.0.0.1/secret")
    assert out["title"] == "" and out["image_bytes"] is None and out["site"] == "127.0.0.1"


def test_parse_html_open_graph():
    doc = """<html><head><title>Fallback</title>
    <meta property="og:title" content="Fresh pasta &amp; more">
    <meta name="description" content="Make tagliatelle at home">
    <meta property='og:image' content='/img/pasta.jpg'>
    <meta property="og:site_name" content="Cookly"></head></html>"""
    info = lp.parse_html(doc, "https://www.cookly.com/r/1")
    assert info == {"title": "Fresh pasta & more", "description": "Make tagliatelle at home",
                    "site": "Cookly", "image_url": "https://www.cookly.com/img/pasta.jpg"}
    plain = lp.parse_html("<title> Just a   page </title>", "https://www.ex.org/")
    assert plain["title"] == "Just a page" and plain["site"] == "ex.org" and plain["image_url"] == ""


def test_find_url():
    assert lp.find_url("look at https://ex.org/a?b=1, nice") == "https://ex.org/a?b=1"
    assert lp.find_url("no link here") is None


# ---- links on items -----------------------------------------------------------------------

def _png(w=900, h=600) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 80, 40)).save(buf, "PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_link_only_item_takes_the_page_title(store, monkeypatch):
    async def fake_preview(url):
        return {"url": url, "title": "Hiking the GR20", "description": "Corsica's famous trail",
                "site": "Trails", "image_bytes": _png()}
    monkeypatch.setattr(lp, "preview", fake_preview)
    item = await store.add("", added_by="Pixel", shared=True)
    assert item["title"] == "Shared by Pixel"
    att = await bm.attach_link(store, item["id"], "https://trails.example/gr20", wait=True)
    await _drain()
    got = store.get(item["id"])
    link = got["attachments"][0]
    assert got["title"] == "Hiking the GR20" and link["status"] == "ready" and link["id"] == att["id"]
    assert link["site"] == "Trails" and store.media_path(link["image"])
    assert "link: Hiking the GR20 — Trails" in bl.format_list(store.snapshot())


@pytest.mark.asyncio
async def test_a_named_item_keeps_its_words(store, monkeypatch):
    async def fake_preview(url):
        return {"url": url, "title": "Some page", "description": "", "site": "ex.org", "image_bytes": None}
    monkeypatch.setattr(lp, "preview", fake_preview)
    item = await store.add("Learn to sail", shared=True)
    await bm.attach_link(store, item["id"], "https://ex.org/sail", wait=True)
    await _drain()
    assert store.get(item["id"])["title"] == "Learn to sail"


# ---- photos and videos ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_photo_upload_is_reencoded_with_a_thumb(store, tmp_path):
    item = await store.add("", added_by="Pixel", shared=True)
    raw = tmp_path / "up.in"
    raw.write_bytes(_png(3000, 2000))
    att = await bm.attach_file(store, item["id"], str(raw), "image/png")
    assert att["kind"] == "image" and att["status"] == "ready" and not raw.exists()
    assert (att["width"], att["height"]) == (1600, 1067)
    assert store.media_path(att["file"]) and store.media_path(att["thumb"])
    assert store.get(item["id"])["title"] == "Photo shared by Pixel"


@pytest.mark.asyncio
async def test_garbage_photo_is_refused(store, tmp_path):
    item = await store.add("x")
    raw = tmp_path / "bad.in"
    raw.write_bytes(b"not an image at all")
    with pytest.raises(ValueError):
        await bm.attach_file(store, item["id"], str(raw), "image/jpeg")
    assert store.get(item["id"])["attachments"] == [] and not raw.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
async def test_video_finishes_in_the_background(store, tmp_path):
    raw = tmp_path / "clip.in"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=15",
                    "-t", "2", "-pix_fmt", "yuv420p", "-f", "mp4", str(raw)], check=True)
    item = await store.add("", added_by="Fold", shared=True)
    att = await bm.attach_file(store, item["id"], str(raw), "video/mp4")
    assert att["status"] == "processing"
    await _drain()
    v = store.get(item["id"])["attachments"][0]
    assert v["status"] == "ready" and (v["width"], v["height"]) == (720, 404) and 1.5 < v["duration"] < 2.5
    assert store.media_path(v["file"]) and store.media_path(v["thumb"])
    assert store.get(item["id"])["title"] == "Video shared by Fold"
    assert not [n for n in os.listdir(store.media_dir) if n.endswith(".in")]


@pytest.mark.asyncio
async def test_broken_video_is_marked_failed(store, tmp_path):
    raw = tmp_path / "bad.in"
    raw.write_bytes(b"\x00" * 2048)
    item = await store.add("x")
    await bm.attach_file(store, item["id"], str(raw), "video/mp4")
    await _drain()
    assert store.get(item["id"])["attachments"][0]["status"] == "failed"


@pytest.mark.asyncio
async def test_removing_an_item_deletes_its_files(store, tmp_path):
    item = await store.add("x")
    raw = tmp_path / "up.in"
    raw.write_bytes(_png())
    att = await bm.attach_file(store, item["id"], str(raw), "image/png")
    path = store.media_path(att["file"])
    await store.remove(item["id"])
    assert not os.path.exists(path)


@pytest.mark.asyncio
async def test_detach_and_merge_moves_attachments(store, tmp_path):
    a = await store.add("northern lights")
    b = await store.add("see the aurora")
    raw = tmp_path / "up.in"
    raw.write_bytes(_png())
    att = await bm.attach_file(store, b["id"], str(raw), "image/png")

    async def llm(_m):
        return json.dumps({"categories": ["Travel"], "items": [
            {"id": a["id"], "title": "See the northern lights", "category": "Travel"},
            {"id": b["id"], "merge_into": a["id"]}]})
    await store.organize(llm)
    kept = store.get(a["id"])
    assert [x["id"] for x in kept["attachments"]] == [att["id"]]
    assert store.media_path(att["file"])                 # the file survived the merge
    assert await store.remove_attachment(a["id"], att["id"])
    assert store.media_path(att["file"]) is None


def test_media_names_are_strict(store):
    for bad in ("../bucket.json", "x.jpg", "0" * 24 + ".png", "0" * 24 + ".in"):
        assert store.media_path(bad) is None


# ---- routes ---------------------------------------------------------------------------------

@pytest.fixture
def routes(store, monkeypatch):
    import sys
    from server.app import routes_bucket as rb
    st = SimpleNamespace(
        bucket=store, bucket_gate=bl.OrganizeGate(),
        pairing=SimpleNamespace(is_valid_token=lambda t: t in ("full", "watch"),
                                scope_allows=lambda t, p: t == "full",
                                device_name=lambda t: "Pixel" if t == "full" else "Watch"))
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: st))
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    return rb, st


def _req(token=None, body=None, raw=b"", ctype="", query=None, extra=None):
    headers = {"authorization": f"Bearer {token}"} if token else {}
    headers.update(extra or {})
    if ctype:
        headers["content-type"] = ctype
    headers["content-length"] = str(len(raw))

    async def json_():
        return body or {}

    async def stream():
        for i in range(0, len(raw), 4096):
            yield raw[i:i + 4096]
    return SimpleNamespace(app=None, headers=headers, json=json_, stream=stream,
                           query_params=query or {}, cookies={})


@pytest.mark.asyncio
async def test_route_share_link_then_photo(routes, monkeypatch):
    rb, st = routes

    async def fake_preview(url):
        return {"url": url, "title": "Kyoto in spring", "description": "", "site": "ex.org", "image_bytes": None}
    monkeypatch.setattr(lp, "preview", fake_preview)
    r = await rb.post_bucket(_req("full", {"text": "https://ex.org/kyoto", "media": 1}))
    item = json.loads(r.body)
    assert r.status_code == 201 and item["text"] == "" and item["attachments"][0]["kind"] == "link"
    r = await rb.upload_bucket_media(item["id"], _req("full", raw=_png(), ctype="image/png"))
    assert r.status_code == 202 and json.loads(r.body)["attachment"]["kind"] == "image"
    await _drain()
    got = st.bucket.get(item["id"])
    assert got["title"] == "Kyoto in spring" and len(got["attachments"]) == 2
    name = got["attachments"][1]["thumb"]
    assert (await rb.get_bucket_media(name, _req(query={"token": "full"}))).status_code == 200
    assert (await rb.get_bucket_media(name, _req(query={"token": "watch"}))).status_code == 403
    assert (await rb.get_bucket_media("../x", _req("full"))).status_code == 404


@pytest.mark.asyncio
async def test_route_refusals(routes):
    rb, st = routes
    item = await st.bucket.add("x")
    assert (await rb.upload_bucket_media("bdeadbeef", _req("full", raw=b"hi", ctype="image/png"))).status_code == 404
    assert (await rb.upload_bucket_media(item["id"], _req("watch", raw=b"hi", ctype="image/png"))).status_code == 403
    r = await rb.post_bucket(_req("full", {"url": "http://10.20.30.80:8123/"}))
    assert r.status_code == 400 and "can't be added" in json.loads(r.body)["error"]
    r = await rb.post_bucket(_req("full", {"text": ""}))
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_route_too_large(routes, monkeypatch):
    rb, st = routes
    monkeypatch.setattr(bm, "MAX_UPLOAD", 1000)
    item = await st.bucket.add("x")
    r = await rb.upload_bucket_media(item["id"], _req("full", raw=b"\0" * 5000, ctype="video/mp4"))
    assert r.status_code == 413


@pytest.mark.asyncio
async def test_chat_tool_attaches_what_was_sent(store, tmp_path, monkeypatch):
    from server.app import bucket_tools
    pic = tmp_path / "in-0123456789ab.jpg"
    pic.write_bytes(_png())
    sink = SimpleNamespace(extra_cards=[], user_media=[(str(pic), "image")])
    sink.add_card = lambda c: sink.extra_cards.append(c)
    tools = {}
    st = SimpleNamespace(bucket=store, bucket_gate=bl.OrganizeGate(), webchat_sink=sink,
                         conversation=SimpleNamespace(_turn_origin=None), pairing=None)
    bucket_tools.register(SimpleNamespace(register=lambda n, d, p, f: tools.__setitem__(n, f)), st, None)
    out = await tools["add_to_bucket_list"]({"text": "Climb this mountain", "attach": True})
    assert "1 photo/video from the chat" in out
    item = store.items()[0]
    assert item["attachments"][0]["kind"] == "image" and pic.exists()   # the chat keeps its copy
    card = sink.extra_cards[-1]
    assert card["categories"][0]["items"][0]["attachments"][0]["kind"] == "image"


def test_hub_proxies_bucket_media():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "rpi" / "audio_streamer" / "main.py").read_text()
    assert "/api/bucket/media/" in src


def test_titles_for_wordless_shares():
    assert bl.title_from_url("https://en.wikipedia.org/wiki/Northern_lights") == "Northern lights · en.wikipedia.org"
    assert bl.title_from_url("https://www.visitnorway.com/") == "Link from visitnorway.com"
    assert bl.title_from_url("https://ex.org/p/9f8e7d6c5b4a3921") == "Link from ex.org"
    assert bl.title_from_url("https://ex.org/places/kyoto-in-spring.html") == "Kyoto in spring · ex.org"
    item = {"placeholder_title": True, "added_by": "Fold",
            "attachments": [{"kind": "image"}, {"kind": "video"}, {"kind": "image"}]}
    bl.BucketList._retitle(item)
    assert item["title"] == "Photos and video shared by Fold"


# ---- the local model looks at pictures --------------------------------------------------------

_SEEN = json.dumps({"description": "Green northern lights over a snowy fjord at night.",
                    "place": "", "activity": "see the northern lights", "tags": ["Aurora", "norway", "winter"],
                    "text": "", "wish": "See the northern lights"})


@pytest.mark.asyncio
async def test_a_photo_is_looked_at_and_names_a_wordless_item(store, tmp_path):
    shown = []

    async def looker(path):
        from PIL import Image
        with Image.open(path) as im:
            shown.append(max(im.size))
        return "```json\n" + _SEEN + "\n```"
    store.looker = looker
    item = await store.add("", added_by="Pixel", shared=True)
    raw = tmp_path / "up.in"
    raw.write_bytes(_png(3000, 2000))
    await bm.attach_file(store, item["id"], str(raw), "image/png")
    await _drain()
    got = store.get(item["id"])
    seen = got["attachments"][0]["seen"]
    assert shown == [1024]                       # a smaller copy, not the 1600 px original
    assert seen["tags"] == ["aurora", "norway", "winter"]
    assert got["title"] == "See the northern lights"
    line = bl.attachment_summary(got)[0]
    assert line.startswith("photo: Green northern lights") and "activity: see the northern lights" in line
    assert not [n for n in os.listdir(store.media_dir) if n.startswith("tmp")]


@pytest.mark.asyncio
async def test_words_win_over_the_picture(store, tmp_path):
    async def looker(path):
        return _SEEN
    store.looker = looker
    item = await store.add("Trip to Tromsø with the kids", shared=True)
    raw = tmp_path / "up.in"
    raw.write_bytes(_png())
    await bm.attach_file(store, item["id"], str(raw), "image/png")
    await _drain()
    got = store.get(item["id"])
    assert got["title"] == "Trip to Tromsø with the kids" and got["attachments"][0]["seen"]


@pytest.mark.asyncio
async def test_unusable_answers_are_retried_a_few_times_then_left(store, tmp_path):
    calls = []

    async def looker(path):
        calls.append(path)
        return "I can't tell."
    store.looker = looker
    item = await store.add("", shared=True)
    raw = tmp_path / "up.in"
    raw.write_bytes(_png())
    att = await bm.attach_file(store, item["id"], str(raw), "image/png")
    await _drain()
    assert len(calls) == 1 and "seen" not in store.get(item["id"])["attachments"][0]
    for _ in range(5):
        await bm.look_missing(store)
    assert len(calls) == bm.LOOK_TRIES
    assert store.get(item["id"])["attachments"][0]["look_tries"] == bm.LOOK_TRIES


@pytest.mark.asyncio
async def test_the_tidy_up_looks_at_pictures_first_and_sees_them(store, tmp_path):
    item = await store.add("", added_by="Pixel", shared=True)
    raw = tmp_path / "up.in"
    raw.write_bytes(_png())
    await bm.attach_file(store, item["id"], str(raw), "image/png")   # no looker yet: model was down

    async def looker(path):
        return _SEEN
    store.looker = looker
    asked = []

    async def llm(messages):
        asked.append(json.loads(messages[1]["content"]))
        return json.dumps({"categories": ["Travel"], "items": [
            {"id": item["id"], "title": "See the aurora in Norway", "category": "Travel",
             "details": "Best from late September to March.", "priority": 2, "order": 1}],
            "summary": "One for this winter."})
    await store.organize(llm)
    sent = asked[0]["items"][0]["attachments"][0]
    assert "northern lights" in sent and "tags: aurora, norway, winter" in sent
    got = store.get(item["id"])
    assert got["title"] == "See the aurora in Norway" and got["category"] == "Travel"


def test_parse_seen():
    assert bm.parse_seen("nope") is None
    assert bm.parse_seen('{"description": ""}') is None
    s = bm.parse_seen('{"description": "A bowl of ramen.", "tags": ["Food", 3, ""], "wish": "Cook ramen"}')
    assert s["tags"] == ["food"] and s["wish"] == "Cook ramen" and s["place"] == ""


@pytest.mark.asyncio
async def test_any_other_file_is_kept_and_only_ever_downloaded(routes):
    """The desktop apps attach PDFs, documents…: stored as-is, named, and served
    as a download (never inline in PAL's origin)."""
    rb, st = routes
    item = await st.bucket.add("Trip papers")
    r = await rb.upload_bucket_media(item["id"], _req("full", raw=b"%PDF-1.7 hello", ctype="application/pdf",
                                                      extra={"x-filename": "Flug%20Lissabon%20%C3%A4.pdf"}))
    assert r.status_code == 202
    att = json.loads(r.body)["attachment"]
    assert (att["kind"], att["name"], att["mime"], att["size"]) == ("file", "Flug Lissabon ä.pdf", "application/pdf", 14)
    assert att["file"].endswith(".dat")
    resp = await rb.get_bucket_media(att["file"], _req("full"))
    assert resp.status_code == 200 and resp.media_type == "application/octet-stream"
    assert resp.headers["content-disposition"].startswith("attachment;")
    assert "Flug%20Lissabon" in resp.headers["content-disposition"]
    assert resp.headers["content-security-policy"] == "sandbox"
    from server.app.bucket_list import attachment_summary
    assert attachment_summary(st.bucket.get(item["id"])) == ["file: Flug Lissabon ä.pdf (14 bytes)"]
    # a typed HTML file is a download too, and a hostile name loses its path
    r = await rb.upload_bucket_media(item["id"], _req("full", raw=b"<script>x</script>", ctype="text/html",
                                                      query={"name": "../../etc/evil.html"}))
    att2 = json.loads(r.body)["attachment"]
    assert att2["name"] == "evil.html"
    resp = await rb.get_bucket_media(att2["file"], _req("full"))
    assert resp.media_type == "application/octet-stream"
    # removing the item removes the stored files
    path = st.bucket.media_path(att["file"])
    assert path and await st.bucket.remove(item["id"])
    assert not os.path.exists(path)
