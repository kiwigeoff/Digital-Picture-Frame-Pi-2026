"""The family page: a second web address with only the picture and the library.

The main interface can change every setting, empty the trash and power the Pi
off.  That is right for the owner and wrong for a room full of visitors, so
this is a server of its own, on a port of its own, for people who should be
able to look, to add photographs, and to pick what is on the wall.

It is a *separate* application rather than the main page with its tabs hidden.
Everything it answers is written out in :meth:`FamilyServer._build`; the
settings, the filters, removing, restarting and the rest are not refused here,
they do not exist here.  A route added to the main interface tomorrow does not
turn up on this port by accident.

What it does share with the main interface is the machinery: the Host and
Origin checks, the login, the upload code and the thumbnail code are the same
ones, reached through :class:`~picframe3.control.http.HttpServer`.

It also says less.  The main API talks in full paths and hands out everything
the frame knows; here a picture is a title, a date and a place, and a folder is
its name inside the picture folder.

**From the internet it needs a link.**  Something like Tailscale Funnel can
carry this port outside.  A visitor who arrives that way must bring the key
that is part of the family link (``family.link_key``); the first visit leaves it
behind as a cookie.  Whether somebody is at home is decided by :func:`at_home`,
and every doubt there counts as "outside".  With no key made, nobody outside
gets in at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import os
import secrets
from http.cookies import CookieError, SimpleCookie
from typing import Any
from urllib.parse import parse_qs, quote

from .. import upload as upload_module
from ..config import FamilyConfig, HttpConfig
from ..events import Action, Command
from .http import (
    HAVE_FASTAPI,
    MAX_BODY_BYTES,
    WEB_ROOT,
    HttpServer,
    _header,
    _in_thread,
    _LocalNetworkGuard,
    _split_host,
    _thumbnail_response,
    _too_many_pixels,
)

if HAVE_FASTAPI:
    # At module scope for the reason given in control/http.py: FastAPI looks
    # the handlers' annotations up here.
    from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
    from fastapi.responses import FileResponse, HTMLResponse
    from fastapi.security import HTTPBasic, HTTPBasicCredentials

_log = logging.getLogger(__name__)

FAMILY_ROOT = os.path.join(os.path.dirname(WEB_ROOT), "web_family")

#: The files the page is made of, and nothing else: address -> file.  The
#: stylesheet, the font and the icons are the main page's own.
ASSETS = {
    "/": (FAMILY_ROOT, "index.html"),
    "/family.js": (FAMILY_ROOT, "family.js"),
    "/family.css": (FAMILY_ROOT, "family.css"),
    "/style.css": (WEB_ROOT, "style.css"),
    "/fonts/inter-latin.woff2": (WEB_ROOT, "fonts/inter-latin.woff2"),
    "/fonts/inter-latin-ext.woff2": (WEB_ROOT, "fonts/inter-latin-ext.woff2"),
    "/favicon.ico": (WEB_ROOT, "favicon.ico"),
    "/favicon.svg": (WEB_ROOT, "favicon.svg"),
    "/apple-touch-icon.png": (WEB_ROOT, "apple-touch-icon.png"),
}

#: The buttons the family has.  ``jump`` is not here: it has a route of its own,
#: which checks the picture first.
BUTTONS = {"previous": Action.PREVIOUS, "next": Action.NEXT,
           "toggle_pause": Action.TOGGLE_PAUSE}

#: uvicorn counts open connections, and a phone opens six.  The main page's 32
#: would turn the sixth phone away, so this port takes more -- and the work
#: behind it is bounded where it costs something, by the slots below.
FAMILY_CONCURRENCY = 160

#: Longest edge of the picture on the "Now showing" tab.
NOW_SIZE = (1080, 1080)


#: Shorter than this is not a key this module made, and counts as none.
MIN_KEY = 32
COOKIE = "picframe_link"
COOKIE_SECONDS = 365 * 24 * 3600

#: What a proxy says about whoever it is speaking for.  Any one of these means
#: the request was passed on, whatever address it came from.
_PASSED_ON = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
              "forwarded", "x-real-ip", "via", "cf-connecting-ip",
              "tailscale-funnel-request", "tailscale-user-login")

_NO_ENTRY = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Picture Frame</title>
<style>:root{color-scheme:light dark}body{font:17px/1.5 system-ui,sans-serif;
max-width:26em;margin:20vh auto;padding:0 20px;text-align:center}</style></head>
<body><h1>This link does not work</h1><p>Open the picture frame with the full
link you were sent. If that is what you did, the link has been replaced: ask
for the new one.</p></body></html>"""


#: The addresses a home network hands out.  Written out because Python's
#: ``is_private`` covers a good deal more than that.  Loopback is left out on
#: purpose, see :func:`at_home`.
HOME_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fc00::/7", "fe80::/10"))


def new_key() -> str:
    return secrets.token_urlsafe(32)


def public_name(cfg: FamilyConfig) -> str:
    """The name on the internet, however much of the address was pasted in."""
    text = str(cfg.public_name or "").strip().lower()
    text = text.split("//", 1)[-1].split("/", 1)[0].split("?", 1)[0]
    return _split_host(text)[0].rstrip(".")


def family_link(cfg: FamilyConfig) -> str:
    """The address to send round, or "" while there is none."""
    name, key = public_name(cfg), str(cfg.link_key or "")
    if not name or len(key) < MIN_KEY:
        return ""
    return f"https://{name}/?key={quote(key, safe='')}"


def at_home(scope: dict, name: str) -> bool:
    """Whether this request came straight from a device on the home network.

    A tunnel runs on the frame itself and so arrives from 127.0.0.1, a port
    forwarded on the router arrives from a public address, and a proxy says so
    in a header.  All three are "outside", as is anything using the public name.
    """
    if any(_header(scope, header) for header in _PASSED_ON):
        return False
    if name and _split_host(_header(scope, "host"))[0].rstrip(".") == name:
        return False
    try:
        peer = ipaddress.ip_address((scope.get("client") or ("",))[0])
    except ValueError:
        return False
    peer = getattr(peer, "ipv4_mapped", None) or peer
    return any(peer in network for network in HOME_NETWORKS)


class _FamilyLink:
    """Lets the house in, and anybody else only with the key.

    Raw ASGI and outermost, so a stranger is turned away before a byte of an
    upload is read, and before any route, file or login is looked at.  The
    settings are read on every request: a new link shuts out the old one, open
    pages included, at once.
    """

    def __init__(self, app, *, settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        cfg = self.settings()
        name = public_name(cfg)
        if at_home(scope, name):
            return await self.app(scope, receive, send)
        key = str(cfg.link_key or "")
        front = scope.get("path") == "/"
        usable = bool(name) and len(key) >= MIN_KEY
        # The cookie is not the key itself, so that a cookie seen somewhere
        # cannot be turned back into a link to pass round.
        ticket = hashlib.sha256(b"picframe-link:" + key.encode()).hexdigest()
        by_link = usable and front and _same(self._key_in_address(scope), key)
        if not by_link and not (usable and _same(self._cookie(scope), ticket)):
            reply = (HTMLResponse(_NO_ENTRY, 403) if front
                     else Response("this address needs the family link", 403,
                                   media_type="text/plain"))
            reply.headers["Cache-Control"] = "no-store"
            return await reply(scope, receive, send)

        async def sending(message):
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", ()),
                           # The key stays in the address, so that the icon on
                           # a home screen carries it. It must go nowhere else.
                           (b"referrer-policy", b"same-origin"),
                           (b"x-robots-tag", b"noindex, nofollow")]
                if by_link:
                    headers.append((b"set-cookie", (
                        f"{COOKIE}={ticket}; Max-Age={COOKIE_SECONDS}; Path=/; "
                        "Secure; HttpOnly; SameSite=Lax").encode()))
                message = {**message, "headers": headers}
            await send(message)

        return await self.app({**scope, "family_link": True}, receive, sending)

    @staticmethod
    def _key_in_address(scope: dict) -> str:
        query = (scope.get("query_string") or b"").decode("latin-1")
        try:
            return parse_qs(query, max_num_fields=20).get("key", [""])[0]
        except ValueError:
            return ""

    @staticmethod
    def _cookie(scope: dict) -> str:
        try:
            found = SimpleCookie(_header(scope, "cookie")).get(COOKIE)
        except CookieError:
            return ""
        return found.value if found else ""


def _same(given: str, wanted: str) -> bool:
    return secrets.compare_digest(given.encode("utf-8", "replace"), wanted.encode())


class _FamilyGuard(_LocalNetworkGuard):
    """The main page's guard, which also answers to the public name."""

    def __init__(self, app, *, settings, allowed_hosts: set[str], **rest):
        super().__init__(app, allowed_hosts=allowed_hosts, **rest)
        self._own = allowed_hosts
        self._settings = settings

    def _refuse(self, scope: dict):
        name = public_name(self._settings())
        self.allowed_hosts = self._own | {name} if name else self._own
        return super()._refuse(scope)


class FamilyServer(HttpServer):
    """The family page's server.  ``main`` is the owner's, when that is on."""

    def __init__(self, app, config: FamilyConfig, main: HttpServer | None = None):
        self.family = config
        #: Two thumbnails at a time, however many phones are scrolling: each
        #: one is a full photograph decoded on the Pi that draws the slideshow.
        self._thumb_slots = asyncio.Semaphore(2)
        #: The picture on the wall as a JPEG, kept until the picture changes,
        #: so ten phones looking at it cost one decode.
        self._now_lock = asyncio.Lock()
        self._now_key: tuple | None = None
        self._now_data: bytes | None = None
        super().__init__(app, HttpConfig(
            host=config.host, port=config.port,
            auth_user=config.auth_user, auth_password=config.auth_password,
            allowed_hosts=list(app.config.http.allowed_hosts or [])))
        if main is not None:
            # One queue and one memory of what has arrived, for both pages.
            self._upload_slots = main._upload_slots
            self._uploaded = main._uploaded

    def _build(self):
        api = FastAPI(title="picframe3 family page", docs_url=None, redoc_url=None,
                      openapi_url=None)
        api.add_middleware(_FamilyGuard, settings=lambda: self.app.config.family,
                           max_body=MAX_BODY_BYTES,
                           allowed_hosts=self.allowed_hosts(),
                           path_limits={"/api/upload":
                                        lambda: upload_module.limit_bytes(self.app.config)})
        # Added last, so it is asked first.
        api.add_middleware(_FamilyLink, settings=lambda: self.app.config.family)
        auth = self._auth_dependency()
        guard = [Depends(auth)] if auth else []

        # -- what is on the wall ---------------------------------------
        @api.get("/api/now", dependencies=guard)
        async def now():
            """Asked every few seconds by each open page, so it is kept cheap."""
            record = self.app.current[0] if self.app.current else None
            return {
                "name": self.app._hostname,
                "controls": bool(self.app.config.family.allow_controls),
                "paused": bool(self.app.paused),
                "display_on": bool(self.app.display_on),
                "current": self._describe(record) if record is not None else None,
            }

        @api.get("/api/now/picture", dependencies=guard)
        async def now_picture():
            data = await self._now_picture()
            return Response(data, media_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

        @api.post("/api/control/{button}", dependencies=guard)
        async def control(button: str):
            action = BUTTONS.get(button)
            if action is None:
                raise HTTPException(404, "no such button")
            self._controls_or_403()
            self.app.bus.submit(Command(action, {}, source="family"))
            return {"ok": True}

        # -- the library -----------------------------------------------
        @api.get("/api/folders", dependencies=guard)
        async def folders():
            rows = await _in_thread(self._folder_names)
            return [{"name": name, "count": count} for name, _path, count in rows]

        @api.get("/api/photos", dependencies=guard)
        async def photos(q: str = Query("", max_length=200),
                         folder: str = Query("", max_length=1000),
                         limit: int = Query(60, ge=1, le=120),
                         offset: int = Query(0, ge=0)):
            return await _in_thread(self._page, q.strip(), folder, limit, offset)

        @api.get("/api/photo/{file_id}/thumb", dependencies=guard)
        async def thumb(file_id: int, v: str = Query("")):
            record = await self._visible(file_id)
            async with self._thumb_slots:
                return await _thumbnail_response(record.path, bool(record.is_video),
                                                 versioned=bool(v))

        @api.post("/api/photo/{file_id}/show", dependencies=guard)
        async def show(file_id: int):
            """Put this picture on the wall; the slideshow carries on after it."""
            self._controls_or_403()
            record = await self._visible(file_id)
            self.app.bus.submit(Command(Action.JUMP, {"id": record.id}, source="family"))
            return {"ok": True}

        # -- adding pictures -------------------------------------------
        @api.get("/api/upload", dependencies=guard)
        async def upload_status():
            info = upload_module.status(self.app.config)
            return {"enabled": info["enabled"] and not info["error"],
                    "max_file_mb": info["max_file_mb"], "videos": info["videos"],
                    "extensions": info["extensions"]}

        @api.put("/api/upload", dependencies=guard)
        async def upload_file(request: Request, name: str = Query(..., max_length=400)):
            """One picture as the request body.  The page offers no folder."""
            async with self._upload_slots:
                try:
                    done = await upload_module.receive(self.app, request, name, "",
                                                       self._uploaded)
                except upload_module.UploadError as exc:
                    raise HTTPException(exc.status, exc.message) from None
            return {"status": done["status"], "name": done["name"]}

        # -- the page itself -------------------------------------------
        for address, (root, name) in ASSETS.items():
            self._serve(api, address, os.path.join(root, name), guard)
        return api

    def _auth_dependency(self):
        """The login, for people at home.  The family link is enough by itself."""
        check = super()._auth_dependency()
        if check is None:
            return None
        scheme = HTTPBasic(auto_error=False)

        def link_or_login(request: Request,
                          credentials: HTTPBasicCredentials | None = Depends(scheme)):
            if request.scope.get("family_link"):
                return "family"
            if credentials is None:
                raise HTTPException(401, "a login is needed",
                                    headers={"WWW-Authenticate": "Basic"})
            return check(credentials)

        return link_or_login

    @staticmethod
    def _serve(api, address: str, path: str, guard: list) -> None:
        @api.get(address, dependencies=guard, include_in_schema=False)
        async def asset():
            # Checked with the frame each time, as the main page's files are,
            # so an update reaches phones that have the page open.
            return FileResponse(path, headers={"Cache-Control": "no-cache"})

    # ------------------------------------------------------------------
    def _controls_or_403(self) -> None:
        if not self.app.config.family.allow_controls:
            raise HTTPException(403, "changing the picture from this page is switched off")

    async def _visible(self, file_id: int):
        """The library's record, unless it is one the library does not show."""
        record = await _in_thread(self.app.library.get, file_id)
        if record is None or record.hidden:
            raise HTTPException(404, "not found")
        return record

    @staticmethod
    def _describe(record) -> dict[str, Any]:
        """A picture, without where it is on the disk or on the map."""
        return {
            "id": record.id,
            # Ids are handed out again after a reindex; see thumbUrl() in app.js.
            "v": int(record.mtime or 0),
            "title": record.title or record.basename,
            "caption": record.caption or "",
            "location": record.location or "",
            "taken_at": record.taken_at,
            "is_video": bool(record.is_video),
        }

    def _page(self, q: str, folder: str, limit: int, offset: int) -> list[dict]:
        path = ""
        if folder:
            path = next((p for name, p, _n in self._folder_names() if name == folder), "")
            if not path:
                return []
        return [self._describe(r) for r in self._photos(q, limit, offset, False, path)
                if not r.hidden]

    def _folder_names(self) -> list[tuple[str, str, int]]:
        """(name, path, pictures) for the folder menu.  Called in a thread.

        The name is the path inside the picture folder.  With several picture
        folders it starts with the folder's own name, and with its number too
        if two of them are called the same, so that one name is one folder.
        """
        roots = [os.path.expanduser(p).rstrip("/") for p in self.app.picture_roots()]
        bases = [os.path.basename(r) for r in roots]
        rows = []
        for path, count in self._library_folders():
            index = next((i for i, r in enumerate(roots)
                          if path == r or path.startswith(r + "/")), None)
            if index is None:
                continue
            inside = os.path.relpath(path, roots[index])
            base = bases[index]
            if bases.count(base) > 1:
                base = f"{base} ({index + 1})"
            if inside == ".":
                name = base
            else:
                name = inside if len(roots) == 1 else f"{base}/{inside}"
            rows.append((name, path, count))
        return rows

    async def _now_picture(self) -> bytes:
        from ..media.preview import render_preview

        async with self._now_lock:
            record = self.app.current[0] if self.app.current else None
            if record is None or not os.path.exists(record.path):
                raise HTTPException(404, "no picture is on the frame")
            key = (record.path, record.mtime)
            if key == self._now_key and self._now_data is not None:
                return self._now_data
            video = bool(record.is_video)
            too_big = await _in_thread(_too_many_pixels, record.path, video)
            if too_big:
                raise HTTPException(413, too_big)
            data = await _in_thread(render_preview, record.path, video, NOW_SIZE, 82)
            if data is None:
                raise HTTPException(415, "cannot render this file as a picture")
            self._now_key, self._now_data = key, data
            return data

    # ------------------------------------------------------------------
    async def run(self) -> None:
        import uvicorn

        server = uvicorn.Server(uvicorn.Config(
            self.api, host=self.config.host, port=self.config.port,
            log_level="warning", access_log=False, lifespan="off",
            limit_concurrency=FAMILY_CONCURRENCY))
        # The signals belong to the frame and the main server; a second server
        # taking them over would be the only one told to stop.
        server.capture_signals = contextlib.nullcontext
        _log.info("family page on http://%s:%d/", self.config.host, self.config.port)
        try:
            await server.serve()
        except asyncio.CancelledError:
            server.should_exit = True
            raise
        except SystemExit:
            # uvicorn's answer to a port that is taken.  Let through, it would
            # take the slideshow down with it, and again after every restart.
            _log.error("family page disabled: could not listen on port %d; "
                       "choose another family.port", self.config.port)
