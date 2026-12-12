"""Link previews (title, description, site, image) for links people share.

PAL fetches the page itself, so this is written to be safe on a home network:
- http(s) only, ports 80/443, no credentials in the URL;
- every hop (redirects are followed by hand, at most 4) resolves the host and
  refuses private, loopback, link-local, multicast and reserved addresses, and
  the connection goes to the very address that was checked (no DNS rebinding);
- small reads (HTML ≤ 1 MB, preview image ≤ 8 MB), short timeouts;
- the preview image is re-encoded locally (clients never load third-party URLs).
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

log = logging.getLogger("hal.link_preview")

MAX_HTML = 1 << 20
MAX_IMAGE = 8 << 20
TIMEOUT = 6.0
MAX_HOPS = 4
UA = "Mozilla/5.0 (compatible; PAL link preview)"

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


class Blocked(Exception):
    pass


def find_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?)]}'\"")


def check_url(url: str) -> tuple[str, str, int, str]:
    """(scheme, host, port, path+query) or raise Blocked."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise Blocked("only http(s) links")
    if p.username or p.password:
        raise Blocked("credentials in the link")
    port = p.port or (443 if p.scheme == "https" else 80)
    if port not in (80, 443):
        raise Blocked("unusual port")
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    return p.scheme, p.hostname, port, path


def public_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local
                                or a.is_multicast or a.is_reserved or a.is_unspecified)


async def resolve_public(host: str, port: int) -> str:
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 4)
        addrs = [i[4][0] for i in infos]
    if not addrs or not all(public_ip(a) for a in addrs):
        raise Blocked("not a public address")
    return addrs[0]


async def safe_get(url: str, limit: int, accept: str) -> tuple[str, str, bytes]:
    """(final url, content-type, body ≤ limit). Raises Blocked / httpx errors."""
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, verify=True) as client:
        for _ in range(MAX_HOPS + 1):
            scheme, host, port, path = check_url(url)
            ip = await resolve_public(host, port)
            netloc = f"[{ip}]" if ":" in ip else ip
            target = urlunsplit((scheme, f"{netloc}:{port}", path, "", ""))
            headers = {"Host": host if port in (80, 443) else f"{host}:{port}",
                       "User-Agent": UA, "Accept": accept, "Accept-Language": "en,*;q=0.5"}
            ext = {"sni_hostname": host} if scheme == "https" else {}
            async with client.stream("GET", target, headers=headers, extensions=ext) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                r.raise_for_status()
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        if accept.startswith("text/html"):
                            break             # the head is enough for a preview
                        raise Blocked("too large")
                return url, r.headers.get("content-type", ""), bytes(body[:limit])
        raise Blocked("too many redirects")


_META = re.compile(r"<meta\b[^>]*>", re.I | re.S)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))""", re.S)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def parse_html(doc: str, base_url: str) -> dict:
    meta: dict[str, str] = {}
    for tag in _META.findall(doc[:MAX_HTML]):
        attrs = {m.group(1).lower(): (m.group(3) or m.group(4) or m.group(5) or "")
                 for m in _ATTR.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and "content" in attrs and key not in meta:
            meta[key] = html.unescape(attrs["content"]).strip()
    title = meta.get("og:title") or meta.get("twitter:title")
    if not title:
        m = _TITLE.search(doc)
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    desc = meta.get("og:description") or meta.get("twitter:description") or meta.get("description") or ""
    image = meta.get("og:image") or meta.get("og:image:url") or meta.get("twitter:image") or ""
    site = meta.get("og:site_name") or (urlsplit(base_url).hostname or "").removeprefix("www.")
    if image:
        image = urljoin(base_url, image)
    return {"title": " ".join(title.split())[:200], "description": " ".join(desc.split())[:300],
            "site": " ".join(site.split())[:80], "image_url": image if image.startswith(("http://", "https://")) else ""}


async def preview(url: str) -> dict:
    """{url, title, description, site, image_bytes|None}. Never raises: a link
    that can't be previewed still gets its host as the site."""
    out = {"url": url, "title": "", "description": "", "site": (urlsplit(url).hostname or "").removeprefix("www."),
           "image_bytes": None}
    try:
        final, ctype, body = await safe_get(url, MAX_HTML, "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5")
        if "html" not in ctype.lower():
            return out
        charset = (re.search(r"charset=([\w-]+)", ctype) or [None, "utf-8"])[1]
        try:
            doc = body.decode(charset, errors="replace")
        except LookupError:
            doc = body.decode("utf-8", errors="replace")
        info = parse_html(doc, final)
        out.update({k: info[k] or out[k] for k in ("title", "description", "site")})
        if info["image_url"]:
            try:
                _u, ictype, img = await safe_get(info["image_url"], MAX_IMAGE, "image/*")
                if ictype.lower().startswith("image/"):
                    out["image_bytes"] = img
            except Exception as e:
                log.info(f"[link] preview image skipped: {type(e).__name__}")
    except Exception as e:
        log.info(f"[link] no preview for {out['site']}: {type(e).__name__}: {e}")
    return out
