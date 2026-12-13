"""Tests for the vga_pong example, no hardware.

- design.v + mrw_vga_adapter.v in Verilator, behind vga_sim's stand-in for
  the server and the board's firmware: the SDK's frames(), viewer and
  virtual keyboard run unchanged against it, with new and old firmware, and
  client_sdk.main() runs as `mrg run` would run it. Skips without verilator.
- A local synth report (skips without the toolchain or Docker).
"""

import importlib.util
import sys
import time
import urllib.request
from pathlib import Path

import pytest

import manhattan_reasoning_gym as mrg

_HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_HERE))

import vga_sim  # noqa: E402


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    try:
        return vga_sim.build(tmp_path_factory.mktemp("vga_pong"))
    except vga_sim.SimUnavailable as exc:
        pytest.skip(str(exc))


@pytest.fixture(params=[False, True], ids=["new-firmware", "old-firmware"])
def sim(binary, request, monkeypatch):
    monkeypatch.setenv("MRG_NO_BROWSER", "1")
    board = vga_sim.SimBoard(binary, old_firmware=request.param)
    server = vga_sim.SimServer(board)
    app = vga_sim.sim_app(server)
    yield board, app
    for v in list(app._viewers):
        v.close()
    app._close_connection()
    server.close()
    board.close()


def _paddle_x(app):
    # A frame can catch the paddle mid-redraw; look until it is whole.
    for frame in app.frames(count=50, depth=1):
        row = frame.pixels[113 * frame.width : 114 * frame.width]
        if row.count(0x1F) == 24:
            return row.index(0x1F)
    return None


def test_adapter_is_detected(sim):
    _, app = sim
    layout = mrg.cloud.VgaLayout.detect(app)
    assert (layout.width, layout.height, layout.pages) == (160, 120, 19)


def test_every_read_path_gives_the_same_frame(sim):
    _, app = sim
    app.write(0x8, 1)                      # pause the game
    time.sleep(0.05)
    full = next(app.frames(mode="full", count=1))
    frames = app.frames(mode="dirty")
    dirty = [next(frames) for _ in range(3)][-1]
    frames.close()
    assert full.checksum() == dirty.checksum()
    assert dirty.pixel(0, 60) == 0xB6      # the left wall
    assert full.pixels.count(0xFC) == 16   # the 4 x 4 ball


def test_keys_move_the_paddle(sim):
    _, app = sim
    x0 = _paddle_x(app)
    app.press_key("right")
    time.sleep(0.3)
    app.press_key("right", down=False)
    x1 = _paddle_x(app)
    assert x0 is not None and x1 > x0


def test_viewer_serves_the_game(sim):
    _, app = sim
    with app.show(open_browser=False) as viewer:
        assert viewer.wait_for_frame(timeout=10) is not None
        with urllib.request.urlopen(viewer.url, timeout=10) as r:
            assert b"vga_pong" in r.read()


def test_client_sdk_runs_against_the_model(sim, tmp_path, monkeypatch, capsys):
    _, app = sim
    spec = importlib.util.spec_from_file_location("vga_pong_client_sdk",
                                                  _HERE / "client_sdk.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    client.app = app
    monkeypatch.chdir(tmp_path)
    client.main()
    assert (tmp_path / "vga_pong.png").read_bytes()[:4] == b"\x89PNG"
    assert "framebuffer 160x120, 19 pages" in capsys.readouterr().out


def test_synth_fits(tmp_path):
    # mrg.build.synth takes one file (mrg run bundles the adapter by itself),
    # so synthesize the design and the adapter concatenated.
    single = tmp_path / "design.v"
    single.write_text(
        (_HERE / "design.v").read_text() + "\n"
        + (_HERE / "mrw_vga_adapter.v").read_text()
    )
    try:
        rep = mrg.build.synth(single)
    except mrg.build.SandboxUnavailableError as exc:
        pytest.skip(str(exc))
    assert rep.ok and rep.synth_cells.get("DP16KD", 0) >= 12
