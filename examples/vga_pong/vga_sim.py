"""Run vga_pong without a board: a Verilator model of design.v behind a local
stand-in for the Manhattan Reasoning server.

    python examples/vga_pong/vga_sim.py            # opens the live viewer
    python examples/vga_pong/vga_sim.py --old-firmware

SimServer speaks the same WebSocket protocol as the server's
/sessions/{id}/stream relay, and answers each request the way the board's
firmware does (mrg-sandbox firmware/sw/wb_engine.h): plain reads and writes,
and, unless old_firmware=True, the bulk-read ops (OP_INFO, the frame sweeps,
FIFO reads). So the real SDK -- App.frames(), App.show(), keyboard
forwarding -- runs unchanged against it. A background thread keeps the
design's clock running between requests, so the game moves on its own.
Needs `verilator` (5.x) on PATH.
"""

from __future__ import annotations

import argparse
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import websockets.sync.server

HERE = Path(__file__).resolve().parent

INFO_MAGIC = 0x4D524746


class SimUnavailable(RuntimeError):
    pass


def build(out_dir, tick_cycles: int = 2000) -> Path:
    """Verilate design.v + the adapter into out_dir; return the binary.

    ``tick_cycles`` is the game step (the board's is 833333 cycles, 60 per
    second at 50 MHz; a smaller one keeps the simulation lively).
    """
    if shutil.which("verilator") is None:
        raise SimUnavailable("verilator is not on PATH")
    out_dir = Path(out_dir)
    cmd = [
        "verilator", "--cc", "--exe", "--build", "-O2",
        "-Wno-fatal", "-Wno-lint", "-Wno-style",
        "--top-module", "vga_pong", f"-GTICK_CYCLES={tick_cycles}",
        "--Mdir", str(out_dir), "-o", "vga_pong_sim",
        str(HERE / "design.v"), str(HERE / "mrw_vga_adapter.v"),
        str(HERE / "sim_main.cpp"),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(f"verilator failed:\n{proc.stdout}\n{proc.stderr}")
    return out_dir / "vga_pong_sim"


class SimBoard:
    """The Verilator model plus the firmware's request handling."""

    def __init__(self, binary: Path, old_firmware: bool = False,
                 cycles_per_ms: int = 2000):
        self.old_firmware = old_firmware
        self.cycles_per_ms = cycles_per_ms
        self.requests: list[bytes] = []
        self._lock = threading.Lock()
        self._proc = subprocess.Popen(
            [str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self._stop = threading.Event()
        self._clock = threading.Thread(target=self._run_clock, daemon=True)
        self._clock.start()

    def close(self) -> None:
        self._stop.set()
        self._clock.join(2)
        with self._lock:
            if self._proc.poll() is None:
                self._proc.stdin.write("Q\n")
                self._proc.stdin.flush()
                self._proc.wait(10)

    def _line(self, cmd: str) -> str:
        self._proc.stdin.write(cmd + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError(f"simulator died (exit {self._proc.wait()})")
        return line.strip()

    def _run_clock(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                self._line(f"T {self.cycles_per_ms}")
            time.sleep(0.001)

    # -- bus ----------------------------------------------------------------

    def _read(self, word: int, n: int) -> list[int]:
        return [int(w, 16) for w in self._line(f"R {word} {n}").split()]

    def _write(self, word: int, words: list[int], fixed: bool = False) -> None:
        hexes = " ".join(f"{w & 0xFFFFFFFF:x}" for w in words)
        op = "F" if fixed else "W"
        assert self._line(f"{op} {word} {len(words)} {hexes}") == "ok"

    # -- firmware -----------------------------------------------------------

    def handle(self, req: bytes) -> bytes:
        """One request -> one reply, as the firmware answers it."""
        self.requests.append(req)
        with self._lock:
            words = self._handle(req)
        if words is None:
            return bytes([1, 0, 0, 0])
        return bytes([0]) + len(words).to_bytes(3, "big") + struct.pack(
            f">{len(words)}I", *words)

    def _handle(self, req: bytes) -> list[int] | None:
        if len(req) < 8:
            return None
        op = req[0]
        length = int.from_bytes(req[1:4], "big")
        addr = struct.unpack(">I", req[4:8])[0]
        n = (len(req) - 8) // 4
        data = list(struct.unpack(f">{n}I", req[8 : 8 + 4 * n]))
        if addr & 3:
            return None
        word = addr // 4
        new = not self.old_firmware
        if op in (0x01, 0x81):
            if length == 0 or len(data) != length:
                return None
            if op == 0x81 and word < 512:
                self._write(word, data, fixed=True)
                return []
            if word + length > 512:
                return None
            self._write(word, data)
            return []
        if op == 0x02 or (op == 0x82 and not new):
            count = data[0] if data else 0
            if length != 1 or count == 0 or word + count > 512:
                return None
            return self._read(word, count)
        if not new:
            return None
        if op == 0x05:
            if length or addr or data:
                return None
            return [INFO_MAGIC, 2, 0b111, (512 << 16) | 512, 0x10E]
        if op == 0x82:
            count = data[0]
            return [self._read(word, 1)[0] for _ in range(count)]
        if op in (0x03, 0x04) and length == 4 and len(data) == 4:
            page_reg = data[0] // 4
            wpp = data[3]
            if word + wpp > 512 or wpp == 0:
                return None
            if op == 0x03:
                first, n_pages = data[1], data[2]
                pages = range(first, first + n_pages)
                out = []
                for p in pages:
                    self._write(page_reg, [p])
                    out += self._read(word, wpp)
                return out
            n_pages = data[2]
            bitmap = self._read(data[1] // 4, (n_pages + 31) // 32)
            out = []
            for p in range(n_pages):
                if bitmap[p // 32] >> (p % 32) & 1:
                    self._write(page_reg, [p])
                    out += [p] + self._read(word, wpp)
            return out
        return None


class SimServer:
    """A local WebSocket endpoint standing in for the server's stream relay:
    ws://127.0.0.1:<port>/sessions/<id>/stream, one reply per request, in
    order."""

    def __init__(self, board: SimBoard):
        self.board = board
        self._server = websockets.sync.server.serve(
            self._handle, "127.0.0.1", 0, max_size=2**24)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _handle(self, ws) -> None:
        for message in ws:
            ws.send(self.board.handle(message))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.socket.getsockname()[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(2)


def sim_app(server: SimServer, name: str = "vga_pong"):
    """An App bound to the simulated board (a session given up front, so
    nothing is built or flashed). Don't release it: there is no server
    behind the stand-in to release to."""
    import manhattan_reasoning_gym as mrg

    return mrg.cloud.App(
        name, design=str(HERE / "design.v"), session="sim-session",
        api_key="sim", api_url=server.url,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--old-firmware", action="store_true",
                    help="answer like firmware without the bulk-read ops")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            binary = build(tmp)
        except SimUnavailable as exc:
            sys.exit(f"error: {exc}")
        board = SimBoard(binary, old_firmware=args.old_firmware)
        server = SimServer(board)
        try:
            app = sim_app(server)
            viewer = app.show()
            print(f"viewer: {viewer.url}  (Ctrl-C to stop)")
            viewer.wait()
            if viewer.error:
                print(f"viewer stopped: {viewer.error}")
        finally:
            server.close()
            board.close()


if __name__ == "__main__":
    main()
