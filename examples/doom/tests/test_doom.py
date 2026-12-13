"""Tests for examples/doom that need no board, no Freedoom and no engine build:

- tools/mkimage.py lays out a session image and rejects bad inputs;
- doom_flash_rd (the flash line cache) against a random stress test, and the
  whole SoC running the small test program (sim/test/test.bin) through the
  Verilator harness: console, framebuffer pages, dirty bits, keys, the frame
  gate, CPU reset and no reads below flash 0x100000. Both skip without
  verilator;
- the design synthesizes (skips without the local toolchain).
"""

import importlib.util
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
RTL = HERE / "rtl"
SIM = HERE / "sim"
RTL_FILES = [
    "doom_top.v",
    "doom_soc.v",
    "doom_flash_rd.v",
    "doom_fb.v",
    "doom_vexriscv.v",
]


def _mkimage():
    spec = importlib.util.spec_from_file_location(
        "doom_mkimage", HERE / "tools" / "mkimage.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wad_region(payload: bytes) -> bytes:
    return b"MRGWAD01" + struct.pack("<II", len(payload), zlib.crc32(payload)) + payload


def _run_mkimage(tmp_path, prog, pack, wad, full16=False):
    files = {}
    for name, data in (("p.bin", prog), ("k.bin", pack), ("w.bin", wad)):
        (tmp_path / name).write_bytes(data)
        files[name] = str(tmp_path / name)
    argv = [
        "mkimage.py",
        str(tmp_path / "out.img"),
        "--program",
        files["p.bin"],
        "--pack",
        files["k.bin"],
        "--wad",
        files["w.bin"],
    ]
    if full16:
        argv += ["--full16", str(tmp_path / "full16.img")]
    old = sys.argv
    sys.argv = argv
    try:
        _mkimage().main()
    finally:
        sys.argv = old


def test_mkimage_layout(tmp_path):
    prog, pack, wad = (
        b"\x13" * 100,
        b"MRGPAK01" + b"\x01" * 50,
        _wad_region(b"\x02" * 300),
    )
    _run_mkimage(tmp_path, prog, pack, wad, full16=True)
    img = (tmp_path / "out.img").read_bytes()
    assert len(img) == 0x400000 + len(wad)
    assert img[:100] == prog and img[100:0x200000] == b"\xff" * (0x200000 - 100)
    assert img[0x200000 : 0x200000 + len(pack)] == pack
    assert img[0x400000:] == wad
    full = (tmp_path / "full16.img").read_bytes()
    assert len(full) == 16 << 20 and full[:0x100000] == b"\xff" * 0x100000
    assert full[0x100000 : 0x100000 + len(img)] == img


@pytest.mark.parametrize("bad", ["pack", "wad_magic", "wad_crc", "program"])
def test_mkimage_rejects(tmp_path, bad):
    prog, pack, wad = b"\x13" * 100, b"MRGPAK01", _wad_region(b"\x02" * 300)
    if bad == "pack":
        pack = b"NOTAPACK"
    elif bad == "wad_magic":
        wad = b"X" + wad[1:]
    elif bad == "wad_crc":
        wad = wad[:-1] + b"\x03"
    else:
        prog = b"\x00" * (0x200000 + 1)
    with pytest.raises(AssertionError):
        _run_mkimage(tmp_path, prog, pack, wad)


def _verilate(tmp_path, top, sources, cpp, out, extra=()):
    if not shutil.which("verilator"):
        pytest.skip("verilator not installed")
    mdir = tmp_path / f"obj_{top}"
    cmd = [
        "verilator",
        "--cc",
        "--exe",
        "--build",
        "-O2",
        "-j",
        str(os.cpu_count() or 2),
        "-Wno-fatal",
        "-Wno-lint",
        "-Wno-style",
        "--top-module",
        top,
        *extra,
        "--Mdir",
        str(mdir),
        "-o",
        out,
        *map(str, sources),
        str(cpp),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    return mdir / out


def test_flash_line_cache_stress(tmp_path):
    exe = _verilate(
        tmp_path,
        "doom_flash_rd",
        [RTL / "doom_flash_rd.v"],
        SIM / "flash_rd_tb.cpp",
        "flash_rd_tb",
        ["-GLINES_LOG2=8"],
    )
    r = subprocess.run(
        [str(exe), "+iters=40000"], capture_output=True, text=True, timeout=600
    )
    assert r.returncode == 0 and " 0 errors" in r.stdout, r.stdout[-2000:]


def test_soc_selftest(tmp_path):
    exe = _verilate(
        tmp_path,
        "doom_top",
        [RTL / f for f in RTL_FILES],
        SIM / "sim_main.cpp",
        "doom_sim",
        ["-DDOOM_FB_INIT"],
    )
    # A 16 MB flash: the test program at 0x100000 (image offset 0) and a small
    # MRGWAD01 region (64 KB) at 0x500000; nothing below 0x100000.
    flash = bytearray(b"\xff" * (16 << 20))
    prog = (SIM / "test" / "test.bin").read_bytes()
    flash[0x100000 : 0x100000 + len(prog)] = prog
    # WAD byte i = (i * 7 + (i >> 8)) & 0xFF: the pattern test.c checks.
    wad = _wad_region(bytes((i * 7 + (i >> 8)) & 0xFF for i in range(0x10000)))
    flash[0x500000 : 0x500000 + len(wad)] = wad
    img = tmp_path / "flash.img"
    img.write_bytes(flash)
    r = subprocess.run(
        [str(exe), f"+flash={img}", "selftest"],
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert "SELFTEST PASSED" in r.stdout, r.stdout[-4000:] + r.stderr[-2000:]


def test_synth(tmp_path):
    mrg = pytest.importorskip("manhattan_reasoning_gym")
    # mrg.build.synth takes one file, so synthesize the RTL concatenated.
    bundle = tmp_path / "doom_top.v"
    bundle.write_text("\n".join((RTL / f).read_text() for f in RTL_FILES))
    try:
        rep = mrg.build.synth(bundle, top="doom_top")
    except mrg.build.SandboxUnavailableError as exc:
        pytest.skip(str(exc))
    assert rep.ok
    # The 64000-byte framebuffer, the CPU RAM and the line cache are block RAM.
    assert rep.synth_cells.get("DP16KD", 0) >= 150


def _client(monkeypatch, argv):
    """client_sdk.py with a board that is not the doom design (main fails at
    once) and a recorded release()."""
    pytest.importorskip("manhattan_reasoning_gym")
    spec = importlib.util.spec_from_file_location("doom_client", HERE / "client_sdk.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    released = []
    monkeypatch.setattr(mod.app, "read", lambda addr, count=1: 0)
    monkeypatch.setattr(mod.app, "release", lambda: released.append(1) or "job-1")
    monkeypatch.setattr(sys, "argv", argv)
    return mod, released


def test_client_releases_board_on_error(monkeypatch, capsys):
    mod, released = _client(monkeypatch, ["mrg", "run", "client_sdk.py"])
    with pytest.raises(AssertionError, match="not the doom design"):
        mod.main()
    assert released == [1]
    assert "board released" in capsys.readouterr().out


def test_client_release_failure_keeps_original_error(monkeypatch, capsys):
    mod, _ = _client(monkeypatch, ["mrg", "run", "client_sdk.py"])

    def boom():
        raise ConnectionError("service unreachable")

    monkeypatch.setattr(mod.app, "release", boom)
    with pytest.raises(AssertionError):
        mod.main()
    assert "run `mrg reset`" in capsys.readouterr().out


def test_client_keeps_board_for_live_view(monkeypatch, capsys):
    mod, released = _client(monkeypatch, ["mrg", "run", "client_sdk.py", "--view"])
    with pytest.raises(AssertionError):
        mod.main()
    assert released == []
    assert "run `mrg reset` when you are done" in capsys.readouterr().out


def test_client_releases_board_after_a_good_run(monkeypatch, capsys):
    mod, released = _client(monkeypatch, ["mrg", "run", "client_sdk.py"])
    monkeypatch.setattr(mod, "play", lambda: None)
    mod.main()
    assert released == [1]
    assert "board released (reset job job-1)" in capsys.readouterr().out
