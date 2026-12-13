"""Doom (Freedoom) on a board: a RISC-V CPU in your design runs the engine
from the session's flash image; you watch and play in your browser.

    examples/doom/build_image.sh                      # once: build/doom.img
    mrg run examples/doom/client_sdk.py --view

main() waits for the engine, prints its console, starts a new game (E1M1)
and measures the frame rate. Without --view it then releases the board
(also when something fails). With --view the page stays open afterwards:
click the picture and play (arrows or WASD, F or X fires, E or Space opens
doors, Esc for the menu). The board stays reserved until you run
`mrg reset`, so run it when you are done playing.
"""

import sys
import time
from pathlib import Path

import manhattan_reasoning_gym as mrg

HERE = Path(__file__).resolve().parent


class Regs(mrg.cloud.RegisterMap):
    ID = 0x000  # "DOOM"
    STATUS = (
        0x00C  # [17:16] flash mode (2 = quad), [15:8] flash status, [0] CPU running
    )
    CONSOLE = 0x018  # pops one console byte: bit 8 valid
    CONSOLE_N = 0x048  # console bytes waiting
    FLASH_CFG = 0x010  # [1:0] lines prefetched per flash miss
    USEC_DIV = 0x024  # clock cycles per microsecond (the game timer)
    FRAME = 0x04C  # frames the engine has finished (bit 31: drawing)
    TIME_US = 0x03C  # microseconds since reset
    FLASH_REQS = 0x034  # flash read requests
    L2_HITS = 0x054  # words served from the flash line cache
    GATE_MODE = 0x080  # frame gate: 0 auto, 1 off, 2 every frame
    DELIVERED = 0x090  # whole frames handed to a sweep
    TEARS = 0x0A0  # drawing while a frame was held (always 0)


CLOCK_HZ = 85_000_000

app = mrg.cloud.App(
    "doom",
    design=str(HERE / "rtl" / "doom_top.v"),
    top="doom_top",
    registers=Regs,
    sys_clk_freq=CLOCK_HZ,
    flash_image=str(HERE / "build" / "doom.img"),
)


def console(app):
    """The engine's console output so far (one request: a FIFO read)."""
    n = app.read(Regs.CONSOLE_N)
    words = app.read_fifo(Regs.CONSOLE, n) if n else []
    return bytes(v & 0xFF for v in words if v & 0x100).decode(errors="replace")


def show(text):
    """Print console output that may end mid-line."""
    if text:
        print(text, end="" if text.endswith("\n") else "\n")


def fps(app, seconds=5.0):
    f0, t0 = app.read(Regs.FRAME) & 0x7FFFFFFF, app.read(Regs.TIME_US)
    time.sleep(seconds)
    f1, t1 = app.read(Regs.FRAME) & 0x7FFFFFFF, app.read(Regs.TIME_US)
    return (f1 - f0) / (((t1 - t0) & 0xFFFFFFFF) / 1e6)


def viewing():
    """True under `mrg run ... --view`: the live view outlives main()."""
    return "--view" in sys.argv[1:]


@app.local_entrypoint()
def main():
    if viewing():
        try:
            play()
        finally:
            print(
                "the board stays reserved for the live view; "
                "run `mrg reset` when you are done"
            )
        return
    played = False
    try:
        play()
        played = True
    finally:
        # Same effect as `mrg reset`: the session ends, the board is wiped
        # (flash image included) and freed. A failed release must not hide
        # the error that got us here.
        try:
            job = app.release()
            print(f"board released (reset job {job})" if job else "board released")
        except Exception as exc:
            print(f"could not release the board ({exc}); run `mrg reset`")
            if played:
                raise


def play():
    assert app.read(Regs.ID) == 0x444F4F4D, "not the doom design"
    st = app.read(Regs.STATUS)
    print(
        f"flash mode {'quad' if (st >> 16) & 3 == 2 else (st >> 16) & 3}, "
        f"status 0x{(st >> 8) & 0xFF:02x}"
    )
    for _ in range(60):
        if app.read(Regs.FRAME) & 0x7FFFFFFF:
            break
        time.sleep(0.5)
    show(console(app))
    print(f"title screen: {fps(app, 3):.1f} fps")

    layout = mrg.cloud.VgaLayout.detect(app)
    for key in [
        "escape",
        "enter",
        "enter",
        "enter",
    ]:  # New Game, episode 1, default skill
        app.press_key(key, layout=layout)
        time.sleep(0.4)
        app.press_key(key, down=False, layout=layout)
        time.sleep(0.4)
    time.sleep(4)
    show(console(app))
    print(f"E1M1, nobody watching: {fps(app):.1f} fps")
    frame = next(iter(app.frames(layout, count=1)))
    frame.save_png("doom.png", scale=2)
    print("saved doom.png")
