"""A fake board for the live-view tests: a local WebSocket server standing in
for the server's ``/sessions/{id}/stream`` relay, answering each request the
way the board's firmware does, over a Python model of a design with an
``mrw_vga_adapter`` (examples/vga_pong) at its default address.

``FakeBoard(firmware=2)`` has the bulk-read ops (OP_INFO, the frame sweeps,
FIFO reads; mrg-sandbox firmware/sw/wb_engine.h); ``firmware=1`` answers like
firmware from before them: an error for OP_INFO/0x03/0x04, and 0x82 read as a
plain incrementing read.
"""

from __future__ import annotations

import struct
import threading
import time

import websockets.exceptions
import websockets.sync.server

MAGIC = 0x4D564741
BASE = 0x300 // 4      # register block, word address
WINDOW = 0x400 // 4    # 256-word window
FIFO = 0x10 // 4       # a counting FIFO register at byte 0x10


class FakeBoard:
    def __init__(self, width=40, height=30, firmware=2, adapter=True, reply_delay=0.0,
                 relay_pipeline=None):
        self.width, self.height = width, height
        self.firmware = firmware
        self.adapter = adapter
        self.reply_delay = reply_delay
        self.words = (width * height + 3) // 4
        self.pages = -(-self.words // 256)
        self.fb = bytearray(4 * self.pages * 256)   # pixel bytes, in order
        self.dirty = (1 << self.pages) - 1
        self.page = 0
        self.keys: list[int] = []                   # key register writes
        self.fifo_next = 1000
        self.regs = [0] * 512
        self.requests: list[bytes] = []
        self.max_in_flight = 0
        self.lock = threading.Lock()
        self.sockets: list = []                     # every connection, in order
        self._moving: set = set()                   # connections to move (4412)
        # A relay that pipelines says how deep in its handshake (the server's
        # X-MRG-Stream-Pipeline); None: an older relay that says nothing.
        self.relay_pipeline = relay_pipeline

        def process_response(connection, request, response):
            if relay_pipeline is not None:
                response.headers["X-MRG-Stream-Pipeline"] = str(relay_pipeline)
            return response

        self._server = websockets.sync.server.serve(
            self._handle, "127.0.0.1", 0, process_response=process_response
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    # -- the design ---------------------------------------------------------

    def draw(self, x, y, colour):
        with self.lock:
            p = y * self.width + x
            self.fb[p] = colour
            self.dirty |= 1 << (p // 1024)

    def pixels(self) -> bytes:
        with self.lock:
            return bytes(self.fb[: self.width * self.height])

    def _read_word(self, w):
        if self.adapter and w >= WINDOW:
            off = 4 * (self.page * 256 + (w - WINDOW))
            b = self.fb[off : off + 4] if off + 4 <= len(self.fb) else b"\0\0\0\0"
            return int.from_bytes(b, "little")
        if self.adapter and BASE <= w < BASE + 32:
            r = w - BASE
            if r == 0:
                return MAGIC
            if r == 1:
                return 1
            if r == 2:
                return (self.width << 16) | self.height
            if r == 3:
                return 1
            if r == 4:
                return (self.pages << 16) | 256
            if r == 5:
                return 0x400
            if r == 6:
                return self.page
            if 16 <= r < 16 + -(-self.pages // 32):
                k = r - 16
                v = (self.dirty >> (32 * k)) & 0xFFFFFFFF
                self.dirty &= ~(0xFFFFFFFF << (32 * k))
                return v
            return 0
        if w == FIFO:
            self.fifo_next += 1
            return self.fifo_next - 1
        return self.regs[w]

    def _write_word(self, w, v):
        if self.adapter and w == BASE + 6:
            self.page = v
        elif self.adapter and w == BASE + 7:
            self.keys.append(v)
        else:
            self.regs[w] = v

    # -- the firmware -----------------------------------------------------------

    def handle(self, req: bytes) -> bytes:
        with self.lock:
            words = self._answer(req)
        if words is None:
            return bytes([1, 0, 0, 0])
        return bytes([0]) + len(words).to_bytes(3, "big") + struct.pack(
            f">{len(words)}I", *words)

    def _answer(self, req: bytes):
        op = req[0]
        addr = struct.unpack(">I", req[4:8])[0]
        data = list(struct.unpack(f">{(len(req) - 8) // 4}I", req[8:]))
        w = addr // 4
        v2 = self.firmware >= 2
        if op in (0x01, 0x81):
            for i, value in enumerate(data):
                self._write_word(w if op == 0x81 else w + i, value)
            return []
        if op == 0x02 or (op == 0x82 and not v2):
            return [self._read_word(w + i) for i in range(data[0])]
        if not v2:
            return None
        if op == 0x05:
            return [0x4D524746, 2, 0b111, (512 << 16) | 512, 0x10E]
        if op == 0x82:
            return [self._read_word(w) for _ in range(data[0])]
        if op == 0x03:
            page_reg, first, n, wpp = data
            out = []
            for p in range(first, first + n):
                self._write_word(page_reg // 4, p)
                out += [self._read_word(w + i) for i in range(wpp)]
            return out
        if op == 0x04:
            page_reg, dirty_base, n, wpp = data
            bits = [self._read_word(dirty_base // 4 + k) for k in range(-(-n // 32))]
            out = []
            for p in range(n):
                if bits[p // 32] >> (p % 32) & 1:
                    self._write_word(page_reg // 4, p)
                    out += [p] + [self._read_word(w + i) for i in range(wpp)]
            return out
        return None

    # -- the relay ----------------------------------------------------------------

    def move(self, reason="moved: reconnect", timeout=2.0) -> None:
        """Move every open connection, as the server does when a share link
        is made or ends: drain (answer each request already being handled,
        handle nothing more), then close with 4412. Requests received but
        not handled are dropped unanswered: they never ran."""
        self._move_reason = reason
        open_now = [ws for ws in self.sockets if ws.state.name == "OPEN"]
        self._moving.update(open_now)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and any(
            ws.state.name == "OPEN" for ws in open_now
        ):
            time.sleep(0.005)

    def _handle(self, ws) -> None:
        self.sockets.append(ws)
        pending: list[bytes] = []
        while True:
            try:
                if ws in self._moving:
                    ws.close(4412, self._move_reason)
                    return
                if not pending:
                    try:
                        pending.append(ws.recv(timeout=0.005))
                    except TimeoutError:
                        continue
                time.sleep(self.reply_delay)
                # Everything else that has arrived: the requests the client
                # has in flight beyond this one.
                while True:
                    try:
                        pending.append(ws.recv(timeout=0))
                    except TimeoutError:
                        break
                self.max_in_flight = max(self.max_in_flight, len(pending))
                message = pending.pop(0)
                self.requests.append(message)
                ws.send(self.handle(message))
            except websockets.exceptions.ConnectionClosed:
                return

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.socket.getsockname()[1]}"

    def ops(self) -> list[int]:
        return [r[0] for r in self.requests]

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(2)
