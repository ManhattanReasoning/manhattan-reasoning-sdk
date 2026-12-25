"""How App.read/App.write and ``mrg read``/``mrg write`` reach the board.

Two transports share one small interface -- ``read``, ``write``, ``close``:

- ``WebSocketTransport`` (the default): one WebSocket to the orchestrator's
  ``/sessions/{session_id}/stream`` relay, opened on the first call, reused by
  every call after it, and kept open until closed or until the server closes it.
- ``HttpTransport``: every call is its own job on the orchestrator's ``/run``
  queue (``_client.read``/``_client.write``). Much slower -- the SDK polls each
  job every 0.5 s -- but plain HTTPS, for networks that block WebSockets.

Users pick HTTP with ``App(..., transport="http")``, ``$MRG_TRANSPORT``, or
``--transport http`` on the CLI. There is no automatic fallback: a WebSocket
that can't open raises, and the message says how to switch.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator

import websockets.exceptions
import websockets.sync.client

from . import _client, _wire

WEBSOCKET = "websocket"
HTTP = "http"
TRANSPORTS = (WEBSOCKET, HTTP)

# How long to wait for the WebSocket handshake. A network that blocks
# WebSockets often stalls the upgrade rather than refusing it outright.
_WS_OPEN_TIMEOUT = 10.0

# Close code the orchestrator's /stream uses after accepting a socket it then
# can't serve because another connection holds the board's link lock. (Its
# refusals before accepting -- board not reserved, not your session -- reach
# the client as an HTTP status on the handshake instead.)
_CLOSE_BUSY = 4409
# On /stream, 4409 means only that: busy. (Share links' viewer-only
# "the channels changed: reconnect now" code is 4205, on /play/{token}/stream,
# which this transport never opens. Neither 4409 nor 4205 is treated as a
# move (4412): nothing is re-sent.)

# The session ended (idle timeout, maximum length, released, or reset). Final:
# the stream must not reconnect into a refusal.
_CLOSE_SESSION_ENDED = 4410

# The board is busy or unavailable: it stayed busy with another operation
# past the server's wait, or a request it was sent wasn't answered in time.
# A call waiting for its reply may or may not have run.
_CLOSE_BOARD_BUSY = 4503

# The board connection moved: a share link was made (the stream is now
# relayed next to the share page) or ended (it goes straight to the board
# again). The server drains first: it answers every request it forwarded,
# then closes with 4412, so a request still unanswered never reached the
# board. The transport reconnects and re-sends those, in order; callers
# don't notice. (A forwarded request that stalls gets 4503 instead.)
_CLOSE_MOVED = 4412
# More moves than this within _MOVE_WINDOW seconds is a fault, not a share
# link being made or ended: give up rather than loop.
_MAX_MOVES = 5
_MOVE_WINDOW = 10.0

#: Largest write burst sent as one transaction. A bigger ``write`` is split
#: into consecutive bursts of at most this many words (a 4096-word burst makes
#: the board host fail with 4502 "Board link failed"; 256 is known to work).
#: With ``fixed_address`` every chunk targets the same address; otherwise each
#: chunk starts where the previous one ended. Words reach the bus in order
#: either way.
MAX_WRITE_BURST_WORDS = 256

_HTTP_HINT = (
    "If your network blocks WebSockets, use HTTP instead: "
    'App(..., transport="http") or MRG_TRANSPORT=http.'
)


class CallAborted(ConnectionError):
    """A board call was cut short by ``abort()`` (``App.abort()``) from
    another thread. Like any dropped call, it may or may not have run on the
    FPGA. The session and its board are kept: the next call opens a fresh
    socket. A ``ConnectionError``, so existing handlers still catch it."""


def resolve_transport(value: str | None = None) -> str:
    """Return the transport to use: *value* > ``$MRG_TRANSPORT`` > websocket.

    Case and surrounding whitespace are ignored; anything other than
    ``"websocket"`` or ``"http"`` raises ``ValueError``.
    """
    raw = value or os.environ.get("MRG_TRANSPORT") or WEBSOCKET
    chosen = raw.strip().lower()
    if chosen not in TRANSPORTS:
        raise ValueError(
            f"unknown transport {raw!r}: expected 'websocket' or 'http'"
        )
    return chosen


def open_transport(
    kind: str | None, target: _client.Target, api_key: str, api_url: str
) -> Transport:
    """Return a transport of *kind* (resolved via ``resolve_transport``) to
    ``target``: your session id (or, for an admin, a board id).

    Never touches the network: a WebSocket opens on its first call.
    """
    if resolve_transport(kind) == HTTP:
        return HttpTransport(target, api_key, api_url)
    return WebSocketTransport(target, api_key, api_url)


def write_chunks(
    addr: int, words: list[int], fixed_address: bool
) -> list[tuple[int, list[int]]]:
    """Split a write into ``(address, words)`` bursts of at most
    ``MAX_WRITE_BURST_WORDS``. An empty write stays one (empty) burst."""
    if len(words) <= MAX_WRITE_BURST_WORDS:
        return [(addr, list(words))]
    chunks = []
    for start in range(0, len(words), MAX_WRITE_BURST_WORDS):
        chunk_addr = addr if fixed_address else addr + 4 * start
        chunks.append((chunk_addr, list(words[start:start + MAX_WRITE_BURST_WORDS])))
    return chunks


class HttpTransport:
    """Each call is its own job on the orchestrator's ``/run`` queue."""

    def __init__(self, target: _client.Target, api_key: str, api_url: str) -> None:
        self._target = target
        self._api_key = api_key
        self._api_url = api_url

    def read(self, addr: int, count: int = 1) -> list[int]:
        return _client.read(self._target, self._api_key, addr, count, self._api_url)

    def write(
        self, addr: int, words: list[int], fixed_address: bool = False
    ) -> None:
        for chunk_addr, chunk in write_chunks(addr, words, fixed_address):
            _client.write(
                self._target, self._api_key, chunk_addr, chunk, self._api_url,
                fixed_address=fixed_address,
            )

    def close(self) -> None:
        """Nothing to close: every call made and finished its own request."""

    def abort(self) -> None:
        """Nothing to cut: each HTTP call is bounded by its own request
        timeouts. Only the WebSocket transport holds a socket that can
        stall."""


#: Handshake response header in which the server's /stream relay says how
#: many requests it keeps in flight to the board (see ``relay_pipeline``).
RELAY_PIPELINE_HEADER = "X-MRG-Stream-Pipeline"


class WebSocketTransport:
    """One WebSocket to the FPGA: opened on first use and kept open until closed.

    The server keeps it open for the whole session and closes it with 4410
    when the session ends; a socket the server closed while idle is replaced
    on the next call. Every call holds ``self._lock`` for its whole
    send/receive, so two threads sharing one App can't interleave frames on
    the wire -- the relay matches replies to requests purely by order.

    ``iter_many`` keeps several requests in flight (pipelining) without
    holding the lock between replies, so other calls -- from another thread,
    or from the loop consuming it -- still work while it runs: a call sends
    its request after the pipelined ones, reads (and keeps) their replies
    first, then its own. While a call is waiting, ``iter_many`` sends nothing
    new, so the call waits for at most the replies already in flight.
    """

    def __init__(self, target: _client.Target, api_key: str, api_url: str) -> None:
        self._target = target
        self._api_key = api_key
        self._api_url = api_url
        self._lock = threading.Lock()
        self._conn: websockets.sync.client.ClientConnection | None = None
        # Bumped by abort(); a call that sees it change was aborted.
        self._aborts = 0
        # The socket abort() shut down; never reused for a new call.
        self._aborted_conn: websockets.sync.client.ClientConnection | None = None
        # Pipelining (iter_many): requests it sent whose replies nobody has
        # read yet, and replies that another call read first, in order.
        # _pipe_gen is bumped whenever the socket is dropped, which loses
        # those replies: an iter_many that sees it change fails.
        self._pipe_active = False
        self._pipe_outstanding = 0
        self._pipe_replies: deque[bytes] = deque()
        self._pipe_gen = 0
        # Every request sent on the current socket whose reply hasn't been
        # read yet, in order: what a move (4412) re-sends on the new socket.
        self._unanswered: deque[bytes] = deque()
        self._moves: list[float] = []
        # Calls blocked waiting for self._lock (iter_many lets them go first).
        self._waiting = 0
        self._waiting_lock = threading.Lock()

    def read(self, addr: int, count: int = 1) -> list[int]:
        """Read ``count`` 32-bit words starting at byte address ``addr``."""
        what = f"read of {count} words at {addr:#x}"
        request = _wire.WishboneRequest(
            op=_wire.WishboneOp.READ, address=addr, count=count
        )
        response = self._transact(request, what)
        if not response.ok:
            raise RuntimeError(f"{what} failed")
        return response.data

    def write(
        self, addr: int, words: list[int], fixed_address: bool = False
    ) -> None:
        """Write ``words`` from ``addr`` up (or all at ``addr`` if fixed).

        Sent as bursts of at most ``MAX_WRITE_BURST_WORDS``; a failure part
        way through means the earlier bursts were written.
        """
        chunks = write_chunks(addr, words, fixed_address)
        for i, (chunk_addr, chunk) in enumerate(chunks):
            what = f"write to {addr:#x}"
            if len(chunks) > 1:
                what += f" (burst {i + 1}/{len(chunks)}, {len(chunk)} words)"
            request = _wire.WishboneRequest(
                op=_wire.WishboneOp.WRITE,
                address=chunk_addr,
                data=chunk,
                fixed_address=fixed_address,
            )
            response = self._transact(request, what)
            if not response.ok:
                raise RuntimeError(f"{what} failed")

    @property
    def relay_pipeline(self) -> int:
        """How many requests the server's relay keeps in flight to the board,
        as its WebSocket handshake said (``X-MRG-Stream-Pipeline``); 1 for a
        relay that doesn't say, which forwards one request at a time, or when
        no socket is open yet. Deeper pipelining only helps when this is > 1.
        """
        conn = self._conn
        response = getattr(conn, "response", None) if conn is not None else None
        if response is None:
            return 1
        try:
            return max(1, int(response.headers.get(RELAY_PIPELINE_HEADER, "1")))
        except ValueError:
            return 1

    def transact_raw(self, payload: bytes, what: str = "a board call") -> bytes:
        """Send one raw request and return its raw reply (any status)."""
        return self._exchange(payload, what)

    def transact_many(self, payloads: Iterable[bytes], depth: int = 8) -> list[bytes]:
        """Send raw requests with up to ``depth`` in flight; replies in order.

        Every relay between here and the board answers strictly in order, one
        reply per request, so pipelining hides the round trip to the server:
        N small calls cost about one round trip plus N times the server's own
        time per call, instead of N round trips.
        """
        return list(self.iter_many(payloads, depth))

    def iter_many(self, payloads: Iterable[bytes], depth: int = 2) -> Iterator[bytes]:
        """Yield the raw replies to ``payloads``, in order, keeping up to
        ``depth`` requests in flight.

        ``payloads`` is pulled lazily, so it may be endless (``App.frames``).
        Only one ``iter_many`` runs on a connection at a time. Stopping early
        (``break``, ``close()``) waits for the replies still in flight and
        drops them, so the connection stays in step. If the socket is lost
        mid-way, raises ``ConnectionError``; requests whose replies never
        came may or may not have run on the FPGA.
        """
        if depth < 1:
            raise ValueError("depth must be at least 1")
        with self._lock:
            if self._pipe_active:
                raise RuntimeError(
                    "another pipelined read (iter_many/App.frames) is already "
                    "running on this connection"
                )
            self._pipe_active = True
            gen = self._pipe_gen
        it = iter(payloads)
        exhausted = False
        mine = 0  # requests sent whose replies this loop hasn't yielded yet
        stepped_aside = False  # gave a waiting call its turn already
        try:
            while True:
                reply = None
                with self._lock:
                    if self._pipe_gen != gen and mine == 0:
                        gen = self._pipe_gen  # reconnected; nothing of ours lost
                    if self._pipe_gen != gen:
                        raise ConnectionError(
                            "Connection to your board was lost during a "
                            "pipelined read. The requests in flight may or "
                            "may not have run on the FPGA."
                        )
                    # A call waiting for the lock goes next: send nothing new
                    # while one is waiting (but only once in a row, so a
                    # stream of calls can't starve the pipeline).
                    while not exhausted and mine < depth and (
                        stepped_aside or not self._waiting
                    ):
                        payload = next(it, None)
                        if payload is None:
                            exhausted = True
                            break
                        # With nothing of ours in flight, a socket that
                        # closed while idle may be replaced; with replies
                        # owed, only a move (4412) may replace it.
                        self._send_locked(payload)
                        if mine == 0 and not self._pipe_replies:
                            gen = self._pipe_gen
                        self._pipe_outstanding += 1
                        mine += 1
                        stepped_aside = False
                    if mine:
                        reply = self._pipe_recv_locked()
                        mine -= 1
                    elif exhausted:
                        return
                if reply is None:
                    stepped_aside = True
                    time.sleep(0.001)  # let the waiting call take the lock
                    continue
                if isinstance(reply, str):
                    raise RuntimeError("received an unexpected text frame")
                yield reply
        except websockets.exceptions.ConnectionClosed as exc:
            with self._lock:
                self._close_locked()
            raise _closed_error(exc, self._target, "a pipelined read") from exc
        except GeneratorExit:
            # Stopped early: read and drop the replies still in flight, so
            # the next call gets its own reply.
            with self._lock:
                try:
                    if self._pipe_gen == gen:
                        for _ in range(mine):
                            self._pipe_recv_locked()
                except BaseException:
                    self._close_locked()
            raise
        except BaseException:
            # Interrupted (Ctrl-C) or failed with replies in flight: the
            # socket is out of step, drop it.
            if mine:
                with self._lock:
                    if self._pipe_gen == gen:
                        self._close_locked()
            raise
        finally:
            with self._lock:
                self._pipe_active = False

    def close(self) -> None:
        """Close the socket. Safe to call twice."""
        with self._lock:
            self._close_locked()

    def abort(self) -> None:
        """Cut the socket so a call blocked on it raises ``CallAborted`` now.

        Safe from any thread, and returns at once: it doesn't wait for the
        call's lock (the blocked call holds it) or for a close handshake (a
        stalled server would never answer one). It shuts the socket down,
        which wakes the blocked ``recv``; the call then drops the socket and
        raises. The session is not released: the next call opens a new
        socket. With no call in flight it just drops the idle socket; a call
        still opening its socket (up to ``_WS_OPEN_TIMEOUT``) isn't cut.
        """
        conn = self._conn
        self._aborted_conn = conn
        self._aborts += 1
        if conn is None:
            return
        # The socket is dead to us: closing it later mustn't wait for a
        # close handshake the stalled server won't answer.
        conn.close_timeout = 0
        try:
            conn.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already closed

    # -- internals; every *_locked method expects self._lock to be held -------

    def _transact(
        self, request: _wire.WishboneRequest, what: str
    ) -> _wire.WishboneResponse:
        raw = self._exchange(request.to_bytes(), what)
        return _wire.WishboneResponse.from_bytes(raw)

    def _exchange(self, payload: bytes, what: str) -> bytes:
        with self._waiting_lock:
            self._waiting += 1
        try:
            self._lock.acquire()
        finally:
            with self._waiting_lock:
                self._waiting -= 1
        try:
            aborts = self._aborts
            try:
                self._send_locked(payload, aborts)
                # Replies to pipelined requests sent before ours come first:
                # keep them for iter_many.
                while self._pipe_outstanding:
                    self._pipe_replies.append(self._recv_locked())
                    self._pipe_outstanding -= 1
                raw = self._recv_locked()
            except websockets.exceptions.ConnectionClosed as exc:
                self._close_locked()
                if self._aborts != aborts:
                    raise _aborted(what) from exc
                raise _closed_error(exc, self._target, what) from exc
            except BaseException:
                # Interrupted mid-exchange (e.g. Ctrl-C while waiting for the
                # reply): the server may still answer, and the relay pairs
                # replies with requests purely by order, so this socket would
                # hand the next call a stale reply. Drop it.
                self._close_locked()
                raise
        finally:
            self._lock.release()
        if isinstance(raw, str):
            raise RuntimeError("received an unexpected text frame")
        return raw

    def _pipe_recv_locked(self) -> bytes | str:
        """The next reply owed to iter_many: one another call already read,
        else the next off the socket."""
        if self._pipe_replies:
            return self._pipe_replies.popleft()
        raw = self._recv_locked()
        self._pipe_outstanding -= 1
        return raw

    def _recv_locked(self) -> bytes | str:
        """The next reply on the socket. If the server moves the connection
        (4412) meanwhile, reconnect, re-send what was unanswered, and keep
        waiting: the caller gets its reply as if nothing happened."""
        while True:
            try:
                raw = self._conn.recv()
            except websockets.exceptions.ConnectionClosed as exc:
                if not self._moved(exc):
                    raise
                self._move_locked(exc)
                continue
            if self._unanswered:
                self._unanswered.popleft()
            return raw

    def _moved(self, exc: websockets.exceptions.ConnectionClosed) -> bool:
        return exc.rcvd is not None and exc.rcvd.code == _CLOSE_MOVED

    def _move_locked(self, exc: websockets.exceptions.ConnectionClosed) -> None:
        """Replace a socket the server closed with 4412 and re-send, in
        order, every request it hadn't answered (the server drained it, so
        none of them ran). Pipelining state is kept: replies come back in the
        same order on the new socket.

        The new socket may be moved too before every request has gone out
        (two handovers back to back: the server closes it on the first
        re-sent request). Then this moves again, within ``_MAX_MOVES``."""
        while True:
            now = time.monotonic()
            self._moves = [t for t in self._moves if now - t < _MOVE_WINDOW] + [now]
            if len(self._moves) > _MAX_MOVES:
                self._close_locked()
                raise ConnectionError(
                    f"The server moved the connection to your board "
                    f"{len(self._moves)} times in {_MOVE_WINDOW:.0f}s "
                    f"(server: {exc.rcvd.reason}); giving up. Nothing unanswered "
                    "had run. Try again in a moment."
                ) from exc
            old, self._conn = self._conn, None
            if old is not None:
                old.close()
            try:
                self._conn = _connect(self._target, self._api_key, self._api_url)
                for payload in self._unanswered:
                    self._conn.send(payload)
                return
            except websockets.exceptions.ConnectionClosed as again:
                if not self._moved(again):
                    self._close_locked()
                    raise
                exc = again
            except BaseException:
                self._close_locked()
                raise

    def _send_locked(
        self, payload: bytes, aborts: int | None = None
    ) -> websockets.sync.client.ClientConnection:
        """Send *payload*, replacing a socket that closed while idle.

        ``aborts`` is ``self._aborts`` when the call started: if ``abort()``
        has run since, the call raises instead of (re)connecting.
        Returns the connection the payload went out on.
        """
        if aborts is not None and self._aborts != aborts:
            raise _aborted("this call")
        conn = self._open_locked()
        try:
            conn.send(payload)
        except websockets.exceptions.ConnectionClosed as exc:
            if aborts is not None and self._aborts != aborts:
                self._close_locked()
                raise _aborted("this call") from exc
            if self._moved(exc):
                # Moved (4412): reconnect, re-send what was unanswered,
                # then this request (one list, so a second move mid-way
                # re-sends this one too).
                self._unanswered.append(payload)
                self._move_locked(exc)
                return self._conn
            if self._unanswered:
                raise  # replies were owed on it: a real loss
            # The socket closed while idle (server restart, network drop,
            # session ended). websockets refuses to send on a socket that
            # isn't open, so nothing reached the server and a fresh socket
            # can safely carry this call -- unless the session ended, which is
            # final: say so instead of reconnecting into a refusal.
            # Only once: a second failure is a real one.
            if exc.rcvd is not None and exc.rcvd.code == _CLOSE_SESSION_ENDED:
                self._close_locked()
                raise _closed_error(exc, self._target, "this call") from exc
            self._close_locked()
            conn = self._open_locked()
            conn.send(payload)
        self._unanswered.append(payload)
        return conn

    def _open_locked(self) -> websockets.sync.client.ClientConnection:
        if self._conn is not None and self._conn is self._aborted_conn:
            self._close_locked()  # aborted while idle: start afresh
        if self._conn is None:
            self._conn = _connect(self._target, self._api_key, self._api_url)
        return self._conn

    def _close_locked(self) -> None:
        conn, self._conn = self._conn, None
        # Replies still owed to iter_many die with the socket.
        self._unanswered.clear()
        self._pipe_gen += 1
        self._pipe_outstanding = 0
        self._pipe_replies.clear()
        if conn is not None:
            conn.close()


def _connect(
    target: _client.Target, api_key: str, api_url: str
) -> websockets.sync.client.ClientConnection:
    try:
        conn = websockets.sync.client.connect(
            _client._ws_url(api_url, target),
            additional_headers={"X-API-Key": api_key},
            open_timeout=_WS_OPEN_TIMEOUT,
        )
    except websockets.exceptions.InvalidStatus as exc:
        status = exc.response.status_code
        if status == 404:
            raise ConnectionError(
                "Couldn't reach your board: the session has ended or isn't "
                "yours (HTTP 404). 'mrg status' lists your sessions."
            ) from exc
        raise ConnectionError(
            f"Couldn't open a WebSocket to your board (HTTP {status}). "
            f"{_HTTP_HINT}"
        ) from exc
    except (OSError, websockets.exceptions.InvalidHandshake) as exc:
        # OSError covers DNS failures, refused connections, and the
        # TimeoutError a stalled upgrade raises after _WS_OPEN_TIMEOUT.
        raise ConnectionError(
            f"Couldn't open a WebSocket to your board ({exc}). {_HTTP_HINT}"
        ) from exc
    # websockets >= 16 warns when a connection is used outside
    # `with connect(...)`. This one deliberately outlives any single block --
    # _close_locked closes it -- so enter its context explicitly.
    return conn.__enter__()


def _aborted(what: str) -> CallAborted:
    return CallAborted(
        f"{what} was aborted (abort() was called). "
        "The operation may or may not have run on the FPGA."
    )


def _closed_error(
    exc: websockets.exceptions.ConnectionClosed, target: _client.Target, what: str
) -> ConnectionError:
    """Explain a socket that closed while a call was waiting for its reply."""
    rcvd = exc.rcvd
    if rcvd is not None and rcvd.code == _CLOSE_SESSION_ENDED:
        return ConnectionError(
            f"Your session has ended ({rcvd.reason}). "
            "Submit your design again to get a board."
        )
    if rcvd is not None and rcvd.code == _CLOSE_BOARD_BUSY:
        return ConnectionError(
            f"Your board is busy or not answering ({rcvd.reason}). If {what} "
            "had already been sent, it may or may not have run on the FPGA. "
            "Try again in a moment."
        )
    if rcvd is not None and rcvd.code == _CLOSE_BUSY:
        # The server never forwarded this call: it closes before reading.
        return ConnectionError(
            "Your board is in use by another connection "
            f"(server: {rcvd.reason}). Close other scripts or terminals "
            "using this board, then try again."
        )
    detail = f" (server closed with {rcvd.code}: {rcvd.reason})" if rcvd else ""
    return ConnectionError(
        f"Connection to your board lost during {what}{detail}. "
        "The operation may or may not have run on the FPGA."
    )


# What open_transport returns; App and the CLI only use read/write/close.
Transport = HttpTransport | WebSocketTransport
