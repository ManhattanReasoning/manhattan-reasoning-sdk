"""vga_pong on a real board: play it in your browser, or let a script watch.

    mrg run examples/vga_pong/client_sdk.py --view

`--view` opens the live view (frames streamed from the board, your keys sent
back to the design's virtual keyboard) while main() runs, and keeps it open
afterwards until Ctrl-C. Left/Right (or A/D) move the paddle, Space pauses,
R restarts. The board stays reserved when you're done: `mrg reset` frees it.

main() itself measures the frame rate, saves the current frame as
vga_pong.png, and nudges the paddle through the same virtual keyboard.
"""

import time
from pathlib import Path

import manhattan_reasoning_gym as mrg


class Regs(mrg.cloud.RegisterMap):
    ID = 0x000        # "PONG"
    SCORE = 0x004     # misses << 16 | score
    CONTROL = 0x008   # bit 0 pause, bit 1 restart
    STEPS = 0x00C     # game steps since reset
    SPEED = 0x010     # ball speed, 1..4 pixels per step


app = mrg.cloud.App(
    "vga_pong",
    design=str(Path(__file__).with_name("design.v")),
    registers=Regs,
)


@app.local_entrypoint()
def main():
    assert app.read(Regs.ID) == 0x504F4E47, "not the vga_pong design"
    info = app.firmware_info()
    print(f"firmware protocol v{info.version}"
          f" ({'one request per frame' if info.sweep else 'page-by-page fallback'})")

    layout = mrg.cloud.VgaLayout.detect(app)
    print(f"framebuffer {layout.width}x{layout.height}, {layout.pages} pages")

    start = time.monotonic()
    for frame in app.frames(layout, count=20):
        pass
    fps = 20 / (time.monotonic() - start)
    print(f"20 frames at {fps:.1f} fps")
    frame.save_png("vga_pong.png", scale=4)
    print("saved vga_pong.png")

    # Hold Right for a moment, like a player would.
    app.press_key("right", layout=layout)
    time.sleep(0.3)
    app.press_key("right", down=False, layout=layout)
    score = app.read(Regs.SCORE)
    print(f"score {score & 0xFFFF}, misses {score >> 16}, "
          f"steps {app.read(Regs.STEPS)}")
