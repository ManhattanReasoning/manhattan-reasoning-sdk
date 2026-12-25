"""Tests for _transport: choosing a transport, the HTTP job-path transport,
and WebSocketTransport against a real local WebSocket server
(websockets.sync.server) -- no mocking of the websockets library itself, so
these exercise the actual wire round trip the SDK depends on."""

from __future__ import annotations

import struct
import threading
import time
import tomllib
from pathlib import Path

import pytest
import websockets.sync.server

import manhattan_reasoning_gym as mrg
from manhattan_reasoning_gym import _app as _app_mod
from manhattan_reasoning_gym import _transport, _wire
from manhattan_reasoning_gym._client import _ws_url

# -- resolve_transport ---------------------------------------------------------


def test_resolve_defaults_to_websocket(monkeypatch):
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    assert _transport.resolve_transport() == "websocket"
    assert _transport.resolve_transport(None) == "websocket"


def test_resolve_reads_env(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", "http")
    assert _transport.resolve_transport() == "http"


def test_resolve_explicit_value_beats_env(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", "http")
    assert _transport.resolve_transport("websocket") == "websocket"


def test_resolve_ignores_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", " HTTP ")
    assert _transport.resolve_transport() == "http"
    assert _transport.resolve_transport("WebSocket") == "websocket"


def test_resolve_empty_env_means_default(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", "")
    assert _transport.resolve_transport() == "websocket"


@pytest.mark.parametrize("bad", ["ftp", "ws", "https"])
def test_resolve_rejects_unknown_values(monkeypatch, bad):
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    with pytest.raises(ValueError, match="expected 'websocket' or 'http'"):
        _transport.resolve_transport(bad)


def test_resolve_rejects_unknown_env_value(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", "carrier-pigeon")
    with pytest.raises(ValueError, match="carrier-pigeon"):
        _transport.resolve_transport()


# -- HttpTransport -------------------------------------------------------------


def test_http_transport_read_delegates_to_the_job_path(monkeypatch):
    seen = []

    def fake_read(fpga_id, api_key, address, count, api_url):
        seen.append((fpga_id, api_key, address, count, api_url))
        return [1, 2]

    monkeypatch.setattr(_transport._client, "read", fake_read)
    t = _transport.HttpTransport(3, "k", "https://api.example")
    assert t.read(0x8, count=2) == [1, 2]
    assert seen == [(3, "k", 0x8, 2, "https://api.example")]


def test_http_transport_write_delegates_to_the_job_path(monkeypatch):
    seen = []

    def fake_write(fpga_id, api_key, address, words, api_url, fixed_address=False):
        seen.append((fpga_id, api_key, address, words, api_url, fixed_address))

    monkeypatch.setattr(_transport._client, "write", fake_write)
    t = _transport.HttpTransport(3, "k", "https://api.example")
    t.write(0x10, [5, 6], fixed_address=True)
    assert seen == [(3, "k", 0x10, [5, 6], "https://api.example", True)]


def test_http_transport_close_is_a_no_op():
    t = _transport.HttpTransport(3, "k", "https://api.example")
    t.close()
    t.close()


# -- a local WebSocket server standing in for the orchestrator's /stream ------


def _response_bytes(status: int, data: list[int]) -> bytes:
    header = struct.pack(">B", status) + struct.pack(">I", len(data))[1:]
    words = struct.pack(f">{len(data)}I", *data) if data else b""
    return header + words


def _default_reply(message: bytes) -> bytes:
    """OK for a write; for a read, echo back the addresses that were read."""
    if message[0] & 0x7F == 0x02:  # READ
        address = struct.unpack(">I", message[4:8])[0]
        count = struct.unpack(">I", message[8:12])[0]
        return _response_bytes(0x00, [address + 4 * i for i in range(count)])
    return _response_bytes(0x00, [])


class _Server:
    """A real local WebSocket server. Knobs, set before the client acts:

    - replies: canned reply frames, used first-in first-out; when empty,
      _default_reply answers.
    - reject_status: refuse the handshake with this HTTP status.
    - close_with: on the next request, close with (code, reason) instead of
      replying (for 4412 this is the server's drain: the request is dropped
      unanswered, so it never ran). close_times: only that many times, then
      reply again (None: every time).
    - close_after_reply: close normally right after replying.
    - delay: seconds to wait before replying.
    - stall: a threading.Event; while it is clear, requests get no reply
      (a board read that never comes back).
    """

    def __init__(self):
        self.requests: list[bytes] = []
        self.paths: list[str] = []
        self.sockets: list = []
        self.headers: list = []
        self.replies: list = []
        self.reject_status: int | None = None
        self.close_with: tuple[int, str] | None = None
        self.close_times: int | None = None
        self.close_after_reply = False
        self.delay = 0.0
        self.stall: threading.Event | None = None
        self.ended = 0  # connections whose handler has finished
        self._ended_lock = threading.Lock()
        self._server = websockets.sync.server.serve(
            self._handle, "127.0.0.1", 0, process_request=self._process_request
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    def _process_request(self, connection, request):
        if self.reject_status is not None:
            return connection.respond(self.reject_status, "rejected\n")
        return None

    def _handle(self, ws) -> None:
        self.paths.append(ws.request.path)
        self.sockets.append(ws)
        # Headers is case-insensitive; keep the object itself rather than a
        # plain dict so lookups like headers["X-API-Key"] still work.
        self.headers.append(ws.request.headers)
        try:
            for message in ws:
                self.requests.append(message)
                if self.close_with is not None and self.close_times != 0:
                    if self.close_times is not None:
                        self.close_times -= 1
                    ws.close(*self.close_with)
                    return
                if self.stall is not None and not self.stall.is_set():
                    continue  # swallow it: the client waits forever
                if self.delay:
                    time.sleep(self.delay)
                reply = self.replies.pop(0) if self.replies else None
                ws.send(reply if reply is not None else _default_reply(message))
                if self.close_after_reply:
                    ws.close()
                    return
        finally:
            with self._ended_lock:
                self.ended += 1

    @property
    def port(self) -> int:
        return self._server.socket.getsockname()[1]

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=2)


@pytest.fixture
def server():
    srv = _Server()
    yield srv
    srv.close()


@pytest.fixture
def transports():
    """Make WebSocketTransports that are always closed after the test."""
    made = []

    def make(server: _Server, target="sess-0") -> _transport.WebSocketTransport:
        t = _transport.WebSocketTransport(target, "k", server.http_url)
        made.append(t)
        return t

    yield make
    for t in made:
        t.close()


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# -- WebSocketTransport: frames and connection reuse ----------------------------


def test_ws_url_conversion():
    assert _ws_url("https://api.manhattanreasoning.com", "abc") == (
        "wss://api.manhattanreasoning.com/sessions/abc/stream"
    )
    # Admins may still name a board by number.
    assert _ws_url("http://127.0.0.1:9000", 0) == "ws://127.0.0.1:9000/fpga/0/stream"


def test_open_transport_picks_the_class(monkeypatch):
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    ws = _transport.open_transport(None, 3, "k", "https://api.example")
    http = _transport.open_transport("http", 3, "k", "https://api.example")
    assert isinstance(ws, _transport.WebSocketTransport)
    assert isinstance(http, _transport.HttpTransport)


def test_open_transport_validates_kind():
    with pytest.raises(ValueError):
        _transport.open_transport("ftp", 3, "k", "https://api.example")


def test_nothing_connects_before_the_first_call(server, transports):
    t = transports(server)
    time.sleep(0.05)
    assert server.paths == []
    assert t._conn is None


def test_write_sends_correct_frame_to_the_right_session(server, transports):
    transports(server, "sess-5").write(0x10, [0xDEADBEEF])
    assert server.paths == ["/sessions/sess-5/stream"]
    assert server.headers[0]["X-API-Key"] == "k"
    # opcode=WRITE(1), length=1, address=0x10, data=[0xDEADBEEF]
    assert server.requests == [
        bytes([0x01, 0x00, 0x00, 0x01])
        + struct.pack(">I", 0x10)
        + struct.pack(">I", 0xDEADBEEF)
    ]


def test_write_fixed_address_sets_flag(server, transports):
    transports(server).write(0x20, [1, 2, 3], fixed_address=True)
    (raw,) = server.requests
    assert raw[0] == 0x01 | 0x80  # WRITE | FLAG_FIXED_ADDR


def test_burst_write_is_one_message(server, transports):
    transports(server).write(0x0, [1, 2, 3])
    assert len(server.requests) == 1


def _decode_write(raw: bytes) -> tuple[int, int, list[int]]:
    """(opcode byte, address, words) of a WRITE request frame."""
    length = struct.unpack(">I", b"\x00" + raw[1:4])[0]
    address = struct.unpack(">I", raw[4:8])[0]
    return raw[0], address, list(struct.unpack(f">{length}I", raw[8:]))


def test_large_fixed_address_write_is_split_into_256_word_bursts(server, transports):
    # A 4096-word burst made the board host fail with 4502; 256 works.
    words = list(range(4096))
    transports(server).write(0x40, words, fixed_address=True)
    frames = [_decode_write(raw) for raw in server.requests]
    assert len(frames) == 16
    assert all(op == 0x01 | 0x80 for op, _, _ in frames)
    assert all(addr == 0x40 for _, addr, _ in frames)
    assert all(len(data) == 256 for _, _, data in frames)
    assert [w for _, _, data in frames for w in data] == words


def test_large_incrementing_write_advances_the_address_per_burst(server, transports):
    words = list(range(600))
    transports(server).write(0x100, words)
    frames = [_decode_write(raw) for raw in server.requests]
    assert [(op, addr, len(data)) for op, addr, data in frames] == [
        (0x01, 0x100, 256),
        (0x01, 0x100 + 4 * 256, 256),
        (0x01, 0x100 + 4 * 512, 88),
    ]
    assert [w for _, _, data in frames for w in data] == words


def test_write_of_exactly_the_cap_is_one_burst(server, transports):
    transports(server).write(0x0, [7] * _transport.MAX_WRITE_BURST_WORDS)
    assert len(server.requests) == 1


def test_failed_burst_names_which_one(server, transports):
    server.replies = [_response_bytes(0x00, []), _response_bytes(0x01, [])]
    with pytest.raises(RuntimeError, match=r"burst 2/2, 44 words\) failed"):
        transports(server).write(0x0, [0] * 300)
    assert len(server.requests) == 2


def test_http_transport_splits_large_writes(monkeypatch):
    seen = []

    def fake_write(target, api_key, address, words, api_url, fixed_address=False):
        seen.append((address, len(words), fixed_address))

    monkeypatch.setattr(_transport._client, "write", fake_write)
    _transport.HttpTransport("s", "k", "u").write(0x8, [1] * 513, fixed_address=True)
    assert seen == [(0x8, 256, True), (0x8, 256, True), (0x8, 1, True)]


def test_read_returns_a_list_of_words(server, transports):
    server.replies = [_response_bytes(0x00, [0x2A])]
    t = transports(server)
    assert t.read(0x8) == [0x2A]
    assert t.read(0x8, count=3) == [0x8, 0xC, 0x10]  # default reply echoes


def test_write_error_status_raises(server, transports):
    server.replies = [_response_bytes(0x01, [])]
    with pytest.raises(RuntimeError, match="write to 0x0 failed"):
        transports(server).write(0x0, [1])


def test_read_error_status_raises(server, transports):
    server.replies = [_response_bytes(0x01, [])]
    with pytest.raises(RuntimeError, match="read of 1 words at 0x8 failed"):
        transports(server).read(0x8)


def test_many_calls_share_one_connection(server, transports):
    t = transports(server)
    for i in range(5):
        t.write(0x0, [i])
    # Exactly one handshake for five ops -- the whole point of the socket.
    assert len(server.paths) == 1
    assert len(server.requests) == 5


def test_close_closes_the_socket_and_is_idempotent(server, transports):
    t = transports(server)
    t.write(0x0, [1])
    t.close()
    t.close()
    assert t._conn is None
    assert _wait_until(lambda: server.ended == 1)


def test_call_after_close_opens_a_new_socket(server, transports):
    t = transports(server)
    t.write(0x0, [1])
    t.close()
    t.write(0x0, [2])
    assert len(server.paths) == 2


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_long_lived_socket_raises_no_deprecation_warning(server, transports):
    # websockets >= 16 warns when a connection is used outside
    # `with connect(...)`; ours outlives any one block, so it must opt in.
    t = transports(server)
    t.write(0x0, [1])
    assert t.read(0x0) == [0x0]


# -- WebSocketTransport: errors -------------------------------------------------


def test_rejected_handshake_names_the_status_and_the_fixes(server, transports):
    server.reject_status = 403
    with pytest.raises(ConnectionError) as info:
        transports(server).write(0x0, [1])
    msg = str(info.value)
    assert "Couldn't open a WebSocket to your board (HTTP 403)" in msg
    assert 'transport="http"' in msg
    assert "MRG_TRANSPORT=http" in msg
    assert server.requests == []


@pytest.mark.parametrize(
    "error", [OSError("connection refused"), TimeoutError("timed out in handshake")]
)
def test_network_failure_on_open_names_the_fix(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(_transport.websockets.sync.client, "connect", fail)
    t = _transport.WebSocketTransport("sess-3", "k", "https://api.example")
    with pytest.raises(ConnectionError) as info:
        t.read(0x0)
    msg = str(info.value)
    assert "Couldn't open a WebSocket to your board" in msg
    assert str(error) in msg
    assert "MRG_TRANSPORT=http" in msg
    assert info.value.__cause__ is error


def test_busy_board_is_reported_as_in_use(server, transports):
    server.close_with = (4409, "FPGA is busy with a run job")
    with pytest.raises(ConnectionError) as info:
        transports(server).write(0x0, [1])
    msg = str(info.value)
    assert "Your board is in use by another connection" in msg
    assert "FPGA is busy with a run job" in msg


@pytest.mark.parametrize(
    "code, reason", [(4502, "FPGA connection failed: timed out"), (1011, "oops")]
)
def test_drop_during_a_call_says_it_may_have_run(server, transports, code, reason):
    server.close_with = (code, reason)
    t = transports(server)
    with pytest.raises(ConnectionError) as info:
        t.write(0x10, [1])
    msg = str(info.value)
    assert "Connection to your board lost during write to 0x10" in msg
    assert f"server closed with {code}: {reason}" in msg
    assert "may or may not have run" in msg
    assert t._conn is None


def test_drop_without_a_close_frame_says_it_may_have_run():
    exc = _transport.websockets.exceptions.ConnectionClosed(None, None)
    err = _transport._closed_error(exc, "sess-3", "read of 1 words at 0x8")
    assert str(err) == (
        "Connection to your board lost during read of 1 words at 0x8. "
        "The operation may or may not have run on the FPGA."
    )


def test_next_call_after_a_drop_opens_a_fresh_socket(server, transports):
    server.close_with = (4502, "FPGA connection failed")
    t = transports(server)
    with pytest.raises(ConnectionError):
        t.write(0x0, [1])
    server.close_with = None
    t.write(0x0, [2])
    assert len(server.paths) == 2


def test_socket_closed_while_idle_is_replaced_silently(server, transports):
    server.close_after_reply = True
    t = transports(server)
    t.write(0x0, [1])
    # The server hung up after replying; wait for that close to finish so the
    # client's socket is no longer open when the next call goes out.
    assert _wait_until(lambda: server.ended == 1)
    server.close_after_reply = False
    t.write(0x0, [2])
    assert len(server.paths) == 2
    # Each call reached the server exactly once.
    assert [struct.unpack(">I", r[8:12])[0] for r in server.requests] == [1, 2]


def test_text_frame_reply_raises(server, transports):
    server.replies = ["not a frame"]
    with pytest.raises(RuntimeError, match="unexpected text frame"):
        transports(server).read(0x0)


# -- WebSocketTransport: open streams and threads ------------------------------


def test_socket_is_not_closed_when_idle(server, transports, monkeypatch):
    # The old idle watcher honoured this; it must have no effect now.
    monkeypatch.setattr(_transport, "_WS_IDLE_TIMEOUT", 0.2, raising=False)
    t = transports(server)
    t.read(0x0)
    time.sleep(0.5)
    assert t._conn is not None  # no idle close any more
    assert server.ended == 0


def test_session_ended_close_is_explained(server, transports):
    server.close_with = (4410, "Session ended: idle timeout.")
    with pytest.raises(
        ConnectionError, match="Your session has ended.*idle timeout"
    ):
        transports(server).read(0x0)


def test_board_busy_close_is_explained(server, transports):
    server.close_with = (4503, "board busy: still in use after 20s")
    with pytest.raises(ConnectionError, match="Your board is busy"):
        transports(server).read(0x0)


def test_session_ended_while_idle_is_not_reconnected(server, transports):
    t = transports(server)
    t.write(0x0, [1])
    # The server ends the session while the socket sits idle.
    for ws in list(server.sockets):
        ws.close(4410, "Session ended: released.")
    assert _wait_until(lambda: server.ended == 1)
    with pytest.raises(
        ConnectionError, match="Your session has ended.*released"
    ):
        t.write(0x0, [2])
    assert len(server.paths) == 1  # did not reconnect
    assert t._conn is None


def test_moved_while_idle_reconnects_by_itself(server, transports):
    # A share link was made (or ended): the server closes the owner's socket
    # with 4412 and the next call simply reconnects.
    t = transports(server)
    t.write(0x0, [1])
    for ws in list(server.sockets):
        ws.close(4412, "moved: reconnect")
    assert _wait_until(lambda: server.ended == 1)
    t.write(0x0, [2])
    assert len(server.paths) == 2
    assert len(server.requests) == 2  # nothing was sent twice


def _read(address: int, count: int = 1) -> bytes:
    return _wire.WishboneRequest(
        op=_wire.WishboneOp.READ, address=address, count=count
    ).to_bytes()


def test_moved_during_a_call_is_resent_transparently(server, transports):
    # 4412 arrives with the request unanswered: the server drained the
    # socket first, so it never ran, and it is re-sent on the new socket.
    t = transports(server)
    server.close_with, server.close_times = (4412, "moved: reconnect"), 1
    assert t.read(0x40, 2) == [0x40, 0x44]
    t.write(0x0, [1])
    assert len(server.paths) == 2
    assert len(server.requests) == 3  # the read twice (dropped, re-sent), the write


def test_moved_during_a_pipelined_read_resends_in_order(server, transports):
    t = transports(server)
    server.close_with, server.close_times = (4412, "moved: reconnect"), 2
    payloads = [_read(0x100 * i) for i in range(8)]
    replies = list(t.iter_many(payloads, depth=4))
    got = [_wire.WishboneResponse.from_bytes(r).data[0] for r in replies]
    assert got == [0x100 * i for i in range(8)]
    assert len(server.paths) == 3


def test_a_second_move_while_re_sending_moves_again(server, transports, monkeypatch):
    # Two handovers back to back: the new socket is moved again before all
    # the unanswered requests are re-sent on it (on a slow machine the close
    # lands between two sends). That is another move, not a lost connection.
    real_connect = _transport._connect
    opened = []

    class MovedMidResend:
        def __init__(self, conn):
            self._conn, self._sends = conn, 0

        def send(self, payload):
            self._sends += 1
            if self._sends == 2:
                raise _transport.websockets.exceptions.ConnectionClosed(
                    _transport.websockets.frames.Close(4412, "moved: reconnect"),
                    None,
                )
            self._conn.send(payload)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return MovedMidResend(conn) if len(opened) == 2 else conn

    monkeypatch.setattr(_transport, "_connect", connect)
    t = transports(server)
    server.close_with, server.close_times = (4412, "moved: reconnect"), 1
    payloads = [_read(0x100 * i) for i in range(8)]
    replies = list(t.iter_many(payloads, depth=4))
    got = [_wire.WishboneResponse.from_bytes(r).data[0] for r in replies]
    assert got == [0x100 * i for i in range(8)]
    assert len(opened) == 3


def test_a_call_and_a_pipelined_read_both_survive_a_move(server, transports):
    t = transports(server)
    pipe = t.iter_many((_read(0x1000 + 4 * i) for i in range(20)), depth=3)
    first = next(pipe)
    server.close_with, server.close_times = (4412, "moved: reconnect"), 1
    assert t.read(0x2000) == [0x2000]  # its reply comes after the pipeline's
    rest = [first] + list(pipe)
    got = [_wire.WishboneResponse.from_bytes(r).data[0] for r in rest]
    assert got == [0x1000 + 4 * i for i in range(20)]
    assert len(server.paths) == 2


def test_moving_over_and_over_gives_up(server, transports):
    t = transports(server)
    server.close_with = (4412, "moved: reconnect")
    with pytest.raises(ConnectionError, match="giving up"):
        t.read(0x0)
    assert len(server.paths) == _transport._MAX_MOVES + 1


def test_4409_is_not_a_move(server, transports):
    # On the owner's stream 4409 means "in use": not a move, no re-send.
    t = transports(server)
    server.close_with, server.close_times = (4409, "FPGA is busy"), 1
    with pytest.raises(ConnectionError, match="in use by another connection"):
        t.read(0x0)
    assert len(server.requests) == 1 and len(server.paths) == 1


def test_4205_is_not_a_move(server, transports):
    # 4205 is the share viewers' "channels changed" code. It should never
    # reach the owner's stream; if a misrouted server sends it anyway, it is
    # an ordinary lost connection: no re-send, no reconnect behind the call.
    t = transports(server)
    server.close_with, server.close_times = (4205, "changed: reconnect now"), 1
    with pytest.raises(ConnectionError, match="may or may not have run"):
        t.read(0x0)
    assert len(server.requests) == 1 and len(server.paths) == 1


def test_board_unavailable_during_a_call_may_have_run(server, transports):
    # 4503: a forwarded request stalled, so it may or may not have run; the
    # call fails and is not re-sent.
    t = transports(server)
    server.close_with = (4503, "board unavailable")
    with pytest.raises(ConnectionError, match="may or may not have run"):
        t.write(0x0, [1])
    assert len(server.requests) == 1


def test_threads_sharing_a_transport_get_their_own_replies(server, transports):
    t = transports(server)
    results: dict[int, list[int]] = {0: [], 1: []}

    def worker(n: int) -> None:
        base = 0x1000 * (n + 1)
        for i in range(50):
            results[n].append(t.read(base + 4 * i)[0])

    threads = [threading.Thread(target=worker, args=(n,)) for n in (0, 1)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)
    assert results[0] == [0x1000 + 4 * i for i in range(50)]
    assert results[1] == [0x2000 + 4 * i for i in range(50)]
    assert len(server.paths) == 1


# -- App ------------------------------------------------------------------------


def _make_app(monkeypatch, tmp_path, *, api_url, **kwargs):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MRG_API_KEY", raising=False)
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    app = mrg.App(
        "x", design="d.py", session="sess-7", api_key="k", api_url=api_url,
        **kwargs,
    )  # a session given up front: no build/program flow
    return app


@pytest.fixture
def no_release(monkeypatch):
    """Stand in for the server's session release (the board reset job)."""
    calls = []
    monkeypatch.setattr(
        _app_mod._client, "release_session",
        lambda *args: calls.append(args) or "job-1",
    )
    return calls


def test_app_uses_a_websocket_by_default(
    server, monkeypatch, tmp_path, no_release
):
    app = _make_app(monkeypatch, tmp_path, api_url=server.http_url)
    with app:
        app.write(0x0, 1)
        app.write(0x4, [2, 3])
        assert app.read(0x8) == 0x8  # one word comes back as an int
        assert app.read(0x8, count=2) == [0x8, 0xC]
    assert server.paths == ["/sessions/sess-7/stream"]  # one socket, four calls
    assert len(server.requests) == 4


def test_app_http_transport_never_opens_a_socket(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        _transport._client, "read", lambda *a, **k: calls.append(("read", a)) or [42]
    )
    monkeypatch.setattr(
        _transport._client, "write", lambda *a, **k: calls.append(("write", a, k))
    )

    def no_socket(*args, **kwargs):
        raise AssertionError("opened a WebSocket")

    monkeypatch.setattr(_transport.websockets.sync.client, "connect", no_socket)
    app = _make_app(
        monkeypatch, tmp_path, api_url="https://api.example", transport="http"
    )
    assert app.read(0x8) == 42
    app.write(0x10, 5, fixed_address=True)
    assert calls[0] == ("read", ("sess-7", "k", 0x8, 1, "https://api.example"))
    assert calls[1] == (
        "write", ("sess-7", "k", 0x10, [5], "https://api.example"),
        {"fixed_address": True},
    )


def test_app_transport_from_env(monkeypatch):
    monkeypatch.setenv("MRG_TRANSPORT", "http")
    assert mrg.App("x", design="d.py", api_key="k").transport == "http"


def test_app_rejects_unknown_transport(monkeypatch):
    monkeypatch.delenv("MRG_TRANSPORT", raising=False)
    with pytest.raises(ValueError, match="expected 'websocket' or 'http'"):
        mrg.App("x", design="d.py", api_key="k", transport="ftp")


def test_release_closes_the_socket_before_releasing_the_board(
    monkeypatch, tmp_path
):
    app = _make_app(monkeypatch, tmp_path, api_url="https://api.example")
    order = []

    class _FakeConnection:
        def close(self):
            order.append("close")

    app._connection = _FakeConnection()
    monkeypatch.setattr(
        _app_mod._client, "release_session",
        lambda *args: order.append("release") or "job-1",
    )
    assert app.release() == "job-1"
    assert order == ["close", "release"]
    assert app._connection is None


def test_release_without_a_socket_is_fine(monkeypatch, tmp_path, no_release):
    app = _make_app(monkeypatch, tmp_path, api_url="https://api.example")
    app.release()
    app.release()
    assert len(no_release) == 2


def test_leaving_with_app_closes_the_socket(
    server, monkeypatch, tmp_path, no_release
):
    app = _make_app(monkeypatch, tmp_path, api_url=server.http_url)
    with app:
        app.write(0x0, 1)
    assert app._connection is None
    assert _wait_until(lambda: server.ended == 1)


def test_app_reused_after_release_talks_to_the_new_board(
    server, monkeypatch, tmp_path, no_release
):
    app = _make_app(monkeypatch, tmp_path, api_url=server.http_url)
    with app:
        app.write(0x0, 1)
    # A second `with app:` reprograms first and may land on another board.
    app._programmed, app.session_id = True, "sess-8"
    with app:
        app.write(0x0, 2)
    assert server.paths == ["/sessions/sess-7/stream", "/sessions/sess-8/stream"]


def test_stream_is_gone_from_the_public_api():
    assert not hasattr(mrg.App, "stream")
    assert not hasattr(mrg.cloud, "Stream")
    assert "Stream" not in mrg.cloud.__all__


def test_interrupted_call_drops_the_socket_so_replies_stay_paired(
    server, transports
):
    t = transports(server)
    t.read(0x1000)  # opens the socket
    conn = t._conn
    real_recv = conn.recv

    def interrupted_recv(*args, **kwargs):
        conn.recv = real_recv
        raise KeyboardInterrupt  # e.g. Ctrl-C while waiting for the reply

    conn.recv = interrupted_recv
    with pytest.raises(KeyboardInterrupt):
        t.read(0x2000)
    # The interrupted read's reply can still arrive on that socket; the relay
    # pairs replies with requests by order, so the next call needs a new one.
    assert t.read(0x3000) == [0x3000]
    assert len(server.paths) == 2


def test_websockets_floor_has_sync_keepalive():
    # The sync client only sends keep-alive pings from websockets 15.0; below
    # that, a silently dead network can hang a call's recv() forever.
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    deps = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
    assert "websockets>=15.0" in deps


# -- abort: cutting a stalled call from another thread -------------------------


def _blocked_read(t):
    """Start ``t.read`` in a thread; returns (thread, outcome dict)."""
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = t.read(0x8)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, outcome


def test_abort_from_another_thread_unblocks_a_stalled_read(server, transports):
    t = transports(server)
    assert t.read(0x4) == [0x4]  # socket open and working
    server.stall = threading.Event()
    th, outcome = _blocked_read(t)
    assert _wait_until(lambda: len(server.requests) == 2)
    th.join(timeout=0.3)
    assert th.is_alive(), "the read should be stuck waiting for a reply"

    started = time.monotonic()
    t.abort()
    assert time.monotonic() - started < 0.5  # never waits on the stuck call
    th.join(timeout=2)
    assert not th.is_alive()
    err = outcome["error"]
    assert isinstance(err, _transport.CallAborted)
    assert isinstance(err, ConnectionError)
    assert "aborted" in str(err) and "may or may not have run" in str(err)

    # The transport stays usable: the next call opens a fresh socket.
    server.stall.set()
    assert t.read(0xC) == [0xC]
    assert len(server.paths) == 2


def test_abort_while_idle_just_replaces_the_socket(server, transports):
    t = transports(server)
    t.read(0x4)
    t.abort()
    assert t.read(0x8) == [0x8]  # not CallAborted: it started after the abort
    assert len(server.paths) == 2


def test_abort_before_any_call_is_harmless(server, transports):
    t = transports(server)
    t.abort()
    assert t.read(0x8) == [0x8]
    assert len(server.paths) == 1


def test_http_abort_is_a_no_op():
    _transport.HttpTransport("sess-0", "k", "https://api.example").abort()


def test_app_abort_unblocks_a_read_and_keeps_the_board(
    server, monkeypatch, tmp_path, no_release
):
    app = _make_app(monkeypatch, tmp_path, api_url=server.http_url)
    app.abort()  # nothing open yet: fine
    assert app.read(0x4) == 0x4
    server.stall = threading.Event()
    outcome: dict = {}

    def run():
        try:
            app.read(0x8)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert _wait_until(lambda: len(server.requests) == 2)
    # As a watchdog would: a timer thread cuts the stalled call.
    threading.Timer(0.05, app.abort).start()
    th.join(timeout=2)
    assert not th.is_alive()
    assert isinstance(outcome["error"], mrg.cloud.CallAborted)
    assert no_release == []  # the board was not released
    server.stall.set()
    assert app.read(0xC) == 0xC
    app.release()
