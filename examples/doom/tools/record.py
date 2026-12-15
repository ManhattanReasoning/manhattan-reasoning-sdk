"""Record Doom's live view through the hardware frame gate while a key script
plays, on a session you hold (after `mrg run examples/doom/client_sdk.py`).

    python record.py SESSION OUTDIR SECONDS "KEYSCRIPT" [--nogate] [--depth N]
    python record.py SESSION out 50 "$(cat gameplay.keys)"

SESSION is the full session id (`mrg status --json`). KEYSCRIPT tokens: a key
("w", "up", "f+up" for several at once, "w*1.5" to hold 1.5 s), "wait:S", or
"text:abc" (typed one key at a time).

Gated (default): host 0x080 = 2, so the engine holds every finished frame
until a dirty sweep has copied it (doom_soc's frame gate). App.frames keeps
sweeps in flight; a sweep that returns all 63 pages is one whole engine
frame, an empty one means no frame was ready. The FIFO at host 0x0A8 gives
the engine frame number of each delivered frame, in order, so every recorded
frame is labelled, and the gate counters say whether any frame was skipped,
abandoned or drawn over while held.

--nogate: host 0x080 = 1 (the engine never waits); the same stream records
whatever the sweeps see (frames are torn while the engine draws).

Outputs: OUTDIR/frames.raw (64000 B per frame, RGB332), OUTDIR/times.json
(times, ids, 1 Hz samples, keys, counters) and a summary on stdout.
"""

import json
import sys
import threading
import time
from pathlib import Path

import manhattan_reasoning_gym as mrg

sess, out, secs, script = (
    sys.argv[1],
    Path(sys.argv[2]),
    float(sys.argv[3]),
    sys.argv[4].split(),
)
NOGATE = "--nogate" in sys.argv
DEPTH = int(sys.argv[sys.argv.index("--depth") + 1]) if "--depth" in sys.argv else None
out.mkdir(parents=True, exist_ok=True)
HOLD, GAP = 0.35, 0.3

a = mrg.cloud.App("doom", design=__file__, session=sess)
lay = mrg.cloud.VgaLayout.detect(a)
assert a.read(0x000) == 0x444F4F4D, "not the doom design"

R = dict(
    frame=0x04C,
    us=0x03C,
    cmds=0x034,
    bytes=0x060,
    hits=0x054,
    stream=0x058,
    wait=0x05C,
    holds=0x08C,
    delivered=0x090,
    skipped=0x094,
    aborted=0x098,
    eng_to=0x09C,
    tears=0x0A0,
    held_cyc=0x0A4,
)


def counters():
    return {k: a.read(v) for k, v in R.items()}


def drain():
    n = a.read(0x0AC)
    return [v & 0x7FFFFFFF for v in a.read_fifo(0x0A8, n)] if n else []


a.write(0x080, 1 if NOGATE else 2)
a.write(0x084, 450)  # hold a frame up to 450 ms (the most the gate allows)
time.sleep(0.2)
drain()
stop = threading.Event()
samples, keylog = [], []
lock = threading.Lock()
t0 = time.monotonic()


def press(keys, t):
    for k in keys:
        a.press_key(k, True, lay)
    keylog.append((round(time.monotonic() - t0, 3), "+".join(keys), t))
    stop.wait(t)
    for k in keys:
        a.press_key(k, False, lay)
    stop.wait(GAP)


def player():
    while not stop.is_set():
        for tok in script:
            if stop.is_set():
                break
            if tok.startswith("wait:"):
                stop.wait(float(tok[5:]))
            elif tok.startswith("text:"):
                for ch in tok[5:]:
                    press([ch], HOLD)
            else:
                t = HOLD
                if "*" in tok:
                    tok, ts = tok.rsplit("*", 1)
                    t = float(ts)
                press(tok.split("+"), t)


def sampler():
    while not stop.is_set():
        samples.append(
            (round(time.monotonic() - t0, 3), a.read(0x04C) & 0x7FFFFFFF, a.read(0x03C))
        )
        stop.wait(1.0)


c0 = counters()
threads = [
    threading.Thread(target=player, daemon=True),
    threading.Thread(target=sampler, daemon=True),
]
for th in threads:
    th.start()
times, ids, empty = [], [], 0
last_drain = time.monotonic()
with open(out / "frames.raw", "wb") as raw:
    for i, f in enumerate(a.frames(lay, mode="dirty", depth=DEPTH)):
        tf = time.monotonic() - t0
        if i == 0:
            continue  # the first request is a full read, not a delivery
        if NOGATE:
            if f.changed:
                raw.write(f.pixels)
                times.append(round(tf, 4))
        elif len(f.changed) == lay.pages:
            raw.write(f.pixels)
            times.append(round(tf, 4))
        else:
            empty += 1
        if not NOGATE and time.monotonic() - last_drain > 1.0:
            ids += drain()
            last_drain = time.monotonic()
        if tf > secs:
            break
stop.set()
for th in threads:
    th.join(5)
for k in ["up", "down", "left", "right", "w", "f", "q", " ", "e", "a", "s", "d"]:
    a.press_key(k, False, lay)
if not NOGATE:
    ids += drain()
c1 = counters()
a.write(0x080, 0)
d = {k: (c1[k] - c0[k]) & 0xFFFFFFFF for k in R}
n = len(times)
dur = times[-1] - times[0] if n > 1 else 0
gaps = [(x, y) for x, y in zip(ids, ids[1:]) if y != x + 1]
eng_s = ((samples[-1][2] - samples[0][2]) & 0xFFFFFFFF) / 1e6
eng_f = samples[-1][1] - samples[0][1]
summary = {
    "gated": not NOGATE,
    "frames": n,
    "seconds": dur,
    "fps_delivered": n / dur if dur else 0,
    "engine_fps": eng_f / eng_s if eng_s else 0,
    "empty_sweeps": empty,
    "ids": len(ids),
    "id_first": ids[0] if ids else None,
    "id_last": ids[-1] if ids else None,
    "id_gaps": gaps,
    "delta": d,
}
(out / "times.json").write_text(
    json.dumps(
        {
            "times": times,
            "ids": ids,
            "samples": samples,
            "keys": keylog,
            "summary": summary,
            "width": lay.width,
            "height": lay.height,
        }
    )
)
print(json.dumps(summary, indent=1))
