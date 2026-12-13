"""HTTP client for the Cloud FPGA orchestrator API (WebSocket side: _transport)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import time
import uuid

import requests

from . import _flash_image

DEFAULT_API_URL = "https://api.manhattanreasoning.com"
_RUN_POLL_INTERVAL = 0.5
_BUILD_POLL_INTERVAL = 2.0
_ANIM_INTERVAL = 0.08  # spinner tick when a progress callback is attached

# Wall-clock deadline for poll_job. This has to outlast the *server's* own build
# ceiling, or the client abandons builds that go on to succeed -- throwing away
# a good bitstream and, if a board was already assigned, programming it for
# nothing.
#
# The server's ceiling is not one number. A build runs four sequentially timed
# stages (orchestrator compiler/stages.py): design export, SoC header
# generation, and firmware compile each get BUILD_SYNTH_TIMEOUT_SECONDS, then
# place-and-route gets BUILD_TIMEOUT_SECONDS. The deployed build image
# (infra/fargate/Dockerfile) sets 1800 and 5400, so the real worst case is
# 3*1800 + 5400 = 10800 s (3 h) of build alone, before any time spent queued
# for one of the finite build slots or waiting for a board to free up to flash.
#
# 4 h leaves ~1 h of margin over that for queueing and flashing. Being too
# generous only costs a wedged client some extra waiting -- with a live status
# in the progress bar and Ctrl-C always available -- whereas being too tight
# silently discards completed work, which is the failure this default exists to
# prevent. Override per call, per App(poll_timeout=...), or with $MRG_POLL_TIMEOUT.
#
# A server that knows its own budget (it can raise a job's build timeout)
# says how long to wait as ``poll_deadline_s`` in the submit or job response;
# poll_job waits that long when it is longer than this default, unless the
# caller set a timeout.
#
# NOTE: if you change BUILD_TIMEOUT_SECONDS or BUILD_SYNTH_TIMEOUT_SECONDS in
# the build image, this is the other half of that change.
DEFAULT_POLL_TIMEOUT = float(os.environ.get("MRG_POLL_TIMEOUT", 14400.0))


class SubmittedJob(str):
    """The job id ``submit`` returns: a plain ``str`` (so every caller that
    treats it as one keeps working), plus the server's ``poll_deadline_s``
    (None if the server sent none) for ``poll_job(server_deadline_s=...)``."""

    poll_deadline_s: float | None

    def __new__(cls, job_id: str, poll_deadline_s: float | None = None):
        obj = super().__new__(cls, job_id)
        obj.poll_deadline_s = poll_deadline_s
        return obj


def server_poll_deadline(value) -> float | None:
    """``poll_deadline_s`` from a server response as seconds, or None when it
    is missing or not a positive, finite number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _env_poll_timeout() -> float | None:
    """``$MRG_POLL_TIMEOUT`` read now, or None when unset or empty."""
    raw = os.environ.get("MRG_POLL_TIMEOUT", "").strip()
    return float(raw) if raw else None

# poll_job keeps going through connection errors and gateway errors (a server
# restart during a deploy, a network blip) for this long before giving up.
_POLL_OUTAGE_GRACE = 300.0
_RETRY_STATUSES = frozenset({502, 503, 504})
# Per-request cap, so one hung connection can't stall a caller forever. Every
# request in the SDK passes one: `requests` has no default timeout, so a
# connection that dies silently (Wi-Fi drop, proxy reset) would otherwise block
# for good. A timeout raises requests.Timeout, which callers can retry.
_REQUEST_TIMEOUT = 30.0
# Uploads (design source, project bundle, local bitstream) may be large on a
# slow link: connect within 10 s, then allow 5 min between bytes.
_UPLOAD_TIMEOUT = (10.0, 300.0)

# Sent with every build: tells the server this client reaches its board by
# session id (/sessions/{id}/...), so it may hand it one.
CLIENT_FEATURES = {"X-MRG-Client-Features": "sessions"}

#: What every board-side call is addressed by. A ``str`` is a session id --
#: the only kind a regular user has. An ``int`` is a physical board id, which
#: only admins may use (the server answers anyone else with 410).
Target = str | int


def _target_path(target: Target) -> str:
    """The API path prefix for a session id (str) or, for admins, a board id."""
    if isinstance(target, bool) or not isinstance(target, (str, int)):
        raise TypeError(f"expected a session id or board id, got {target!r}")
    if isinstance(target, int):
        return f"/fpga/{target}"
    return f"/sessions/{target}"


def exchange_github_token(github_token: str, api_url: str) -> dict:
    """Exchange a GitHub token for an API key.

    Returns the decoded {"api_key", "github_username"} response.
    """
    resp = requests.post(
        f"{api_url}/auth/github/exchange",
        json={"github_token": github_token},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


class LinkLoginUnsupported(Exception):
    """The orchestrator has no link login (``/auth/cli``): an older server."""


def cli_login_start(api_url: str) -> dict:
    """Start a link login (POST /auth/cli/start).

    Returns ``{"url", "poll_token", "interval", "expires_in"}``. Raises
    ``LinkLoginUnsupported`` if the server doesn't have it.
    """
    resp = requests.post(f"{api_url}/auth/cli/start", timeout=_REQUEST_TIMEOUT)
    if resp.status_code in (404, 405):
        raise LinkLoginUnsupported(api_url)
    resp.raise_for_status()
    return resp.json()


def cli_login_poll(poll_token: str, api_url: str) -> dict:
    """Ask where a link login stands (POST /auth/cli/poll).

    Returns ``{"status": "pending" | "ok" | "denied" | "expired", ...}``;
    ``"ok"`` carries ``api_key`` and ``github_username``.
    """
    resp = requests.post(
        f"{api_url}/auth/cli/poll",
        json={"poll_token": poll_token},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def revoke_key(api_key: str, api_url: str) -> None:
    """Revoke the calling user's API key (DELETE /auth/keys/me)."""
    resp = requests.delete(
        f"{api_url}/auth/keys/me",
        headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()


def submit(
    design_path: str,
    api_key: str,
    api_url: str,
    top: str | None = None,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    *,
    sources: list[str] | None = None,
    include_dir: str | None = None,
    command: str | None = None,
    project: str | None = None,
    solve_cycle_counter: bool = False,
    peripherals: list[str] | None = None,
    flash_image=None,
) -> str:
    """Submit a design for build_and_program and return its job id.

    Never touches a board: the server claims a build slot (a network identity
    baked into the bitstream) and runs the build. Once it is flashed, the
    completed job's ``session_id`` is how you reach the board -- see
    ``poll_job``. You never choose, or learn, which physical board it is.

    ``design_path``'s extension picks the language server-side (.py ->
    Amaranth, .v -> plain Verilog); ``top`` is a Verilog-only top-module
    disambiguator (ignored for Amaranth), only needed when the file has more
    than one module exposing the required Wishbone contract.

    ``command`` and ``project`` are only for the web dashboard, which shows
    them with the build: the command line that started it and the project
    name. ``App`` sends both, with secret values in the command hidden
    (``_app._command_line``); a build submitted without them shows neither.
    Both are cut to the length the server keeps.

    ``solve_cycle_counter=True`` builds the SoC with the FPSAT solve-cycle
    counter: words 10-11 of the design's register window (byte addresses
    0x28/0x2C) are answered by the SoC, counting design-clock cycles from an
    accepted START to DONE/REJECTED/ABORT, and never reach the design. The
    finished job reports ``design_clock_hz``, the achieved clock to divide
    the count by. A server from before the counter ignores the field.

    ``peripherals`` (names from ``list_peripherals``) asks for a board that
    has all of them; without it the server prefers a board with none. A server
    from before peripherals would ignore the field, so ``App`` checks
    ``list_peripherals`` first.

    ``flash_image`` (a ``_flash_image.FlashImage``) is sent as the
    ``flash_image`` part: the server writes it to the board's flash at
    0x100000 before loading the bitstream and erases it when the session
    ends. A server that doesn't acknowledge it (``flash_image`` in its reply)
    predates flash images: the job is cancelled and
    ``FlashImageUnsupported`` raised.
    """
    # Inspect local dependencies without importing or executing the design.
    url = f"{api_url}/submit"
    # Optional multipart form fields; older servers simply ignore extra fields.
    # top disambiguates a Verilog design's top module; sys_clk_freq re-clocks
    # the SoC (Hz); timing_target_mhz is the PnR/grading constraint (MHz),
    # sent only when the caller overrides the sys-clock default.
    data = {}
    if top:
        data["top"] = top
    if sys_clk_freq:
        data["sys_clk_freq"] = str(sys_clk_freq)
    if timing_target_mhz:
        data["timing_target_mhz"] = str(timing_target_mhz)
    if solve_cycle_counter:
        data["solve_cycle_counter"] = "true"
    if peripherals:
        data["peripherals"] = ",".join(peripherals)
    # Shown on the web dashboard; older servers ignore them.
    if command:
        data["command"] = command[:1000]
    if project:
        data["project"] = project[:100]
    data = data or None
    from ._project import source_bundle

    bundle = source_bundle(design_path, sources, include_dir, single_file_raw=True)
    extra = {"flash_image": flash_image.part()} if flash_image is not None else {}
    if bundle is not None:
        resp = requests.post(
            url, headers={"X-API-Key": api_key, **CLIENT_FEATURES},
            files={"file": ("project.zip", bundle, "application/zip"), **extra},
            data=data,
            timeout=_UPLOAD_TIMEOUT,
        )
    else:
        with open(design_path, "rb") as f:
            resp = requests.post(
                url, headers={"X-API-Key": api_key, **CLIENT_FEATURES},
                files={"file": f, **extra}, data=data,
                timeout=_UPLOAD_TIMEOUT,
            )
    resp.raise_for_status()
    body = resp.json()
    if flash_image is not None and not _flash_image.confirmed(body, flash_image):
        # An older server built the design and dropped the image: stop it
        # rather than hand over a board whose flash lacks the data.
        try:
            cancel_job(body["job_id"], api_key, api_url)
        except Exception:  # noqa: BLE001 -- best effort; the error says why
            pass
        raise _flash_image.FlashImageUnsupported(_flash_image.UNSUPPORTED)
    return SubmittedJob(
        body["job_id"], server_poll_deadline(body.get("poll_deadline_s"))
    )


class LocalBuildAPIError(RuntimeError):
    """The server refused a local-build call; ``code`` is its error code.

    ``message`` is the server's message. ``bitstream``, when set, is the
    bitstream this machine had ready before the refusal: built by this run,
    or (``reused``) a saved build of the same inputs. It stays in the build
    folder, and the error says where.
    """

    def __init__(
        self, status: int, code: str, message: str, *, bitstream=None,
        reused: bool = False,
    ) -> None:
        text = message
        if bitstream is not None:
            what = (
                "The saved build was reused (nothing was rebuilt) and is still at"
                if reused else "The bitstream was built and kept at"
            )
            text = f"{message.rstrip('. ')}. {what} {bitstream}"
        super().__init__(f"{text} ({status} {code})")
        self.status = status
        self.code = code
        self.message = message
        self.bitstream = bitstream
        self.reused = reused


def _error_detail(resp) -> dict:
    """The ``detail`` of an error response as a dict (empty if it has none)."""
    try:
        detail = resp.json().get("detail") or {}
    except (ValueError, AttributeError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {"message": str(detail)}
    return detail


def _raise_api_error(resp) -> None:
    if resp.ok:
        return
    detail = _error_detail(resp)
    raise LocalBuildAPIError(
        resp.status_code,
        detail.get("error", "http_error"),
        detail.get("message", resp.reason or "request failed"),
    )


def server_refusal(resp) -> tuple[int, str, str] | None:
    """``(status, code, message)`` when ``resp`` is one of the server's own
    refusals (a ``detail`` with an ``error`` code and a ``message``, as the
    board quota, billing and account checks send), else None: an error with
    no such detail (a proxy's page, a validation dump, a crash) is not one."""
    if resp is None or resp.ok:
        return None
    detail = _error_detail(resp)
    code, message = detail.get("error"), detail.get("message")
    if not isinstance(code, str) or not code or not isinstance(message, str):
        return None
    return resp.status_code, code, message


#: Added to CLIENT_FEATURES by a local build whose bitstream carries the
#: placeholder identity: the server may then leave ``slot_id`` out of the
#: reservation and give the board its identity when it flashes it.
FLASH_IDENTITY_FEATURE = "flash-identity"


def reserve_local_build(
    api_key: str,
    api_url: str,
    *,
    flash_identity: bool = False,
    peripherals: list[str] | None = None,
    flash_image=None,
) -> dict:
    """Create the job a bitstream built on this machine is uploaded to.

    Returns ``job_id`` and, from a server that bakes the network identity in
    at build time, ``slot_id``, ``ip``, ``mac`` and ``expires_at`` (the
    upload deadline). ``flash_identity=True`` tells the server the bitstream
    carries the placeholder identity; a server that assigns identity at flash
    time then sends no ``slot_id`` (or a null one). ``peripherals`` asks for
    a board with them, as ``submit``'s does. ``flash_image`` (a
    ``_flash_image.FlashImage``) is declared (size, sha256) so the server can
    refuse one that won't fit before anything is held; the upload then
    carries it. A server that predates flash images refuses the field:
    ``FlashImageUnsupported``.
    """
    features = CLIENT_FEATURES["X-MRG-Client-Features"]
    if flash_identity:
        features += f",{FLASH_IDENTITY_FEATURE}"
    body: dict = {}
    if peripherals:
        body["peripherals"] = list(peripherals)
    if flash_image is not None:
        body["flash_image"] = flash_image.declaration()
    resp = requests.post(
        f"{api_url}/builds/local",
        headers={"X-API-Key": api_key, "X-MRG-Client-Features": features},
        **({"json": body} if body else {}),
        timeout=_REQUEST_TIMEOUT,
    )
    if flash_image is not None and resp.status_code == 422:
        if "error" not in _error_detail(resp):  # a validation error, not a refusal
            raise _flash_image.FlashImageUnsupported(_flash_image.UNSUPPORTED)
    _raise_api_error(resp)
    reservation = resp.json()
    if flash_image is not None and not _flash_image.confirmed(
        reservation, flash_image
    ):
        try:
            cancel_job(reservation["job_id"], api_key, api_url)
        except Exception:  # noqa: BLE001 -- best effort
            pass
        raise _flash_image.FlashImageUnsupported(_flash_image.UNSUPPORTED)
    return reservation


#: How much of the end of ``build.log`` an upload sends (the server keeps the
#: same amount): the timing summary and any error are at the end.
BUILD_LOG_UPLOAD_BYTES = 256 * 1024


def _log_tail(path) -> bytes | None:
    """The last ``BUILD_LOG_UPLOAD_BYTES`` of a log file (or of the log
    itself, given as bytes), or None if unreadable or empty."""
    if isinstance(path, bytes):
        return path[-BUILD_LOG_UPLOAD_BYTES:] or None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - BUILD_LOG_UPLOAD_BYTES))
            return f.read() or None
    except OSError:
        return None


def upload_bitstream(
    job_id: str,
    bitstream_path,
    manifest: dict,
    api_key: str,
    api_url: str,
    *,
    filename: str | None = None,
    command: str | None = None,
    project: str | None = None,
    build_started_at: str | None = None,
    build_log=None,
    sources: list | None = None,
    bitstream: bytes | None = None,
    flash_image=None,
) -> dict:
    """Upload a locally built ``.bit`` and its manifest; the server queues a flash.

    The keyword arguments are only for the web dashboard, like ``submit``'s
    ``command``/``project``: the design file's name, the command line, the
    project name, when the build started (ISO 8601, same clock as the
    manifest's ``built_at``), ``build_log``, the path of ``build.log`` or
    the log itself as bytes (its last ``BUILD_LOG_UPLOAD_BYTES`` are sent),
    and ``sources``, the files built
    (``[{"path", "sha256"}]``, as in ``manifest.json``). They go as extra
    form fields, never in the manifest (the server refuses manifest fields
    it doesn't know); a server from before them ignores them.

    ``bitstream``: the bitstream's bytes, sent instead of reading
    ``bitstream_path`` (which then only names the file), so what goes up is
    exactly what the manifest describes even if the file was replaced since.

    ``flash_image`` (a ``_flash_image.FlashImage``, declared when the job was
    reserved) goes as the ``flash_image`` part; a reply that doesn't
    acknowledge it raises ``FlashImageUnsupported``.
    """
    data = {"manifest": json.dumps(manifest)}
    if filename:
        data["filename"] = os.path.basename(str(filename))[:255]
    if command:
        data["command"] = command[:1000]
    if project:
        data["project"] = project[:100]
    if build_started_at:
        data["build_started_at"] = build_started_at
    if sources:
        data["sources"] = json.dumps(sources)
    log = _log_tail(build_log) if build_log else None
    with (
        contextlib.nullcontext(bitstream) if bitstream is not None
        else open(bitstream_path, "rb")
    ) as f:
        files = {"file": (os.path.basename(str(bitstream_path)), f)}
        if log:
            files["build_log"] = ("build.log", log, "text/plain")
        if flash_image is not None:
            files["flash_image"] = flash_image.part()
        resp = requests.put(
            f"{api_url}/jobs/{job_id}/bitstream",
            headers={"X-API-Key": api_key},
            files=files,
            data=data,
            timeout=_UPLOAD_TIMEOUT,
        )
    _raise_api_error(resp)
    body = resp.json()
    if flash_image is not None and not _flash_image.confirmed(body, flash_image):
        raise _flash_image.FlashImageUnsupported(_flash_image.UNSUPPORTED)
    return body


def poll_job(
    job_id: str,
    api_key: str,
    api_url: str,
    timeout: float | None = None,
    on_poll=None,
    *,
    server_deadline_s: float | None = None,
) -> dict:
    """Block until a job completes, and return the final job record.

    ``timeout`` is the wall-clock deadline in seconds. ``None`` takes
    ``$MRG_POLL_TIMEOUT``, else ``DEFAULT_POLL_TIMEOUT`` (see there for how
    it's derived from the server's build ceiling), raised to the server's
    ``poll_deadline_s`` when that is longer. The point of the default is that
    the client outlasts the server, so this surfaces the real
    ``complete``/``failed`` status rather than giving up on a build that is
    still running and may yet succeed. A timeout the caller set (argument or
    env var) always wins over the server's.

    ``poll_deadline_s`` comes from the submit response (``server_deadline_s``)
    or any job record, a later one replacing an earlier one. It is the build's
    whole budget in seconds from submission, excluding time the job waits
    ``queued`` (for a build slot or a free board). So while the job is
    ``queued`` the server's deadline doesn't run down: it is counted from
    the last time the job was seen queued, which can only overestimate the
    wait, the safe direction. A server without the field leaves the default.

    The server is the authority on when a build has taken too long -- it
    enforces its own per-stage ceilings and marks the job ``failed``. This
    deadline is only a backstop for a server that has gone away or a job that
    has wedged, so erring long is deliberate.

    If ``on_poll`` is given it's called as ``on_poll(status)`` on a fast tick
    (~12/s) so callers can animate a spinner, while the job itself is only
    queried every ``_BUILD_POLL_INTERVAL`` seconds.

    A completed build_and_program job carries ``session_id``: the handle for
    the board it was flashed onto.
    """
    explicit = timeout is not None
    if not explicit:
        timeout = _env_poll_timeout()
        explicit = timeout is not None
    server_budget = None if explicit else server_poll_deadline(server_deadline_s)
    if not explicit:
        timeout = max(DEFAULT_POLL_TIMEOUT, server_budget or 0.0)
    url = f"{api_url}/jobs/{job_id}"
    headers = {"X-API-Key": api_key}
    tick = _ANIM_INTERVAL if on_poll else _BUILD_POLL_INTERVAL
    started = time.monotonic()
    deadline = started + timeout
    next_check = 0.0
    failing_since: float | None = None
    job = {"status": "queued"}
    while time.monotonic() < deadline:
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + _BUILD_POLL_INTERVAL
            try:
                resp = requests.get(url, headers=headers, timeout=_REQUEST_TIMEOUT)
                if resp.status_code in _RETRY_STATUSES:
                    raise requests.ConnectionError(f"HTTP {resp.status_code}")
            except (requests.ConnectionError, requests.Timeout):
                # A dropped connection or a restarting server says nothing
                # about the build, which keeps running server-side. Keep
                # polling through a short outage instead of abandoning it.
                now = time.monotonic()
                failing_since = failing_since or now
                if now - failing_since > _POLL_OUTAGE_GRACE:
                    raise
                if on_poll:
                    on_poll(job["status"])
                time.sleep(tick)
                continue
            failing_since = None
            resp.raise_for_status()
            job = resp.json()
            if not explicit:
                server = server_poll_deadline(job.get("poll_deadline_s"))
                if server is not None:
                    server_budget = server
                    timeout = max(DEFAULT_POLL_TIMEOUT, server)
                    deadline = started + timeout
                if server_budget is not None and job.get("status") == "queued":
                    # Queued time is outside the server's budget: restart
                    # the server's clock from now.
                    deadline = max(deadline, time.monotonic() + server_budget)
            if job["status"] == "complete":
                if on_poll:
                    on_poll(job["status"])
                return job
            if job["status"] in ("failed", "cancelled"):
                logs_resp = requests.get(
                    f"{url}/logs", headers=headers,
                    timeout=_REQUEST_TIMEOUT,
                )
                logs = _log_text(logs_resp) if logs_resp.ok else "no logs available"
                raise RuntimeError(
                    f"Job {job_id!r} ended with status {job['status']!r}.\n{logs}"
                )
        if on_poll:
            on_poll(job["status"])
        time.sleep(tick)
    # Giving up here says nothing about the job: the server keeps building, and
    # this one may still complete. Say so, so a timeout isn't misread as a
    # failed build (and so the id needed to recover it isn't buried in a log).
    raise TimeoutError(
        f"Job {job_id!r} was still {job['status']!r} after {timeout}s, so this "
        f"client stopped waiting. The build has NOT been cancelled and may "
        f"still complete -- check `mrg jobs` or GET /jobs/{job_id}. If builds "
        f"legitimately take this long, raise the deadline with "
        f"$MRG_POLL_TIMEOUT or App(poll_timeout=...)."
    )


def read(
    target: Target, api_key: str, address: int, count: int, api_url: str
) -> list[int]:
    """One Wishbone read as a queued run job on your session's board."""
    url = f"{api_url}{_target_path(target)}/run"
    resp = requests.post(
        url,
        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        json={"op": 2, "address": address, "data": [], "count": count},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return _poll_run(resp.json()["job_id"], api_key, api_url)


def write(
    target: Target,
    api_key: str,
    address: int,
    words: list[int],
    api_url: str,
    fixed_address: bool = False,
) -> None:
    """One Wishbone write as a queued run job on your session's board."""
    url = f"{api_url}{_target_path(target)}/run"
    resp = requests.post(
        url,
        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        json={
            "op": 1,
            "address": address,
            "data": words,
            "count": 0,
            "fixed_address": fixed_address,
        },
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    _poll_run(resp.json()["job_id"], api_key, api_url)


def list_sessions(api_key: str, api_url: str) -> list[dict]:
    """Your live sessions (usually zero or one), newest first."""
    resp = requests.get(
        f"{api_url}/sessions", headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


class PeripheralsUnsupported(RuntimeError):
    """The server predates board peripherals (no ``GET /peripherals``)."""


def peripheral_available(entry: dict) -> bool:
    """Whether a board with this peripheral is free now: ``available``, or on
    an older server that sent counts, ``free > 0``."""
    if "available" in entry:
        return bool(entry["available"])
    return bool(entry.get("free"))


def list_peripherals(api_key: str, api_url: str) -> list[dict]:
    """The board peripherals you can ask for (``App(peripherals=[...])``):
    ``name``, ``kind``, ``bus``, ``address``, ``io_voltage``, ``pins``
    (signal -> ``{"site": FPGA ball, "header_pin": ...}``), ``notes``, and
    ``available``: whether a board with it is idle and in service now (see
    ``peripheral_available``; servers before it sent ``boards``/``free``
    counts instead).

    Raises:
        PeripheralsUnsupported: The server has no peripherals endpoint.
    """
    return peripheral_catalog(api_key, api_url)["peripherals"]


def peripheral_catalog(api_key: str, api_url: str) -> dict:
    """``GET /peripherals`` whole: ``peripherals`` (see ``list_peripherals``)
    and ``standard``, the hardware every board has (the Ethernet module),
    which you never need to ask for.

    Raises:
        PeripheralsUnsupported: The server has no peripherals endpoint.
    """
    resp = requests.get(
        f"{api_url}/peripherals", headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    if resp.status_code == 404:
        raise PeripheralsUnsupported(
            f"{api_url} does not support board peripherals yet"
        )
    resp.raise_for_status()
    body = resp.json()
    body.setdefault("standard", [])
    return body


def list_fpgas(api_key: str, api_url: str) -> list[dict]:
    """Every board, by id. Admins only (anyone else gets 410)."""
    resp = requests.get(
        f"{api_url}/fpga", headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def get_fpga(fpga_id: int, api_key: str, api_url: str) -> dict:
    """One board, by id. Admins only (anyone else gets 410)."""
    resp = requests.get(
        f"{api_url}/fpga/{fpga_id}", headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def admin_list_fpgas(api_key: str, api_url: str) -> list[dict]:
    """Every board in physical stack order, top first (admin-only)."""
    resp = requests.get(
        f"{api_url}/admin/fpga", headers={"X-API-Key": api_key}, timeout=15.0
    )
    resp.raise_for_status()
    return resp.json()


def set_fpga_online(
    fpga_id: int,
    online: bool,
    api_key: str,
    api_url: str,
    reason: str | None = None,
) -> dict:
    """Bring a board into, or take it out of, the build rotation (admin-only).

    ``reason`` is a note kept with the change in the server's audit log (a
    server without audited availability ignores it)."""
    action = "online" if online else "offline"
    resp = requests.post(
        f"{api_url}/fpga/{fpga_id}/{action}",
        headers={"X-API-Key": api_key},
        json={"reason": reason} if reason else None,
        timeout=15.0,
    )
    resp.raise_for_status()
    return resp.json()


def resolve_job_id(job_id: str, api_key: str, api_url: str) -> str:
    """Turn a job id or a unique prefix of one (as ``mrg jobs`` prints) into
    the full id.

    Raises:
        ValueError: If no job, or more than one, starts with ``job_id``.
    """
    prefix = job_id.strip().rstrip("…").rstrip(".").lower()
    try:
        return str(uuid.UUID(prefix))
    except ValueError:
        pass
    if not prefix:
        raise ValueError("empty job id")
    matches = [
        j["job_id"] for j in list_jobs(api_key, api_url)
        if str(j.get("job_id", "")).lower().startswith(prefix)
    ]
    if not matches:
        raise ValueError(f"no job of yours starts with {job_id!r}")
    if len(matches) > 1:
        raise ValueError(
            f"{len(matches)} of your jobs start with {job_id!r}; "
            f"use more characters"
        )
    return matches[0]


def get_job(job_id: str, api_key: str, api_url: str) -> dict:
    resp = requests.get(
        f"{api_url}/jobs/{job_id}",
        headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def list_jobs(
    api_key: str,
    api_url: str,
    status: str | None = None,
    *,
    timeout: float | None = None,
) -> list[dict]:
    """Return every job the caller (the owner of ``api_key``) has submitted,
    newest first. Pass ``status`` (e.g. ``"running"``) to filter."""
    params = {"status": status} if status else None
    resp = requests.get(
        f"{api_url}/jobs", headers={"X-API-Key": api_key}, params=params,
        timeout=_REQUEST_TIMEOUT if timeout is None else timeout,
    )
    resp.raise_for_status()
    return resp.json()


def get_logs(job_id: str, api_key: str, api_url: str) -> str:
    resp = requests.get(
        f"{api_url}/jobs/{job_id}/logs",
        headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return _log_text(resp)


def _log_text(resp) -> str:
    """The log as plain text. The server sends it as a JSON string, which
    printed raw is one line of escaped ``\\n``s."""
    if "json" in (getattr(resp, "headers", None) or {}).get("content-type", ""):
        try:
            body = resp.json()
        except ValueError:
            return resp.text
        if isinstance(body, str):
            return body
    return resp.text


def cancel_job(job_id: str, api_key: str, api_url: str) -> None:
    resp = requests.delete(
        f"{api_url}/jobs/{job_id}",
        headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()


def get_session(target: Target, api_key: str, api_url: str) -> dict:
    """A live session: its deadlines and the state of its board.

    404 if the session has ended, isn't yours, or doesn't exist.
    """
    path = _target_path(target)
    if isinstance(target, int):
        path += "/session"
    resp = requests.get(
        f"{api_url}{path}", headers={"X-API-Key": api_key},
        timeout=_REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def release_session(target: Target, api_key: str, api_url: str) -> str:
    """End a session; the board is wiped and freed. Returns the reset job id."""
    path = _target_path(target)
    path += "/session/release" if isinstance(target, int) else "/release"
    resp = requests.post(
        f"{api_url}{path}", headers={"X-API-Key": api_key}, timeout=10.0
    )
    resp.raise_for_status()
    return resp.json()["job_id"]


def reset_session(target: Target, api_key: str, api_url: str) -> dict:
    """End a session by resetting its board (reflashes the base image)."""
    resp = requests.post(
        f"{api_url}{_target_path(target)}/reset",
        headers={"X-API-Key": api_key},
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()


#: The name this had when boards were addressed by id; same function.
reset_fpga = reset_session


class ReclockError(RuntimeError):
    """A reclock the server refused, or one whose flash failed."""


def reclock(target: Target, api_key: str, sys_clk_freq: int, api_url: str) -> dict:
    """Queue a reflash of a reserved board's build at another user clock (Hz).

    Every build is also packed at each clock its PLL reaches without moving the
    control plane (VCO / n); the server snaps ``sys_clk_freq`` to the nearest
    of those within 1%. Returns the server's response, whose ``sys_clk_freq`` is
    the exact rate that will be flashed.

    Raises:
        ReclockError: The server refused (409/422) -- its message says why,
            e.g. listing the rates this build can reach.
    """
    resp = requests.post(
        f"{api_url}{_target_path(target)}/reclock",
        headers={"X-API-Key": api_key},
        json={"sys_clk_freq": int(sys_clk_freq)},
        timeout=10.0,
    )
    if resp.status_code in (409, 422):
        try:
            message = resp.json()["detail"]["message"]
        except (ValueError, KeyError, TypeError):
            message = resp.text
        raise ReclockError(message)
    resp.raise_for_status()
    return resp.json()


def wait_job(
    job_id: str, api_key: str, api_url: str, timeout: float = 600.0
) -> dict:
    """Block until a board-side job (reset, reclock) finishes; return its record."""
    deadline = time.monotonic() + timeout
    while True:
        job = get_job(job_id, api_key, api_url)
        if job["status"] in ("complete", "failed", "cancelled"):
            return job
        if time.monotonic() > deadline:
            raise TimeoutError(f"job {job_id!r} did not finish in {timeout:.0f}s")
        time.sleep(_BUILD_POLL_INTERVAL)


def _poll_run(job_id: str, api_key: str, api_url: str) -> list[int]:
    status_url = f"{api_url}/jobs/{job_id}"
    result_url = f"{status_url}/result"
    headers = {"X-API-Key": api_key}
    for _ in range(120):
        resp = requests.get(status_url, headers=headers, timeout=_REQUEST_TIMEOUT)
        resp.raise_for_status()
        status = resp.json()["status"]
        if status == "complete":
            resp = requests.get(result_url, headers=headers, timeout=_REQUEST_TIMEOUT)
            resp.raise_for_status()
            result = resp.json()
            if result.get("ok"):
                return result.get("data", [])
            raise RuntimeError(f"Run op failed: {result}")
        if status in ("failed", "cancelled"):
            raise RuntimeError(f"Run job {job_id!r} ended with status {status!r}")
        time.sleep(_RUN_POLL_INTERVAL)
    raise TimeoutError(f"Run job {job_id!r} did not complete in time")


def _ws_url(api_url: str, target: Target) -> str:
    """Convert the orchestrator's http(s):// API URL to its /stream ws(s):// form."""
    if api_url.startswith("https://"):
        base = "wss://" + api_url[len("https://") :]
    elif api_url.startswith("http://"):
        base = "ws://" + api_url[len("http://") :]
    else:
        base = api_url
    return f"{base}{_target_path(target)}/stream"


def get_health(api_url: str) -> dict:
    """Read public server health with a bounded wait for status display."""
    response = requests.get(f"{api_url.rstrip('/')}/health", timeout=3)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid health response")
    return data

