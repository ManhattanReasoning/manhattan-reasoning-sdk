from __future__ import annotations

import os
from collections.abc import Callable

from . import _client, _credentials, _progress

# All App instances created at module import time are registered here so the
# CLI can discover them without the user needing to export anything explicitly.
_registry: list[App] = []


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

    ``fpga_id`` is optional and normally left unset -- a fresh build never
    picks a board itself, the server assigns whichever one frees up first once
    the build finishes, and this fills in automatically once ``_program()``
    completes. Pass it explicitly only to reconnect to a board you already
    have a live session on without rebuilding (``mrg run --no-program
    --fpga-id N`` / ``App(..., fpga_id=N)`` with programming skipped).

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
        top: str | None = None,
        fpga_id: int | None = None,
        registers: type[RegisterMap] | None = None,
        api_key: str | None = None,
        api_url: str = _client.DEFAULT_API_URL,
        sys_clk_freq: int | None = None,
        timing_target_mhz: float | None = None,
        poll_timeout: float | None = None,
    ) -> None:
        self.name = name
        self.design = design
        # How long _program() waits for a build before giving up. None takes
        # _client.DEFAULT_POLL_TIMEOUT, which is sized to outlast the server's
        # own build ceiling. Raise it only if your designs build slower than
        # that; lowering it risks abandoning builds that would have succeeded.
        self.poll_timeout = poll_timeout
        # Verilog-only top-module disambiguator (ignored for an Amaranth
        # design); only needed when the file has more than one module
        # exposing the Wishbone contract -- otherwise auto-detected.
        self.top = top
        self.fpga_id = fpga_id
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
            or _credentials.load(api_url)
            or ""
        )
        self._entrypoint: Callable | None = None
        self._programmed = False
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
        data = _client.read(self.fpga_id, self.api_key, addr, count, self.api_url)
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
        _client.write(
            self.fpga_id, self.api_key, addr, words, self.api_url,
            fixed_address=fixed_address,
        )

    def stream(self) -> _client.Stream:
        """Open a persistent, low-latency session for many small ops.

        Unlike ``write()``/``read()``, ops on the returned ``Stream`` skip the
        per-call job queue and poll loop -- use this for tight loops like
        streaming a CNF instance in one literal per write, or an RL reward
        loop that needs many ops per episode. Programs the FPGA first if not
        already done.
        """
        self._ensure_programmed()
        return _client.Stream(self.fpga_id, self.api_key, self.api_url)

    def _program(self) -> None:
        """Submit the design and block until it's built and flashed.

        No board is chosen up front: the server assigns one once the build
        finishes and some board's worker is ready to flash it. ``self.fpga_id``
        is set from the completed job, not decided here -- it's discovered,
        not picked.
        """
        job_id = _client.submit(
            self.design, self.api_key, self.api_url,
            top=self.top,
            sys_clk_freq=self.sys_clk_freq,
            timing_target_mhz=self.timing_target_mhz,
        )
        bar = _progress.BuildProgress(self.name)
        try:
            job = _client.poll_job(
                job_id, self.api_key, self.api_url,
                timeout=self.poll_timeout,
                on_poll=bar.update,
            )
        except BaseException:
            bar.abort()
            raise
        self.fpga_id = job["fpga_id"]
        bar.finish(self.fpga_id)
        self._programmed = True

    def reclock(self, sys_clk_freq: float) -> int:
        """Switch the design to another clock without rebuilding it.

        Reflashes this board with the same build re-packed at ``sys_clk_freq``
        (Hz): identical placement and routing, only the user-clock PLL divider
        differs, so a sweep over clocks is a true overclock test at a few
        seconds per point. Reachable rates are VCO / n (e.g. 600 MHz / n: 50,
        60, 75, 85.7, 100, 120, 150, ...); anything within 1% of one snaps to it.

        The board, session, and network identity carry over, but reflashing
        resets the design -- re-write any registers you had set.

        Returns:
            The exact clock flashed, in Hz (also stored as ``self.sys_clk_freq``).

        Raises:
            ReclockError: The server refused the rate (the message lists the
                ones this build can reach), or the flash failed. A failed flash
                usually means the design didn't come up at that clock; the
                server then recovers the board and ends the session.
        """
        if not self._programmed or self.fpga_id is None:
            raise _client.ReclockError("no board programmed yet; nothing to reclock")
        queued = _client.reclock(
            self.fpga_id, self.api_key, int(sys_clk_freq), self.api_url
        )
        job = _client.wait_job(queued["job_id"], self.api_key, self.api_url)
        if job["status"] != "complete":
            state = _client.get_fpga(self.fpga_id, self.api_key, self.api_url)
            self._programmed = state.get("state") == "reserved"
            raise _client.ReclockError(
                f"reclock to {queued['sys_clk_freq'] / 1e6:g} MHz "
                f"{job['status']} (FPGA {self.fpga_id} is now {state.get('state')}); "
                f"see `mrg logs {queued['job_id']}`"
            )
        self.sys_clk_freq = queued["sys_clk_freq"]
        return self.sys_clk_freq

    def release(self) -> str:
        """Release the active session, returning the reset job_id."""
        job_id = _client.release_session(self.fpga_id, self.api_key, self.api_url)
        self._programmed = False
        return job_id

    def __enter__(self) -> App:
        return self

    def __exit__(self, *_) -> None:
        self.release()

    def _ensure_programmed(self) -> None:
        if not self._programmed:
            self._program()
