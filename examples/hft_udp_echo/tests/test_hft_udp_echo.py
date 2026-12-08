"""Tests for the hft_udp_echo example, no hardware.

- The reference model and checker in pure Python (always run).
- design.v + the fetched eth_udp_echo core in Verilator, driven over
  Wishbone by the same client_sdk.py that `mrg run` runs on a board. Skips
  when verilator isn't installed or the core can't be fetched.
- A local synth report, like verilog_hello (skips without the toolchain or
  Docker).
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_HERE))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"hft_udp_echo_{name}", _HERE / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Plain imports (unique names), so these are the same module objects that
# client_sdk.py and udp_echo_sim.py import.
import udp_echo_core as core_mod  # noqa: E402
import udp_frames as frames_mod  # noqa: E402

# --- reference model / checker (pure Python) --------------------------------


def _ideal_capture(frames, latency=2, first_in=5):
    """What a perfect core would emit, as captured beats with timestamps."""
    out, t = [], first_in
    for f in frames:
        data, abort = frames_mod.expected(f)
        echo = frames_mod.Frame(f.name, data, tuser=abort, gap=f.gap)
        for i, (d, k, last, user, _) in enumerate(frames_mod.to_beats(echo)):
            out.append((d, k, last, user, t + latency + i))
        t += f.beats + f.gap
    return out


def test_match_rule():
    f = frames_mod
    assert f.should_echo(f.udp_frame(18))
    assert f.should_echo(f.udp_frame(18, flags_frag=0))  # no DF
    assert not f.should_echo(f.udp_frame(18, dst_port=1235))
    assert not f.should_echo(f.udp_frame(18, dst_ip=bytes([192, 168, 1, 129])))
    assert not f.should_echo(f.udp_frame(18, flags_frag=0x2000))  # MF
    assert not f.should_echo(f.tcp_frame(10))


def test_frame_sizes():
    frames = frames_mod.bench_frames()
    sizes = [len(f.data) for f in frames]
    assert min(sizes) == frames_mod.MIN_FRAME
    assert max(sizes) == frames_mod.MAX_FRAME
    assert frames_mod.Frame("x", bytes(1514)).beats == 190


def test_checker_accepts_ideal_output():
    frames = frames_mod.bench_frames()
    results = frames_mod.check(frames, _ideal_capture(frames), first_in=5)
    assert all(not r.errors for r in results)
    assert {r.latency for r in results} == {2}
    assert [r.got_echo for r in results] == [r.expect_echo for r in results]


@pytest.mark.parametrize("fault", ["byte", "tuser", "bubble", "latency"])
def test_checker_catches_faults(fault):
    frames = frames_mod.bench_frames()
    cap = _ideal_capture(frames, latency=3 if fault == "latency" else 2)
    i = frames[0].beats + 3  # inside good_256
    d, k, last, user, ts = cap[i]
    if fault == "byte":
        cap[i] = (d ^ 0x100, k, last, user, ts)
    elif fault == "tuser":
        j = frames[0].beats + frames[1].beats - 1  # good_256's last beat
        d, k, last, user, ts = cap[j]
        cap[j] = (d, k, last, True, ts)
    elif fault == "bubble":
        cap[i] = (d, k, last, user, ts + 1)
    results = frames_mod.check(frames, cap, first_in=5)
    if fault == "latency":
        assert {r.latency for r in results} == {3}
    else:
        assert results[1].errors and not results[0].errors


# --- Verilator: the whole client flow over Wishbone ----------------------------


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    simmod = _load("udp_echo_sim")
    try:
        binary = simmod.build(tmp_path_factory.mktemp("hft_udp_echo_sim"))
    except (simmod.SimUnavailable, core_mod.CoreUnavailable) as exc:
        pytest.skip(str(exc))
    return simmod, binary


def test_client_passes_in_sim(sim, capsys):
    simmod, binary = sim
    client = simmod.load_client(simmod.SimApp(binary))
    client.main()
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "PASS"
    assert (
        "latency (hardware counters): min 2 max 2 avg 2.00 cycles over 19 frames"
        in out
    )
    assert "full rate: underruns 0, input bubbles 0, output bubbles 0" in out
    assert "frames in/out 19/19: 12 echoed, 7 aborted" in out


def test_registers_and_window(sim):
    simmod, binary = sim
    client = simmod.load_client(simmod.SimApp(binary))
    R = client.Regs
    with client.app as app:
        assert app.read(R.ID) == client.ID_VALUE
        assert app.read(R.DEPTH) == 1024
        assert app.read(R.CTRL) == 0  # idle, not done
        app.write(R.N_BEATS, 5000)
        assert app.read(R.N_BEATS) == 1024  # clamped to the buffer
        app.write(R.PAGE, 0x1F)
        assert app.read(R.PAGE) == 0x1F
        app.write(R.PAGE, 7)  # input buffer, page 7
        words = [0x01234567, 0x89ABCDEF, 0x2FF, 0xBEEF]
        app.write(R.WINDOW + 4 * 4 * 63, words)  # last beat of the page
        assert app.read(R.WINDOW + 4 * 4 * 63, count=4) == words
        app.write(R.PAGE, 6)
        assert app.read(R.WINDOW + 4 * 4 * 63, count=4) != words


def test_reruns_are_independent(sim):
    """A second run (different frames) resets every counter and pointer."""
    simmod, binary = sim
    client = simmod.load_client(simmod.SimApp(binary))
    f = frames_mod
    with client.app:
        assert client.bench(f.bench_frames())
        small = [f.Frame("a", f.udp_frame(18)), f.Frame("b", f.tcp_frame(10), gap=40),
                 f.Frame("c", f.udp_frame(100, seed=7), tuser=True)]
        assert client.bench(small)
        assert client.counters()["FRAMES_OUT"] == 3


def test_full_buffer_back_to_back(sim):
    """1024 beats with no gaps: as many maximum-size frames as fit, then
    minimum-size frames up to the last beat."""
    simmod, binary = sim
    client = simmod.load_client(simmod.SimApp(binary))
    f = frames_mod
    big = f.max_udp_payload()
    frames = [f.Frame(f"max{i}", f.udp_frame(big, seed=i)) for i in range(5)]
    left = 1024 - sum(x.beats for x in frames)
    frames += [
        f.Frame(f"min{i}", f.udp_frame(18, seed=50 + i)) for i in range(left // 8 - 1)
    ]
    tail_bytes = 8 * (8 + left % 8)  # one more frame takes the rest exactly
    frames.append(f.Frame("tail", f.udp_frame(tail_bytes - 42)))  # 42 = Eth+IP+UDP
    assert sum(x.beats for x in frames) == 1024
    with client.app:
        assert client.bench(frames)
        c = client.counters()
        assert c["UNDERRUNS"] == 0 and c["OUT_BUBBLES"] == 0
        assert c["BEATS_OUT"] == 1024


# --- local synth report ------------------------------------------------------------


def test_synth_infers_block_ram(tmp_path):
    mrg = pytest.importorskip("manhattan_reasoning_gym")
    try:
        core = core_mod.ensure(quiet=True)
        # mrg.build.synth takes one file (mrg run bundles the core by itself),
        # so synthesize the wrapper and the core concatenated.
        single = tmp_path / "design.v"
        single.write_text(
            (_HERE / "design.v").read_text() + "\n" + Path(core).read_text()
        )
        rep = mrg.build.synth(single)
    except (mrg.build.SandboxUnavailableError, core_mod.CoreUnavailable) as exc:
        pytest.skip(str(exc))
    assert rep.ok and rep.scope == "core"
    assert rep.synth_cells.get("DP16KD", 0) >= 8
