"""Per-session flash data: App(flash_image=...), mrg run --flash-image, and
what the client sends. No network: requests is faked."""

from __future__ import annotations

import hashlib
import sys

import pytest

from manhattan_reasoning_gym import _app, _cli, _client, _flash_image, cloud

MiB = 1024 * 1024


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.ok = status < 400
        self._body = body
        self.reason = "x"

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise _client.requests.HTTPError(response=self)


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "doom.img"
    path.write_bytes(bytes(range(256)) * 16)
    return path


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.v"
    path.write_text("module m; endmodule\n")
    return str(path)


@pytest.fixture
def server(monkeypatch):
    """A fake orchestrator. ``seen["ack"] = False`` plays an old server that
    ignores the flash_image part."""
    seen = {"posts": [], "puts": [], "deletes": [], "ack": True}

    def fake_post(url, headers, timeout, **kwargs):
        seen["posts"].append((url, kwargs))
        if url.endswith("/builds/local"):
            body = kwargs.get("json") or {}
            if seen.get("validation_422"):
                return _Resp(422, {"detail": [{"loc": ["body", "flash_image"]}]})
            if seen.get("refuse"):
                return _Resp(
                    413,
                    {"detail": {"error": "flash_image_too_large", "message": "big"}},
                )
            reply = {"job_id": "job-1", "expires_at": "2026-12-12T00:00:00Z"}
            if seen["ack"] and "flash_image" in body:
                reply["flash_image"] = {**body["flash_image"], "offset": 0x100000}
            return _Resp(201, reply)
        reply = {"job_id": "job-1", "poll_deadline_s": 60}
        files = kwargs.get("files") or {}
        if seen["ack"] and "flash_image" in files:
            data = files["flash_image"][1]
            reply["flash_image"] = {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "offset": 0x100000,
            }
        return _Resp(202, reply)

    def fake_put(url, headers, timeout, files, data):
        seen["puts"].append((url, files, data))
        reply = {"job_id": "job-1", "status": "queued"}
        if seen["ack"] and "flash_image" in files:
            d = files["flash_image"][1]
            reply["flash_image"] = {
                "bytes": len(d),
                "sha256": hashlib.sha256(d).hexdigest(),
            }
        return _Resp(202, reply)

    def fake_delete(url, headers, timeout, **kwargs):
        seen["deletes"].append(url)
        return _Resp(200, {})

    monkeypatch.setattr(_client.requests, "post", fake_post)
    monkeypatch.setattr(_client.requests, "put", fake_put)
    monkeypatch.setattr(_client.requests, "delete", fake_delete)
    return seen


# ------------------------------------------------------------ the file


def test_limits_are_exported():
    assert cloud.FLASH_OFFSET == 0x100000
    assert cloud.MAX_FLASH_IMAGE_BYTES == 15 * MiB


def test_load_reads_and_hashes(image):
    img = _flash_image.load(image)
    assert img.size == 4096
    assert img.sha256 == hashlib.sha256(image.read_bytes()).hexdigest()
    assert img.declaration() == {"bytes": 4096, "sha256": img.sha256}


def test_load_accepts_exactly_15_mib(tmp_path):
    path = tmp_path / "max.bin"
    path.write_bytes(b"\x00" * (15 * MiB))
    assert _flash_image.load(path).size == 15 * MiB


def test_load_refuses_one_byte_more(tmp_path):
    path = tmp_path / "big.bin"
    path.write_bytes(b"\x00" * (15 * MiB + 1))
    with pytest.raises(cloud.FlashImageError, match="15 MiB"):
        _flash_image.load(path)


def test_load_refuses_missing_and_empty(tmp_path):
    with pytest.raises(cloud.FlashImageError, match="nope.bin"):
        _flash_image.load(tmp_path / "nope.bin")
    (tmp_path / "e.bin").write_bytes(b"")
    with pytest.raises(cloud.FlashImageError, match="empty"):
        _flash_image.load(tmp_path / "e.bin")


# ------------------------------------------------------------ cloud build


def test_submit_sends_the_image(server, design, image):
    img = _flash_image.load(image)
    job = _client.submit(design, "k", "https://api.example", flash_image=img)
    assert job == "job-1"
    (_, kwargs), = server["posts"]
    part = kwargs["files"]["flash_image"]
    assert part == ("doom.img", img.data, "application/octet-stream")


def test_submit_without_an_image_sends_none(server, design):
    _client.submit(design, "k", "https://api.example")
    (_, kwargs), = server["posts"]
    assert "flash_image" not in kwargs["files"]


def test_an_old_server_gets_its_job_cancelled(server, design, image):
    server["ack"] = False
    img = _flash_image.load(image)
    with pytest.raises(cloud.FlashImageUnsupported, match="does not take flash"):
        _client.submit(design, "k", "https://api.example", flash_image=img)
    assert server["deletes"] == ["https://api.example/jobs/job-1"]


def test_program_checks_the_file_before_building(server, design, tmp_path):
    big = tmp_path / "big.bin"
    big.write_bytes(b"\x00" * (15 * MiB + 1))
    app = _app.App("t", design=design, api_key="k", flash_image=big)
    with pytest.raises(cloud.FlashImageError):
        app._program()
    assert server["posts"] == []  # nothing submitted


def test_program_submits_with_the_image(server, design, image, monkeypatch, capsys):
    app = _app.App("t", design=design, api_key="k", flash_image=str(image))
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id, **kw: None)
    app._program()
    (_, kwargs), = server["posts"]
    assert kwargs["files"]["flash_image"][1] == image.read_bytes()
    out = capsys.readouterr().out
    assert "4096 bytes" in out and "0x100000" in out and "erased" in out


# ------------------------------------------------------------ local build


def test_reserve_declares_the_image(server, image):
    img = _flash_image.load(image)
    res = _client.reserve_local_build(
        "k", "https://api.example", flash_identity=True, flash_image=img
    )
    assert res["flash_image"]["sha256"] == img.sha256
    (_, kwargs), = server["posts"]
    assert kwargs["json"] == {"flash_image": {"bytes": 4096, "sha256": img.sha256}}


def test_reserve_on_a_server_without_the_field(server, image):
    server["validation_422"] = True
    with pytest.raises(cloud.FlashImageUnsupported):
        _client.reserve_local_build(
            "k", "https://api.example", flash_image=_flash_image.load(image)
        )


def test_reserve_refusal_keeps_the_servers_reason(server, image):
    server["refuse"] = True
    with pytest.raises(_client.LocalBuildAPIError) as exc:
        _client.reserve_local_build(
            "k", "https://api.example", flash_image=_flash_image.load(image)
        )
    assert exc.value.code == "flash_image_too_large"


def test_reserve_that_ignores_the_image_is_cancelled(server, image):
    server["ack"] = False
    with pytest.raises(cloud.FlashImageUnsupported):
        _client.reserve_local_build(
            "k", "https://api.example", flash_image=_flash_image.load(image)
        )
    assert server["deletes"] == ["https://api.example/jobs/job-1"]


def test_upload_sends_the_image(server, image, tmp_path):
    img = _flash_image.load(image)
    bit = tmp_path / "design.bit"
    bit.write_bytes(b"BIT")
    body = _client.upload_bitstream(
        "job-1", bit, {"target": "ecp5"}, "k", "https://api.example", flash_image=img
    )
    assert body["flash_image"]["sha256"] == img.sha256
    (_, files, _), = server["puts"]
    assert files["flash_image"][1] == img.data


def test_upload_not_acknowledged_raises(server, image, tmp_path):
    server["ack"] = False
    bit = tmp_path / "design.bit"
    bit.write_bytes(b"BIT")
    with pytest.raises(cloud.FlashImageUnsupported):
        _client.upload_bitstream(
            "job-1", bit, {}, "k", "https://api.example",
            flash_image=_flash_image.load(image),
        )


def test_reserve_after_build_passes_the_image(monkeypatch, image):
    seen = {}

    def reserve(api_key, api_url, **kwargs):
        seen.update(kwargs)
        return {"job_id": "j1"}

    monkeypatch.setattr(_app._client, "reserve_local_build", reserve)
    img = _flash_image.load(image)
    _app._reserve_after_build("t", "k", "https://api.example", flash_image=img)
    assert seen == {"flash_identity": True, "flash_image": img}


# ------------------------------------------------------------ CLI


def test_run_flag_sets_the_image(monkeypatch):
    captured = {}
    monkeypatch.setattr(_cli, "cmd_run", lambda args: captured.update(args=args))
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "x.py", "--flash-image", "d.img"])
    _cli.main()
    assert captured["args"].flash_image == "d.img"
