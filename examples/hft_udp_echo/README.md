# HFT UDP echo

> **Credit:** the UDP echo core, its design and its original testbench are
> the work of [**@sumit-git-hub-design**](https://github.com/sumit-git-hub-design),
> from [`HFT/eth_udp_echo`](https://github.com/sumit-git-hub-design/HFT/tree/main/eth_udp_echo).
> This example adds only the harness that runs it on a board. The core is
> not copied here: it is downloaded from their repository when you run the
> example.

Verify a 2-cycle UDP echo core on real silicon, with the open toolchain
(yosys + nextpnr, no Vivado). The core is
[`eth_udp_echo`](https://github.com/sumit-git-hub-design/HFT/tree/main/eth_udp_echo),
a cut-through echo for a 64-bit AXI-Stream Ethernet datapath: it starts
sending a frame back **2 clock cycles** after its first beat arrives, swaps
MACs, IPs and UDP ports on the fly, and aborts (`m_tuser = 1` on the last
beat) anything that isn't UDP to 192.168.1.128:1234.

This example wraps the core in a `user_design` that streams frames into it
from block RAM at full rate, captures everything it emits into a second
BRAM with a cycle timestamp per beat, and measures latency in hardware. The
host builds the frames, runs the core, reads the capture back and checks it
against a reference model.

Source: [`examples/hft_udp_echo/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/hft_udp_echo)
in the `manhattan-reasoning-sdk` repo.

## The core is fetched, not included

The upstream repository has **no license**, so this SDK does not
redistribute `eth_udp_echo.v`. `udp_echo_core.py` downloads it from
`sumit-git-hub-design/HFT` at a pinned commit (`79f997e`), checks its
SHA-256, and puts it in `third_party/` (git-ignored) next to `design.v`.
`client_sdk.py` and the tests call it for you; to fetch it by hand:

```bash
python examples/hft_udp_echo/udp_echo_core.py
```

`$HFT_UDP_ECHO_CORE=/path/to/eth_udp_echo.v` uses a local copy instead (the
hash is still checked).

## Run it

From the root of the SDK repo:

```bash
# Simulation: the same client, against a Verilator model (no board)
python examples/hft_udp_echo/udp_echo_sim.py
pytest examples/hft_udp_echo

# Local synth report (no board; needs Docker), after fetching the core
mrg synth examples/hft_udp_echo/design.v

# On real hardware (after mrg login)
mrg run examples/hft_udp_echo/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead),
then programs a board and runs the app. It needs no peripheral and no GPIO.

Output from `udp_echo_sim.py`, which runs the same `client_sdk.main()` over
Wishbone in Verilator:

```text
loaded 19 frames, 586 beats of 64 bits
frame          bytes  expect got    latency
good_min          60  echo   echo         2
good_256         298  echo   echo         2
wrong_port       106  abort  abort        2
wrong_ip         106  abort  abort        2
tcp               94  abort  abort        2
bad_fcs          142  abort  abort        2
fragment         106  abort  abort        2
good_no_df       106  echo   echo         2
max_1514        1514  echo   echo         2
max_1514_b2b    1514  echo   echo         2
burst0_echo       60  echo   echo         2
burst1_echo       60  echo   echo         2
burst2_drop       60  abort  abort        2
burst3_echo       60  echo   echo         2
burst4_echo       60  echo   echo         2
burst5_drop       60  abort  abort        2
burst6_echo       60  echo   echo         2
burst7_echo       60  echo   echo         2
good_last         73  echo   echo         2
frames in/out 19/19: 12 echoed, 7 aborted
beats in/out 586/586 in 614 cycles
latency (hardware counters): min 2 max 2 avg 2.00 cycles over 19 frames
full rate: underruns 0, input bubbles 0, output bubbles 0
PASS
```

The program exits with status 1 on FAIL.

## What gets checked

The frames (`udp_frames.bench_frames()`), in order and mostly back to back:
UDP echoes of 60, 298, 106 and 73 bytes; wrong destination port; wrong
destination IP; TCP to the echo address; a fragment (MF set); a good frame
with a bad FCS (`tuser` on its last beat); two 1514-byte frames back to
back; and a burst of eight minimum-size frames with drops mixed in. A few
frames are followed by idle cycles to exercise gaps.

For every frame the host compares, against `udp_frames.expected()`:

- every byte (via `tkeep`), `tlast` on exactly the last beat, and `tuser`:
  set on the last beat for drops and bad frames, clear for echoes. The core
  rewrites the header fields before it knows the verdict, so aborted frames
  are compared byte for byte too;
- latency: the cycle its first beat left the core minus the cycle its first
  beat went in (from the `FIRST_IN` register plus the known input schedule);
- no gaps inside an output frame (consecutive timestamps).

It also checks the hardware's own counters: beats and frames in = out, the
abort count, min = max = 2 cycles of latency, and zero underruns and
bubbles, so the core really was fed one beat per clock.

## The design

`design.v` is `udp_echo_bench`, the [Wishbone contract](https://docs.manhattanreasoning.com/reference/hardware/)
module (auto-detected; registered single-cycle ack), instantiating the
fetched `eth_udp_echo`. Everything is in the user clock domain.

- **Input buffer**: 1024 beats (several frames, up to 5 maximum-size ones),
  each 64 data bits, `tkeep`, `tlast`, `tuser` and a 16-bit count of idle
  cycles to insert after the beat.
- **Feeder**: prefetches from the BRAM into a 4-entry FIFO and only starts
  once it is primed, so from the first beat on it delivers one beat per
  clock with no bubbles (`UNDERRUNS` counts any cycle it couldn't).
- **Capture buffer**: 1024 beats of core output, each with the cycle it
  appeared on.
- **Latency**: a small FIFO of frame-start cycles; each output frame start
  pops one and updates min / max / sum / count. Measured exactly like the
  core's own testbench: first input beat to first output beat, both sampled
  at the same clock edge.

The 2 KB window can't hold 2 x 1024 beats directly, so the buffers are paged:
`PAGE` selects a buffer and a 64-beat page, which appears at words 256-511,
four words per beat. One page is one 256-word burst.

### Register map

32-bit registers; byte offset = 4 x word offset.

| Word | Byte | Access | Contents |
| --- | --- | --- | --- |
| 0 | `0x000` | W | bit 0 = start a run (ignored while busy) |
| 0 | `0x000` | R | bit 0 busy, bit 1 done, bit 2 capture overflow, bit 3 latency FIFO error |
| 1 | `0x004` | R | ID, `0x55445031` |
| 2 | `0x008` | RW | `N_BEATS`, beats to stream (clamped to 1024) |
| 3 | `0x00C` | RW | `PAGE`: bits 3:0 page, bit 4 buffer (0 input, 1 output) |
| 4 | `0x010` | R | `DEPTH`, 1024 |
| 5-9 | `0x014`-`0x024` | R | beats in, beats out, frames in, frames out, aborts |
| 10-13 | `0x028`-`0x034` | R | latency min, max, sum, count (cycles) |
| 14 | `0x038` | R | cycles from start to done |
| 15-17 | `0x03C`-`0x044` | R | underruns, input bubbles, output bubbles |
| 18 | `0x048` | R | cycle the first beat entered the core |
| 256-511 | `0x400`-`0x7FC` | RW / R | the selected page, 4 words per beat (below) |

| Beat word | Input buffer | Output buffer |
| --- | --- | --- |
| +0 | `tdata[31:0]` | `tdata[31:0]` |
| +1 | `tdata[63:32]` | `tdata[63:32]` |
| +2 | `tkeep` (7:0), `tlast` (8), `tuser` (9) | same |
| +3 | idle cycles after this beat | cycle it left the core (0 = start of run) |

The input buffer can be written only while idle. A run: write the pages,
write `N_BEATS`, write 1 to word 0, poll word 0 for done, read the counters
(words 5-18 in one burst), then read the output pages.

## Results

**On a board** (`mrg run --cloud examples/hft_udp_echo/client_sdk.py`,
2026-12-08, default 50 MHz user clock): PASS, every frame as the reference
model expects and 2 cycles of latency on every one, measured by the
design's own counters.

```text
loaded 19 frames, 586 beats of 64 bits
frame          bytes  expect got    latency
good_min          60  echo   echo         2
good_256         298  echo   echo         2
wrong_port       106  abort  abort        2
wrong_ip         106  abort  abort        2
tcp               94  abort  abort        2
bad_fcs          142  abort  abort        2
fragment         106  abort  abort        2
good_no_df       106  echo   echo         2
max_1514        1514  echo   echo         2
max_1514_b2b    1514  echo   echo         2
burst0_echo       60  echo   echo         2
burst1_echo       60  echo   echo         2
burst2_drop       60  abort  abort        2
burst3_echo       60  echo   echo         2
burst4_echo       60  echo   echo         2
burst5_drop       60  abort  abort        2
burst6_echo       60  echo   echo         2
burst7_echo       60  echo   echo         2
good_last         73  echo   echo         2
frames in/out 19/19: 12 echoed, 7 aborted
beats in/out 586/586 in 614 cycles
latency (hardware counters): min 2 max 2 avg 2.00 cycles over 19 frames
full rate: underruns 0, input bubbles 0, output bubbles 0
PASS
```

**Simulation** (Verilator 5.020): the run above, PASS; `pytest
examples/hft_udp_echo` also fills all 1024 beats back to back (5 x 1514-byte
frames plus minimum-size ones) and reruns with a different frame set. A
deliberately broken core (destination port changed) makes the client report
FAIL with every good frame "aborted, expected echo".

**Place and route** of `udp_echo_bench` + core on its own, on the boards'
part (`yowasp-nextpnr-ecp5 --um5g-85k --speed 8 --package CABGA381`, seeds
1-3): **165-181 MHz** (the core alone closes at about 181-186 MHz). That is
the wrapper with its ports on pads, not inside the SoC; `mrg pnr` gives the
in-SoC figure.

| Resource | Used |
| --- | --- |
| LUT4 | 2,221 |
| FF | 1,466 |
| DP16KD (BRAM) | 13 |
| Distributed RAM (TRELLIS_RAMW) | 31 |
| DSP | 0 |

The user clock defaults to 50 MHz, well inside that.

## Clock sweep

`clock_sweep.py` builds once at a chosen user clock and timing target, runs
the bench 3 times, then uses `app.reclock()` to step the *same* bitstream up
through every faster rate its PLL reaches (no rebuild), stopping at the first
failure:

```bash
python examples/hft_udp_echo/clock_sweep.py 150        # build for 150 MHz
python examples/hft_udp_echo/clock_sweep.py 200 120    # placed for 120, run at 200
```

Results on live boards (2026-12-08), 3 bench runs per point:

| Built for (timing target) | Run at | Result |
| --- | --- | --- |
| 150 MHz | 150 MHz | PASS 3/3 |
| 200 MHz | 200 MHz | PASS 3/3 |
| 120 MHz | 120 → 150 → 200 MHz, reclocked | PASS 3/3 at each |
| 120 MHz, a second build | 120 → 150 MHz, reclocked | PASS 3/3 at each |
| same second build | 200 MHz, reclocked | FAIL 0/3, corrupted bytes |
| 120 MHz, built at 200 MHz | 200 MHz | FAIL 0/3, corrupted bytes |

- **Built for the clock it runs at, it passes up to 200 MHz**, the platform's
  maximum user clock (the server refuses anything above 200 MHz). At
  200 MHz the 2-cycle latency is 10 ns, first byte in to first byte out.
- **Overclocking is per build.** Placed for 120 MHz and run at 200 MHz (67%
  over), one build out of three still passed; the other two returned
  corrupted frames. Builds with the same constraint land differently on the
  chip and have different slack.
- **Latency never changes**: 2 cycles in every run, passing or failing. What
  breaks when overclocked is the data, not the timing of the output.

## Limitations

- **No real Ethernet.** The board's LAN8720 PHY belongs to the control
  plane (the SoC's own network link), so the core never sees a wire. This
  is a loopback through BRAM: it checks the core's logic, latency and
  full-rate behaviour on silicon, at the user clock, not at 10G line rate
  and not with a MAC.
- **Clock.** The core was written for 156.25 MHz. `client_sdk.py` runs at
  the default 50 MHz user clock; pass `--sys-clk` to `mrg run`, or use
  `clock_sweep.py`, to go up to 200 MHz (see Clock sweep).
- **Only what the core does.** Frames must be 60-1514 bytes with no gaps
  inside a frame (the core has no `tready` and restarts its beat count on
  a gap). Runts and VLAN-tagged frames aren't in the frame set.
- **1024 beats per run**, about 5 maximum-size frames; run again for more.
- **Not vendored.** If the upstream file moves or disappears the fetch
  fails (the hash check keeps a changed file out); the tests then skip.

## Contents

- `design.v`: `udp_echo_bench`, the wrapper above
- `client_sdk.py`: the `mrg run` app (load, run, read back, check)
- `clock_sweep.py`: build at one clock, then reclock and rerun up to the
  first failure
- `udp_frames.py`: frame builders, beat packing, the reference model and
  the checker
- `udp_echo_core.py`: fetches the pinned core into `third_party/`
- `udp_echo_sim.py` + `sim_main.cpp`: Verilator model and a stand-in for
  `App` with the same `read`/`write`, to run `client_sdk.py` without a board
- `tests/`: the reference model and checker, the client in simulation
  (skips without `verilator`), and a local synth report (skips without
  Docker)
