"""Local-build usability: pull progress, emulation note, output folder, part.

No Docker is run: subprocess is faked.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys

import pytest
from fake_containers import Containers

from manhattan_reasoning_gym import (
    _app,
    _cli,
    _docker,
    _local_bitstream,
    _local_build,
    _progress,
)
from manhattan_reasoning_gym._report import FPGA_PART, BuildReport

IMAGE = "ghcr.io/manhattanreasoning/mrg-sandbox:latest"

UP_TO_DATE = [
    "latest: Pulling from manhattanreasoning/mrg-sandbox\n",
    "Digest: sha256:63d944155353\n",
    f"Status: Image is up to date for {IMAGE}\n",
    f"{IMAGE}\n",
]
DOWNLOADING = [
    "latest: Pulling from manhattanreasoning/mrg-sandbox\n",
    "2f990bb0b794: Pulling fs layer\n",
    "0368e22f8728: Pulling fs layer\n",
    "2f990bb0b794: Download complete\n",
    "2f990bb0b794: Pull complete\n",
    "0368e22f8728: Pull complete\n",
    "Digest: sha256:63d944155353\n",
    f"Status: Downloaded newer image for {IMAGE}\n",
]


@pytest.fixture(autouse=True)
def _cloud_platform(monkeypatch):
    """Pin the platform; tests of the native default unset it."""
    monkeypatch.setenv("MRG_BUILD_PLATFORM", "linux/amd64")


class _FakePopen:
    def __init__(self, lines, rc=0):
        self.stdout = iter(lines)
        self._rc = rc

    def wait(self):
        return self._rc

    def kill(self):
        pass


def _fake_popen(monkeypatch, lines, rc=0):
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        return _FakePopen(lines, rc)

    monkeypatch.setattr(_docker.subprocess, "Popen", popen)
    return seen


def _fake_run(monkeypatch, answers):
    """subprocess.run answering by command prefix (tuple -> (rc, stdout))."""
    seen = []

    def run(cmd, capture_output=True, text=True, timeout=None):
        seen.append(cmd)
        for prefix, (rc, out) in answers.items():
            if tuple(cmd[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(cmd, rc, out, "")
        raise AssertionError(cmd)

    monkeypatch.setattr(_docker.subprocess, "run", run)
    return seen


# -- pull progress ---------------------------------------------------------------


def test_a_current_image_pulls_silently(monkeypatch):
    seen = _fake_popen(monkeypatch, UP_TO_DATE)
    monkeypatch.setattr(
        _docker, "download_size", lambda *a: pytest.fail("no size lookup")
    )
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, platform="linux/amd64", stream=out)
    assert proc.returncode == 0
    assert out.getvalue() == ""
    assert seen == [["docker", "pull", "--platform", "linux/amd64", IMAGE]]


def test_a_download_names_the_image_and_its_size(monkeypatch):
    _fake_popen(monkeypatch, DOWNLOADING)
    sizes = []
    monkeypatch.setattr(
        _docker, "download_size",
        lambda image, arch: sizes.append((image, arch)) or 1_655_770_062,
    )
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, platform="linux/amd64", stream=out)
    text = out.getvalue()
    assert proc.returncode == 0
    assert sizes == [(IMAGE, "amd64")]
    assert f"pulling the build image {IMAGE} (~1.7 GB compressed)" in text
    assert "pulled" in text.splitlines()[-1]
    assert "\r" not in text  # not a TTY: no live line


def test_a_failed_pull_returns_its_output(monkeypatch):
    _fake_popen(monkeypatch, ["Error response from daemon: denied\n"], rc=1)
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, stream=out)
    assert proc.returncode == 1 and "denied" in proc.stdout
    assert out.getvalue() == ""


def test_the_live_pull_line_counts_layers():
    out = io.StringIO()
    bar = _progress.PullProgress(IMAGE, None, stream=out)
    bar.color = True
    bar.update(3, 11)
    bar.finish()
    text = out.getvalue()
    assert "3/11 layers" in text and "\r" in text
    assert "compressed)" not in text  # size unknown: not guessed


def test_download_size_follows_the_index_to_the_platform_manifest(monkeypatch):
    index = {"manifests": [
        {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
    ]}
    amd = {"layers": [{"size": 1_000}, {"size": 2_000}]}
    seen = _fake_run(monkeypatch, {
        ("docker", "manifest", "inspect", "reg:5000/a/b:tag"): (0, json.dumps(index)),
        ("docker", "manifest", "inspect", "reg:5000/a/b@sha256:amd"): (
            0, json.dumps(amd),
        ),
    })
    assert _docker.download_size("reg:5000/a/b:tag", "amd64") == 3_000
    assert len(seen) == 2


def test_download_size_is_none_when_the_registry_says_nothing(monkeypatch):
    _fake_run(monkeypatch, {("docker", "manifest"): (1, "")})
    assert _docker.download_size(IMAGE, "amd64") is None


# -- emulation -------------------------------------------------------------------


@pytest.mark.parametrize("server_arch", ["arm64", "aarch64"])
def test_amd64_on_arm_is_emulated(monkeypatch, server_arch):
    _fake_run(monkeypatch, {("docker", "version"): (0, server_arch + "\n")})
    note = _docker.emulation_note("linux/amd64")
    assert "emulation" in note and "slow" in note and "arm64" in note
    assert "\n" not in note


def test_native_or_unknown_is_not_emulated(monkeypatch):
    _fake_run(monkeypatch, {("docker", "version"): (0, "x86_64\n")})
    assert _docker.emulation_note("linux/amd64") is None
    _fake_run(monkeypatch, {("docker", "version"): (1, "")})
    assert _docker.emulation_note("linux/amd64") is None


def test_image_present_for_the_build_platform(monkeypatch):
    plat = ("docker", "image", "inspect", "--format", "{{.Architecture}}",
            "--platform", "linux/amd64")
    # containerd store: the platform-specific answer decides.
    _fake_run(monkeypatch, {plat: (0, "amd64\n"),
                            ("docker", "image", "inspect"): (0, "\n")})
    assert _docker.image_present(IMAGE, "linux/amd64")
    # Only an arm64 copy here: not present for amd64.
    _fake_run(monkeypatch, {plat: (1, ""),
                            ("docker", "image", "inspect"): (0, "arm64\n")})
    assert not _docker.image_present(IMAGE, "linux/amd64")
    # Older Docker without --platform: the classic store's one architecture.
    _fake_run(monkeypatch, {plat: (1, "unknown flag"),
                            ("docker", "image", "inspect"): (0, "amd64\n")})
    assert _docker.image_present(IMAGE, "linux/amd64")


@pytest.mark.parametrize("daemon,expected", [
    ("arm64\n", "linux/arm64"), ("aarch64\n", "linux/arm64"),
    ("amd64\n", "linux/amd64"), ("x86_64\n", "linux/amd64"),
])
def test_the_default_platform_is_native(monkeypatch, daemon, expected):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _fake_run(monkeypatch, {("docker", "version"): (0, daemon)})
    assert _docker.build_platform() == expected
    # Native: no emulation note.
    assert _docker.emulation_note(_docker.build_platform()) is None


def test_without_docker_the_machine_decides(monkeypatch):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _fake_run(monkeypatch, {("docker", "version"): (1, "")})
    monkeypatch.setattr(_docker._platform, "machine", lambda: "arm64")
    assert _docker.build_platform() == "linux/arm64"
    monkeypatch.setattr(_docker._platform, "machine", lambda: "riscv64")
    assert _docker.build_platform() == "linux/amd64"


def test_the_platform_can_be_overridden(monkeypatch):
    monkeypatch.setenv("MRG_BUILD_PLATFORM", "arm64")
    assert _docker.build_platform() == "linux/arm64"
    assert _docker.build_platform("linux/amd64") == "linux/amd64"
    assert _docker.build_platform("x86_64") == "linux/amd64"


def test_the_note_shows_only_for_a_foreign_platform(monkeypatch):
    _fake_run(monkeypatch, {("docker", "version"): (0, "arm64\n")})
    assert "amd64" in _docker.emulation_note("linux/amd64")
    assert _docker.emulation_note("linux/arm64") is None


def test_the_platform_label_says_whether_it_matches_the_cloud():
    assert "same as the cloud" in _docker.platform_label("linux/amd64")
    label = _docker.platform_label("linux/arm64")
    assert "linux/arm64" in label and "can differ" in label


def test_synth_and_bitstream_builds_run_the_same_platform(monkeypatch, tmp_path):
    monkeypatch.setenv("MRG_BUILD_PLATFORM", "linux/arm64")
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    runs = []

    def start(c):
        (c.output / "design.bit").write_bytes(b"bit")
        return 0, "", ""

    containers = Containers(start)

    def run(cmd, capture_output=True, text=False, **kw):
        runs.append(cmd)
        if (answer := containers.handle(cmd, text=text, **kw)) is not None:
            return answer
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"mode": "pnr", "ok": True, "scope": "soc"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(_local_build, "_have_local_toolchain", lambda: False)
    monkeypatch.setattr(_local_build.shutil, "which", lambda _: "/usr/bin/docker")
    prepared = []
    monkeypatch.setattr(
        _local_build, "_prepare_image",
        lambda image, platform, line: prepared.append(platform),
    )
    monkeypatch.setattr(
        _docker, "image_present", lambda image, platform=None: True
    )
    monkeypatch.setattr(_local_bitstream.subprocess, "run", run)
    rep = _local_build.pnr(design)
    _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="sha:x")
    docker_runs = [
        c for c in runs if c[:2] in (["docker", "run"], ["docker", "create"])
    ]
    platforms = [c[c.index("--platform") + 1] for c in docker_runs]
    assert platforms == ["linux/arm64", "linux/arm64"]
    assert prepared == ["linux/arm64"]
    assert rep.platform == "linux/arm64"
    assert json.loads(rep.to_json())["platform"] == "linux/arm64"
    # An explicit argument wins over the environment.
    _local_build.synth(design, platform="linux/amd64")
    last = [c for c in runs if c[:2] == ["docker", "run"]][-1]
    assert last[last.index("--platform") + 1] == "linux/amd64"


def test_the_bitstream_summary_names_the_platform():
    log = "Info: Max frequency for clock 'clk': 99.00 MHz (PASS at 50.00 MHz)\n"
    summary = _local_bitstream.summarize_build(log, platform="linux/arm64")
    assert "  platform: linux/arm64 (the cloud builds linux/amd64" in summary


def test_platform_flags(monkeypatch):
    for argv, cmd in (
        (["synth", "d.py", "--platform", "linux/amd64"], "cmd_synth"),
        (["pnr", "d.py", "--platform", "linux/amd64"], "cmd_pnr"),
        (["run", "app.py", "--local", "--platform", "linux/amd64"], "cmd_run"),
    ):
        captured = {}
        monkeypatch.setattr(_cli, cmd, lambda args: captured.update(a=args))
        monkeypatch.setattr(sys, "argv", ["mrg", *argv])
        _cli.main()
        assert captured["a"].build_platform == "linux/amd64"
    captured = {}
    monkeypatch.setattr(_cli, "cmd_synth", lambda args: captured.update(a=args))
    monkeypatch.setattr(sys, "argv", ["mrg", "synth", "d.py"])
    _cli.main()
    assert captured["a"].build_platform is None


# -- mrg synth / pnr in Docker ---------------------------------------------------


@pytest.mark.parametrize("present", [True, False])
def test_synth_pulls_only_a_missing_image_and_notes_on_stderr(
    monkeypatch, capsys, present
):
    pulls = []
    asked = []
    monkeypatch.setattr(
        _docker, "image_present",
        lambda image, platform: asked.append(platform) or present,
    )
    monkeypatch.setattr(
        _docker, "pull_image",
        lambda image, **kw: pulls.append((image, kw)),
    )
    monkeypatch.delenv("MRG_SANDBOX_IMAGE", raising=False)
    _local_build._prepare_image(IMAGE, "linux/amd64", "linux/amd64 will be slow")
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is the JSON report's
    assert "linux/amd64 will be slow" in captured.err
    assert asked == ["linux/amd64"]
    if present:
        assert pulls == []
    else:
        assert pulls == [(IMAGE, {"platform": "linux/amd64", "stream": sys.stderr})]


# -- output folder ---------------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    a = _app.App("my design/v2", design=str(design), api_key="k", local=True)
    yield a
    _app._registry.remove(a)


def test_the_default_output_folder_is_build_slash_app_name(
    monkeypatch, tmp_path, app
):
    monkeypatch.delenv("MRG_BUILD_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert app.local_build_dir() == (tmp_path / "build" / "my_design_v2").resolve()


def test_the_output_folder_can_be_overridden(monkeypatch, tmp_path, app):
    monkeypatch.setenv("MRG_BUILD_DIR", str(tmp_path / "env"))
    assert app.local_build_dir() == (tmp_path / "env").resolve()
    app.build_dir = tmp_path / "arg"
    assert app.local_build_dir() == (tmp_path / "arg").resolve()


def test_a_local_build_writes_there_and_prints_the_paths(
    monkeypatch, tmp_path, app, capsys
):
    monkeypatch.delenv("MRG_BUILD_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    used = {}

    def build(design, *, out_dir, **kw):
        used["out_dir"] = out_dir
        seen.append(("build", kw["platform"]))
        out_dir.mkdir(parents=True)
        bit = out_dir / "design.bit"
        bit.write_bytes(b"bit")
        return _local_bitstream.LocalBitstream(bit, {}, "")

    monkeypatch.setenv("MRG_BUILD_PLATFORM", "linux/riscv64")
    seen = []
    monkeypatch.setattr(
        _docker, "resolve_build_platform",
        lambda image, override: seen.append(("note", override)) or (
            "linux/riscv64", "EMULATED"
        ),
    )
    monkeypatch.setattr(
        _local_bitstream, "resolve_image",
        lambda platform: seen.append(("resolve", platform)) or "sha256:img",
    )
    monkeypatch.setattr(
        _local_bitstream, "identity_placeholder",
        lambda image, platform: seen.append(("probe", platform)) or [0],
    )
    monkeypatch.setattr(_local_bitstream, "build_bitstream", build)
    monkeypatch.setattr(
        _app._client, "reserve_local_build",
        lambda *a, **k: {"job_id": "job-1", "slot_id": None},
    )
    monkeypatch.setattr(_app._client, "upload_bitstream", lambda *a, **k: None)
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id, **kw: None)

    app._program()

    out_dir = tmp_path / "build" / "my_design_v2"
    assert used["out_dir"] == out_dir.resolve()
    assert seen == [("note", None)] + [
        (step, "linux/riscv64") for step in ("resolve", "probe", "build")
    ]
    text = capsys.readouterr().out
    assert "EMULATED" in text
    assert f"bitstream: {out_dir.resolve() / 'design.bit'}" in text
    assert f"build output (manifest, build.log, litex.log): {out_dir.resolve()}" in text


def test_a_rebuild_clears_the_previous_outputs_only(tmp_path):
    for name in ("design.bit", "design.slot3.bit", "manifest.slot3.json",
                 "result.json", "litex.log", "identity_3.hex", "notes.txt"):
        (tmp_path / name).write_text("old")
    _local_bitstream.clear_outputs(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.txt"]


def test_run_build_dir_flag(monkeypatch):
    monkeypatch.setattr(_cli, "cmd_run", lambda args: captured.update(a=args))
    captured = {}
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--local",
                                      "--build-dir", "out/here"])
    _cli.main()
    assert captured["a"].build_dir == "out/here"


def test_cmd_run_applies_build_dir(monkeypatch):
    class _FakeApp:
        top = None
        local = False
        build_dir = None
        build_timeout = None
        api_url = "https://api.example"
        api_key = "k"
        _entrypoint = staticmethod(lambda: None)

        def _program(self):
            pass

    fake = _FakeApp()
    monkeypatch.setattr(
        _cli, "_load_user_module", lambda path: _app._registry.append(fake)
    )
    args = argparse.Namespace(
        file="app.py", fpga_id=None, session=None, sys_clk_freq=None,
        timing_target_mhz=None, top=None, api_url=None, api_key=None,
        no_program=False, transport=None, local=True, build_dir="out/here",
        build_timeout=600,
    )
    try:
        _cli.cmd_run(args)
    finally:
        _app._registry.remove(fake)
    assert fake.build_dir == "out/here" and fake.build_timeout == 600


# -- FPGA part -------------------------------------------------------------------


def test_the_part_is_the_speed_grade_8_5g_device():
    assert FPGA_PART == "LFE5UM5G-85F-8BG381"
    from manhattan_reasoning_gym import build

    assert build.FPGA_SPEED_GRADE == 8
    assert "speed grade 8" in build.FPGA_PART_DESCRIPTION


def test_soc_reports_name_the_part_and_core_reports_do_not():
    soc = BuildReport.from_dict({"mode": "pnr", "ok": True, "scope": "soc"})
    assert soc.part == FPGA_PART and json.loads(soc.to_json())["part"] == FPGA_PART
    core = BuildReport.from_dict({"mode": "synth", "ok": True})
    assert core.part is None
    told = BuildReport.from_dict(
        {"mode": "pnr", "ok": True, "scope": "soc", "part": "OTHER"}
    )
    assert told.part == "OTHER"


def test_the_bitstream_summary_names_the_part():
    log = "Info: Max frequency for clock 'clk': 99.00 MHz (PASS at 50.00 MHz)\n"
    summary = _local_bitstream.summarize_build(log)
    assert "target: Lattice ECP5-5G LFE5UM5G-85F, speed grade 8" in summary


# -- gateware timeout ------------------------------------------------------------


def _timeout_docker(monkeypatch, tmp_path, *, fail=False):
    runs = []

    def start(c):
        if fail:
            return (
                1, "",
                "Build failed at build_gateware: build_gateware timed out "
                "after 1800 seconds.",
            )
        (c.output / "design.bit").write_bytes(b"bit")
        return 0, "", ""

    containers = Containers(start)

    def run(cmd, capture_output=True, text=False, **kw):
        runs.append(cmd)
        if (answer := containers.handle(cmd, text=text, **kw)) is not None:
            return answer
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(_local_bitstream.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(_local_bitstream.subprocess, "run", run)
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    return design, runs


def _env(runs):
    """``-e`` values of the last ``docker create``."""
    cmd = [c for c in runs if c[:2] == ["docker", "create"]][-1]
    return [cmd[i + 1] for i, part in enumerate(cmd) if part == "-e"]


def test_no_gateware_limit_unless_one_is_set(monkeypatch, tmp_path):
    """Unset, the image would apply the cloud's 1800 s and 0 would time out at
    once, so "no limit" is the largest value its subprocess.run accepts."""
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    no_limit = _local_bitstream.NO_BUILD_TIMEOUT
    assert no_limit == (2**31 - 1) // 1000
    for unset in (None, 0):
        _local_bitstream.build_bitstream(
            design, out_dir=tmp_path / "o", image="sha:x", build_timeout=unset
        )
        assert f"BUILD_TIMEOUT_SECONDS={no_limit}" in _env(runs)
    _local_bitstream.build_bitstream(
        design, out_dir=tmp_path / "o", image="sha:x", build_timeout=5400
    )
    assert "BUILD_TIMEOUT_SECONDS=5400" in _env(runs)
    # Beyond what the image accepts: capped rather than crashing it.
    _local_bitstream.build_bitstream(
        design, out_dir=tmp_path / "o", image="sha:x", build_timeout=10**9
    )
    assert f"BUILD_TIMEOUT_SECONDS={no_limit}" in _env(runs)
    with pytest.raises(ValueError):
        _local_bitstream.build_bitstream(
            design, out_dir=tmp_path / "o", image="sha:x", build_timeout=-1
        )


def test_a_timed_out_build_names_the_option(monkeypatch, tmp_path):
    design, _ = _timeout_docker(monkeypatch, tmp_path, fail=True)
    with pytest.raises(_local_bitstream.LocalBuildError) as exc:
        _local_bitstream.build_bitstream(
            design, out_dir=tmp_path / "o", image="sha:x", build_timeout=1800
        )
    msg = str(exc.value)
    assert "1800s limit" in msg
    assert "build_timeout" in msg and "--build-timeout" in msg
    assert "MRG_BUILD_TIMEOUT" in msg


def test_other_failures_do_not_mention_the_timeout(monkeypatch, tmp_path):
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    monkeypatch.setattr(
        _local_bitstream.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "yosys error"),
    )
    with pytest.raises(_local_bitstream.LocalBuildError) as exc:
        _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="x")
    assert "build_timeout" not in str(exc.value)


def test_app_build_timeout_from_arg_env_and_cli(monkeypatch, tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    monkeypatch.setenv("MRG_BUILD_TIMEOUT", "3600")
    a = _app.App("t", design=str(design), api_key="k")
    b = _app.App("t", design=str(design), api_key="k", build_timeout=900)
    monkeypatch.delenv("MRG_BUILD_TIMEOUT")
    c = _app.App("t", design=str(design), api_key="k")
    try:
        assert (a.build_timeout, b.build_timeout, c.build_timeout) == (3600, 900, None)
        seen = {}
        monkeypatch.setattr(
            _local_bitstream, "build_bitstream",
            lambda *a, **kw: seen.update(kw) or _local_bitstream.LocalBitstream(
                tmp_path / "design.bit", {}, ""
            ),
        )
        b._local_build(tmp_path / "o", "sha:x", None)
        assert seen["build_timeout"] == 900
    finally:
        for app in (a, b, c):
            _app._registry.remove(app)

    captured = {}
    monkeypatch.setattr(_cli, "cmd_run", lambda args: captured.update(a=args))
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--local",
                                      "--build-timeout", "5400"])
    _cli.main()
    assert captured["a"].build_timeout == 5400


# -- Ctrl-C while waiting for a cloud build --------------------------------------


@pytest.fixture
def cloud_app(monkeypatch):
    a = _app.App("demo", design="d.py", api_key="k")
    monkeypatch.setattr(_app._client, "submit", lambda *a, **k: "build-job-123")
    yield a
    _app._registry.remove(a)


def test_ctrl_c_cancels_the_build_and_says_so(monkeypatch, cloud_app, capsys):
    import signal

    seen = {}

    def cancel(job_id, api_key, api_url):
        # A second Ctrl-C can't cut the cancel request short.
        seen["sigint"] = signal.getsignal(signal.SIGINT)
        seen["job"] = job_id

    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(
        _app._client, "poll_job",
        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    monkeypatch.setattr(_app._client, "cancel_job", cancel)
    with pytest.raises(KeyboardInterrupt):
        cloud_app._program()
    assert seen == {"sigint": signal.SIG_IGN, "job": "build-job-123"}
    assert signal.getsignal(signal.SIGINT) is before
    assert "cancelled job build-jo on the server" in capsys.readouterr().err


def test_a_failed_cancel_says_how_to_clean_up(
    monkeypatch, cloud_app, capsys
):
    monkeypatch.setattr(
        _app._client, "poll_job",
        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    def cancel(*a):
        raise ConnectionError("offline")

    monkeypatch.setattr(_app._client, "cancel_job", cancel)
    with pytest.raises(KeyboardInterrupt):
        cloud_app._program()
    err = capsys.readouterr().err
    assert "could not cancel job build-jo (offline)" in err
    assert "'mrg status'" in err and "mrg reset --session ID" in err


def test_a_poll_timeout_leaves_the_build_running(monkeypatch, cloud_app):
    """poll_job's TimeoutError says the build was NOT cancelled; keep it so."""
    monkeypatch.setattr(
        _app._client, "poll_job",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("NOT been cancelled")),
    )
    monkeypatch.setattr(
        _app._client, "cancel_job", lambda *a: pytest.fail("must not cancel")
    )
    with pytest.raises(TimeoutError):
        cloud_app._program()


def test_in_process_reports_this_machine_without_docker(monkeypatch):
    import types

    fake = types.ModuleType("mrg_build")

    class _Rep:
        def to_dict(self):
            return {"mode": "synth", "ok": True}

    fake.build = lambda **kw: _Rep()
    monkeypatch.setitem(sys.modules, "mrg_build", fake)
    monkeypatch.setattr(
        _docker, "daemon_arch", lambda: pytest.fail("no docker in the image")
    )
    monkeypatch.setattr(_docker._platform, "machine", lambda: "aarch64")
    assert _local_build.synth("d.py").platform == "linux/arm64"


# -- a missing platform variant --------------------------------------------------


def _variants(monkeypatch, *, local=(), remote=None, daemon="arm64"):
    """Fake what Docker knows: variants here, the registry's, the daemon arch."""
    monkeypatch.setattr(
        _docker, "image_present",
        lambda image, platform=None: platform in local,
    )
    monkeypatch.setattr(
        _docker, "_registry_platforms",
        lambda image: None if remote is None else set(remote),
    )
    monkeypatch.setattr(_docker, "daemon_arch", lambda: daemon)


def test_a_variant_only_in_the_registry_is_kept_and_pulled(monkeypatch):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _variants(monkeypatch, local=("linux/amd64",),
              remote=("linux/amd64", "linux/arm64"))
    assert _docker.resolve_build_platform(IMAGE) == ("linux/arm64", None)
    # ...and the pull asks for that platform (mrg synth/pnr; mrg run --local
    # pulls its platform on every run).
    pulls = []
    monkeypatch.setattr(
        _docker, "pull_image", lambda image, **kw: pulls.append(kw["platform"])
    )
    _local_build._prepare_image(IMAGE, "linux/arm64")
    assert pulls == ["linux/arm64"]


def test_the_native_default_falls_back_to_a_variant_the_image_has(monkeypatch):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    custom = "ghcr.io/me/amd64-only:1"
    _variants(monkeypatch, local=("linux/amd64",), remote=("linux/amd64",))
    platform, line = _docker.resolve_build_platform(custom)
    assert platform == "linux/amd64"
    assert line.count("\n") == 0
    assert f"{custom} has no linux/arm64 variant" in line
    assert "building linux/amd64 instead" in line
    assert "under emulation" in line  # the emulation note, on the same line


def test_a_local_only_image_falls_back_too(monkeypatch):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _variants(monkeypatch, local=("linux/amd64",))
    monkeypatch.setattr(
        _docker, "_registry_platforms", lambda image: pytest.fail("not a registry")
    )
    assert _docker.resolve_build_platform("mrg-local-build:latest")[0] == "linux/amd64"


@pytest.mark.parametrize("how", ["env", "arg"])
def test_an_explicit_platform_the_image_lacks_is_an_error(monkeypatch, how):
    _variants(monkeypatch, local=(), remote=("linux/amd64",), daemon="amd64")
    if how == "env":
        monkeypatch.setenv("MRG_BUILD_PLATFORM", "linux/arm64")
        override = None
    else:
        monkeypatch.delenv("MRG_BUILD_PLATFORM")
        override = "linux/arm64"
    with pytest.raises(_docker.NoPlatformVariantError) as exc:
        _docker.resolve_build_platform(IMAGE, override)
    msg = str(exc.value)
    assert "no linux/arm64 variant" in msg and "provides linux/amd64" in msg
    assert "--platform" in msg


def test_unknown_variants_leave_the_choice_alone(monkeypatch):
    """Offline with no copy here: run as chosen; docker run reports problems."""
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _variants(monkeypatch, local=(), remote=None)
    assert _docker.resolve_build_platform(IMAGE) == ("linux/arm64", None)


def test_a_variant_here_needs_no_registry_check(monkeypatch):
    monkeypatch.delenv("MRG_BUILD_PLATFORM")
    _variants(monkeypatch, local=("linux/arm64",))
    monkeypatch.setattr(
        _docker, "_registry_platforms", lambda image: pytest.fail("no network")
    )
    assert _docker.resolve_build_platform(IMAGE) == ("linux/arm64", None)


def test_registry_platforms_skip_attestations(monkeypatch):
    doc = [
        {"Descriptor": {"platform": {"os": "linux", "architecture": "amd64"}}},
        {"Descriptor": {"platform": {"os": "unknown", "architecture": "unknown"}}},
        {"Descriptor": {"platform": {"os": "linux", "architecture": "arm64",
                                     "variant": "v8"}}},
    ]
    _fake_run(monkeypatch, {("docker", "manifest", "inspect", "--verbose"): (
        0, json.dumps(doc))})
    assert _docker._registry_platforms(IMAGE) == {"linux/amd64", "linux/arm64"}
    single = {"Descriptor": {"platform": {"os": "linux", "architecture": "amd64"}}}
    _fake_run(monkeypatch, {("docker", "manifest", "inspect", "--verbose"): (
        0, json.dumps(single))})
    assert _docker._registry_platforms(IMAGE) == {"linux/amd64"}
    _fake_run(monkeypatch, {("docker", "manifest"): (1, "")})
    assert _docker._registry_platforms(IMAGE) is None


def test_mrg_pnr_reports_a_missing_explicit_variant_cleanly(monkeypatch, capsys):
    monkeypatch.setattr(_local_build, "_have_local_toolchain", lambda: False)
    monkeypatch.setattr(_local_build.shutil, "which", lambda _: "/usr/bin/docker")

    def no_variant(image, override=None):
        raise _docker.NoPlatformVariantError("no linux/arm64 variant; provides x")

    monkeypatch.setattr(_docker, "resolve_build_platform", no_variant)
    monkeypatch.setattr(
        sys, "argv", ["mrg", "pnr", __file__, "--platform", "linux/arm64"]
    )
    with pytest.raises(SystemExit) as exc:
        _cli.main()
    assert "no linux/arm64 variant" in str(exc.value.code)


def test_mrg_run_local_prints_the_fallback_line(monkeypatch, tmp_path, app, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        _docker, "resolve_build_platform",
        lambda image, override: ("linux/amd64", "FALLBACK LINE"),
    )
    monkeypatch.setattr(_local_bitstream, "resolve_image", lambda platform: "sha:x")
    monkeypatch.setattr(
        _local_bitstream, "identity_placeholder",
        lambda image, platform: (_ for _ in ()).throw(RuntimeError("stop")),
    )
    with pytest.raises(RuntimeError, match="stop"):
        app._program()
    assert "[my design/v2] FALLBACK LINE" in capsys.readouterr().out


# -- local limits match (or exceed) the cloud's --------------------------------


def test_the_synth_stages_have_no_limit_either(monkeypatch, tmp_path):
    """The pipeline's own synth-stage default (600 s) is stricter than the
    cloud's 1800 s, so a local build sends "no limit" for those stages too,
    whatever the gateware limit is."""
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    no_limit = _local_bitstream.NO_BUILD_TIMEOUT
    for bt in (None, 5400):
        _local_bitstream.build_bitstream(
            design, out_dir=tmp_path / "o", image="sha:x", build_timeout=bt
        )
        assert f"BUILD_SYNTH_TIMEOUT_SECONDS={no_limit}" in _env(runs)


def test_the_memory_ceiling_defaults_to_the_clouds(monkeypatch, tmp_path):
    monkeypatch.delenv("MRG_BUILD_MAX_MEMORY_MB", raising=False)
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="sha:x")
    assert _local_bitstream.CLOUD_BUILD_MAX_MEMORY_MB == 26624
    assert "BUILD_MAX_MEMORY_MB=26624" in _env(runs)


def test_the_memory_ceiling_is_capped_at_what_docker_has(monkeypatch, tmp_path):
    """An RLIMIT_AS above the Docker VM's memory can never bite (the OOM killer
    would get there first, with no log), so the ceiling is the smaller one."""
    monkeypatch.delenv("MRG_BUILD_MAX_MEMORY_MB", raising=False)
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    monkeypatch.setattr(_docker, "memory_mb", lambda: 7836)
    _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="sha:x")
    assert "BUILD_MAX_MEMORY_MB=7836" in _env(runs)
    monkeypatch.setattr(_docker, "memory_mb", lambda: 64_000)
    _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="sha:x")
    assert "BUILD_MAX_MEMORY_MB=26624" in _env(runs)


def test_the_memory_ceiling_can_be_set(monkeypatch, tmp_path):
    design, runs = _timeout_docker(monkeypatch, tmp_path)
    monkeypatch.setattr(_docker, "memory_mb", lambda: 7836)
    monkeypatch.setenv("MRG_BUILD_MAX_MEMORY_MB", "12000")
    _local_bitstream.build_bitstream(design, out_dir=tmp_path / "o", image="sha:x")
    assert "BUILD_MAX_MEMORY_MB=12000" in _env(runs)
    _local_bitstream.build_bitstream(
        design, out_dir=tmp_path / "o", image="sha:x", max_memory_mb=4096
    )
    assert "BUILD_MAX_MEMORY_MB=4096" in _env(runs)
    for bad in ("0", "-5", "lots"):
        monkeypatch.setenv("MRG_BUILD_MAX_MEMORY_MB", bad)
        with pytest.raises(ValueError, match="MRG_BUILD_MAX_MEMORY_MB"):
            _local_bitstream.local_max_memory_mb()
    with pytest.raises(ValueError):
        _local_bitstream.build_bitstream(
            design, out_dir=tmp_path / "o", image="sha:x", max_memory_mb=0
        )


@pytest.mark.parametrize(
    "raw, expected",
    [("8217448448\n", 7836), ("", None), ("0", None), ("n/a", None), (None, None)],
)
def test_docker_memory_is_read_from_docker_info(raw, expected):
    assert _docker._mem_total_mb(raw) == expected


# -- image pinning ---------------------------------------------------------------

#: What the cloud build pins today (Manhattan-Reasoning-Cloud
#: infra/fargate/Dockerfile SANDBOX_TAG / SANDBOX_DIGEST). Bump with it.
CLOUD_SANDBOX_TAG = "949214a50695"
CLOUD_SANDBOX_DIGEST = (
    "sha256:08f008a5803599bf6ba3c2ee6b505165eb36c11d83f611594349fa74bc6ab60b"
)


def test_every_default_image_is_the_one_pinned_by_digest():
    from manhattan_reasoning_gym.bench import launcher

    pinned = _docker.SANDBOX_IMAGE
    assert pinned == (
        f"ghcr.io/manhattanreasoning/mrg-sandbox@{CLOUD_SANDBOX_DIGEST}"
    )
    assert _docker.SANDBOX_IMAGE_TAG == CLOUD_SANDBOX_TAG
    assert _local_bitstream.DEFAULT_LOCAL_BUILD_IMAGE == pinned
    assert _local_build.DEFAULT_SANDBOX_IMAGE == pinned
    assert launcher.DEFAULT_IMAGE == pinned
    assert launcher.SandboxProfile().image == pinned
    # A registry reference: it is pulled (by digest) for the build platform.
    assert _docker.from_registry(pinned)
    assert _docker._repository(pinned) == "ghcr.io/manhattanreasoning/mrg-sandbox"


def test_the_pinned_image_can_be_overridden(monkeypatch):
    monkeypatch.delenv("MRG_LOCAL_BUILD_IMAGE", raising=False)
    monkeypatch.delenv("MRG_SANDBOX_IMAGE", raising=False)
    assert _local_bitstream.image_name() == _docker.SANDBOX_IMAGE
    assert _local_build._image() == _docker.SANDBOX_IMAGE
    monkeypatch.setenv("MRG_LOCAL_BUILD_IMAGE", IMAGE)
    monkeypatch.setenv("MRG_SANDBOX_IMAGE", IMAGE)
    assert _local_bitstream.image_name() == IMAGE
    assert _local_build._image() == IMAGE
