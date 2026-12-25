# Doom: a RISC-V CPU in your design runs Freedoom

A user design with its own CPU: a VexRiscv RV32IM core at 85 MHz with 232 KB
of RAM and a 320x200 framebuffer. It runs a port of
[doomgeneric](https://github.com/ozkl/doomgeneric) with the
[Freedoom](https://freedoom.github.io/) Phase 1 game data. The engine and the
WAD go to the board as the session's flash image (`flash_image=`), and the CPU
executes the engine in place from that flash through the platform's flash read
engine. You watch and play in your browser through the SDK's live view.

Source: [`examples/doom/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/doom)
in the `manhattan-reasoning-sdk` repo.

## Watch it

[![Doom E1M1 drawn by the FPGA: the pistol firing at two monsters](https://docs.manhattanreasoning.com/assets/doom/doom-demo-poster.png)](https://docs.manhattanreasoning.com/assets/doom/doom-demo.mp4)

[The video](https://docs.manhattanreasoning.com/assets/doom/doom-demo.mp4)
(63 s, 12.6 MB) is a minute of E1M1 on Hurt Me Plenty: the hall and the
south room, then north for the shotgun and into the cave for the armor,
twelve kills. Every picture in it was drawn by this design on a cloud board
and copied out whole over the network.

The player is a small bot, not a person. It played the level in a simulator
of this exact design, and its moves were saved as a standard Doom demo. The
board then played that demo back with `-timedemo`, which draws one frame per
game tic, while a recorder copied the frames out. Doom replays a demo the
same way every time, so we could check the board against the simulator. Each
of the 1,649 frames the recorder caught matches the simulator's frame for the
same tic pixel for pixel, and so does the last frame. The other frames went
by before the recorder got to them: each copy is a network round trip, and
this one was made far from the boards. The video holds the previous picture
for those, so it plays at true game speed with a slight stutter.

## Run it

You need:

* Docker, running: `build_image.sh` compiles the engine in a container, and
  `mrg run` builds the bitstream locally with it by default;
* bash, curl, unzip, git and python3 (for `build_image.sh`);
* the SDK: `pip install manhattan-reasoning-gym`;
* an account with cloud board access. The boards are in beta, so your GitHub
  account has to be on the allowlist: `mrg login` signs you in, and if your
  account isn't approved yet it tells you where to apply (see
  [Authentication](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk#authentication-cloud-only)).

Then, from the root of a clone of this repo, two commands (the first only
once), and `mrg reset` when you're done:

```bash
examples/doom/build_image.sh                       # once: examples/doom/build/doom.img
mrg run examples/doom/client_sdk.py --view
mrg reset                                          # when you're done: frees the board
```

`build_image.sh` downloads Freedoom and doomgeneric (neither is in this
repo), checks them against pinned hashes, compiles the engine in the
`mrg-sandbox` image and lays out `build/doom.img` (about 14 MB). `mrg run` then builds the bitstream (locally
by default, `--cloud` to build in the service), writes the image to your
board's flash at offset 0x100000 before loading the bitstream, and erases it
when the session ends. Writing the image adds about two minutes to the start.

`client_sdk.py` waits for the engine, prints its console, starts a new game
(Esc, New Game, episode 1, default skill) and measures the frame rate. With
`--view` the page stays open afterwards: click the picture and play (arrows or
WASD to move, F or X to fire, E or Space to open doors, Esc for the menu).

To let friends watch, or play, without installing anything, share the game
instead of opening the local view (needs SDK 0.9.0 or later):

```bash
mrg run examples/doom/client_sdk.py --view --share                    # anyone with the link can watch
mrg run examples/doom/client_sdk.py --view --share --share-mode play  # ... and play
```

The link is printed and opened in your browser as soon as the board is up,
so viewers see the engine start and the script start a new game. Anyone who has it can watch, and it lasts until `mrg reset` or the
session's time limit. `mrg share --play`, `--watch` and `--revoke` change it
later. See
[Share your game](https://docs.manhattanreasoning.com/guides/share/).

Run `mrg reset` when you're done, with or without `--view`. With `--view` the
board stays reserved after you stop playing (Ctrl-C) until you reset it; the
script reminds you. Without `--view` the script releases the board itself
when it finishes, or fails, which is the same as `mrg reset`; running
`mrg reset` afterwards makes sure (if you hold no session it just says so).

```text
flash mode quad, status 0x40
MRW_PackInit: map pack at 0x20200000, 2095504 bytes, 9 maps
Doom Generic 0.1
Z_Init: Init zone memory allocation daemon.
...
title screen: 52.5 fps
E1M1, nobody watching: 19.4 fps
saved doom.png
the board stays reserved for the live view; run `mrg reset` when you are done
```

![E1M1 on a board](https://raw.githubusercontent.com/ManhattanReasoning/manhattan-reasoning-sdk/main/examples/doom/doom.png)

## How it fits together

```text
 session flash image (build/doom.img)      doom_top (your design, 85 MHz)
 offset    CPU address                    +-------------------------------+
 0x000000  0x20000000  engine (XIP)  <----|  doom_flash_rd: 64 KB line    |<-- spiflash_rd_*
 0x200000  0x20200000  map pack      <----|  cache in front of the        |    (platform flash
 0x400000  0x20400000  MRGWAD01 WAD  <----|  platform flash read engine   |     read engine)
                                          |  VexRiscv RV32IM, 232 KB RAM  |
                                          |  doom_fb: 320x200 RGB332      |<-- Wishbone user
                                          |  registers, keys, frame gate  |    region (SDK)
                                          +-------------------------------+
```

* **Flash.** The design never sees the flash pins. It asks the platform's read
  engine (`spiflash_rd_*` ports) for byte ranges of the session image: quad
  I/O, about 12.5 MB/s. `doom_flash_rd.v` is a direct-mapped cache of 2048
  32-byte lines in block RAM. A miss asks the engine for the line plus the
  next one (host register 0x010 sets 0 to 3 extra lines) and hands the CPU
  each word as it arrives. The CPU's own caches (8 KB for instructions,
  16 KB 2-way for data) sit in front of it, and their refills are bursts:
  from RAM and from line cache hits they stream one word per cycle.
* **What stays out of flash.** The engine keeps its hottest code in RAM, and
  when a level leaves room it copies the renderer's lookup tables there too
  (`port/mrw_tables.c`; they go back to flash before the zone could run
  out). Wall columns made of several patches are composited ahead of time by
  `tools/mappack.py` and stored in the map pack, textures the maps use first,
  so drawing a wall never walks the patches at run time. All of this is
  exact: the engine draws the same pixels as without it.
* **Picture.** The CPU draws RGB332 pixels straight into the framebuffer. The
  framebuffer speaks the live view's adapter layout (`MVGA` at 0x300, a page
  window at 0x400, dirty bits), so `VgaLayout.detect`, `App.frames()` and
  `--view` work unchanged.
* **Keys** come from the live view's virtual keyboard through the same
  adapter registers; the engine drains the key event FIFO every tic, so a short
  tap still registers.

### Tear-free frames: the frame gate

The engine draws for most of each frame, so a plain stream of dirty sweeps
catches half-drawn pictures. The design can hold the engine instead: when a
frame is finished the engine waits (before it starts drawing the next one)
until a sweep has copied the whole picture, then goes on. Game logic still
runs at 35 tics per second, so the game keeps real time; only the drawing
waits.

The gate is entirely in hardware and works with the SDK's ordinary
`App.frames(mode="dirty")`:

* while a frame is held, the dirty bitmap reports every page once, so the
  next sweep reads the whole frame, then reports nothing until the next frame;
* the engine is released as soon as every page of the held frame has been
  read, or 5 ms after the reads stop (a reader that went away);
* a frame nobody picks up within `HOLD_MS` (host 0x084, default 100 ms) is
  released unread and counted as skipped. Writes above 450 ms are clamped to
  450: the engine stops waiting at 500 ms on its own, and a longer hold would
  turn the gate off;
* each delivered frame's engine frame number goes into a FIFO (host 0x0A8), so
  a recorder can prove that no frame was lost.

| `GATE_MODE` (0x080) | |
|---|---|
| 0 (default) | auto: gate on while something polls the dirty bits (the live view) |
| 1 | off: the engine never waits (frames may be torn) |
| 2 | every frame, even when nobody is polling |

`tools/record.py` records the gated stream with a key script and writes
`frames.raw` plus a JSON summary with the frame numbers and counters.

### Measured

Measured with 0.9.0 (before the speedups below; the gate works the same). On
a board, 50 s of E1M1 with the same key script (`tools/gameplay.keys`),
from a machine about 14 ms from the service:

| | engine fps | whole frames recorded | skipped | torn |
|---|---|---|---|---|
| gate off (`GATE_MODE` 1) | 28.9 | 0 of 4913 sweeps | | every frame overlaps drawing |
| gate on (`GATE_MODE` 2) | 20.5 | **1030** (20.7 per second) | 0 | 0 |

With the gate on, the 1030 frames carry consecutive engine frame numbers, so
every frame the engine drew is in the recording. The engine waits about 20 ms
per frame for the copy (63 pages); more of that is the round trip than the
reading, so a reader farther away sees fewer frames per second, and the
picture stays whole. Other figures (0.9.0): title screen 52 fps, the E1M1
start view 12 fps (19.4 fps now), the line cache serves about 80 % of the CPU's flash words, and the
CPU waits on flash about a quarter of the time.

### Speed

The benchmark is Doom's own: `-timedemo demo1` (Freedoom's E1M6 demo) draws
one frame per game tic, so every run draws exactly the same frames, and with
`-framecrc` the engine prints a hash of the frames every 256 frames. Frames
100 to about 2000 on a board:

| | design clock | fps |
|---|---|---|
| 0.9.0 (4 KB caches, single-word refills) | 85.7 MHz | 12.0 |
| this version | 85.7 MHz | **20.8** |
| this version, overclocked (`app.reclock(100_000_000)`) | 100 MHz | 22.7 |

The two versions and both clocks print the same frame hashes. Where the time
went before: about a third of all cycles waited on flash reads (texture
columns, the renderer's tables and the map data), and cache refills took two
cycles per word from RAM and three from the line cache. Each step's gain in
the simulator, in cycles per frame: burst refills 8%, bigger caches with
dynamic branch prediction 14%, tables in RAM 7%, the column and span loops
rewritten 7%, columns composited ahead of time 10%.

The design clock is the platform PLL's 600 MHz divided by a whole number, so
the next steps up are 100, 120 and 150 MHz. The flash read engine stays at
the platform's 50 MHz, which is why 100 MHz gives 9 % and not 17 %. Static
timing puts this design at about 90 MHz, so 100 MHz runs on the margin
silicon usually has: it played the whole benchmark with the right hashes,
but it is not guaranteed. At 120 MHz it does not start.

## Register map (byte addresses)

| Address | Register | |
|---|---|---|
| 0x000 | ID | `0x444F4F4D` ("DOOM") |
| 0x008 | CPU_CTRL | bit 0: CPU running (write 0 then 1 to restart the engine) |
| 0x00C | STATUS | [17:16] flash read mode (2 = quad), [15:8] flash status, [0] CPU running |
| 0x010 | FLASH_CFG | [1:0] extra lines fetched per cache miss (default 1) |
| 0x018 | CONSOLE | pops one console byte: bit 8 valid (`read_fifo` friendly) |
| 0x024 | USEC_DIV | clock cycles per microsecond (the game timer) |
| 0x034 | FLASH_REQS | requests to the flash read engine |
| 0x03C | TIME_US | microseconds since reset |
| 0x048 | CONSOLE_N | console bytes waiting |
| 0x04C | FRAME | frames the engine has finished (bit 31: drawing now) |
| 0x054-0x060 | L2 counters | words hit, words streamed, CPU wait cycles, flash bytes |
| 0x080 | GATE_MODE | see above |
| 0x084 | HOLD_MS | longest hold before a frame is skipped (max 450 ms) |
| 0x08C-0x0A4 | gate counters | holds, delivered, skipped, aborted, engine timeouts, tears, held cycles |
| 0x0A8 / 0x0AC | FRAME_FIFO / count | engine frame number of each delivered frame |
| 0x300-0x7FC | live view adapter | as in [vga_pong](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/vga_pong) |

## Tests

`tests/test_doom.py` needs no board, no Freedoom and no engine build:

* `tools/mkimage.py` lays out an image and rejects bad inputs;
* `sim/flash_rd_tb.cpp` drives the line cache with random runs of reads,
  Wishbone incrementing bursts as the CPU caches issue them, conflicts and
  prefetch changes against a model of the read engine and checks every
  word (Verilator);
* `sim/sim_main.cpp` runs the whole design with a small test program
  (`sim/test/`, committed as `test.bin`, 2 KB) and checks the console,
  framebuffer pages, dirty bits, keys, the frame gate, CPU restart and that
  nothing reads below flash 0x100000 (Verilator);
* `client_sdk.py` releases the board when it ends or fails without
  `--view`, and keeps it (with a reminder) under `--view`;
* a local synthesis (skips without docker).

The Verilator harness also runs the real engine: build `doom.img`, place it
at 0x100000 of a 16 MB file (`tools/mkimage.py ... --full16`) and run
`doom_sim +flash=FILE doom +frames=40 +gate=2 +ppm=out.ppm`.

## Contents

| Path | |
|---|---|
| `client_sdk.py` | the App and a short run |
| `rtl/` | `doom_top.v` (top), `doom_soc.v` (CPU, RAM, registers, gate), `doom_flash_rd.v` (line cache), `doom_fb.v` (framebuffer and adapter), `doom_vexriscv.v` (generated VexRiscv) |
| `build_image.sh` | fetches and builds everything that goes into `build/doom.img` |
| `engine/` | the port (`port/`, `libc/`), the patch against doomgeneric, the file list and Makefile |
| `tools/` | `wadtool.py` (strip and pack the WAD), `mappack.py` (level data and composited columns precomputed for flash), `mkimage.py`, `record.py`, `gameplay.keys`, `gen_vexriscv.sh` (regenerates `rtl/doom_vexriscv.v`) |
| `sim/` | Verilator harness, line cache stress test, test program |

## Licenses and credits

* **Freedoom** game data is © 2001-2024 Contributors to the Freedoom
  project, under the BSD 3-Clause license. `build_image.sh` downloads release
  0.13.0 and leaves its `COPYING.txt` and `CREDITS.txt` in `build/dl/`;
  anyone redistributing `build/doom.img` must include them. This example uses
  only Freedoom: no id Software data.
* **The engine** (`engine/`, `tools/mappack.py`) is derived from
  doomgeneric and Chocolate Doom and is under the GNU GPL version 2 or later
  (`engine/COPYING`). doomgeneric is fetched at a pinned commit, not included.
* **The gateware** (`rtl/`) and the rest of the example are MIT, like this
  repository. `doom_vexriscv.v` is generated from
  [VexRiscv](https://github.com/SpinalHDL/VexRiscv) (MIT) by
  `tools/gen_vexriscv.sh`.
