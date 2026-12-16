from __future__ import annotations

import os
import re
import shlex
import signal
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import requests

from . import (
    _client,
    _credentials,
    _docker,
    _flash_image,
    _progress,
    _share,
    _transport,
    _vga,
    _wire,
)

# All App instances created at module import time are registered here so the
# CLI can discover them without the user needing to export anything explicitly.
_registry: list[App] = []


#: The longest command line sent; the server keeps at most this much.
_MAX_COMMAND = 1000
#: A flag or ``NAME=value`` whose name contains one of these has its value
#: hidden: ``--api-key``, ``--token``, ``--db-password``, ``SECRET=...``.
_SECRET_WORDS = ("key", "token", "secret", "passw")


def _is_api_key_flag(name: str) -> bool:
    """``--api-key`` or a shortened form of it, which argparse also accepts."""
    return len(name) >= len("--api") and "--api-key".startswith(name)


def _is_secret_name(name: str) -> bool:
    lowered = name.lower()
    return _is_api_key_flag(name) or any(w in lowered for w in _SECRET_WORDS)


def _redact(args: list[str]) -> list[str]:
    """``args`` with the value of every secret-looking flag replaced by ``***``."""
    out: list[str] = []
    hide_next = False
    for arg in args:
        # A word starting with "-" is the next flag, not the secret's value.
        if hide_next and not arg.startswith("-"):
            out.append("***")
            hide_next = False
            continue
        hide_next = False
        name, eq, _ = arg.partition("=")
        if eq and _is_secret_name(name):
            out.append(f"{name}=***")
        elif arg.startswith("-") and _is_secret_name(arg):
            out.append(arg)
            hide_next = True
        else:
            out.append(arg)
    return out


def _join(words: list[str]) -> str:
    """Shell-quote ``words``, dropping whole words at the end (marked ``...``)
    rather than cutting a quoted one in half."""
    line = ""
    for word in words:
        quoted = shlex.quote(word)
        longer = f"{line} {quoted}" if line else quoted
        if len(longer) > _MAX_COMMAND - len(" ..."):
            return f"{line} ..." if line else quoted[:_MAX_COMMAND]
        line = longer
    return line


def _main_module() -> str | None:
    """``pkg.mod`` when this program was started as ``python -m pkg.mod``."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return getattr(spec, "name", None)


def _command_line(argv: list[str] | None = None, module: str | None = None) -> str:
    """How this program was started, for the dashboard: ``mrg run sat.py``,
    ``python sat.py --n 64`` or ``python -m pkg.mod``.

    Secret-looking values are replaced by ``***`` (``_redact``). A notebook
    sends only ``jupyter``, because the kernel's arguments are a local file
    path, and ``python -c`` sends no code. ``module`` is the ``-m`` module;
    with no ``argv`` both are read from this process.
    """
    if argv is None:
        argv, module = sys.argv, _main_module()
    args = list(argv)
    if not args or not args[0]:
        return "python"
    # Split on both separators: a Windows path must work when tests run on Linux.
    prog = args[0].replace("\\", "/").rsplit("/", 1)[-1]
    if prog.lower().endswith(".exe"):
        prog = prog[:-4]
    if module == "ipykernel_launcher" or prog.startswith("ipykernel_launcher"):
        return "jupyter"
    if prog == "-c":
        return "python -c"
    if module and module != "__main__":
        head = ["python", "-m", module.removesuffix(".__main__")]
    elif prog.endswith(".py"):
        head = ["python", prog]
    else:
        head = [prog]
    return _join(head + _redact(args[1:]))


def _peripheral_names(names) -> list[str]:
    """``App(peripherals=...)`` as the server stores it: sorted, unique,
    lowercase. A single string counts as one name."""
    if names is None:
        return []
    if isinstance(names, str):
        names = [names]
    return sorted({str(n).strip().lower() for n in names} - {""})


def _peripheral_kwargs(names: list[str] | None) -> dict:
    """``peripherals=`` for a client call, only when there are any."""
    return {"peripherals": list(names)} if names else {}


class UnknownPeripheral(ValueError):
    """``peripherals=`` names a peripheral no board has."""


def _warn_fpga_id() -> None:
    warnings.warn(
        "fpga_id is no longer used: the server picks the board, and you reach "
        "it through your session (App.session_id). To reconnect to a session "
        "you hold, pass App(session=...) or run `mrg run --no-program`.",
        FutureWarning,
        stacklevel=3,
    )


class RegisterMap:
    """Base class for FPGA register address maps.

    Subclass and define integer class attributes for named register byte addresses:

        class Regs(manhattan_reasoning_gym.RegisterMap):
            CTRL     = 0x0000
            DATA_IN  = 0x0004
            DATA_OUT = 0x0008
    """


class App:
    """A Manhattan Reasoning Gym application: design source + register map + API config.

    The API key is resolved automatically (explicit ``api_key`` arg >
    ``$MRG_API_KEY`` > the key stored by ``mrg login``), so it
    usually doesn't need to be passed explicitly.

    You never pick a board: the server assigns one once the build finishes,
    and ``session_id`` -- your handle for that reservation -- fills in when
    ``_program()`` completes. Pass ``session=`` to reconnect to a session you
    already hold without rebuilding (``mrg run --no-program`` finds it for
    you; ``mrg status`` lists your sessions). ``fpga_id=`` is no longer used.

    ``peripherals=["mpu6050"]`` asks for a board with those peripherals
    wired to it (``mrg peripherals`` lists them and their pins). Without it
    you get a board with none, or, when no such board is free, one with
    peripherals nobody is waiting for (``mrg status`` shows which). If every
    board with them is busy, the build
    waits for one, like any build waits for a free board. Your design reaches
    the pins through the user GPIO ports (see ``examples/mpu6050``).

    ``flash_image="data.bin"`` sends a file for the board's SPI flash with
    the build (cloud or local). It is written to the flash of the board you
    get, at flash byte 0x100000 (1 MiB) and up, and checked by reading it
    back, before your bitstream is loaded, so the design can read it (for
    example execute a program in place) from its first cycle. At most 15 MiB;
    writing takes about 10 s per MiB when the session starts. The flash is
    yours for the session only: it is erased when the session ends.

    The bitstream is built on this machine, in Docker, by default. Without
    a usable Docker, ``_program()`` stops with ``LocalBuildUnavailable``,
    which says how to fix that; the cloud builds only when asked for:
    ``local=False`` (or ``mrg run --cloud``, ``$MRG_BUILD=cloud``).
    ``local=True`` always builds here (or fails with the underlying error);
    ``$MRG_BUILD`` (``local``/``cloud``/``auto``) sets the default.
    A local build reuses the previous one in ``local_build_dir()`` when its
    inputs (sources, image, platform, clock, ...) are unchanged;
    ``rebuild=True`` (``mrg run --rebuild``, ``$MRG_REBUILD=1``) always builds.

    ``read()``/``write()`` go over one WebSocket, opened on the first call and
    kept open for the whole session (the server closes it when the session
    ends; the next call after that raises a clear error). Pass
    ``transport="http"`` -- or set ``$MRG_TRANSPORT=http`` -- to make each call
    its own HTTP job instead: much slower, but it works on networks that block
    WebSockets.

    Typical usage::

        app = manhattan_reasoning_gym.App(
            "my_design",
            design="path/to/design.py",
        )

        @app.local_entrypoint()
        def main():
            app.write(Regs.DATA_IN, 0xDEADBEEF)
            print(hex(app.read(Regs.DATA_OUT)))

    Run with::

        mrg run myfile.py
    """

    def __init__(
        self,
        name: str,
        *,
        design: str,
        sources: list[str] | None = None,
        include_dir: str | None = None,
        top: str | None = None,
        session: str | None = None,
        fpga_id: int | None = None,
        registers: type[RegisterMap] | None = None,
        api_key: str | None = None,
        api_url: str = _client.DEFAULT_API_URL,
        sys_clk_freq: int | None = None,
        timing_target_mhz: float | None = None,
        poll_timeout: float | None = None,
        transport: str | None = None,
        local: bool | None = None,
        solve_cycle_counter: bool | None = None,
        build_dir: str | os.PathLike | None = None,
        build_timeout: int | None = None,
        build_platform: str | None = None,
        peripherals: list[str] | None = None,
        rebuild: bool | None = None,
        flash_image: str | os.PathLike | None = None,
    ) -> None:
        self.name = name
        # A file for the board's SPI flash, written at 0x100000 before the
        # bitstream is loaded and erased when the session ends (at most
        # 15 MiB). `mrg run --flash-image` sets it.
        self.flash_image = flash_image
        self._flash_data: _flash_image.FlashImage | None = None
        # Board peripherals the design needs, by name ('mrg peripherals'
        # lists them, with their pins): the board you get has all of them.
        # Without any you get a plain board (or, if none is free, one with
        # peripherals nobody is waiting for). `mrg run --peripheral` adds.
        self.peripherals = _peripheral_names(peripherals)
        # Docker platform a local build runs on. None takes
        # $MRG_BUILD_PLATFORM, else this machine's native one (no emulation;
        # Fmax and bitstream can differ from the cloud's linux/amd64 build).
        # `mrg run --platform` sets it.
        self.build_platform = build_platform
        # Seconds a local build's gateware stage (yosys + nextpnr) may take.
        # None takes $MRG_BUILD_TIMEOUT, else no limit (the cloud allows 90
        # minutes for this stage, 3 x 30 before it). The stages before it have
        # no limit locally either. `mrg run --build-timeout` sets it.
        _env_bt = os.environ.get("MRG_BUILD_TIMEOUT")
        self.build_timeout = build_timeout or (
            int(float(_env_bt)) if _env_bt else None
        )
        # Where a local build writes design.bit, manifest.json
        # and its logs. None takes $MRG_BUILD_DIR, else ./build/<name>/ under
        # the current directory; see local_build_dir().
        self.build_dir = build_dir
        # Build the SoC with the FPSAT solve-cycle counter (words 10-11 answered
        # by the SoC; see solve_cycles()). Off by default; falls back to
        # $MRG_SOLVE_CYCLE_COUNTER, and `mrg run --solve-cycle-counter` sets it.
        if solve_cycle_counter is None:
            solve_cycle_counter = os.environ.get(
                "MRG_SOLVE_CYCLE_COUNTER", ""
            ).strip().lower() in ("1", "true", "yes", "on")
        self.solve_cycle_counter = solve_cycle_counter
        # A local build reuses the previous build in local_build_dir() when
        # nothing that decides the bitstream changed (same sources, image,
        # platform, clock, ...; see _local_bitstream.build_inputs). True
        # always builds again. Falls back to $MRG_REBUILD; `mrg run
        # --rebuild` sets it.
        if rebuild is None:
            rebuild = os.environ.get("MRG_REBUILD", "").strip().lower() in (
                "1", "true", "yes", "on"
            )
        self.rebuild = rebuild
        # The achieved clock (Hz) of the bitstream on the board -- what the PLL
        # really produces, which can be up to ~1% from sys_clk_freq. Set once
        # the build is flashed (None if the server didn't report one) and
        # updated by reclock(). Divide solve_cycles() by it for seconds.
        self.design_clock_hz: float | None = None
        # Whether the bitstream on the board has the counter, as the server
        # reported it (False if not requested, or a server/image without it).
        # Only then do words 10-11 come from the SoC rather than the design.
        self.has_solve_cycle_counter = False
        # Where the bitstream is built. True: on this machine (`mrg run
        # --local`): build in the pinned image, upload, then the server
        # flashes it exactly like a cloud build. False: on the build server
        # (`mrg run --cloud`). None (default): $MRG_BUILD (local, cloud,
        # auto), else auto -- local when Docker is usable, else an error
        # saying how to fix it; the cloud builds only when asked for. See
        # _build_choice.
        self.local = local
        self.design = design
        self.sources = None if sources is None else list(sources)
        self.include_dir = include_dir
        # How long _program() waits for a build before giving up. None takes
        # $MRG_POLL_TIMEOUT, else _client.DEFAULT_POLL_TIMEOUT raised to the
        # server's poll_deadline_s for the job when that is longer; both are
        # sized to outlast the server's own build ceiling. Raise it only if
        # your designs build slower than that; lowering it risks abandoning
        # builds that would have succeeded.
        self.poll_timeout = poll_timeout
        # How read()/write() reach the board: "websocket" (default) keeps one
        # socket open across calls; "http" makes each call its own queued job
        # -- much slower, for networks that block WebSockets. Falls back to
        # $MRG_TRANSPORT; `mrg run --transport` overrides it.
        self.transport = _transport.resolve_transport(transport)
        # Verilog-only top-module disambiguator (ignored for an Amaranth
        # design); only needed when the file has more than one module
        # exposing the Wishbone contract -- otherwise auto-detected.
        self.top = top
        if fpga_id is not None:
            _warn_fpga_id()
        # The session this App drives: set by _program(), or given to reconnect
        # to one you already hold (then there is nothing to program).
        self.session_id: str | None = session
        self.registers = registers
        self.api_url = api_url
        # Optional override for the SoC compute-domain clock (Hz). None lets the
        # build server use its default (50 MHz). Falls back to $MRG_SYS_CLK_FREQ
        # so the same knob works from the CLI, the env, or an explicit arg.
        _env_clk = os.environ.get("MRG_SYS_CLK_FREQ")
        self.sys_clk_freq = sys_clk_freq or (int(_env_clk) if _env_clk else None)
        # Optional PnR/grading timing target (MHz); defaults server-side to the
        # sys clock. Falls back to $MRG_TIMING_TARGET_MHZ, mirroring sys_clk_freq.
        _env_tt = os.environ.get("MRG_TIMING_TARGET_MHZ")
        self.timing_target_mhz = timing_target_mhz or (
            float(_env_tt) if _env_tt else None
        )
        # Resolve the key: explicit arg > $MRG_API_KEY > stored login.
        # Left empty if none found; the CLI re-checks before running, and
        # programmatic callers can set .api_key later.
        self.api_key = (
            api_key
            or os.environ.get("MRG_API_KEY")
            or _credentials.load_or_collect(api_url)
            or ""
        )
        self._entrypoint: Callable | None = None
        self._platform: str | None = None  # resolved by _program_local()
        self._bundle: bytes | None = None  # likewise: multi-file source bundle
        self._programmed = session is not None
        self._connection: _transport.Transport | None = None
        # Live viewers (show()) reading over this App's connection; closed
        # before the session is released.
        self._viewers: list = []
        # (session_id, FirmwareInfo) once firmware_info() has asked the board.
        self._firmware_info: tuple | None = None
        # The transport read/write used before share() moved them to HTTP
        # (the share page holds the board's stream); restored on revoke.
        self._transport_before_share: str | None = None
        _registry.append(self)

    def local_entrypoint(self) -> Callable:
        """Decorator that marks a function as the CLI entrypoint for this app.

        The decorated function is called by ``mrg run`` after the FPGA
        has been programmed.  It is NOT called automatically when the file is
        imported or run with ``python``.
        """

        def decorator(fn: Callable) -> Callable:
            self._entrypoint = fn
            return fn

        return decorator

    def read(self, addr: int, count: int = 1) -> int | list[int]:
        """Read ``count`` 32-bit words starting at byte address ``addr``.

        Returns a single ``int`` when *count* is 1, or a ``list[int]`` otherwise.
        Programs the FPGA first if not already done.
        """
        self._ensure_programmed()
        data = self._open_connection().read(addr, count)
        return data[0] if count == 1 else data

    def write(
        self, addr: int, value: int | list[int], fixed_address: bool = False
    ) -> None:
        """Write one or more 32-bit words to byte address ``addr``.

        *value* may be a single ``int`` or a ``list[int]`` for a burst write.
        ``fixed_address=True`` repeats ``addr`` for every word instead of
        incrementing it -- for a hardware FIFO/push-register port (a design
        that keeps its own internal write_idx), where a normal burst would
        scatter words across whatever registers happen to sit at
        address+1, address+2, ... Programs the FPGA first if not already done.
        """
        self._ensure_programmed()
        words = [value] if isinstance(value, int) else value
        self._open_connection().write(addr, words, fixed_address=fixed_address)

    def firmware_info(self) -> _wire.FirmwareInfo:
        """What the board's firmware can do: protocol ``version`` and the
        bulk-read ops (``sweep``, ``sweep_dirty``, ``read_fifo``).

        Asked once per session (one small request; firmware from before these
        ops answers it with an error, which reads as version 1, no bulk ops).
        ``frames()`` and ``read_fifo()`` use it to pick the fast path or the
        fallback, so you rarely need it yourself.
        """
        self._ensure_programmed()
        cached = self._firmware_info
        if cached is not None and cached[0] == self.session_id:
            return cached[1]
        conn = self._open_connection()
        if isinstance(conn, _transport.WebSocketTransport):
            raw = conn.transact_raw(_wire.info_request(), "the firmware info probe")
            info = _wire.FirmwareInfo.from_response(raw)
        else:
            info = _wire.FirmwareInfo()  # HTTP jobs carry only reads and writes
        self._firmware_info = (self.session_id, info)
        return info

    def read_fifo(self, addr: int, count: int) -> list[int]:
        """Read the register at byte address ``addr`` ``count`` times.

        For a FIFO's pop port (or any register whose read moves on to the
        next value): ``read(addr, count)`` would read ``count`` *different*
        registers. With firmware that has the FIFO-read op it is one request
        of any length (up to 16M words); otherwise the reads are pipelined,
        one word per request, which is still far faster than a loop of
        ``read()`` calls.
        """
        if count < 1:
            raise ValueError("count must be at least 1")
        self._ensure_programmed()
        conn = self._open_connection()
        if not isinstance(conn, _transport.WebSocketTransport):
            return [conn.read(addr, 1)[0] for _ in range(count)]
        what = f"FIFO read of {count} words at {addr:#x}"
        if self.firmware_info().read_fifo:
            raw = conn.transact_raw(_wire.read_fifo_request(addr, count), what)
            resp = _wire.WishboneResponse.from_bytes(raw)
            if not resp.ok:
                raise RuntimeError(f"{what} failed")
            return resp.data
        one = _wire.WishboneRequest(
            op=_wire.WishboneOp.READ, address=addr, count=1
        ).to_bytes()
        out = []
        for raw in conn.iter_many((one for _ in range(count)), 16):
            resp = _wire.WishboneResponse.from_bytes(raw)
            if not resp.ok:
                raise RuntimeError(f"{what} failed")
            out.append(resp.data[0])
        return out

    def frames(
        self,
        layout: _vga.VgaLayout | None = None,
        *,
        mode: str = "dirty",
        depth: int | None = None,
        count: int | None = None,
        max_fps: float | None = None,
    ) -> Iterator[_vga.Frame]:
        """Yield frames of the design's framebuffer, as fast as they come.

        ``layout`` says where the framebuffer is; by default it is read from
        an ``mrw_vga_adapter`` at byte 0x300 (``VgaLayout.detect``; see
        ``examples/vga_pong``). Each item is a ``Frame``: ``pixels`` (RGB332,
        row-major), ``changed`` pages, ``png()``/``save_png()``.

        ``mode="dirty"`` (default) reads the whole frame once, then only the
        pages the design marked in its dirty bitmap; ``"full"`` reads every
        page every time. On a board with current firmware (100 Mbit/s link)
        a 160 x 120 frame comes at about 38 fps dirty, 30 fps full.
        ``depth`` frames are requested ahead, to hide the round trip to the
        board; by default 6 through a server whose relay pipelines requests
        (it says so when the socket opens), else 2. ``count`` stops after
        that many frames
        (default: forever), ``max_fps`` paces them.

        One request per frame with firmware that has the bulk-read ops
        (``firmware_info()``); older firmware gets the same frames from
        pipelined page reads, more slowly. Needs the WebSocket transport.
        ``read()``/``write()`` keep working meanwhile, from any thread: each
        waits for at most the ``depth`` frames already requested.
        """
        return _vga.frames(
            self, layout, mode=mode, depth=depth, count=count, max_fps=max_fps
        )

    def show(
        self,
        layout: _vga.VgaLayout | None = None,
        *,
        mode: str = "dirty",
        depth: int | None = None,
        port: int = 0,
        open_browser: bool | None = None,
        scale: int = 4,
    ):
        """Open a live view of the design's framebuffer in your browser.

        Starts a small server on 127.0.0.1 (``port``; 0 picks a free one)
        and opens its page, which paints ``frames()`` as they arrive and
        sends the keys you press there to the design's virtual keyboard.
        Frames are read over this App's own connection, so your script's
        ``read``/``write`` calls go on working (a second connection to the
        board would be refused as busy). Returns a ``Viewer``; ``viewer.url``
        is the page, ``viewer.close()`` stops it (so does releasing the
        session), ``viewer.wait()`` blocks until Ctrl-C. ``open_browser``:
        default yes, unless ``$MRG_NO_BROWSER`` is set. ``mrg run --view``
        does this for you before your entrypoint runs.
        """
        from ._viewer import Viewer

        return Viewer(
            self, layout, mode=mode, depth=depth, port=port,
            open_browser=open_browser, scale=scale,
        )

    def share(self, mode: str | None = None) -> _share.ShareLink:
        """Make a public link to this session's live view and keyboard.

        Returns a ``ShareLink`` (``.url``, ``.mode``, ``.channels``,
        ``.ends_at``, ``.set_mode()``, ``.revoke()``).

        Anyone with ``link.url`` can open it in a browser, with no account.
        The link shares the design's channels, which the server finds on
        the board: today its live view and keyboard (an ``mrw_vga_adapter``
        at byte 0x300, as for ``show()``); ``link.channels`` lists them.
        ``mode="play"`` also sends viewers' input (keys) to the design;
        ``"watch"`` (the default for a new link) doesn't. A session has at
        most one link: if it already has one, that link is returned,
        switched to ``mode`` when you give one.
        The link lasts until the session ends (``mrg reset``, ``release()``,
        or the session's time limit, ``link.ends_at``) or until revoked.

        The server reads the frames for the share page itself, using the
        board's stream, so it must be free: a ``show()`` viewer on this App
        must be closed first. This App's own WebSocket is closed for you,
        and its ``read``/``write`` go over HTTP while the link is open
        (slower, but they keep working); ``frames()`` and ``show()`` don't
        work until the link is revoked.

        Raises ``ShareError`` (``.code``: ``stream_busy``,
        ``no_channels``, ``session_not_found``, ...) or
        ``ShareUnsupported`` for a server without share links.
        """
        if mode is not None:
            _share._check_mode(mode)
        self._ensure_programmed()
        if any(v.running for v in self._viewers):
            raise _share.ShareError(
                409, "stream_busy",
                "Close this App's live view first (viewer.close(), or Ctrl-C "
                "on 'mrg run --view'): the share page needs the board's stream.",
            )
        freed = self._release_stream()
        deadline = time.monotonic() + (3.0 if freed else 0.0)
        while True:
            try:
                data, created = _share.create(
                    self.session_id, mode or "watch", self.api_key, self.api_url
                )
                break
            except _share.ShareError as exc:
                # The server may take a moment to see the socket we just
                # closed as gone.
                if exc.code != "stream_busy" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        link = self._share_link(data)
        if not created and mode is not None and link.mode != mode:
            link.set_mode(mode)
        return link

    def share_link(self) -> _share.ShareLink | None:
        """This session's share link, or None if it has none (``share()``
        makes one). Raises ``ShareUnsupported`` for a server without share
        links."""
        if self.session_id is None:
            return None
        data = _share.get(self.session_id, self.api_key, self.api_url)
        if data is None:
            return None
        self._release_stream()
        return self._share_link(data)

    def _share_link(self, data: dict) -> _share.ShareLink:
        return _share.ShareLink.from_json(
            data, self.session_id, self.api_key, self.api_url,
            on_revoke=self._stream_back,
        )

    def _release_stream(self) -> bool:
        """Close this App's WebSocket and use HTTP for read/write while the
        session is shared. True if a socket was open."""
        was_open = self._connection is not None
        self._close_connection()
        if self.transport == _transport.WEBSOCKET:
            self._transport_before_share = self.transport
            self.transport = _transport.HTTP
        return was_open

    def _stream_back(self) -> None:
        """The link is revoked: read/write may use the WebSocket again."""
        before = self._transport_before_share
        if before is not None and self.transport == _transport.HTTP:
            self._close_connection()
            self.transport = before
        self._transport_before_share = None

    def press_key(
        self, key: str | int, down: bool = True, layout: _vga.VgaLayout | None = None
    ) -> None:
        """Press (``down=False``: release) a key on the design's virtual
        keyboard, as the viewer does: ``"left"``, ``"a"``, ``" "``, a code.
        ``layout`` defaults to the adapter's (``VgaLayout.detect``)."""
        layout = layout or _vga.VgaLayout.detect(self)
        if layout.key_reg is None:
            raise RuntimeError("this framebuffer has no key register")
        self.write(layout.key_reg, _vga.key_code(key) | (0x100 if down else 0))

    @property
    def fpga_id(self) -> None:
        """Removed: boards aren't addressed by id any more. Use ``session_id``."""
        _warn_fpga_id()
        return None

    @fpga_id.setter
    def fpga_id(self, _value: int | None) -> None:
        _warn_fpga_id()

    def _program(self) -> None:
        """Submit the design and block until it's built and flashed.

        No board is chosen: the server assigns one once the build finishes.
        ``self.session_id`` is set from the completed job.
        """
        self._check_peripherals()
        self._load_flash_image()
        if self._build_here():
            return
        job_id = _client.submit(
            self.design,
            self.api_key,
            self.api_url,
            top=self.top,
            sys_clk_freq=self.sys_clk_freq,
            timing_target_mhz=self.timing_target_mhz,
            command=_command_line(),
            project=self.name,
            **({"solve_cycle_counter": True} if self.solve_cycle_counter else {}),
            **_peripheral_kwargs(self.peripherals),
            **self._flash_kwargs(),
            **({"sources": self.sources} if self.sources is not None else {}),
            **(
                {"include_dir": self.include_dir}
                if self.include_dir is not None else {}
            ),
        )
        self._wait_for_board(job_id)

    def _load_flash_image(self) -> None:
        """Read and check ``flash_image`` before anything is built, so a
        missing or oversize file costs nothing (``FlashImageError``)."""
        self._flash_data = None
        if not self.flash_image:
            return
        self._flash_data = _flash_image.load(self.flash_image)
        print(
            f"[{self.name}] flash image: {_shown_path(self._flash_data.path)} "
            f"({self._flash_data.size} bytes) goes to flash offset "
            f"{_flash_image.FLASH_OFFSET:#x} on your board before the "
            "bitstream; erased when the session ends",
            flush=True,
        )

    def _flash_kwargs(self) -> dict:
        """``flash_image=`` for a client call, only when there is one."""
        return {"flash_image": self._flash_data} if self._flash_data else {}

    def _check_peripherals(self) -> None:
        """Before building: refuse peripherals the server doesn't have, and a
        server too old to honour them (it would silently ignore the request
        and hand out any board)."""
        if not self.peripherals:
            return
        try:
            catalog = _client.peripheral_catalog(self.api_key, self.api_url)
        except _client.PeripheralsUnsupported as exc:
            raise RuntimeError(
                f"{exc}; App(peripherals=...) needs a server that does"
            ) from None
        # Every board has standard equipment (the Ethernet module): asking
        # for it asks for nothing.
        standard = {s["name"] for s in catalog["standard"]}
        self.peripherals = [n for n in self.peripherals if n not in standard]
        names = {p["name"] for p in catalog["peripherals"]}
        unknown = [n for n in self.peripherals if n not in names]
        if unknown:
            raise UnknownPeripheral(
                f"no board has {', '.join(unknown)}. Peripherals you can ask "
                f"for: {', '.join(sorted(names)) or 'none'} ('mrg peripherals')"
            )

    def _build_here(self) -> bool:
        """Decide where to build (``_build_choice``); if here, build, upload
        and wait for the board, and return True. False: build in the cloud."""
        from . import _build_choice

        choice = _build_choice.choose(self.local)
        for note in choice.notes:
            print(f"[{self.name}] {note}", flush=True)
        return choice.local and self._program_local(auto=choice.auto)

    def _program_local(self, *, auto: bool = False) -> bool:
        """Build the bitstream here, upload it, and block until it's flashed.

        The build runs in the pinned image on this machine, and the upload
        hands the job to the same flash queue a cloud build uses. How the
        board's network identity gets in depends on the image (see
        ``_local_bitstream``):

        - Flash-time identity: build first, holding nothing on the server, so
          no reservation can expire however long the build takes; then create
          the job and upload. If the server still reserves a build slot, that
          slot's identity is patched into the finished bitstream first.
        - Build-time identity (older image): reserve a slot, build for it,
          upload before the reservation expires.

        Any failure after the job exists cancels it, so a reserved slot goes
        straight back to the pool.

        A multi-file design (``sources``, ``include_dir`` or discovered
        dependencies) is built from the same source bundle a cloud build
        uploads, so it builds the same files, wherever they live.

        ``auto`` (the build mode wasn't chosen): if the build image can't be
        had (say, offline with no copy here) or can't build a source bundle
        (an older ``$MRG_LOCAL_BUILD_IMAGE``), raise
        ``_build_choice.LocalBuildUnavailable``, which also says how to build
        in the cloud; an explicit local build raises the underlying error.
        Returns True once the board is flashed.
        """
        from . import _build_choice, _docker, _local_bitstream
        from ._local_build import SandboxUnavailableError
        from ._project import source_bundle

        # None for a single file (built from the design folder as before).
        self._bundle = source_bundle(
            self.design, self.sources, self.include_dir, single_file_raw=True
        )

        # The image may lack this machine's platform (a custom amd64-only
        # $MRG_LOCAL_BUILD_IMAGE): the native default then falls back to one
        # it has, and an explicit choice fails listing what it has.
        self._platform, line = _docker.resolve_build_platform(
            _local_bitstream.image_name(), self.build_platform
        )
        if line:
            print(f"[{self.name}] {line}", flush=True)
        name = _local_bitstream.image_name()
        if (
            auto and _docker.from_registry(name)
            and not _docker.image_present(name, self._platform)
        ):
            # The user didn't ask for a local build: say why it is downloading.
            print(
                f"[{self.name}] first local build: downloading the build image "
                "once (--cloud or MRG_BUILD=cloud builds in the cloud instead)",
                flush=True,
            )
        try:
            image = _local_bitstream.resolve_image(platform=self._platform)
        except SandboxUnavailableError as exc:
            if not auto:
                raise
            raise _build_choice.unavailable(str(exc)) from exc
        if self._bundle is not None and not _local_bitstream.supports_bundles(
            image, self._platform
        ):
            why = (
                "this local build image can't build multi-file designs "
                "(it predates source bundles)"
            )
            if not auto:
                raise _local_bitstream.LocalBuildError(
                    f"{why}. Use the image this SDK pins (unset "
                    "$MRG_LOCAL_BUILD_IMAGE), or build in the cloud (--cloud)."
                )
            raise _build_choice.unavailable(
                f"{why}. Use the image this SDK pins (unset "
                "$MRG_LOCAL_BUILD_IMAGE)"
            )
        placeholder = _local_bitstream.identity_placeholder(image, self._platform)
        if placeholder is None:
            self._program_local_slot_first(image)
        else:
            self._program_local_build_first(image, placeholder)
        return True

    def local_build_dir(self) -> Path:
        """The folder a local build writes into.

        ``build_dir`` if given, else ``$MRG_BUILD_DIR``, else
        ``./build/<name>/`` in the current directory. Each build replaces the
        previous build's files there (``design.bit``, ``manifest.json``,
        ``build.log``, ``litex.log``, ...) and leaves anything else alone.
        A build whose inputs match the previous one's reuses it instead
        (unless ``rebuild``).
        """
        chosen = self.build_dir or os.environ.get("MRG_BUILD_DIR")
        if chosen:
            return Path(chosen).expanduser().resolve()
        return (Path.cwd() / "build" / _dir_name(self.name)).resolve()

    def _reusable_build(self, out_dir: Path, image: str, slot_id: int | None):
        """The previous build in ``out_dir`` if it is this build's exact
        inputs (and ``rebuild`` is off), announced; else None."""
        from . import _local_bitstream

        if self.rebuild:
            return None
        built = _local_bitstream.find_reusable(
            self.design,
            out_dir=out_dir,
            image=image,
            slot_id=slot_id,
            sys_clk_freq=self.sys_clk_freq,
            timing_target_mhz=self.timing_target_mhz,
            top=self.top,
            solve_cycle_counter=self.solve_cycle_counter,
            platform=self._platform,
            bundle=self._bundle,
        )
        if built is not None:
            print(
                f"[{self.name}] design unchanged since the last build; reusing "
                f"{_shown_path(built.path)} (use --rebuild to build again)",
                flush=True,
            )
        return built

    def _local_build(self, out_dir: Path, image: str, slot_id: int | None):
        from . import _local_bitstream

        built = _local_bitstream.build_bitstream(
            self.design,
            slot_id=slot_id,
            out_dir=out_dir,
            sys_clk_freq=self.sys_clk_freq,
            timing_target_mhz=self.timing_target_mhz,
            top=self.top,
            image=image,
            solve_cycle_counter=self.solve_cycle_counter,
            build_timeout=self.build_timeout,
            platform=self._platform,
            bundle=self._bundle,
        )
        if built.summary:
            print(f"[{self.name}] {built.summary}", flush=True)
        return built

    def _print_build_output(self, built) -> None:
        print(
            f"[{self.name}] bitstream: {built.path}\n"
            f"[{self.name}] build output (manifest, build.log, litex.log): "
            f"{built.path.parent}",
            flush=True,
        )

    def _program_local_build_first(self, image: str, placeholder: list[int]) -> None:
        from . import _local_bitstream

        out_dir = self.local_build_dir()
        built = self._reusable_build(out_dir, image, None)
        if built is None:
            print(
                f"[{self.name}] building locally (no board reserved until the "
                f"build finishes). Output: {out_dir}",
                flush=True,
            )
            try:
                built = self._local_build(out_dir, image, None)
            except KeyboardInterrupt:
                _say(self.name, (
                    "build stopped; nothing was reserved on the server and "
                    f"{_shown_path(out_dir)} is as it was"
                ))
                raise
        res = _reserve_after_build(
            self.name, self.api_key, self.api_url, built.path,
            reused=built.reused, **_peripheral_kwargs(self.peripherals),
            **self._flash_kwargs(),
        )
        job_id = res["job_id"]
        try:
            slot_id = res.get("slot_id")
            if slot_id is not None:
                # A server from before flash-time identity: it flashes what it
                # gets, and talks to the board at the reserved slot's address.
                print(
                    f"[{self.name}] server reserved build slot {slot_id} "
                    f"(IP {res['ip']}); writing its identity into the bitstream",
                    flush=True,
                )
                built = _local_bitstream.patch_identity(
                    built, image=image, placeholder=placeholder,
                    slot_id=slot_id, ip=res["ip"], mac=res["mac"],
                    platform=self._platform,
                )
            self._print_build_output(built)
            self._upload(job_id, built)
        except KeyboardInterrupt:
            # The upload may have landed: then the job can be past cancelling.
            _cancel_abandoned_job(self.name, job_id, self.api_key, self.api_url)
            raise
        except BaseException:
            _cancel_quietly(job_id, self.api_key, self.api_url)
            raise
        self._wait_for_board(job_id, flash_only=True)

    def _program_local_slot_first(self, image: str) -> None:
        res = _client.reserve_local_build(
            self.api_key, self.api_url, **_peripheral_kwargs(self.peripherals),
            **self._flash_kwargs(),
        )
        job_id = res["job_id"]
        try:
            slot_id = res.get("slot_id")
            if slot_id is None:
                from ._local_bitstream import LocalBuildError

                raise LocalBuildError(
                    "the server assigns each board its network identity at "
                    "flash time, but this local build image bakes it in at "
                    "build time. Use the current public image (unset "
                    "$MRG_LOCAL_BUILD_IMAGE to use the image this SDK pins, "
                    f"{_docker.SANDBOX_IMAGE})."
                )
            out_dir = self.local_build_dir()
            print(
                f"[{self.name}] reserved build slot {slot_id} "
                f"(IP {res['ip']})",
                flush=True,
            )
            # This image bakes the slot into the bitstream, so only a
            # previous build for this same slot can be reused.
            built = self._reusable_build(out_dir, image, slot_id)
            if built is None:
                print(
                    f"[{self.name}] building locally, upload due by "
                    f"{res['expires_at']}. Output: {out_dir}",
                    flush=True,
                )
                built = self._local_build(out_dir, image, slot_id)
            self._print_build_output(built)
            try:
                self._upload(job_id, built)
            except _client.LocalBuildAPIError as exc:
                if exc.code == "reservation_expired":
                    raise _client.LocalBuildAPIError(
                        exc.status,
                        exc.code,
                        "the build finished after the reservation expired; "
                        "run `mrg run --local` again to reserve a new slot",
                    ) from exc
                raise
        except KeyboardInterrupt:
            _cancel_abandoned_job(self.name, job_id, self.api_key, self.api_url)
            raise
        except BaseException:
            _cancel_quietly(job_id, self.api_key, self.api_url)
            raise
        self._wait_for_board(job_id, flash_only=True)

    def _upload(self, job_id: str, built) -> None:
        """Upload a local build, with what the dashboard shows for it: the
        design's name, command line and project (as ``_program`` sends with
        a cloud build), the build's start time, its ``build.log`` and the
        list of files it built.

        Sends this run's own bitstream bytes and log (``built.data``,
        ``built.log``), never re-reads ``build/<name>/``: another run of the
        same app may have published its own build there meanwhile."""
        _client.upload_bitstream(
            job_id, built.path, built.manifest, self.api_key, self.api_url,
            filename=Path(self.design).name,
            command=_command_line(),
            project=self.name,
            build_started_at=built.started_at,
            build_log=(
                built.log.encode() if built.log is not None
                else built.path.parent / "build.log"
            ),
            sources=built.sources,
            bitstream=built.data,
            **self._flash_kwargs(),
        )

    def _wait_for_board(self, job_id: str, *, flash_only: bool = False) -> None:
        """Block until ``job_id`` is flashed onto a board; keep its session.

        A ``job_id`` from ``_client.submit`` carries the submit response's
        ``poll_deadline_s``: how long the server says to wait, used unless
        ``poll_timeout`` (or ``$MRG_POLL_TIMEOUT``) is set. ``flash_only``:
        the bitstream was built here and uploaded, so the job only flashes.
        """
        server_deadline_s = getattr(job_id, "poll_deadline_s", None)
        # The short id `mrg jobs` shows; `mrg job`/`logs`/`cancel` take it.
        print(f"[{self.name}] job {str(job_id)[:8]}", flush=True)
        bar = _progress.BuildProgress(self.name, flash_only=flash_only)
        try:
            job = _client.poll_job(
                job_id,
                self.api_key,
                self.api_url,
                timeout=self.poll_timeout,
                on_poll=bar.update,
                **(
                    {"server_deadline_s": server_deadline_s}
                    if server_deadline_s is not None else {}
                ),
            )
        except TimeoutError:
            # poll_job's message says the build was NOT cancelled and gives
            # its id: the server keeps building, and it may still complete.
            bar.abort()
            raise
        except BaseException:
            # Ctrl-C, or anything else that ends the wait: cancel the job so
            # it doesn't keep building (and holding a board) for nobody, and
            # say so either way.
            bar.abort()
            _cancel_abandoned_job(self.name, job_id, self.api_key, self.api_url)
            raise
        session_id = job.get("session_id")
        if not session_id:
            raise RuntimeError(
                f"Job {job_id!r} completed but the server sent no session id. "
                "It may be older than this SDK; see `mrg job "
                f"{job_id}`."
            )
        self.session_id = session_id
        hz = job.get("design_clock_hz")
        self.design_clock_hz = float(hz) if isinstance(hz, int | float) else None
        self.has_solve_cycle_counter = job.get("solve_cycle_counter") is True
        if self.solve_cycle_counter and not self.has_solve_cycle_counter:
            print(
                f"[{self.name}] warning: the solve-cycle counter was requested "
                "but the server did not report building it (an older server "
                "or build image); words 10-11 go to the design.",
                flush=True,
            )
        bar.finish(session=session_id)
        self._programmed = True

    def reclock(self, sys_clk_freq: float) -> int:
        """Switch the design to another clock without rebuilding it.

        Reflashes this board with the same build re-packed at ``sys_clk_freq``
        (Hz): identical placement and routing, only the user-clock PLL divider
        differs, so a sweep over clocks is a true overclock test at a few
        seconds per point. Reachable rates are VCO / n (e.g. 600 MHz / n: 50,
        60, 75, 85.7, 100, 120, 150, ...); anything within 1% of one snaps to it.

        The board, session, and network identity carry over, but reflashing
        resets the design -- re-write any registers you had set. This App's
        WebSocket is closed first (an open socket holds the board's link lock,
        which the reflash needs); the next ``read()``/``write()`` reopens it.

        Returns:
            The exact clock flashed, in Hz (also stored as ``self.sys_clk_freq``).

        Raises:
            ReclockError: The server refused the rate (the message lists the
                ones this build can reach), or the flash failed. A failed flash
                usually means the design didn't come up at that clock; the
                server then recovers the board and ends the session.
        """
        if not self._programmed or self.session_id is None:
            raise _client.ReclockError("no board programmed yet; nothing to reclock")
        self._close_connection()
        queued = _client.reclock(
            self.session_id, self.api_key, int(sys_clk_freq), self.api_url
        )
        job = _client.wait_job(queued["job_id"], self.api_key, self.api_url)
        if job["status"] != "complete":
            try:
                state = _client.get_session(
                    self.session_id, self.api_key, self.api_url
                ).get("state")
            except requests.HTTPError as exc:
                # 404: the session is over (the failed flash ended it and the
                # board went back to be wiped).
                if exc.response is None or exc.response.status_code != 404:
                    raise
                state = "ended"
            self._programmed = state == "reserved"
            where = "still yours" if self._programmed else "your session has ended"
            raise _client.ReclockError(
                f"reclock to {queued['sys_clk_freq'] / 1e6:g} MHz "
                f"{job['status']} ({where}); "
                f"see `mrg logs {queued['job_id']}`"
            )
        self.sys_clk_freq = queued["sys_clk_freq"]
        # A variant is named by its achieved rate, so this is its f_design.
        self.design_clock_hz = float(self.sys_clk_freq)
        return self.sys_clk_freq

    #: Byte addresses of the FPSAT solve-cycle counter (register map v1 words
    #: 10-11, CYCLES_LO / CYCLES_HI), answered by the SoC when the build was
    #: made with ``solve_cycle_counter=True``.
    CYCLES_LO_ADDR = 0x28
    CYCLES_HI_ADDR = 0x2C

    def solve_cycles(self) -> int:
        """Read the SoC's 64-bit solve-cycle counter (FPSAT register map v1).

        Counts design-clock cycles from an accepted START (a START written
        while the design was idle) to the SoC seeing DONE or REJECTED in the
        design's STATUS, or an ABORT; it then holds until the next accepted
        START. Reads CYCLES_HI, CYCLES_LO, CYCLES_HI and retries if the two
        high halves differ, so it is safe while the counter runs. Divide by
        ``design_clock_hz`` for seconds.

        Only meaningful when ``has_solve_cycle_counter`` is true (the build
        was made with ``solve_cycle_counter=True`` and the server built it);
        otherwise words 10-11 are the design's own.
        """
        while True:
            hi = self.read(self.CYCLES_HI_ADDR)
            lo = self.read(self.CYCLES_LO_ADDR)
            if self.read(self.CYCLES_HI_ADDR) == hi:
                return (hi << 32) | lo

    def release(self) -> str:
        """Release the active session, returning the reset job_id.

        Closes this App's WebSocket first: an open socket holds the board's
        link lock, which the reset job needs.
        """
        if self.session_id is None:
            return ""

        for viewer in list(self._viewers):
            viewer.close()
        self._close_connection()

        orig_handler = None
        try:
            # Shield the network call from SIGINT so mashing Ctrl-C does not abort
            # the release request while it's in flight.
            if threading.current_thread() is threading.main_thread():
                try:
                    orig_handler = signal.getsignal(signal.SIGINT)
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                except (ValueError, TypeError):
                    orig_handler = None
            try:
                job_id = _client.release_session(
                    self.session_id, self.api_key, self.api_url
                )
            except requests.HTTPError as exc:
                if exc.response is None or exc.response.status_code != 404:
                    raise
                # 404: the session already ended (timeout, reset); the server
                # is already wiping the board, so there is nothing to release.
                job_id = ""
            self._programmed = False
            return job_id
        finally:
            if orig_handler is not None:
                signal.signal(signal.SIGINT, orig_handler)

    def __enter__(self) -> App:
        return self

    def __exit__(self, exc_type, *_) -> None:
        try:
            self.release()
        except Exception:
            # Do not let release errors mask exceptions raised inside the with-block
            if exc_type is None:
                raise

    def _ensure_programmed(self) -> None:
        if not self._programmed:
            self._program()

    def _open_connection(self) -> _transport.Transport:
        # Made on first use, not in __init__: the session is only known once
        # the board has been programmed.
        if self._connection is None:
            self._connection = _transport.open_transport(
                self.transport, self.session_id, self.api_key, self.api_url
            )
        return self._connection

    def abort(self) -> None:
        """Cut short a ``read``/``write`` blocked in another thread.

        Thread-safe and returns at once. The blocked call raises
        ``mrg.cloud.CallAborted`` (a ``ConnectionError``); like any dropped
        call it may or may not have run on the FPGA. The board is **not**
        released: the session stays yours and the next ``read``/``write``
        opens a new connection. Use it as a watchdog, e.g. from a
        ``threading.Timer``, when a reply never comes. With no call in flight
        it does nothing harmful. Only the WebSocket transport (the default)
        can stall like this; on ``transport="http"`` it does nothing.
        """
        conn = self._connection
        if conn is not None:
            conn.abort()

    def _close_connection(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None


def _shown_path(path: Path) -> str:
    """``path`` relative to the current directory when it is under it
    (``build/<name>/design.bit``), else absolute."""
    try:
        return str(path.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def _dir_name(name: str) -> str:
    """``name`` as a single, safe folder name (``./build/<name>/``)."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return safe or "app"


#: After a local build, how long to keep asking for a job while the server
#: says "not now", and how often. The bitstream is already built, so waiting
#: a while beats throwing it away.
_RESERVE_RETRY_FOR = 600.0
_RESERVE_RETRY_EVERY = 15.0

#: Reservation refusals that clear by themselves: the slot pool is full, or
#: this account's other build (e.g. a second ``mrg run --local`` started
#: alongside this one -- builds no longer hold anything on the server, so two
#: can now run at once) has not finished flashing yet. Servers that run any
#: number of flash-identity local builds at once never send the second; older
#: ones do. Either way the bitstream is already built: only flashing waits.
_RESERVE_RETRY_CODES = {
    "no_build_capacity": "the server has no room for another build yet",
    "build_in_flight": (
        "the server flashes one local build of yours at a time and another "
        "is still in flight"
    ),
}


def _reserve_after_build(
    name: str,
    api_key: str,
    api_url: str,
    bitstream: Path | None = None,
    *,
    reused: bool = False,
    peripherals: list[str] | None = None,
    flash_image: _flash_image.FlashImage | None = None,
) -> dict:
    """``reserve_local_build`` for a finished flash-time-identity bitstream,
    retrying while the server answers ``503 no_build_capacity`` or
    ``402 build_in_flight``. If it gives up, the error says where the
    bitstream is, and whether it was built now or ``reused`` (a saved
    build)."""
    deadline = time.monotonic() + _RESERVE_RETRY_FOR
    while True:
        try:
            return _client.reserve_local_build(
                api_key, api_url, flash_identity=True,
                **_peripheral_kwargs(peripherals),
                **({"flash_image": flash_image} if flash_image else {}),
            )
        except _client.LocalBuildAPIError as exc:
            reason = _RESERVE_RETRY_CODES.get(exc.code)
            if reason is None or time.monotonic() >= deadline:
                if bitstream is None:
                    raise
                raise _client.LocalBuildAPIError(
                    exc.status, exc.code, exc.message, bitstream=bitstream,
                    reused=reused,
                ) from exc
        print(
            f"[{name}] bitstream {'ready' if reused else 'built'}; waiting to "
            f"flash it: {reason} "
            f"(retrying in {_RESERVE_RETRY_EVERY:.0f}s)",
            flush=True,
        )
        time.sleep(_RESERVE_RETRY_EVERY)


_sigint_shielded = _progress.sigint_shielded


#: After Ctrl-C, how long to wait for a job the server can no longer cancel
#: (it is being flashed) to reach its board, so that board can be released;
#: and how often to look. A second Ctrl-C stops waiting.
_ABANDON_WAIT = 30.0
_ABANDON_POLL = 1.0


def _say(name: str, text: str) -> None:
    print(f"[{name}] {text}", file=sys.stderr, flush=True)


def _server_says(exc: Exception) -> str:
    """The server's message for a failed request, else the exception."""
    response = getattr(exc, "response", None)
    refusal = _client.server_refusal(response)
    if refusal is not None:
        return refusal[2].rstrip(".")
    return str(exc)


def _cancel_abandoned_job(name: str, job_id: str, api_key: str, api_url: str) -> None:
    """Stop a job this client stopped waiting for (Ctrl-C), and leave no
    board held for nobody. Says what happened either way.

    Cancels the job. Once it is being flashed the server refuses (409): then
    wait up to ``_ABANDON_WAIT`` s for it to reach its board and release that
    session (a second Ctrl-C stops waiting). If that can't be done, print the
    exact command that does it -- never only ``mrg cancel``, which the server
    would refuse too.
    """
    short = str(job_id)[:8]
    try:
        with _sigint_shielded():
            _client.cancel_job(job_id, api_key, api_url)
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 409:
            _say(name, (
                f"could not cancel job {short} ({_server_says(exc)}). Check "
                "'mrg status': 'mrg cancel JOB' stops a build, 'mrg reset "
                "--session ID' releases a board."
            ))
            return
    except Exception as exc:
        _say(name, (
            f"could not cancel job {short} ({exc}). Check 'mrg status': "
            "'mrg cancel JOB' stops a build, 'mrg reset --session ID' "
            "releases a board."
        ))
        return
    else:
        _say(name, f"cancelled job {short} on the server")
        return
    _release_when_flashed(name, job_id, api_key, api_url)


def _release_when_flashed(name: str, job_id: str, api_key: str, api_url: str) -> None:
    """For a job too far along to cancel: wait (bounded, interruptible) for
    the session it starts, release it, and say so; or say how to."""
    short = str(job_id)[:8]
    _say(name, (
        f"job {short} is already being flashed and can't be cancelled; "
        f"waiting up to {_ABANDON_WAIT:.0f}s to release its board "
        "(Ctrl-C again to stop waiting)"
    ))
    session = None
    deadline = time.monotonic() + _ABANDON_WAIT
    try:
        while True:
            try:
                job = _client.get_job(job_id, api_key, api_url)
            except requests.RequestException:
                job = {}
            session = job.get("session_id") or session
            status = job.get("status")
            if status in ("failed", "cancelled"):
                _say(name, f"job {short} ended ({status}); no board is held")
                return
            if session and status == "complete":
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(_ABANDON_POLL)
    except KeyboardInterrupt:
        pass
    if session and _release_quietly(session, api_key, api_url):
        _say(name, f"released the board job {short} was flashed onto")
        return
    if session:
        _say(name, (
            f"job {short}'s board is still yours; release it with: "
            f"mrg reset --session {session}"
        ))
    else:
        _say(name, (
            f"job {short} may still give you a board once it is flashed; "
            "run 'mrg status' and release it with: mrg reset --session ID"
        ))


def _release_quietly(session_id: str, api_key: str, api_url: str) -> bool:
    """Release a session; True if it is over (released now, or already)."""
    try:
        with _sigint_shielded():
            _client.release_session(session_id, api_key, api_url)
    except requests.HTTPError as exc:
        # 404: the session already ended.
        return exc.response is not None and exc.response.status_code == 404
    except Exception:
        return False
    return True


def _cancel_quietly(job_id: str, api_key: str, api_url: str) -> None:
    try:
        _client.cancel_job(job_id, api_key, api_url)
    except Exception:
        pass
