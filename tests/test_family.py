"""The family page: what it offers, and above all what it does not."""

from __future__ import annotations

import asyncio
import io
import os
import socket

import pytest
from PIL import Image

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from picframe3 import screens, uischema  # noqa: E402
from picframe3.app import PicFrame  # noqa: E402
from picframe3.config import Config  # noqa: E402
from picframe3.control import family  # noqa: E402
from picframe3.control.family import FamilyServer  # noqa: E402
from picframe3.control.http import HttpServer  # noqa: E402
from picframe3.events import Action  # noqa: E402


def jpeg(colour=(200, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), colour).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def config(tmp_path, photo_dir):
    cfg = Config()
    cfg.library.picture_folders = [str(photo_dir)]
    cfg.library.database = str(tmp_path / "library.db3")
    cfg.upload.enabled = True
    cfg.family.enabled = True
    return cfg


@pytest.fixture
def frame(config, library):
    frame = PicFrame(config)
    frame.library = library
    frame.sent = []
    frame.bus.submit = frame.sent.append
    return frame


@pytest.fixture
def client(frame, config):
    return at_home(frame, config)


#: A phone on the sofa, and the tunnel's own end on the frame.
SOFA, TUNNEL = ("192.168.1.20", 50000), ("127.0.0.1", 50000)
NAME = "frame.tail1234.ts.net"


def at_home(frame, config):
    return TestClient(FamilyServer(frame, config.family).api, client=SOFA)


def outside(frame, config, **kw):
    return TestClient(FamilyServer(frame, config.family).api, client=TUNNEL,
                      base_url=f"https://{NAME}", **kw)


def test_the_page_and_everything_it_loads_is_served(client):
    page = client.get("/")
    assert page.status_code == 200 and "Now showing" in page.text
    for path in ("/style.css", "/family.css", "/family.js", "/favicon.ico",
                 "/fonts/inter-latin.woff2"):
        assert client.get(path).status_code == 200, path


def test_nothing_else_answers_on_this_port(client):
    """The list is the point of the whole module: a new route is a decision."""
    def walk(routes):
        for r in routes:
            inner = getattr(r, "original_router", None)
            if inner is not None:
                yield from walk(inner.routes)
            else:
                yield r
    routes = {r.path for r in walk(client.app.routes)}
    assert {r for r in routes if r.startswith("/api")} == {
        "/api/now", "/api/now/picture", "/api/control/{button}", "/api/folders",
        "/api/photos", "/api/photo/{file_id}/thumb", "/api/photo/{file_id}/show",
        "/api/upload"}


def test_the_owners_interface_is_not_reachable(frame, config, client):
    """Every address of the main page, tried on this port."""
    main = HttpServer(frame, config.http).api.openapi()["paths"]
    shared = {"/api/upload"}
    assert len(main) > 40
    for path, methods in main.items():
        if path in shared:
            continue
        for method in methods:
            url = path.replace("{file_id}", "1").replace("{stored_as}", "x").replace(
                "{action}", "delete")
            assert client.request(method.upper(), url, json={}).status_code in (404, 405), url
    for path in ("/mcp", "/app.js", "/index.html", "/save/1", "/../config.yaml"):
        assert client.get(path).status_code == 404, path
    assert frame.sent == []


@pytest.mark.parametrize("button", ["delete", "shutdown", "restart", "set_config",
                                    "display_off", "jump", "set_filters"])
def test_only_three_buttons(client, frame, button):
    assert client.post(f"/api/control/{button}", json={"key": "x"}).status_code == 404
    assert frame.sent == []


def test_the_buttons_and_tapping_a_picture(client, frame):
    assert client.post("/api/control/next").status_code == 200
    photo = client.get("/api/photos").json()[0]
    assert client.post(f"/api/photo/{photo['id']}/show").status_code == 200
    assert [c.action for c in frame.sent] == [Action.NEXT, Action.JUMP]
    assert frame.sent[1].payload == {"id": photo["id"]}


def test_controls_can_be_switched_off_while_running(client, frame, config):
    photo = client.get("/api/photos").json()[0]
    config.family.allow_controls = False
    assert client.post("/api/control/next").status_code == 403
    assert client.post(f"/api/photo/{photo['id']}/show").status_code == 403
    assert client.get("/api/now").json()["controls"] is False
    assert frame.sent == []


def test_no_paths_and_no_coordinates_leave_the_frame(client, frame, photo_dir, library):
    frame.current = library.query("SELECT * FROM files WHERE basename='exif.jpg'")
    said = "".join(client.get(p).text for p in
                   ("/api/now", "/api/photos", "/api/folders", "/api/upload"))
    assert str(photo_dir) not in said
    assert "latitude" not in said and "48.1" not in said


def test_now_and_its_picture(client, frame, library):
    assert client.get("/api/now").json()["current"] is None
    assert client.get("/api/now/picture").status_code == 404
    frame.current = library.query("SELECT * FROM files WHERE basename='img01.jpg'")
    assert client.get("/api/now").json()["current"]["title"] == "img01.jpg"
    reply = client.get("/api/now/picture")
    assert Image.open(io.BytesIO(reply.content)).width == 1080


def test_folders_are_names_and_can_be_asked_for(client):
    folders = {f["name"]: f["count"] for f in client.get("/api/folders").json()}
    assert folders == {"2023": 3, "2024": 4}
    assert len(client.get("/api/photos", params={"folder": "2024"}).json()) == 4
    assert client.get("/api/photos", params={"folder": "/etc"}).json() == []


def test_folders_of_the_same_name_stay_apart(frame, config, client, monkeypatch):
    monkeypatch.setattr(frame, "picture_roots", lambda: ["/a/pics", "/b/pics"])
    monkeypatch.setattr(frame.library, "folders", lambda: [("/a/pics/x", 1), ("/b/pics/x", 2)])
    names = [f["name"] for f in client.get("/api/folders").json()]
    assert names == ["pics (1)/x", "pics (2)/x"]


def test_a_hidden_picture_is_not_there(client, library):
    photo = client.get("/api/photos").json()[0]
    assert client.get(f"/api/photo/{photo['id']}/thumb").status_code == 200
    library.connect().execute("UPDATE files SET hidden=1 WHERE id=?", (photo["id"],))
    library.connect().commit()
    assert client.get(f"/api/photo/{photo['id']}/thumb").status_code == 404
    assert client.post(f"/api/photo/{photo['id']}/show").status_code == 404


def test_adding_a_picture(client, photo_dir):
    reply = client.put("/api/upload", params={"name": "beach.jpg", "folder": "x"}, content=jpeg())
    assert reply.json() == {"status": "saved", "name": "beach.jpg"}
    assert os.path.exists(photo_dir / "Upload" / "beach.jpg")
    again = client.put("/api/upload", params={"name": "b.jpg"}, content=jpeg())
    assert again.json()["status"] == "duplicate"


def test_adding_obeys_the_upload_switch(client, config):
    config.upload.enabled = False
    assert client.get("/api/upload").json()["enabled"] is False
    assert client.put("/api/upload", params={"name": "a.jpg"}, content=jpeg()).status_code == 403


def test_a_file_that_is_no_picture_is_refused(client):
    reply = client.put("/api/upload", params={"name": "a.jpg"}, content=b"<html>")
    assert reply.status_code == 415


def test_the_same_guard_against_other_websites(client):
    assert client.get("/api/now", headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/api/control/next",
                       headers={"Origin": "https://evil.example"}).status_code == 403


def test_its_login_is_its_own(frame, config):
    config.http.auth_user, config.http.auth_password = "owner", "secret"
    config.family.auth_user, config.family.auth_password = "family", "photos"
    client = at_home(frame, config)
    for path in ("/", "/family.js", "/api/now", "/api/photos", "/api/upload"):
        assert client.get(path).status_code == 401, path
    assert client.get("/api/now", auth=("owner", "secret")).status_code == 401
    assert client.get("/api/now", auth=("family", "photos")).status_code == 200


def test_a_taken_port_does_not_stop_the_frame(frame, config, caplog):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        config.family.host, config.family.port = "127.0.0.1", taken.getsockname()[1]
        asyncio.run(FamilyServer(frame, config.family).run())
    assert "family page disabled" in caplog.text


def test_two_screens_get_two_ports():
    main = Config()
    main.family.enabled = True
    two = screens.make_second_config(main)
    assert len({main.http.port, main.family.port, two.http.port, two.family.port}) == 4


def test_off_by_default_and_its_password_is_masked():
    cfg = Config()
    assert cfg.family.enabled is False
    cfg.family.auth_password = "photos"
    assert uischema.redact(cfg.as_dict())["family"]["auth_password"] == uischema.REDACTED


# --------------------------------------------------------------------------
# From outside the house
# --------------------------------------------------------------------------
EVERYTHING = ("/", "/family.js", "/style.css", "/favicon.ico", "/api/now",
              "/api/now/picture", "/api/photos", "/api/folders", "/api/upload",
              "/api/photo/1/thumb", "/nothing")


@pytest.fixture
def linked(config):
    config.family.public_name = f"https://{NAME}/"
    config.family.link_key = family.new_key()
    return family.family_link(config.family)


def test_the_link_opens_the_page_and_keeps_it_open(frame, config, linked):
    phone = outside(frame, config)
    page = phone.get(linked)
    assert page.status_code == 200 and "Now showing" in page.text
    cookie = page.headers["set-cookie"]
    assert all(w in cookie for w in ("Secure", "HttpOnly", "SameSite=Lax"))
    assert config.family.link_key not in cookie
    for path in ("/", "/family.js", "/api/now", "/api/photos", "/api/upload"):
        assert phone.get(path).status_code == 200, path
    same = {"Origin": f"https://{NAME}"}
    assert phone.post("/api/control/next", headers=same).status_code == 200
    assert phone.put("/api/upload", params={"name": "a.jpg"}, content=jpeg(),
                     headers=same).status_code == 200


@pytest.mark.parametrize("path", EVERYTHING)
def test_without_the_link_there_is_nothing(frame, config, linked, path):
    phone = outside(frame, config)
    assert phone.get(path).status_code == 403
    assert phone.get(path, params={"key": "x" * 43}).status_code == 403
    assert phone.get(path, headers={"Cookie": f"{family.COOKIE}=x"}).status_code == 403
    assert phone.put("/api/upload", params={"name": "a.jpg"},
                     content=jpeg()).status_code == 403
    assert "set-cookie" not in phone.get(path).headers


def test_with_no_key_made_nobody_gets_in(frame, config):
    config.family.public_name = NAME
    for key in ("", "short"):
        config.family.link_key = key
        assert outside(frame, config).get("/", params={"key": key}).status_code == 403
    config.family.link_key, config.family.public_name = family.new_key(), ""
    assert outside(frame, config).get(
        "/", params={"key": config.family.link_key}).status_code == 403


def test_a_new_link_shuts_out_the_old_one(frame, config, linked):
    phone = outside(frame, config)
    assert phone.get(linked).status_code == 200
    config.family.link_key = family.new_key()
    assert phone.get("/api/now").status_code == 403
    assert phone.get(linked).status_code == 403
    assert phone.get(family.family_link(config.family)).status_code == 200


@pytest.mark.parametrize("client, headers", [
    (TUNNEL, {"Host": "192.168.1.5:9080"}),             # a tunnel that hides itself
    (TUNNEL, {"Host": "localhost"}),
    (SOFA, {"Host": NAME}),                             # the public name, from inside
    (SOFA, {"X-Forwarded-For": "192.168.1.9"}),         # a proxy elsewhere in the house
    (SOFA, {"Forwarded": "for=192.168.1.9"}),
    (("203.0.113.9", 5000), {"Host": "192.168.1.5"}),   # a port opened on the router
    (("::ffff:203.0.113.9", 5000), {}),
    (("", 0), {}),
])
def test_every_doubt_counts_as_outside(frame, config, linked, client, headers):
    api = TestClient(FamilyServer(frame, config.family).api, client=client)
    assert api.get("/api/photos", headers=headers).status_code == 403


def test_at_home_nothing_changes(frame, config, linked):
    home = at_home(frame, config)
    assert home.get("/").status_code == 200
    assert "set-cookie" not in home.get("/").headers


def test_the_link_is_enough_where_home_has_a_login(frame, config, linked):
    config.family.auth_user, config.family.auth_password = "family", "photos"
    assert at_home(frame, config).get("/").status_code == 401
    phone = outside(frame, config)
    assert phone.get(linked).status_code == 200
    assert phone.get("/api/photos").status_code == 200


def test_another_site_cannot_use_the_cookie(frame, config, linked):
    phone = outside(frame, config)
    phone.get(linked)
    assert phone.post("/api/control/next",
                      headers={"Origin": "https://evil.example"}).status_code == 403


def test_the_link_is_made_and_saved_from_the_main_page(config, library, tmp_path):
    frame = PicFrame(config)
    frame.library = library
    frame.bus.submit = lambda c: frame._apply_setting(c.payload["key"], c.payload["value"])
    config.source_path = str(tmp_path / "config.yaml")
    main = TestClient(HttpServer(frame, config.http).api)
    config.family.public_name = NAME
    assert main.get("/api/family/link").json()["link"] == ""
    first = main.post("/api/family/link").json()["link"]
    assert first.startswith(f"https://{NAME}/?key=") and len(first) > 70
    assert Config.from_file(config.source_path).family.link_key in first
    assert main.post("/api/family/link").json()["link"] != first
    assert config.family.link_key not in main.get("/api/config").text
    assert config.family.link_key not in main.get("/api/config/schema").text


# --------------------------------------------------------------------------
# Beside the page for guests, which is somebody else's page altogether
# --------------------------------------------------------------------------
def test_settings_from_when_it_was_called_guest_move_over():
    """The link the family has on their phones must survive the new name."""
    key = family.new_key()
    old = {"guest": {"enabled": True, "port": 9080, "allow_controls": False,
                     "public_name": NAME, "link_key": key}}
    cfg = Config.from_dict(old)
    assert cfg.family.enabled and cfg.family.link_key == key
    assert cfg.family.public_name == NAME and cfg.family.allow_controls is False
    # That page asks for no password, so it must not come on by itself.
    assert cfg.guest.enabled is False
    again = Config.from_dict(cfg.as_dict())
    assert again.as_dict() == cfg.as_dict()


@pytest.mark.parametrize("data", [
    {"guest": {"enabled": True, "allow_controls": False}},
    {"guest": {"enabled": True}, "family": {"enabled": True}},
    {"guest": None}, {},
])
def test_the_guests_page_keeps_its_own_settings(data):
    cfg = Config.from_dict(data)
    assert cfg.guest.enabled is bool((data.get("guest") or {}).get("enabled"))
    assert cfg.family.enabled is bool((data.get("family") or {}).get("enabled"))


def test_the_guests_page_is_not_on_this_port(frame, config, linked):
    config.guest.enabled = True
    phone = outside(frame, config)
    assert phone.get("/add").status_code == 403
    phone.get(linked)
    for path in ("/add", "/add/status", "/add/guest.js", "/api/guest", "/api/backup"):
        assert phone.get(path).status_code == 404, path


def test_updates_come_from_where_this_page_is():
    """The original has no family page, so its Update button would remove it."""
    from picframe3 import updates
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("update-helper.sh", "install.sh"):
        with open(os.path.join(root, "packaging", name), encoding="utf-8") as fh:
            code = [line for line in fh if not line.lstrip().startswith("#")]
        assert "sapnho/" not in "".join(code) and updates.REPO in "".join(code), name
