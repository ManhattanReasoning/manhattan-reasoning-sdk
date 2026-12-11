import asyncio
import subprocess

import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402

from manhattan_reasoning_gym import mcp_server  # noqa: E402


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MRG_MCP_ROOT", str(tmp_path))
    (tmp_path / "design.py").write_text("")
    return tmp_path


def _fake_mrg(monkeypatch, stdout="", stderr="", code=0):
    calls = []

    def fake(args, timeout=0):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    monkeypatch.setattr(mcp_server, "_mrg", fake)
    return calls


def _call(name, arguments=None):
    async def go():
        async with Client(mcp_server.mcp) as client:
            return await client.call_tool(name, arguments or {})

    return asyncio.run(go())


def test_tools_are_listed():
    async def go():
        async with Client(mcp_server.mcp) as client:
            return await client.list_tools()

    names = {tool.name for tool in asyncio.run(go()).tools}
    assert {"synthesize", "place_and_route", "start_run", "release_board"} <= names


def test_failed_build_still_returns_its_report(project, monkeypatch):
    calls = _fake_mrg(monkeypatch, stdout='{"ok": false}', code=1)
    result = _call("synthesize", {"design_path": "design.py"})
    assert not result.is_error
    assert result.structured_content == {"ok": False}
    assert calls == [["synth", str((project / "design.py").resolve())]]


def test_cli_error_reaches_the_agent(project, monkeypatch):
    _fake_mrg(monkeypatch, stderr="error: Docker not found", code=1)
    result = _call("synthesize", {"design_path": "design.py"})
    assert result.is_error
    assert "Docker not found" in result.content[0].text


@pytest.mark.parametrize("path", ["../outside.py", "/etc/hosts"])
def test_files_outside_the_project_are_refused(project, monkeypatch, path):
    calls = _fake_mrg(monkeypatch)
    assert _call("start_run", {"app_path": path}).is_error
    assert calls == []


def test_option_lookalikes_are_refused(monkeypatch):
    calls = _fake_mrg(monkeypatch)
    assert _call("job_logs", {"job_id": "--api-url=x"}).is_error
    assert calls == []


def test_run_is_started_and_polled(project):
    (project / "app.py").write_text("print('hello')\n")
    run_id = _call("start_run", {"app_path": "app.py"}).structured_content["run_id"]
    mcp_server._runs[run_id].process.wait(timeout=60)
    status = _call("run_status", {"run_id": run_id}).structured_content
    # The file defines no App, so the CLI stops before touching the cloud.
    assert status["state"] == "failed"
    assert "no manhattan_reasoning_gym.App" in status["output"]
