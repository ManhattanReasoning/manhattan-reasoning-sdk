"""Live framebuffer view: bulk-read wire ops, pipelining on the WebSocket
transport, App.frames() (fast path and old-firmware fallback), read_fifo,
the virtual keyboard, PNG output, and the local viewer (App.show()).

All against tests/unit/fake_board.py: a real local WebSocket server that
answers like the board's firmware over a model of a design with the
mrw_vga_adapter (examples/vga_pong).
"""

from __future__ import annotations

import json
import struct
import threading
import time
import urllib.error
import urllib.request
import zlib

import pytest
from fake_board import FakeBoard

import manhattan_reasoning_gym as mrg
from manhattan_reasoning_gym import _app as _app_mod
from manhattan_reasoning_gym import _transport, _vga, _wire


@pytest.fixture
def board():
    boards = []

    def make(**kwargs):
        b = FakeBoard(**kwargs)
        boards.append(b)
        return b

    yield make
    for b in boards:
        b.close()


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MRG_API_KEY", raising=False)
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    monkeypatch.setenv("MRG_NO_BROWSER", "1")
    monkeypatch.setattr(_app_mod._client, "release_session", lambda *a: "job-1")
    apps = []

    def make(board, **kwargs):
        app = mrg.App("x", design="d.v", session="sess-1", api_key="k",
                      api_url=board.url, **kwargs)
        apps.append(app)
        return app

    yield make
    for app in apps:
        for v in list(app._viewers):
            v.close()
        app._close_connection()


def paint(board, seed=1):
    for i in range(board.width * board.height):
        board.fb[i] = (i * 7 + seed) & 0xFF


# -- wire ------------------------------------------------------------------------


def test_info_probe_and_reply():
    assert _wire.info_request() == bytes([0x05, 0, 0, 0, 0, 0, 0, 0])
    ok = bytes([0, 0, 0, 4]) + struct.pack(">4I", 0x4D524746, 2, 7, (512 << 16) | 512)
    info = _wire.FirmwareInfo.from_response(ok)
    caps = (info.version, info.sweep, info.sweep_dirty, info.read_fifo)
    assert caps == (2, True, True, True)
    assert info.dirty_max_pages == 512 and info.region_words == 512
    assert info.link_mbps is None
    five = bytes([0, 0, 0, 5]) + struct.pack(
        ">5I", 0x4D524746, 2, 7, (512 << 16) | 512, 0x10E | (1 << 8))
    linked = _wire.FirmwareInfo.from_response(five)
    assert (linked.link_mbps, linked.full_duplex) == (100, True)
    old = _wire.FirmwareInfo.from_response(bytes([1, 0, 0, 0]))
    assert (old.version, old.sweep, old.read_fifo) == (1, False, False)


def test_bulk_request_encodings():
    assert _wire.sweep_request(0x400, 0x318, 0, 19, 256) == (
        bytes([0x03, 0, 0, 4]) + struct.pack(">5I", 0x400, 0x318, 0, 19, 256))
    assert _wire.sweep_dirty_request(0x400, 0x318, 0x340, 19, 256)[0] == 0x04
    expect = bytes([0x82, 0, 0, 1]) + struct.pack(">2I", 0x10, 5)
    assert _wire.read_fifo_request(0x10, 5) == expect


def test_split_dirty_body():
    body = struct.pack(">3I", 4, 1, 2) + struct.pack(">3I", 9, 3, 4)
    assert _wire.split_dirty_body(body, 2) == [
        (4, struct.pack(">2I", 1, 2)), (9, struct.pack(">2I", 3, 4))]
    with pytest.raises(ValueError):
        _wire.split_dirty_body(body[:-4], 2)


def test_response_body_refuses_errors():
    with pytest.raises(ValueError, match="refused"):
        _wire.response_body(bytes([1, 0, 0, 0]))


# -- pipelining -------------------------------------------------------------------


def read_req(addr, count=1):
    return _wire.WishboneRequest(
        op=_wire.WishboneOp.READ, address=addr, count=count).to_bytes()


def test_iter_many_keeps_depth_requests_in_flight(board):
    b = board(reply_delay=0.02)
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        b.regs[20:28] = range(101, 109)
        replies = list(t.iter_many([read_req(4 * i) for i in range(20, 28)], depth=3))
        assert [_wire.WishboneResponse.from_bytes(r).data[0] for r in replies] == list(
            range(101, 109))
        assert b.max_in_flight == 3
    finally:
        t.close()


def test_transact_many_returns_replies_in_order(board):
    b = board()
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        b.regs[:4] = [5, 6, 7, 8]
        out = t.transact_many([read_req(4 * i) for i in range(4)], depth=8)
        words = [_wire.WishboneResponse.from_bytes(r).data for r in out]
        assert words == [[5], [6], [7], [8]]
    finally:
        t.close()


def test_calls_during_iteration_get_their_own_replies(board):
    b = board(reply_delay=0.005)
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        b.regs[1] = 11
        b.regs[2] = 22
        got = []
        for i, raw in enumerate(t.iter_many((read_req(4) for _ in range(20)), depth=2)):
            got.append(_wire.WishboneResponse.from_bytes(raw).data[0])
            if i % 5 == 0:  # same thread, mid-iteration
                assert t.read(8) == [22]
        assert got == [11] * 20
    finally:
        t.close()


def test_other_thread_calls_interleave_with_a_pipeline(board):
    b = board(reply_delay=0.002)
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        b.regs[1] = 11
        b.regs[2] = 22
        stop = threading.Event()
        side = []

        def other():
            while not stop.is_set():
                side.append(t.read(8)[0])

        th = threading.Thread(target=other)
        th.start()
        main = [_wire.WishboneResponse.from_bytes(r).data[0]
                for r in t.iter_many((read_req(4) for _ in range(60)), depth=2)]
        stop.set()
        th.join()
        assert main == [11] * 60
        assert side and set(side) == {22}
    finally:
        t.close()


def test_stopping_early_drops_replies_in_flight(board):
    b = board(reply_delay=0.01)
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        b.regs[1] = 11
        b.regs[2] = 22
        it = t.iter_many((read_req(4) for _ in range(100)), depth=4)
        next(it)
        it.close()
        assert t.read(8) == [22]  # not a stale 11
    finally:
        t.close()


def test_only_one_pipeline_at_a_time(board):
    b = board()
    t = _transport.WebSocketTransport("s", "k", b.url)
    try:
        it = t.iter_many((read_req(4) for _ in range(5)), depth=2)
        next(it)
        with pytest.raises(RuntimeError, match="already"):
            next(t.iter_many([read_req(4)]))
        it.close()
    finally:
        t.close()


# -- frames -------------------------------------------------------------------------


def test_detect_reads_the_adapter(board, make_app):
    b = board(width=40, height=30)
    layout = _vga.VgaLayout.detect(make_app(b))
    assert (layout.width, layout.height, layout.pages) == (40, 30, 2)
    assert (layout.window, layout.page_reg, layout.dirty_base, layout.key_reg) == (
        0x400, 0x318, 0x340, 0x31C)


def test_detect_without_an_adapter_says_what_to_do(board, make_app):
    with pytest.raises(LookupError, match="VgaLayout"):
        _vga.VgaLayout.detect(make_app(board(adapter=False)))


@pytest.mark.parametrize("firmware", [2, 1])
@pytest.mark.parametrize("mode", ["full", "dirty"])
def test_frames_match_the_framebuffer(board, make_app, firmware, mode):
    b = board(width=40, height=30, firmware=firmware)
    paint(b)
    app = make_app(b)
    frames = app.frames(mode=mode, count=3, depth=1)  # in step with the drawing
    first = next(frames)
    assert first.pixels == b.pixels() and first.changed == (0, 1)
    b.draw(5, 2, 0xE0)            # page 0
    b.draw(39, 29, 0x1C)          # page 1 (pixel 1199: word 299)
    second = next(frames)
    assert second.pixels == b.pixels()
    if mode == "dirty":
        # The full first read doesn't clear the bitmap; once it has been
        # read, a frame with no drawing changes nothing.
        assert next(frames).changed == ()
    frames.close()
    ops = set(b.ops())
    if firmware == 1:
        assert not ops & {0x03, 0x04, 0x82}    # never the bulk ops
    else:
        assert 0x03 in ops and (mode == "full" or 0x04 in ops)


def test_dirty_frames_carry_only_changed_pages(board, make_app):
    b = board(width=64, height=64)            # 4 pages
    app = make_app(b)
    frames = app.frames(mode="dirty", depth=1)
    next(frames)
    next(frames)                              # bitmap read once: now clean
    b.draw(0, 40, 0xFF)                       # pixel 2560 -> word 640 -> page 2
    f = next(frames)
    assert f.changed == (2,) and f.pixel(0, 40) == 0xFF
    frames.close()


@pytest.mark.parametrize(("relay", "depth"), [(None, 2), (8, 6), (3, 3)])
def test_frames_request_ahead_as_deep_as_the_relay_pipelines(
    board, make_app, relay, depth
):
    b = board(width=64, height=64, reply_delay=0.01, relay_pipeline=relay)
    app = make_app(b)
    frames = app.frames(mode="full", count=20)
    for _ in frames:
        pass
    assert app._open_connection().relay_pipeline == (relay or 1)
    assert b.max_in_flight == depth


def test_an_explicit_depth_wins_over_the_relays(board, make_app):
    b = board(width=64, height=64, reply_delay=0.01, relay_pipeline=8)
    app = make_app(b)
    for _ in app.frames(mode="full", count=10, depth=1):
        pass
    assert b.max_in_flight == 1


def test_frames_need_the_websocket_transport(board, make_app):
    app = make_app(board(), transport="http")
    with pytest.raises(RuntimeError, match="WebSocket"):
        next(app.frames(_vga.VgaLayout()))


def test_firmware_info_is_asked_once_per_session(board, make_app):
    b = board()
    app = make_app(b)
    assert app.firmware_info().version == 2
    assert app.firmware_info().sweep
    assert b.ops().count(0x05) == 1


@pytest.mark.parametrize("firmware", [2, 1])
def test_read_fifo(board, make_app, firmware):
    b = board(firmware=firmware)
    app = make_app(b)
    assert app.read_fifo(0x10, 5) == [1000, 1001, 1002, 1003, 1004]
    if firmware == 1:
        assert 0x82 not in b.ops()           # old firmware: 0x82 means something else
    else:
        assert b.ops().count(0x82) == 1


def test_frame_png_is_a_valid_image():
    f = _vga.Frame(0, 3, 2, bytes([0xE0, 0x1C, 0x03, 0xFF, 0x00, 0x92]))
    png = f.png(scale=2)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    assert (w, h) == (6, 4)
    idat = png[png.index(b"IDAT") + 4 : png.index(b"IEND") - 8]
    rows = zlib.decompress(idat)
    assert len(rows) == 4 * (1 + 3 * 6)
    assert rows[1:4] == bytes([255, 0, 0]) and rows[4:7] == bytes([255, 0, 0])
    assert f.rgb()[3:6] == bytes([0, 255, 0])


# -- keyboard --------------------------------------------------------------------------


@pytest.mark.parametrize("key,code", [
    ("a", 0x61), ("A", 0x61), (" ", 0x20), ("space", 0x20), ("left", 0x13),
    ("ArrowRight", 0x14), ("enter", 0x0D), (0x41, 0x41),
])
def test_key_codes(key, code):
    assert _vga.key_code(key) == code


def test_press_key_writes_the_key_register(board, make_app):
    b = board()
    app = make_app(b)
    app.press_key("left")
    app.press_key("left", down=False)
    assert b.keys == [0x113, 0x013]


# -- viewer ----------------------------------------------------------------------------


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, dict(r.headers), r.read()


def test_viewer_serves_frames_and_forwards_keys(board, make_app):
    b = board(width=40, height=30)
    paint(b, seed=3)
    app = make_app(b)
    v = app.show(open_browser=False)
    try:
        base, token = v.url.split("?t=")
        assert base.startswith("http://127.0.0.1:")
        status, _, page = _get(v.url)
        assert status == 200 and b"<canvas" in page
        status, headers, body = _get(f"{base}frame?after=-1&t={token}")
        assert status == 200 and body == b.pixels()
        assert headers["X-Width"] == "40" and headers["X-Height"] == "30"
        press = json.dumps({"code": 0x14, "down": True}).encode()
        req = urllib.request.Request(f"{base}key?t={token}", method="POST", data=press)
        assert urllib.request.urlopen(req, timeout=10).status == 204
        req = urllib.request.Request(f"{base}key?t={token}", method="POST",
                                     data=json.dumps({"release_all": True}).encode())
        urllib.request.urlopen(req, timeout=10)
        assert b.keys == [0x114, 0x200]
        # The script's own calls keep working while the viewer reads frames.
        b.regs[1] = 77
        assert [app.read(4) for _ in range(5)] == [77] * 5
    finally:
        v.close()
    assert not v.running


def test_viewer_refuses_requests_without_its_token_or_host(board, make_app):
    app = make_app(board())
    v = app.show(open_browser=False)
    try:
        base = v.url.split("?t=")[0]
        for url, headers in [(base, {}), (f"{base}frame?t=wrong", {}),
                             (v.url, {"Host": "evil.example"})]:
            with pytest.raises(urllib.error.HTTPError) as exc:
                _get(url, headers)
            assert exc.value.code == 403
    finally:
        v.close()


def test_release_stops_the_viewer_first(board, make_app):
    app = make_app(board())
    v = app.show(open_browser=False)
    assert v.wait_for_frame(timeout=5) is not None
    app.release()
    assert not v.running and app._viewers == []


# -- the connection moves (a share link made or ended: close 4412) ----------


def test_frames_go_on_after_the_connection_moves(board, make_app):
    b = board()
    paint(b)
    app = make_app(b)
    frames = app.frames(depth=2)
    first = next(frames)
    assert len(first.changed) == b.pages
    next(frames)
    b.move()
    after = [next(frames) for _ in range(4)]
    assert len(b.sockets) == 2                 # reconnected once
    # The new socket starts with a whole frame, so nothing is missed.
    assert any(len(f.changed) == b.pages for f in after)
    assert after[-1].pixels == b.pixels()
    seqs = [first.seq] + [f.seq for f in after]
    assert seqs == sorted(seqs)
    frames.close()


def test_frames_count_is_kept_across_a_move(board, make_app):
    b = board()
    app = make_app(b)
    got = []
    for f in app.frames(count=6, depth=2):
        got.append(f)
        if len(got) == 2:
            b.move()
    assert [f.seq for f in got] == list(range(6))


def test_frames_give_up_when_the_connection_keeps_moving(board, make_app):
    b = board()
    app = make_app(b)
    frames = app.frames(depth=2)
    next(frames)
    with pytest.raises(mrg.cloud.StreamMoved):
        for _ in range(_vga._MAX_MOVES + 1):
            b.move()
            next(frames)
            next(frames)
    frames.close()


def test_viewer_keeps_running_when_the_connection_moves(board, make_app):
    b = board()
    paint(b)
    app = make_app(b)
    v = app.show(depth=2)
    assert v.wait_for_frame(timeout=5) is not None
    b.move()
    paint(b, seed=9)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(b.sockets) < 2:
        time.sleep(0.02)
    n = v.frames_received
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and v.frames_received < n + 3:
        time.sleep(0.02)
    assert v.running and v.error is None
    assert v.frames_received >= n + 3
    v.close()


# -- mrg run --view -----------------------------------------------------------------


def test_run_view_flags_parse(monkeypatch):
    import sys

    from manhattan_reasoning_gym import _cli

    seen = {}
    monkeypatch.setattr(_cli, "cmd_run", lambda args: seen.update(vars(args)))
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--view",
                                      "--view-mode", "dirty"])
    _cli.main()
    assert seen["view"] is True and seen["view_mode"] == "dirty"
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py"])
    _cli.main()
    assert seen["view"] is False and seen["view_mode"] == "dirty"


def test_run_view_opens_the_viewer_around_the_entrypoint(board, make_app, monkeypatch,
                                                         capsys):
    import argparse

    from manhattan_reasoning_gym import _cli

    b = board()
    app = make_app(b)
    during = {}

    def entry():
        v = app._viewers[0]
        during["frame"] = v.wait_for_frame(timeout=5) is not None
        app.release()          # as `with app:` does: the viewer stops too

    app._entrypoint = entry
    monkeypatch.setattr(_cli, "_load_user_module",
                        lambda path: _app_mod._registry.append(app))
    monkeypatch.setattr(_cli, "_resolve_session", lambda *a: "sess-1")
    args = argparse.Namespace(
        file="app.py", fpga_id=None, session="sess-1", sys_clk_freq=None,
        timing_target_mhz=None, top=None, api_url=None, api_key=None,
        no_program=True, transport=None, view=True, view_mode="full",
    )
    _cli.cmd_run(args)
    assert during["frame"]
    assert "live view: http://127.0.0.1:" in capsys.readouterr().out
    assert app._viewers == []
