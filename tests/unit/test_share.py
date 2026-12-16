"""Share links: App.share(), ShareLink, `mrg share` and `mrg run --view
--share`, against a mock server that speaks the owner endpoints
(POST/GET/PATCH/DELETE /sessions/{id}/share) over real HTTP."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import manhattan_reasoning_gym as mrg
from manhattan_reasoning_gym import _app as _app_mod
from manhattan_reasoning_gym import _cli, _share, _transport

SESSION = "a" * 32
URL_BASE = "https://app.example.test/#/play/"


class MockServer:
    """The share-link owner endpoints, in memory.

    ``sessions`` are the live sessions the key holds; ``stream_open`` makes
    POST answer 409 stream_busy (``busy_for`` POSTs, then it frees up);
    ``framebuffer=False`` makes it answer 422 no_channels; ``supported=False`` makes the
    routes not exist (a server from before share links).
    """

    def __init__(self):
        self.sessions = {SESSION}
        self.link: dict | None = None
        self.busy_for = 0
        self.framebuffer = True
        self.supported = True
        self.unavailable = False
        self.calls: list[tuple[str, str, dict | None]] = []
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body=None):
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def _handle(self, method):
                body = self._body()
                mock.calls.append((method, self.path, body))
                if self.headers.get("X-API-Key") != "k":
                    return self._send(401, {"detail": "Not authenticated"})
                parts = self.path.strip("/").split("/")
                if (not mock.supported or len(parts) != 3
                        or parts[0] != "sessions" or parts[2] != "share"):
                    return self._send(404, {"detail": "Not Found"})
                if parts[1] not in mock.sessions:
                    return self._send(404, {"detail": {
                        "error": "session_not_found",
                        "message": "No such session."}})
                return getattr(mock, f"do_{method}")(self._send, body)

            def do_POST(self):
                self._handle("POST")

            def do_GET(self):
                self._handle("GET")

            def do_PATCH(self):
                self._handle("PATCH")

            def do_DELETE(self):
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # -- the endpoints ------------------------------------------------------

    def _no_link(self, send):
        send(404, {"detail": {"error": "share_not_found",
                              "message": "This session has no share link."}})

    def do_POST(self, send, body):
        if self.link is not None:
            return send(200, self.link)
        if self.busy_for:
            self.busy_for -= 1
            return send(409, {"detail": {"error": "stream_busy",
                                         "message": "Close your stream."}})
        if not self.framebuffer:
            return send(422, {"detail": {"error": "no_channels",
                                         "message": "Nothing to share."}})
        if self.unavailable:
            return send(503, {"detail": {"error": "board_unavailable",
                                         "message": "Board unavailable."}})
        self.link = {
            "url": URL_BASE + "t" * 22, "token": "t" * 22,
            "mode": (body or {}).get("mode", "watch"),
            "channels": [
                {"id": 0, "type": "framebuffer", "sharing": "broadcast",
                 "width": 160, "height": 120, "format": "rgb332",
                 "page_bytes": 1024, "pages": 19},
                {"id": 1, "type": "keys", "sharing": "broadcast"},
                {"id": 2, "type": "hologram", "sharing": "turns"},
            ],
            "created_at": "2026-12-16T18:00:00Z",
            "ends_at": "2026-12-16T20:00:00Z",
            "viewers": 0, "max_viewers": 50,
        }
        send(201, self.link)

    def do_GET(self, send, body):
        if self.link is None:
            return self._no_link(send)
        send(200, self.link)

    def do_PATCH(self, send, body):
        if self.link is None:
            return self._no_link(send)
        self.link = {**self.link, "mode": body["mode"]}
        send(200, self.link)

    def do_DELETE(self, send, body):
        if self.link is None:
            return self._no_link(send)
        self.link = None
        send(204)


@pytest.fixture
def server():
    s = MockServer()
    yield s
    s.close()


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MRG_API_KEY", raising=False)
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    monkeypatch.setenv("MRG_NO_BROWSER", "1")

    def make(server, **kwargs):
        return mrg.App("x", design="d.v", session=SESSION, api_key="k",
                       api_url=server.url, **kwargs)

    return make


def posts(server):
    return [c for c in server.calls if c[0] == "POST"]


# -- App.share() ------------------------------------------------------------


def test_share_makes_a_watch_link(server, make_app):
    link = make_app(server).share()
    assert isinstance(link, mrg.cloud.ShareLink)
    assert link.url == URL_BASE + "t" * 22
    assert link.mode == "watch"
    assert link.ends_at is not None and link.ends_at.year == 2026
    assert link.max_viewers == 50
    assert [c["type"] for c in link.channels] == ["framebuffer", "keys", "hologram"]
    assert link.channel("framebuffer")["width"] == 160
    assert link.channel("text") is None
    assert posts(server) == [("POST", f"/sessions/{SESSION}/share", {"mode": "watch"})]


def test_share_play_and_set_mode(server, make_app):
    app = make_app(server)
    link = app.share("play")
    assert link.mode == "play"
    assert link.set_mode("watch") is link and link.mode == "watch"
    assert server.link["mode"] == "watch"


def test_share_again_returns_the_existing_link(server, make_app):
    app = make_app(server)
    first = app.share("play")
    again = app.share()          # no mode given: the existing one is kept
    assert again.url == first.url and again.mode == "play"
    switched = app.share("watch")  # a mode given: the link is switched
    assert switched.mode == "watch"
    assert [c[0] for c in server.calls] == ["POST", "POST", "POST", "PATCH"]


def test_share_link_and_revoke(server, make_app):
    app = make_app(server)
    assert app.share_link() is None
    link = app.share()
    assert app.share_link().url == link.url
    assert link.revoke() is True
    assert app.share_link() is None
    assert link.revoke() is False  # already gone
    with pytest.raises(mrg.cloud.ShareError) as exc:
        link.refresh()
    assert exc.value.code == "share_not_found"


def test_bad_mode_is_refused_before_any_request(server, make_app):
    with pytest.raises(ValueError, match="watch"):
        make_app(server).share("spectate")
    assert server.calls == []


@pytest.mark.parametrize(
    "setup, code, words",
    [
        (lambda s: setattr(s, "busy_for", 99),
         "stream_busy", "Close the local viewer"),
        (lambda s: setattr(s, "framebuffer", False),
         "no_channels", "nothing to share: no live view adapter found"),
        (lambda s: s.sessions.clear(), "session_not_found", "mrg status"),
        (lambda s: setattr(s, "unavailable", True),
         "board_unavailable", "Try again"),
    ],
)
def test_refusals_say_what_to_do(server, make_app, setup, code, words):
    setup(server)
    with pytest.raises(mrg.cloud.ShareError) as exc:
        make_app(server).share()
    assert exc.value.code == code
    assert words in str(exc.value)
    assert not isinstance(exc.value, mrg.cloud.ShareUnsupported)


def test_a_server_without_share_links_says_so(server, make_app):
    server.supported = False
    app = make_app(server)
    unsupported = "doesn't support share links yet"
    with pytest.raises(mrg.cloud.ShareUnsupported, match=unsupported):
        app.share()
    with pytest.raises(mrg.cloud.ShareUnsupported):
        app.share_link()


def test_share_closes_the_apps_own_socket_and_moves_read_write_to_http(
    server, make_app, monkeypatch
):
    app = make_app(server)
    closed = []

    class Sock:
        def close(self):
            closed.append(True)

    app._connection = Sock()
    server.busy_for = 1  # the server still sees the socket for a moment
    monkeypatch.setattr(_app_mod.time, "sleep", lambda s: None)
    link = app.share()
    assert closed == [True] and app._connection is None
    assert len(posts(server)) == 2
    assert app.transport == _transport.HTTP
    link.revoke()
    assert app.transport == _transport.WEBSOCKET


def test_share_with_the_apps_own_viewer_open_is_refused(server, make_app):
    app = make_app(server)

    class Viewer:
        running = True

    app._viewers.append(Viewer())
    with pytest.raises(mrg.cloud.ShareError, match="live view") as exc:
        app.share()
    assert exc.value.code == "stream_busy"
    assert server.calls == []


def test_owner_stream_refused_while_shared_explains_it():
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    exc = ConnectionClosedError(Close(4503, "shared: watch on the share page"), None)
    err = _transport._closed_error(exc, SESSION, "a read")
    assert "share link" in str(err) and "mrg share --revoke" in str(err)
    busy = ConnectionClosedError(Close(4503, "board busy"), None)
    assert "busy" in str(_transport._closed_error(busy, SESSION, "a read"))


# -- mrg share ----------------------------------------------------------------


def _share_args(server, **kw):
    base = dict(api_key="k", api_url=server.url, session=None, mode=None,
                revoke=False, json=False)
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def one_session(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(_cli._client, "list_sessions",
                        lambda key, url: [{"session_id": SESSION}])


def test_share_flags_parse(monkeypatch):
    seen = {}
    monkeypatch.setattr(_cli, "cmd_share", lambda args: seen.update(vars(args)))
    for argv, mode, revoke in (([], None, False), (["--play"], "play", False),
                               (["--watch"], "watch", False),
                               (["--revoke"], None, True)):
        monkeypatch.setattr(sys, "argv", ["mrg", "share", *argv])
        _cli.main()
        assert (seen["mode"], seen["revoke"]) == (mode, revoke)
    monkeypatch.setattr(sys, "argv", ["mrg", "share", "--play", "--revoke"])
    with pytest.raises(SystemExit):
        _cli.main()


def test_mrg_share_creates_switches_and_revokes(server, one_session, capsys):
    _cli.cmd_share(_share_args(server))
    out = capsys.readouterr().out
    assert "share link created (watch: anyone with the link can watch)" in out
    assert URL_BASE in out and "mrg reset" in out and "0 of 50" in out
    # unknown channel types are named, not dropped or crashed on
    assert "live view 160x120, keyboard, hologram" in out

    _cli.cmd_share(_share_args(server, mode="play"))
    out = capsys.readouterr().out
    assert "(play: anyone with the link can watch and play)" in out
    assert server.link["mode"] == "play"

    _cli.cmd_share(_share_args(server))  # shows it, mode unchanged
    assert "(play:" in capsys.readouterr().out

    _cli.cmd_share(_share_args(server, revoke=True))
    assert "revoked" in capsys.readouterr().out and server.link is None
    _cli.cmd_share(_share_args(server, revoke=True))
    assert "no share link" in capsys.readouterr().out


def test_mrg_share_json(server, one_session, capsys):
    _cli.cmd_share(_share_args(server, json=True))
    assert json.loads(capsys.readouterr().out)["mode"] == "watch"


@pytest.mark.parametrize(
    "setup, words",
    [
        (lambda s: setattr(s, "busy_for", 99), "Close the local viewer"),
        (lambda s: setattr(s, "framebuffer", False), "nothing to share"),
        (lambda s: setattr(s, "supported", False), "doesn't support share links yet"),
    ],
)
def test_mrg_share_errors_are_one_line(server, one_session, setup, words):
    setup(server)
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_share(_share_args(server))
    assert str(exc.value).startswith("error: ") and words in str(exc.value)


# -- mrg run --view --share ------------------------------------------------------


def _run_args(server, **kw):
    base = dict(
        file="app.py", fpga_id=None, session=SESSION, sys_clk_freq=None,
        timing_target_mhz=None, top=None, api_url=None, api_key=None,
        no_program=True, transport=None, view=True, view_mode="dirty",
        share=True, share_mode=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _run_app(server, make_app, monkeypatch, entry=None):
    app = make_app(server)
    app._entrypoint = entry or (lambda: None)
    monkeypatch.setattr(_cli, "_load_user_module",
                        lambda path: _app_mod._registry.append(app))
    monkeypatch.setattr(_cli, "_resolve_session", lambda *a: SESSION)
    monkeypatch.setattr(app, "show", lambda **kw: pytest.fail("no local viewer"))
    return app


def test_run_share_flags_parse(monkeypatch):
    seen = {}
    monkeypatch.setattr(_cli, "cmd_run", lambda args: seen.update(vars(args)))
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--view", "--share",
                                      "--share-mode", "play"])
    _cli.main()
    assert seen["share"] is True and seen["share_mode"] == "play"
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--view"])
    _cli.main()
    assert seen["share"] is False and seen["share_mode"] is None


def test_run_view_share_shares_after_the_entrypoint(server, make_app, monkeypatch,
                                                    capsys):
    during = {}
    opened = []
    monkeypatch.setattr(_cli, "_can_open_browser", lambda: True)
    monkeypatch.delenv("MRG_NO_BROWSER")
    import webbrowser
    monkeypatch.setattr(webbrowser, "open", opened.append)
    app = _run_app(server, make_app, monkeypatch,
                   entry=lambda: during.update(link=server.link))
    _cli.cmd_run(_run_args(server, share_mode="play"))
    out = capsys.readouterr().out
    assert during["link"] is None            # the script had the stream to itself
    assert server.link["mode"] == "play"
    assert URL_BASE in out
    assert "until you run 'mrg reset' or the session reaches its time limit" in out
    assert opened == [server.link["url"]]
    assert app._viewers == []


def test_run_share_respects_mrg_no_browser(server, make_app, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(_cli, "_can_open_browser", lambda: True)
    import webbrowser
    monkeypatch.setattr(webbrowser, "open", opened.append)
    _run_app(server, make_app, monkeypatch)
    _cli.cmd_run(_run_args(server))
    assert opened == [] and URL_BASE in capsys.readouterr().out


def test_run_share_without_view_is_refused(server, make_app, monkeypatch):
    _run_app(server, make_app, monkeypatch)
    with pytest.raises(SystemExit, match="--share goes with --view"):
        _cli.cmd_run(_run_args(server, view=False))
    assert server.calls == []


def test_run_share_failure_keeps_the_board_and_says_so(server, make_app, monkeypatch):
    server.framebuffer = False
    released = []
    monkeypatch.setattr(_app_mod._client, "release_session",
                        lambda *a: released.append(a) or "job")
    _run_app(server, make_app, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_run(_run_args(server))
    assert "nothing to share" in str(exc.value) and "mrg reset" in str(exc.value)
    assert released == []


def test_run_share_not_made_when_the_entrypoint_fails(server, make_app, monkeypatch):
    def boom():
        raise RuntimeError("script failed")

    _run_app(server, make_app, monkeypatch, entry=boom)
    with pytest.raises(RuntimeError, match="script failed"):
        _cli.cmd_run(_run_args(server))
    assert server.calls == []


def test_share_module_names_are_exported():
    assert mrg.cloud.ShareUnsupported.__mro__[1] is mrg.cloud.ShareError
    assert _share.MODES == ("watch", "play")
