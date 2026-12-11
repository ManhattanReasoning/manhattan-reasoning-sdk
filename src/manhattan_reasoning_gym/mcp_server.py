"""Local MCP server (``mrg-mcp``): the ``mrg`` CLI as tools an agent can call.

It talks over stdio and runs on the user's machine, with the user's Docker and
``mrg login`` key. Each tool runs ``mrg`` in a child process, so behaviour and
error messages match the CLI, and nothing the CLI prints (or a user's app file
prints) can corrupt the protocol on this process's stdout.

File arguments must be inside the project folder: ``$MRG_MCP_ROOT``, or the
folder the server was started in. That limits which files a tool is pointed at;
it is not a sandbox. ``start_run`` executes the app file on this machine.

Needs the ``mcp`` extra: ``pip install "manhattan-reasoning-gym[mcp]"``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

_INSTRUCTIONS = """\
Tools for Manhattan Reasoning: build FPGA designs locally and run them on real
cloud boards (Lattice ECP5).

Usual order: synthesize (seconds), place_and_route (tens of seconds), start_run
(minutes; poll run_status), read_register / write_register, release_board.

Both local build tools need Docker. Cloud tools need a login (the login tool).
Register addresses are byte addresses: word n is 4*n. A board stays reserved
after a run, so call release_board when finished.
"""

_BUILD_TIMEOUT = 1800
_CALL_TIMEOUT = 120
_TAIL_CHARS = 6000

mcp = MCPServer("manhattan-reasoning", instructions=_INSTRUCTIONS)

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_CHANGES_BOARD = ToolAnnotations(read_only_hint=False, destructive_hint=True)


@dataclass
class _Run:
    process: subprocess.Popen
    log: Path


_runs: dict[str, _Run] = {}


def _root() -> Path:
    return Path(os.environ.get("MRG_MCP_ROOT") or os.getcwd()).resolve()


def _project_file(path: str) -> str:
    root = _root()
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ToolError(f"{path} is outside the project folder {root}")
    if not resolved.is_file():
        raise ToolError(f"file not found: {resolved}")
    return str(resolved)


def _value(text: str) -> str:
    """A caller's string that goes on the command line: never an option."""
    if text.startswith("-"):
        raise ToolError(f"invalid value: {text!r}")
    return text


def _command(args: list[str]) -> list[str]:
    return [sys.executable, "-m", "manhattan_reasoning_gym._cli", *args]


def _tail(text: str) -> str:
    text = text.strip()
    if len(text) <= _TAIL_CHARS:
        return text
    return "[earlier output cut]\n" + text[-_TAIL_CHARS:]


def _mrg(args: list[str], timeout: int = _CALL_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            _command(args),
            cwd=_root(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"mrg {args[0]} did not finish in {timeout} s") from None


def _text(args: list[str]) -> str:
    done = _mrg(args)
    output = f"{done.stdout}\n{done.stderr}"
    if done.returncode != 0:
        raise ToolError(_tail(output))
    return _tail(output)


def _json(args: list[str], timeout: int = _CALL_TIMEOUT):
    """The JSON ``mrg`` printed. A failed build also prints a report and exits
    non-zero, so the report wins over the exit code."""
    done = _mrg(args, timeout)
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        raise ToolError(_tail(f"{done.stdout}\n{done.stderr}")) from None


def _option(flag: str, value) -> list[str]:
    return [] if value is None else [flag, str(value)]


@mcp.tool(annotations=_READ_ONLY)
def synthesize(design_path: str, top: str | None = None) -> dict[str, Any]:
    """Local synthesis report (resource use) for an Amaranth .py or Verilog .v
    design. Needs Docker; no board. top picks the Verilog top module."""
    args = ["synth", _project_file(design_path)]
    if top is not None:
        args += ["--top", _value(top)]
    return _json(args, _BUILD_TIMEOUT)


@mcp.tool(annotations=_READ_ONLY)
def place_and_route(
    design_path: str,
    top: str | None = None,
    sys_clk_mhz: float | None = None,
    timing_target_mhz: float | None = None,
) -> dict[str, Any]:
    """Local place-and-route of the full SoC: fmax, timing_met and resource
    use. Needs Docker; no board."""
    args = ["pnr", _project_file(design_path)]
    if top is not None:
        args += ["--top", _value(top)]
    args += _option("--sys-clk-mhz", sys_clk_mhz)
    args += _option("--timing-target-mhz", timing_target_mhz)
    return _json(args, _BUILD_TIMEOUT)


@mcp.tool()
def login() -> str:
    """Start a cloud login. Returns a link: give it to the user to open and
    approve. The next cloud tool call picks up the approval."""
    return _text(["login", "--no-browser"])


@mcp.tool(annotations=_CHANGES_BOARD)
def start_run(
    app_path: str,
    cloud_build: bool = False,
    peripherals: list[str] | None = None,
) -> dict[str, Any]:
    """Build an app file (a .py defining mrg.App and a local_entrypoint),
    program a real cloud board and run the entrypoint. This executes the file
    on this machine. Returns at once with a run_id; poll run_status. The board
    stays reserved afterwards until release_board."""
    args = ["run", _project_file(app_path)]
    if cloud_build:
        args.append("--cloud")
    for name in peripherals or []:
        args += ["--peripheral", _value(name)]
    run_id = uuid.uuid4().hex[:8]
    fd, name = tempfile.mkstemp(prefix=f"mrg-run-{run_id}-", suffix=".log")
    with os.fdopen(fd, "wb") as log:
        process = subprocess.Popen(
            _command(args),
            cwd=_root(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    _runs[run_id] = _Run(process, Path(name))
    return {"run_id": run_id, "log_file": name}


@mcp.tool(annotations=_READ_ONLY)
def run_status(run_id: str) -> dict[str, Any]:
    """State of a run from start_run: running, succeeded or failed, with the
    end of its output."""
    run = _runs.get(run_id)
    if run is None:
        raise ToolError(f"no run {run_id!r} started by this server")
    code = run.process.poll()
    state = "running" if code is None else "succeeded" if code == 0 else "failed"
    return {
        "state": state,
        "exit_code": code,
        "output": _tail(run.log.read_text(errors="replace")),
    }


@mcp.tool(annotations=_READ_ONLY)
def sessions() -> list:
    """The board sessions you hold."""
    return _json(["status", "--json"])


@mcp.tool(annotations=_READ_ONLY)
def list_peripherals() -> str:
    """Peripherals you can ask start_run for, with their pins."""
    return _text(["peripherals", "--json"])


@mcp.tool(annotations=_READ_ONLY)
def list_jobs() -> str:
    """Your cloud jobs as JSON, including builds that have no board yet."""
    return _text(["jobs", "--json"])


@mcp.tool(annotations=_READ_ONLY)
def job_logs(job_id: str) -> str:
    """The end of a cloud job's build log."""
    return _text(["logs", _value(job_id)])


@mcp.tool(annotations=_CHANGES_BOARD)
def cancel_job(job_id: str) -> str:
    """Cancel a cloud job."""
    return _text(["cancel", _value(job_id)])


@mcp.tool(annotations=_READ_ONLY)
def read_register(address: int, count: int = 1, session: str | None = None) -> str:
    """Read 32-bit words from your board. address is a byte address."""
    args = ["read", str(address), "--count", str(count)]
    if session is not None:
        args += ["--session", _value(session)]
    return _text(args)


@mcp.tool(annotations=_CHANGES_BOARD)
def write_register(address: int, value: int, session: str | None = None) -> str:
    """Write a 32-bit word to your board. address is a byte address."""
    args = ["write", str(address), str(value)]
    if session is not None:
        args += ["--session", _value(session)]
    return _text(args)


@mcp.tool(annotations=_CHANGES_BOARD)
def release_board(session: str | None = None) -> str:
    """End your session and wipe its board. Takes about a minute to finish."""
    args = ["reset"]
    if session is not None:
        args += ["--session", _value(session)]
    return _text(args)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
