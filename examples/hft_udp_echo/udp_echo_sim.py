"""Run the example against a Verilator model of design.v instead of a board.

    python examples/hft_udp_echo/udp_echo_sim.py

Builds design.v + the fetched core with Verilator (sim_main.cpp is the
Wishbone driver), swaps client_sdk.app for SimApp, and runs the same
client_sdk.main() that `mrg run` runs on silicon: same register writes,
same reads, same checks. Needs `verilator` (5.x) on PATH.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import udp_echo_core  # noqa: E402


class SimUnavailable(RuntimeError):
    pass


def build(out_dir: str | os.PathLike) -> Path:
    """Verilate the wrapper + core into out_dir; return the binary's path."""
    if shutil.which("verilator") is None:
        raise SimUnavailable("verilator is not on PATH")
    core = udp_echo_core.ensure(quiet=True)
    out_dir = Path(out_dir)
    cmd = [
        "verilator", "--cc", "--exe", "--build", "-O2",
        "-Wno-fatal", "-Wno-lint", "-Wno-style",
        "--top-module", "udp_echo_bench",
        "--Mdir", str(out_dir),
        "-o", "udp_echo_bench_sim",
        str(HERE / "design.v"), str(core), str(HERE / "sim_main.cpp"),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(f"verilator failed:\n{proc.stdout}\n{proc.stderr}")
    return out_dir / "udp_echo_bench_sim"


class SimApp:
    """Stands in for client_sdk.app: write()/read() over Wishbone in Verilator.

    Same byte-address API as mrg.cloud.App. One model instance lives for
    the whole `with` block, so registers and buffers persist like on a board.
    """

    def __init__(self, binary: Path):
        self.binary = binary
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            [str(self.binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1,
        )
        return self

    def __exit__(self, *exc):
        if self.proc:
            self.proc.stdin.write("Q\n")
            self.proc.stdin.flush()
            rc = self.proc.wait(timeout=30)
            self.proc = None
            if rc:
                raise RuntimeError(f"simulator exited with {rc}")
        return False

    def _line(self, cmd: str) -> str:
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"simulator died (exit {self.proc.wait()})")
        return line.strip()

    def write(self, addr, value, fixed_address=False):
        assert addr % 4 == 0, "byte addresses must be word aligned"
        words = [value] if isinstance(value, int) else list(value)
        assert addr // 4 + (1 if fixed_address else len(words)) <= 512
        op = "F" if fixed_address else "W"
        hexes = " ".join(f"{w & 0xFFFFFFFF:x}" for w in words)
        assert self._line(f"{op} {addr // 4} {len(words)} {hexes}") == "ok"

    def read(self, addr, count=1):
        assert addr % 4 == 0 and addr // 4 + count <= 512
        words = [int(w, 16) for w in self._line(f"R {addr // 4} {count}").split()]
        return words[0] if count == 1 else words


def load_client(app):
    """Load client_sdk.py with its module-level app replaced by `app`.

    Loaded under a unique module name so it never collides with another
    example's client_sdk in one pytest run.
    """
    spec = importlib.util.spec_from_file_location(
        "hft_udp_echo_client_sdk", HERE / "client_sdk.py"
    )
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    client.app = app
    return client


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        try:
            binary = build(tmp)
        except (SimUnavailable, udp_echo_core.CoreUnavailable) as exc:
            sys.exit(f"error: {exc}")
        client = load_client(SimApp(binary))
        client.main()
