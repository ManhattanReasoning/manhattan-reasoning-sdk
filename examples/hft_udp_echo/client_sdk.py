"""hft_udp_echo: a 2-cycle UDP echo core, loopback-tested on real silicon.

Run with:
    mrg run examples/hft_udp_echo/client_sdk.py

Builds frames (good echoes, wrong port / IP, TCP, a fragment, a bad FCS,
minimum and maximum size, a back-to-back burst), loads them into the
design's input BRAM, streams them through the eth_udp_echo core at full
rate, reads the captured output back, and checks every frame against the
reference model in udp_frames.py. Prints per-frame latency and PASS/FAIL.

The core itself is fetched at a pinned commit on first use (see
udp_echo_core.py: the upstream repository has no license, so it is not
redistributed here). Run `mrg login` first (or set MRG_API_KEY).
"""

import sys
import time
from pathlib import Path

import udp_echo_core
import udp_frames

import manhattan_reasoning_gym as mrg

# design.v instantiates eth_udp_echo; make sure it is next to it before the
# SDK bundles the design's sources.
udp_echo_core.ensure()

BEATS_PER_PAGE = 64
EXPECTED_LATENCY = 2


class Regs(mrg.cloud.RegisterMap):
    CTRL = 0x000         # W: bit 0 start.  R: STATUS
    ID = 0x004
    N_BEATS = 0x008
    PAGE = 0x00C         # [3:0] page, [4] 0 = input buffer, 1 = output buffer
    DEPTH = 0x010
    BEATS_IN = 0x014
    BEATS_OUT = 0x018
    FRAMES_IN = 0x01C
    FRAMES_OUT = 0x020
    ABORTS = 0x024
    LAT_MIN = 0x028
    LAT_MAX = 0x02C
    LAT_SUM = 0x030
    LAT_COUNT = 0x034
    RUN_CYCLES = 0x038
    UNDERRUNS = 0x03C
    IN_BUBBLES = 0x040
    OUT_BUBBLES = 0x044
    FIRST_IN = 0x048
    WINDOW = 0x400       # 256 words: one page, 4 words per beat


STATUS_BUSY, STATUS_DONE, STATUS_OVERFLOW, STATUS_LAT_ERR = 1, 2, 4, 8
ID_VALUE = 0x55445031

app = mrg.cloud.App(
    "hft_udp_echo",
    design=str(Path(__file__).with_name("design.v")),
    registers=Regs,
)


def load(frames):
    beats = [b for f in frames for b in udp_frames.to_beats(f)]
    depth = app.read(Regs.DEPTH)
    if len(beats) > depth:
        raise ValueError(f"{len(beats)} beats do not fit the {depth}-beat buffer")
    for page in range(0, (len(beats) + BEATS_PER_PAGE - 1) // BEATS_PER_PAGE):
        chunk = beats[page * BEATS_PER_PAGE: (page + 1) * BEATS_PER_PAGE]
        app.write(Regs.PAGE, page)
        app.write(Regs.WINDOW, [w for b in chunk for w in udp_frames.beat_words(b)])
    app.write(Regs.N_BEATS, len(beats))
    return len(beats)


def run(timeout_s=10.0):
    app.write(Regs.CTRL, 1)
    deadline = time.monotonic() + timeout_s
    while True:
        status = app.read(Regs.CTRL)
        if status & STATUS_DONE:
            return status
        if time.monotonic() > deadline:
            raise TimeoutError(f"run never finished (status {status:#x})")


def capture(n_beats):
    out = []
    for page in range(0, (n_beats + BEATS_PER_PAGE - 1) // BEATS_PER_PAGE):
        n = min(BEATS_PER_PAGE, n_beats - page * BEATS_PER_PAGE)
        app.write(Regs.PAGE, 0x10 | page)
        words = app.read(Regs.WINDOW, count=4 * n)
        out += [udp_frames.from_words(words[4 * i: 4 * i + 4]) for i in range(n)]
    return out


def counters():
    names = ["BEATS_IN", "BEATS_OUT", "FRAMES_IN", "FRAMES_OUT", "ABORTS",
             "LAT_MIN", "LAT_MAX", "LAT_SUM", "LAT_COUNT", "RUN_CYCLES",
             "UNDERRUNS", "IN_BUBBLES", "OUT_BUBBLES", "FIRST_IN"]
    words = app.read(Regs.BEATS_IN, count=len(names))
    return dict(zip(names, words))


def _verdict(echo):
    return "-" if echo is None else ("echo" if echo else "abort")


def bench(frames):
    """Run the whole flow once. Returns True on PASS."""
    ident = app.read(Regs.ID)
    if ident != ID_VALUE:
        print(f"FAIL: design ID {ident:#010x}, expected {ID_VALUE:#010x}")
        return False

    n_beats = load(frames)
    print(f"loaded {len(frames)} frames, {n_beats} beats of 64 bits")
    status = run()
    c = counters()
    results = udp_frames.check(frames, capture(c["BEATS_OUT"]), c["FIRST_IN"])

    print(f"{'frame':<14}{'bytes':>6}  {'expect':<7}{'got':<7}{'latency':>7}")
    errors = []
    for r in results:
        lat = "-" if r.latency is None else str(r.latency)
        mark = "" if not r.errors else "  <-- " + "; ".join(r.errors)
        print(f"{r.name:<14}{r.length:>6}  {_verdict(r.expect_echo):<7}"
              f"{_verdict(r.got_echo):<7}{lat:>7}{mark}")
        errors += [f"{r.name}: {e}" for e in r.errors]
        if r.latency is not None and r.latency != EXPECTED_LATENCY:
            errors.append(f"{r.name}: latency {r.latency}, expected {EXPECTED_LATENCY}")

    n = len(frames)
    echoes = sum(r.got_echo is True for r in results)
    avg = c["LAT_SUM"] / c["LAT_COUNT"] if c["LAT_COUNT"] else float("nan")
    print(f"frames in/out {c['FRAMES_IN']}/{c['FRAMES_OUT']}: "
          f"{echoes} echoed, {c['ABORTS']} aborted")
    print(f"beats in/out {c['BEATS_IN']}/{c['BEATS_OUT']} in {c['RUN_CYCLES']} cycles")
    print(f"latency (hardware counters): min {c['LAT_MIN']} max {c['LAT_MAX']} "
          f"avg {avg:.2f} cycles over {c['LAT_COUNT']} frames")
    print(f"full rate: underruns {c['UNDERRUNS']}, input bubbles {c['IN_BUBBLES']}, "
          f"output bubbles {c['OUT_BUBBLES']}")

    if status & (STATUS_OVERFLOW | STATUS_LAT_ERR):
        errors.append(f"status flags {status:#x}")
    want = {"BEATS_IN": n_beats, "BEATS_OUT": n_beats, "FRAMES_IN": n,
            "FRAMES_OUT": n, "LAT_COUNT": n, "LAT_MIN": EXPECTED_LATENCY,
            "LAT_MAX": EXPECTED_LATENCY, "UNDERRUNS": 0, "IN_BUBBLES": 0,
            "OUT_BUBBLES": 0, "ABORTS": sum(not r.expect_echo for r in results)}
    errors += [f"{k} = {c[k]}, expected {v}" for k, v in want.items() if c[k] != v]

    for e in errors:
        print(f"  error: {e}")
    print("PASS" if not errors else f"FAIL ({len(errors)} errors)")
    return not errors


@app.local_entrypoint()
def main():
    with app:
        ok = bench(udp_frames.bench_frames())
    if not ok:
        sys.exit(1)
