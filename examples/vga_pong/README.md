# VGA pong: a live framebuffer view

One-player pong (squash) drawn by the FPGA. You watch and play it in your
browser: the SDK streams the board's framebuffer to a local page and sends
your keys back to the design.

Source: [`examples/vga_pong/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/vga_pong)
in the `manhattan-reasoning-sdk` repo.

![The live view of vga_pong on a board](https://raw.githubusercontent.com/ManhattanReasoning/manhattan-reasoning-sdk/main/examples/vga_pong/live_view.png)

## Run it

From the root of the SDK repo:

```bash
# On a real board (after mrg login)
mrg run examples/vga_pong/client_sdk.py --view

# Without a board: a Verilator model behind a stand-in for the server
python examples/vga_pong/vga_sim.py
```

`--view` opens the live view in your browser while `client_sdk.py` runs, and
leaves it open until Ctrl-C. Click the picture, then use Left/Right (or A/D)
to move the paddle, Space to pause and R to restart. Each return scores a
point (the green bar); a miss resets the score. The board stays reserved
afterwards: `mrg reset` frees it.

`client_sdk.py` reads 20 frames, prints the frame rate, saves the last one
as `vga_pong.png`, and presses Right for a moment through the same virtual
keyboard:

```text
firmware protocol v2 (one request per frame)
framebuffer 160x120, 19 pages
20 frames at 20.4 fps
saved vga_pong.png
score 0, misses 3, steps 317
```

The frame rate depends on the round trip between your machine and the
service: that run was about 250 ms away, where 20 frames include filling
the pipeline (up to 6 frames in flight) and a longer stream runs at about
47 fps. From about 14 ms away the view streams at 250 fps or more. The
[SDK README](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk#live-framebuffer-view-appshow--mrg-run---view)
has the measured table. With older board firmware the first line says
`v1 (page-by-page fallback)` and frames come at a few per second.

## The adapter: `mrw_vga_adapter.v`

A drop-in module for your own designs. The drawing side is the port of the
classic course VGA adapter: put a pixel's `x`, `y` and `colour` (8-bit
RGB332, `rrrgggbb`) on its inputs and raise `plot` for a cycle. It keeps
the framebuffer in block RAM: 160 x 120 by default (`WIDTH`/`HEIGHT`
parameters, up to 320 x 240).

```verilog
mrw_vga_adapter #(.WIDTH(160), .HEIGHT(120)) vga (
    .clk(clk), .rst(rst),
    .x(px), .y(py), .colour(pcol), .plot(plot),
    .key_down(key_down), .key_event(key_event), .key_code(key_code),
    .key_pressed(key_pressed),
    .wb_cyc(wb_cyc), .wb_stb(wb_stb), .wb_we(wb_we), .wb_adr(wb_adr),
    .wb_dat_w(wb_dat_w), .wb_dat_r(vga_dat_r), .wb_ack(vga_ack),
    .wb_claim(vga_claim)
);
assign wb_dat_r = vga_claim ? vga_dat_r : own_dat_r;
assign wb_ack   = vga_ack | own_ack;   // and never ack a claimed access yourself
```

On the bus it takes byte addresses 0x300-0x37F (registers) and 0x400-0x7FC
(a window onto one 1024-pixel page), leaving 0x000-0x2FC for your own
registers. The SDK reads all of it for you: `VgaLayout.detect(app)` finds
the adapter by its magic word.

| Byte address | Register | |
|---|---|---|
| 0x300 | MAGIC | `0x4D564741` ("MVGA") |
| 0x304 | VERSION | 1 |
| 0x308 | GEOMETRY | `WIDTH << 16 \| HEIGHT` |
| 0x30C | FORMAT | 1 = RGB332, 4 pixels per word |
| 0x310 | LAYOUT | `PAGES << 16 \| 256` |
| 0x314 | WINDOW | 0x400 |
| 0x318 | PAGE | the page the window shows |
| 0x31C | KEY | write: bit 8 pressed, bits 7..0 key code; bit 9 releases all |
| 0x320-0x32C | KEYS | `key_down[127:0]` |
| 0x340... | DIRTY | one bit per page changed since last read; reading clears it |

Key codes are printable ASCII as typed (letters in lower case), plus Enter
`0x0D`, Escape `0x1B`, Backspace `0x08`, Tab `0x09` and the arrows Up `0x11`,
Down `0x12`, Left `0x13`, Right `0x14`. Your design sees them as
`key_down[code]` (held) and a one-cycle `key_event` with `key_code` and
`key_pressed`.

## The game: `design.v`

A small rectangle engine plots one pixel per cycle. Each game step (60 per
second) the game erases the ball and paddle, moves them, and draws them
again. Its own registers:

| Byte address | Register | |
|---|---|---|
| 0x000 | ID | `0x504F4E47` ("PONG") |
| 0x004 | SCORE | `misses << 16 \| score` |
| 0x008 | CONTROL | bit 0 pause; write bit 1: restart |
| 0x00C | STEPS | game steps since reset |
| 0x010 | SPEED | ball speed, 1..4 pixels per step |

## Tests

`tests/test_vga_pong.py` runs the design in Verilator behind `vga_sim.py`.
`vga_sim.py` answers like the board's firmware, both new and old. Against
it, the tests check that the SDK's frames, viewer and keyboard work
unchanged, that full, dirty and page-by-page reads give the same picture,
that keys move the paddle, and that `client_sdk.main()` runs. They need
`verilator` (5.x) and skip without it.
