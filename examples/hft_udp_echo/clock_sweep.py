"""Clock sweep: run the hft_udp_echo bench at faster and faster user clocks.

    python examples/hft_udp_echo/clock_sweep.py [BUILD_MHZ] [TIMING_TARGET_MHZ]

Builds once in the cloud with the user clock at BUILD_MHZ (default 150) and
place-and-route constrained to TIMING_TARGET_MHZ (default: the same), runs
the bench, then uses ``app.reclock()`` to step the same bitstream through
every faster rate its PLL reaches (no rebuild, a few seconds each). It stops
at the first rate that fails and releases the board.

A timing target below the build clock is an overclock: the design is placed
for the lower clock and run at the higher one.
"""

import io
import re
import sys
from contextlib import redirect_stdout

import client_sdk as c
import udp_frames

REPS = 3


def bench_quiet():
    """One bench run with its output captured: (ok, latency line, errors)."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            ok = c.bench(udp_frames.bench_frames())
        except Exception as exc:  # a design that hangs or returns garbage
            print(f"  error: {exc!r}")
            ok = False
    out = buf.getvalue()
    lat = re.search(r"latency \(hardware counters\): (.*)", out)
    errors = [ln.strip() for ln in out.splitlines() if "error" in ln][:4]
    return ok, (lat.group(1) if lat else "?"), errors


def point(label):
    """REPS bench runs at the current clock; True if all of them pass."""
    runs = [bench_quiet() for _ in range(REPS)]
    passes = sum(ok for ok, _, _ in runs)
    print(f"{label}: {passes}/{REPS} PASS; latency {runs[0][1]}", flush=True)
    for ok, _, errors in runs:
        if not ok:
            for e in errors:
                print(f"    {e}", flush=True)
            break
    return passes == REPS


def reachable_rates(app):
    """The clocks this build can be reclocked to (MHz), from the server."""
    try:
        app.reclock(1_234_567)  # never a variant: the refusal lists the real ones
    except Exception as exc:
        m = re.search(r"Available \(MHz\):\s*([\d.,\s]+)", str(exc))
        if m:
            return sorted(
                float(x) for x in m.group(1).replace(" ", "").strip(".").split(",") if x
            )
    return []


def main(build_mhz=150.0, target_mhz=None):
    app = c.app
    app.local = False
    app.sys_clk_freq = int(build_mhz * 1e6)
    app.timing_target_mhz = target_mhz or build_mhz
    print(f"build: user clock {build_mhz:g} MHz, timing target "
          f"{app.timing_target_mhz:g} MHz", flush=True)
    try:
        app.read(c.Regs.ID)  # builds and programs the board
        ok = point(f"{app.design_clock_hz / 1e6:g} MHz (as built)")
        built = app.design_clock_hz
        faster = [r for r in reachable_rates(app) if r * 1e6 > built * 1.001]
        for mhz in faster if ok else []:
            try:
                got = app.reclock(mhz * 1e6)
            except Exception as exc:
                print(f"{mhz:g} MHz: the design did not come up ({exc})", flush=True)
                break
            if not point(f"{got / 1e6:g} MHz (reclocked)"):
                break
    finally:
        app.release()


if __name__ == "__main__":
    args = [float(a) for a in sys.argv[1:3]]
    main(*args)
