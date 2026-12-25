"""mrg CLI entry point."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import importlib.util
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

from . import _client, _credentials, _share, _transport

# ── terminal colour helpers ──────────────────────────────────────────────────

_RESET  = "\033[0m"
_BOLD   = "\033[1m"
_RED    = "\033[31m"
_GREEN  = "\033[32m"
_YELLOW = "\033[33m"
_CYAN   = "\033[36m"
_MAGENTA = "\033[35m"
_DIM    = "\033[2m"

_USE_COLOR = sys.stdout.isatty()


def _c(text: str, *codes: str) -> str:
    if not _USE_COLOR:
        return text
    return "".join(codes) + text + _RESET


_STATE_COLOR = {
    "idle":         _GREEN,
    "programming":  _YELLOW,
    "reserved":     _CYAN,
    "error":        _RED,
    "dirty":        _MAGENTA,
}

_JOB_COLOR = {
    "queued":    _YELLOW,
    "running":   _YELLOW,
    "complete":  _GREEN,
    "failed":    _RED,
    "cancelled": _DIM,
}


def _fmt_state(s: str) -> str:
    return _c(s, _BOLD, _STATE_COLOR.get(s, ""))


def _fmt_status(s: str) -> str:
    return _c(s, _JOB_COLOR.get(s, ""))


def _fmt_id(s: str | None) -> str:
    if s is None:
        return _c("-", _DIM)
    # Show first 8 chars of UUID so rows stay narrow
    return _c(s[:8] + "…", _DIM)


def _short(session_id: str | None) -> str:
    """The first 8 characters of a session id -- enough to tell yours apart,
    and accepted anywhere a session id is."""
    return session_id[:8] if session_id else "-"


# ── helpers ──────────────────────────────────────────────────────────────────

def _creds(args: argparse.Namespace) -> tuple[str, str]:
    api_url = args.api_url or _client.DEFAULT_API_URL
    # Precedence: explicit flag > env var > stored login.
    api_key = (
        args.api_key
        or os.environ.get("MRG_API_KEY")
        or _credentials.load_or_collect(api_url)
        or ""
    )
    if not api_key:
        sys.exit(_no_key_message(api_url))
    return api_key, api_url


def _no_key_message(api_url: str) -> str:
    pending = _credentials.load_pending(api_url)
    if pending:
        return (
            "error: not logged in yet: the login link hasn't been approved.\n"
            f"  open {pending['url']} and click Authorize,\n"
            "  then run 'mrg login --wait' (it returns once approved)"
        )
    return (
        "error: no API key found.\n"
        "  run 'mrg login', set $MRG_API_KEY, or pass --api-key"
    )


def _creds_optional(args: argparse.Namespace) -> tuple[str, str]:
    """Same resolution as _creds, but never exits.

    Job status and logs by id are public read endpoints -- the orchestrator
    doesn't check the key for them -- so a caller with no stored login
    shouldn't be blocked from reading them. Session status needs a key:
    without one the server answers 401, which ``_request_failed`` turns into a
    sign-in hint. Anything that mutates state goes through _creds.
    """
    api_url = args.api_url or _client.DEFAULT_API_URL
    api_key = (
        args.api_key
        or os.environ.get("MRG_API_KEY")
        or _credentials.load_or_collect(api_url)
        or ""
    )
    return api_key, api_url


def _load_user_module(path: str):
    p = Path(path).resolve()
    if not p.exists():
        sys.exit(f"error: file not found: {path}")
    spec = importlib.util.spec_from_file_location("_mrg_user", p)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(p.parent))
    spec.loader.exec_module(mod)
    return mod


# ── subcommand handlers ──────────────────────────────────────────────────────

def _exchange_failure(e: requests.HTTPError) -> str:
    status = e.response.status_code if e.response is not None else "?"
    detail = ""
    try:
        detail = e.response.json().get("detail", {}).get("message", "")
    except Exception:
        pass
    return f"error: token exchange failed ({status}). {detail}".rstrip()


def _can_open_browser() -> bool:
    """Whether a graphical browser is likely: never a console one (lynx,
    w3m) in a headless sandbox, which would take over the terminal."""
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _wait_for_approval(poll_token: str, api_url: str, expires_at: float) -> dict:
    """Poll until the login is approved; exit if it is cancelled or expires."""
    print(_c("Waiting for approval... (Ctrl-C to cancel)", _DIM), flush=True)
    interval = 2
    deadline = time.monotonic() + max(0.0, expires_at - time.time())
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            result = _client.cli_login_poll(poll_token, api_url)
        except requests.RequestException:
            continue  # a blip; the login is still there on the next poll
        status = result.get("status")
        if status == "ok":
            return result
        if status == "denied":
            _credentials.clear_pending(api_url)
            sys.exit("error: login was cancelled in the dashboard")
        if status == "expired":
            break
    _credentials.clear_pending(api_url)
    sys.exit("error: the login link expired; run 'mrg login' again")


def _not_yet(url: str, first: bool) -> None:
    """No terminal: hand over the link and exit, instead of blocking."""
    lead = "Open this link to log in:" if first else "Not approved yet. Open:"
    print(
        f"{lead}\n\n  {url}\n\n"
        "Click Authorize there. To finish, run 'mrg login --wait': it returns\n"
        "as soon as the link is approved (the link lasts 10 minutes).",
        flush=True,
    )
    sys.exit(0)


def _link_login(api_url: str, open_browser: bool, wait: bool) -> dict | None:
    """Log in by opening a link: approve in the dashboard, where you are
    signed in with GitHub already. Only ever talks to ``api_url``, so it
    works where github.com is out of reach (agent sandboxes, CI proxies).

    ``wait``: block until approved (a terminal). Otherwise print the link and
    exit; the next ``mrg login`` (or any command needing a key) collects it.

    Returns the ``{"api_key", "github_username"}`` result, or None if the
    server doesn't have link login (an older orchestrator).
    """
    pending = _credentials.load_pending(api_url)
    if pending is not None:
        try:
            result = _client.cli_login_poll(pending["poll_token"], api_url)
        except requests.RequestException as e:
            sys.exit(f"error: could not reach {api_url}: {e}")
        status = result.get("status")
        if status == "ok":
            return result
        if status == "denied":
            _credentials.clear_pending(api_url)
            sys.exit(
                "error: login was cancelled in the dashboard;"
                " run 'mrg login' again for a new link"
            )
        if status == "pending":
            if not wait:
                _not_yet(pending["url"], first=False)
            print(f"\nOpen this link to log in:\n\n  {_c(pending['url'], _BOLD)}\n")
            return _wait_for_approval(
                pending["poll_token"], api_url, float(pending["expires_at"])
            )
        _credentials.clear_pending(api_url)  # expired: start a new one

    try:
        start = _client.cli_login_start(api_url)
    except _client.LinkLoginUnsupported:
        return None
    except requests.RequestException as e:
        sys.exit(f"error: could not start login at {api_url}: {e}")

    url = start["url"]
    expires_in = int(start.get("expires_in", 600))
    _credentials.save_pending(api_url, start["poll_token"], url, expires_in)
    if open_browser and _can_open_browser():
        import webbrowser

        with contextlib.suppress(Exception):
            webbrowser.open(url)
    if not wait:
        _not_yet(url, first=True)
    print(f"\nOpen this link to log in:\n\n  {_c(url, _BOLD)}\n", flush=True)
    return _wait_for_approval(start["poll_token"], api_url, time.time() + expires_in)


def cmd_login(args: argparse.Namespace) -> None:
    import requests

    from . import _oauth

    api_url = args.api_url or _client.DEFAULT_API_URL
    result = None

    # 1. An explicit PAT is exchanged as given; a failure is final.
    if args.github_token:
        try:
            result = _client.exchange_github_token(args.github_token, api_url)
        except requests.HTTPError as e:
            sys.exit(_exchange_failure(e))

    # 2. $GITHUB_TOKEN may not be yours to exchange: agent sandboxes and CI
    #    set one that GitHub (or a proxy) only honors from inside. If the
    #    server refuses it, say so and log in another way.
    #    Not again while a link login is pending: it was refused last time.
    env_token = os.environ.get("GITHUB_TOKEN")
    if (
        result is None
        and env_token
        and not args.client_id
        and _credentials.load_pending(api_url) is None
    ):
        try:
            result = _client.exchange_github_token(env_token, api_url)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status not in (401, 403):
                sys.exit(_exchange_failure(e))
            print(
                f"{_c('warning:', _YELLOW)} the server refused $GITHUB_TOKEN"
                f" ({status}); logging in with a link instead",
                file=sys.stderr,
                flush=True,
            )

    # 3. The default: open a link, approve in the dashboard. --client-id asks
    #    for GitHub's device flow instead.
    if result is None and not args.client_id:
        result = _link_login(
            api_url,
            open_browser=not args.no_browser,
            wait=args.wait or sys.stdout.isatty(),
        )

    # 4. An older server without link login: GitHub's device flow, run from
    #    here (needs github.com), or paste a token.
    if result is None:
        github_token = None
        client_id = (
            args.client_id
            or os.environ.get("MRG_GITHUB_CLIENT_ID")
            or _oauth.DEFAULT_CLIENT_ID
        )
        if client_id:
            try:
                github_token = _oauth.device_flow_token(
                    client_id,
                    on_prompt=lambda m: print(f"\n  {_c(m, _BOLD)}\n", flush=True),
                )
            except (_oauth.DeviceFlowError, requests.HTTPError) as e:
                sys.exit(f"error: GitHub device login failed: {e}")
        else:
            print(
                "Paste a GitHub token (a personal access token with no scopes is\n"
                "sufficient — it's only used to read your username). Input is hidden.\n"
                "Create one at: https://github.com/settings/tokens"
            )
            github_token = getpass.getpass("GitHub token: ").strip()
        if not github_token:
            sys.exit("error: no GitHub token provided")
        try:
            result = _client.exchange_github_token(github_token, api_url)
        except requests.HTTPError as e:
            sys.exit(_exchange_failure(e))

    _credentials.clear_pending(api_url)
    path = _credentials.save(api_url, result["api_key"], result["github_username"])
    print(
        f"{_c('✓', _GREEN)} logged in as {_c(result['github_username'], _BOLD)} "
        f"@ {api_url}\n  credentials saved to {path}"
    )


def cmd_logout(args: argparse.Namespace) -> None:
    api_url = args.api_url or _client.DEFAULT_API_URL
    api_key = _credentials.load(api_url)
    if not api_key:
        print(f"not logged in to {api_url}")
        return

    # Best-effort server-side revocation; clear the local key regardless.
    try:
        _client.revoke_key(api_key, api_url)
    except Exception as e:
        print(_c(f"warning: server-side revoke failed: {e}", _YELLOW))

    _credentials.clear(api_url)
    print(f"{_c('✓', _GREEN)} logged out of {api_url}")


def cmd_run(args: argparse.Namespace) -> None:
    from . import _app

    _app._registry.clear()
    _load_user_module(args.file)

    if not _app._registry:
        sys.exit("error: no manhattan_reasoning_gym.App found in file")

    app = _app._registry[-1]

    if getattr(args, "fpga_id", None) is not None:
        sys.exit(
            "error: --fpga-id was removed: the server picks the board and you "
            "reach it through your session.\n"
            "  'mrg run --no-program' reconnects to the session you hold; "
            "--session ID picks one if you hold several."
        )
    if args.sys_clk_freq is not None:
        app.sys_clk_freq = args.sys_clk_freq
    if args.timing_target_mhz is not None:
        app.timing_target_mhz = args.timing_target_mhz
    if getattr(args, "solve_cycle_counter", False):
        app.solve_cycle_counter = True
    if getattr(args, "peripherals", None):
        app.peripherals = _app._peripheral_names(
            list(app.peripherals or []) + args.peripherals
        )
    if getattr(args, "flash_image", None):
        app.flash_image = args.flash_image
    if getattr(args, "sources", None):
        app.sources = list(app.sources or []) + args.sources
    if getattr(args, "include_dir", None) is not None:
        app.include_dir = args.include_dir
    if args.top is not None:
        app.top = args.top
    if args.transport is not None:
        app.transport = args.transport
    if getattr(args, "local", None) is not None:
        app.local = args.local
    if getattr(args, "build_dir", None) is not None:
        app.build_dir = args.build_dir
    if getattr(args, "build_timeout", None) is not None:
        app.build_timeout = args.build_timeout
    if getattr(args, "build_platform", None) is not None:
        app.build_platform = args.build_platform
    if getattr(args, "rebuild", False):
        app.rebuild = True
    if args.api_url:
        app.api_url = args.api_url
    if args.api_key:
        app.api_key = args.api_key
    elif not app.api_key:
        # Fall back to a stored login for the app's orchestrator URL.
        app.api_key = _credentials.load_or_collect(app.api_url) or ""
    if not app.api_key:
        sys.exit(_no_key_message(app.api_url))

    if not app._entrypoint:
        sys.exit("error: no @app.local_entrypoint() found in file")

    # Checked before anything is built.
    share = getattr(args, "share", False)
    if share and not getattr(args, "view", False):
        sys.exit(
            "error: --share goes with --view: "
            f"mrg run {args.file} --view --share"
        )

    wanted = getattr(args, "session", None)
    if wanted is not None or args.no_program:
        # Reconnect to a session you hold instead of building.
        app.session_id = _resolve_session(wanted, app.api_key, app.api_url)
        app._programmed = True
    else:
        from ._build_choice import BuildModeError, LocalBuildUnavailable

        try:
            app._program()
        except LocalBuildUnavailable as exc:
            sys.exit(f"error: {exc.cli_message()}")
        except (BuildModeError, _app.UnknownPeripheral) as exc:
            sys.exit(f"error: {exc}")
        except (_client.LocalBuildAPIError, requests.HTTPError) as exc:
            message = _refusal_message(exc)
            if message is None:
                raise
            sys.exit(message)

    link = None
    if share:
        # The board is up: share it now, before the entrypoint runs (which
        # may never return). The script's own connection is relayed next to
        # the share page, so it keeps working; no local viewer is opened.
        link = _share_board(app, getattr(args, "share_mode", None))
    viewer = None
    if getattr(args, "view", False) and not share:
        try:
            viewer = app.show(mode=args.view_mode)
        except (LookupError, RuntimeError, ConnectionError) as exc:
            sys.exit(f"error: --view: {exc}")
        print(f"[{app.name}] live view: {viewer.url}", flush=True)
    try:
        app._entrypoint()
    finally:
        if viewer is not None:
            if viewer.running:
                print(
                    f"[{app.name}] live view still open at {viewer.url} "
                    "(Ctrl-C to stop; the board stays reserved)",
                    flush=True,
                )
                viewer.wait()
            viewer.close()
            if viewer.error:
                print(f"[{app.name}] live view stopped: {viewer.error}", flush=True)
    if link is not None:
        print(
            f"[{app.name}] still shared at {link.url or 'the link above'} "
            "until you run "
            "'mrg reset' or the session reaches its time limit",
            flush=True,
        )


def _open_in_browser(url: str) -> None:
    """Open ``url`` unless $MRG_NO_BROWSER is set or there is no browser."""
    if os.environ.get("MRG_NO_BROWSER", "") not in ("", "0"):
        return
    if not _can_open_browser():
        return
    import webbrowser

    with contextlib.suppress(Exception):
        webbrowser.open(url)


def _when(value: datetime | None) -> str:
    if value is None:
        return "when the session ends"
    return value.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


def _who(mode: str) -> str:
    if mode == "play":
        return "anyone with the link can watch and play"
    return "anyone with the link can watch"


def _print_share(link: _share.ShareLink, *, created: bool = False) -> None:
    head = "share link created" if created else "share link"
    print(f"{head} ({link.mode}: {_who(link.mode)}):")
    if link.url:
        print(f"\n  {_c(link.url, _BOLD)}\n")
    else:
        print(
            "\n  (the server can't show this link any more: its signing key "
            "changed.\n   'mrg share --revoke', then 'mrg share', makes a "
            "new one)\n"
        )
    shares = _channels_text(link.channels)
    if shares:
        print(f"  {'shares:':<13} {shares}")
    print(
        f"  {'lasts until:':<13} {_when(link.ends_at)} "
        "(the session's limit; 'mrg reset' ends it sooner)"
    )
    seats = f" of {link.max_viewers}" if link.max_viewers else ""
    print(f"  {'watching:':<13} {link.viewers}{seats}")
    other = "--watch" if link.mode == "play" else "--play"
    print(_c(
        f"  'mrg share {other}' switches it, 'mrg share --revoke' ends it",
        _DIM,
    ))


def _channels_text(channels: list[_share.Channel]) -> str:
    """``screen (image 160x120), keys (keys)``: what a link shares, one
    entry per channel, by name and view (or kind, for a channel without a
    view). Kinds and views the SDK doesn't know are shown as given."""
    words = []
    for ch in channels:
        hint = ch.view or ch.kind or ""
        if ch.view == "image" and ch.get("width") and ch.get("height"):
            hint += f" {ch['width']}x{ch['height']}"
        name = ch.name or (f"#{ch.id}" if ch.id is not None else "?")
        words.append(f"{name} ({hint})" if hint else name)
    return ", ".join(words)


def _share_board(app, mode: str | None) -> _share.ShareLink:
    """``mrg run --view --share``: make the link, print and open it."""
    try:
        link = app.share(mode)
    except _share.ShareError as exc:
        sys.exit(
            f"error: --share: {exc}\n"
            "  the board stays reserved: 'mrg share' tries again, "
            "'mrg reset' frees it"
        )
    except requests.RequestException as exc:
        sys.exit(
            f"error: --share: could not reach the server ({exc})\n"
            "  the board stays reserved: 'mrg share' tries again, "
            "'mrg reset' frees it"
        )
    print(f"[{app.name}] ", end="")
    _print_share(link)
    if link.url:
        _open_in_browser(link.url)
    print(
        f"[{app.name}] the game stays up for whoever has the link until you "
        "run 'mrg reset' or the session reaches its time limit",
        flush=True,
    )
    return link


def cmd_share(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    session = _resolve_session(getattr(args, "session", None), api_key, api_url)
    try:
        if args.revoke:
            if _share.revoke(session, api_key, api_url):
                print("share link revoked: the page no longer works, and "
                      "everyone watching was disconnected")
            else:
                print("this session has no share link")
            return
        data, created = _share.create(session, args.mode or "watch", api_key, api_url)
        if not created and args.mode and data.get("mode") != args.mode:
            data = _share.set_mode(session, args.mode, api_key, api_url)
    except _share.ShareError as exc:
        sys.exit(f"error: {exc}")
    except requests.RequestException as exc:
        sys.exit(f"error: could not reach the server ({exc})")
    if args.json:
        print(json.dumps(data, indent=2))
        return
    _print_share(
        _share.ShareLink.from_json(data, session, api_key, api_url),
        created=created,
    )


#: A line of advice after the server's message, for refusals it helps with.
_REFUSAL_HINTS = {
    "board_quota_exceeded": (
        "see 'mrg status'; 'mrg reset --session ID' releases a board, "
        "'mrg cancel JOB' cancels a build"
    ),
}


def _refusal_message(exc: Exception) -> str | None:
    """The ``error: ...`` text for a request the server deliberately refused
    (an error code and a message: board quota, billing, an inactive account,
    no capacity) or for not being signed in; None for anything else (a
    server crash, a proxy's error page, a refusal we don't expect), which
    keeps its traceback."""
    bitstream, reused = None, False
    if isinstance(exc, _client.LocalBuildAPIError):
        status, code, message = exc.status, exc.code, exc.message
        bitstream, reused = exc.bitstream, getattr(exc, "reused", False)
        structured = code != "http_error"
    else:
        refusal = _client.server_refusal(exc.response)
        status = exc.response.status_code if exc.response is not None else None
        structured = refusal is not None
        if structured:
            status, code, message = refusal
    if status == 401:
        return (
            "error: this needs you to be signed in.\n"
            "  run 'mrg login', set $MRG_API_KEY, or pass --api-key"
        )
    if not structured or not (400 <= status < 500 or status == 503):
        return None
    lines = [f"error: {message} ({status} {code})"]
    if code in _REFUSAL_HINTS:
        lines.append(f"  {_REFUSAL_HINTS[code]}")
    if bitstream is not None and reused:
        lines.append(
            f"  nothing was rebuilt: the saved build at {bitstream} was reused "
            "and is still there; run the same command again to flash it"
        )
    elif bitstream is not None:
        lines.append(
            f"  the bitstream was built and is kept at {bitstream}; run the "
            "same command again to flash it (an unchanged design isn't rebuilt)"
        )
    return "\n".join(lines)


def _print_server_version(api_url: str) -> None:
    try:
        health = _client.get_health(api_url)
        commit = health.get("git_commit")
        if not isinstance(commit, str) or not commit:
            commit = "unknown"
        elif health.get("git_dirty") is True:
            commit += " (modified source)"
    except (requests.RequestException, ValueError):
        commit = "unavailable"
    print(f"  server commit: {commit}")


def _elapsed_since(value, now: datetime, end=None) -> str:
    """Format a timestamp duration; legacy or invalid values stay unknown."""
    try:
        start = datetime.fromisoformat(value)
        stop = datetime.fromisoformat(end) if end is not None else now
        if start.tzinfo is None or stop.tzinfo is None:
            return "-"
        seconds = max(0, int((stop - start).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return "-"
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _job_elapsed(job: dict, now: datetime) -> str:
    terminal = job.get("status") in {"complete", "failed", "cancelled"}
    if terminal and not job.get("updated_at"):
        return "-"
    return _elapsed_since(
        job.get("created_at"), now,
        job.get("updated_at") if terminal else None,
    )


def _print_active_builds(api_key: str, api_url: str, now: datetime) -> None:
    # Builds run without a board until flashing, so a board-only table misses them.
    try:
        jobs = _client.list_jobs(api_key, api_url, timeout=3)
    except (requests.RequestException, ValueError):
        print("  Your active builds: unavailable")
        return
    active = [
        j for j in jobs if j.get("type") == "build_and_program"
        and j.get("status") in {"queued", "running"}
    ]
    if not active:
        return
    print("  Your active builds (elapsed since submission, including waiting):")
    for job in active:
        stage = job.get("build_stage") or job["status"]
        print(f"  {_fmt_id(job['job_id'])}  {_job_elapsed(job, now)}  {stage}")
    print()


def _request_failed(exc: requests.HTTPError) -> None:
    """Exit with a readable message for the errors a user can hit (not signed
    in; a session that is over or isn't theirs; an admin-only command);
    re-raise anything else."""
    status = exc.response.status_code if exc.response is not None else None
    if status == 401:
        sys.exit(
            "error: this needs you to be signed in.\n"
            "  run 'mrg login', set $MRG_API_KEY, or pass --api-key"
        )
    if status == 404:
        sys.exit(
            "error: no such session, it has ended, or it isn't yours.\n"
            "  'mrg status' lists the sessions you hold."
        )
    if status in (403, 410):
        sys.exit("error: --board is for operators (admin accounts) only.")
    raise exc


def _resolve_session(wanted: str | None, api_key: str, api_url: str) -> str:
    """The session id to act on: ``wanted`` (a full id, or the 8-character
    prefix 'mrg status' shows), else the one session you hold."""
    if wanted is not None and len(wanted) >= 32:
        return wanted
    if wanted is not None and wanted.isdigit() and len(wanted) < 8:
        sys.exit(
            f"error: {wanted!r} looks like a board number. Boards aren't "
            "addressed by number any more; 'mrg status' lists your sessions."
        )
    try:
        sessions = _client.list_sessions(api_key, api_url)
    except requests.HTTPError as exc:
        _request_failed(exc)
    ids = [s["session_id"] for s in sessions]
    by_id = {s["session_id"]: s for s in sessions}
    if wanted is not None:
        ids = [i for i in ids if i.startswith(wanted)]
        if len(ids) == 1:
            return ids[0]
        if not ids:
            sys.exit(
                f"error: you hold no session starting with {wanted!r}.\n"
                "  'mrg status' lists the sessions you hold."
            )
        sys.exit(
            f"error: {wanted!r} matches several of your sessions; give more of it."
        )
    if len(ids) == 1:
        return ids[0]
    if not ids:
        sys.exit(
            "error: you don't hold a board right now. 'mrg run' gets you one."
        )
    now = datetime.now(UTC)
    lines = []
    for i in ids:
        s = by_id[i]
        line = f"  {_short(i)}  held for {_elapsed_since(s.get('created_at'), now)}"
        if s.get("peripherals"):
            line += f"  board has: {', '.join(s['peripherals'])}"
        lines.append(line)
    sys.exit(
        "error: you hold several sessions; pick one with --session:\n"
        + "\n".join(lines)
    )


def _without_board(value):
    """``value`` with every ``fpga_id`` key removed.

    The server sends board ids to admins only, so without this an admin's
    ``mrg job``/``mrg jobs``/``mrg status`` would show which board a session
    landed on while everyone else's never does. Those commands print the
    same thing for every caller; board ids belong to ``mrg admin`` and
    ``mrg status --board/--boards``.
    """
    if isinstance(value, dict):
        return {k: _without_board(v) for k, v in value.items() if k != "fpga_id"}
    if isinstance(value, list):
        return [_without_board(v) for v in value]
    return value


def _target(args: argparse.Namespace, api_key: str, api_url: str):
    """What a board command acts on: an admin's --board, else your session."""
    board = getattr(args, "board", None)
    if board is not None:
        return board
    return _resolve_session(getattr(args, "session", None), api_key, api_url)


def _print_session(d: dict, now: datetime) -> None:
    print(f"\n  session {d['session_id']}")
    print(f"  {'state:':<14} {_fmt_state(d['state'])}")
    print(f"  {'held for:':<14} {_elapsed_since(d.get('created_at'), now)}")
    print(f"  {'expires at:':<14} {d.get('expires_at', '-')}")
    if "peripherals" in d:
        print(f"  {'peripherals:':<14} {', '.join(d['peripherals']) or '-'}")
    cj = d.get("current_job_id")
    print(f"  {'current job:':<14} {_c(cj, _DIM) if cj else _c('-', _DIM)}")
    if cj:
        job_age = _elapsed_since(d.get("current_job_created_at"), now)
        print(f"  {'job age:':<14} {job_age}")
    print()


def _print_board(d: dict, now: datetime) -> None:
    """One board, by id (the admin view)."""
    sess = d.get("session") or {}
    print(f"\n  board {d['fpga_id']}")
    print(f"  {'state:':<14} {_fmt_state(d['state'])}")
    owner = d.get("owner")
    print(f"  {'owner:':<14} {owner if owner else _c('-', _DIM)}")
    if sess:
        print(f"  {'session:':<14} {sess.get('session_id', '-')}")
        print(f"  {'expires at:':<14} {sess.get('expires_at', '-')}")
        print(f"  {'held for:':<14} {_elapsed_since(sess.get('created_at'), now)}")
    else:
        print(f"  {'session:':<14} {_c('-', _DIM)}")
    cj = d.get("current_job_id")
    print(f"  {'current job:':<14} {_c(cj, _DIM) if cj else _c('-', _DIM)}")
    if cj:
        job_age = _elapsed_since(d.get("current_job_created_at"), now)
        print(f"  {'job age:':<14} {job_age}")
    print()


def _print_fleet(fpgas: list[dict], now: datetime) -> None:
    """Every board (the admin view)."""
    header = (
        f"  {'BOARD':>5}  {'STATE':<14}  {'OWNER':<12}  "
        f"{'HELD FOR':<12}  {'JOB AGE':<12}  CURRENT JOB"
    )
    print()
    print(_c(header, _BOLD))
    print(_c("  " + "─" * (len(header) - 2), _DIM))
    for d in fpgas:
        owner = d.get("owner") or "-"
        held_for = _elapsed_since((d.get("session") or {}).get("created_at"), now)
        job_age = _elapsed_since(d.get("current_job_created_at"), now)
        print(
            f"  {d['fpga_id']:>5}  {_fmt_state(d['state']):<14}  {owner:<12}  "
            f"{held_for:<12}  {job_age:<12}  {_fmt_id(d.get('current_job_id'))}"
        )
    print()


def cmd_status(args: argparse.Namespace) -> None:
    positional = getattr(args, "session_arg", None)
    if positional is not None:
        if getattr(args, "session", None) not in (None, positional):
            sys.exit("error: give the session once (SESSION or --session ID)")
        args.session = positional  # `mrg status <id>`
    api_key, api_url = _creds_optional(args)
    now = datetime.now(UTC)
    board = getattr(args, "board", None)
    try:
        if getattr(args, "boards", False):
            data = _client.list_fpgas(api_key, api_url)
        elif board is not None:
            data = _client.get_fpga(board, api_key, api_url)
        elif getattr(args, "session", None) is not None:
            sid = _resolve_session(args.session, api_key, api_url)
            data = _without_board(_client.get_session(sid, api_key, api_url))
        else:
            data = _without_board(_client.list_sessions(api_key, api_url))
    except requests.HTTPError as exc:
        _request_failed(exc)
    if args.json:
        print(json.dumps(data, indent=2))
        return
    _print_server_version(api_url)
    if getattr(args, "boards", False):
        _print_fleet(data, now)
        return
    if board is not None:
        _print_board(data, now)
        return
    if getattr(args, "session", None) is not None:
        _print_session(data, now)
        return
    if not data:
        print("\n  You don't hold a board right now. 'mrg run' gets you one.\n")
        if api_key:
            _print_active_builds(api_key, api_url, now)
        return
    header = (
        f"  {'SESSION':<10}  {'STATE':<14}  {'HELD FOR':<12}  "
        f"{'JOB AGE':<12}  CURRENT JOB"
    )
    print()
    print(_c(header, _BOLD))
    print(_c("  " + "─" * (len(header) - 2), _DIM))
    for d in data:
        held_for = _elapsed_since(d.get("created_at"), now)
        job_age = _elapsed_since(d.get("current_job_created_at"), now)
        print(
            f"  {_short(d['session_id']):<10}  {_fmt_state(d['state']):<14}  "
            f"{held_for:<12}  {job_age:<12}  {_fmt_id(d.get('current_job_id'))}"
        )
        if d.get("peripherals"):
            print(_c(f"  {'':<10}  board has: {', '.join(d['peripherals'])}", _DIM))
    print()
    if api_key:
        _print_active_builds(api_key, api_url, now)


# ``mrg jobs --type`` values -> the job types they show.
_JOB_TYPES = {
    "build": {"build_and_program"},
    "run": {"run"},
    "reset": {"reset"},
    "all": None,  # no filter
}
_DEFAULT_JOBS_LIMIT = 10


def cmd_jobs(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    jobs = _without_board(_client.list_jobs(api_key, api_url, status=args.status))
    if args.json:
        # The server's response, unfiltered apart from board ids (which only
        # admins are sent; see _without_board): scripts depend on its shape.
        print(json.dumps(jobs, indent=2))
        return

    # The table shows your most recent builds by default. Every app.read()/
    # app.write() over HTTP is its own `run` job, so an unfiltered history is
    # mostly those, with the builds you're looking for buried among them.
    job_type = getattr(args, "type", "build") or "build"
    wanted = _JOB_TYPES[job_type]
    matching = [d for d in jobs if wanted is None or d.get("type") in wanted]
    limit = None if getattr(args, "all", False) else getattr(
        args, "limit", _DEFAULT_JOBS_LIMIT
    )
    shown = matching if limit is None else matching[:limit]

    if not shown:
        what = "jobs" if wanted is None else f"{job_type} jobs"
        hint = "" if wanted is None else " (try --type all)"
        print(f"\n  no {what}{hint}\n")
        return
    now = datetime.now(UTC)
    header = (
        f"  {'JOB_ID':<10}  {'TYPE':<18}  {'STATUS':<10}  "
        f"{'SESSION':<9}  {'ELAPSED':<12}  CREATED"
    )
    sep    = "  " + "─" * (len(header) - 2)
    print()
    print(_c(header, _BOLD))
    print(_c(sep, _DIM))
    for d in shown:
        print(
            f"  {_fmt_id(d['job_id']):<10}  "
            f"{d['type']:<18}  "
            f"{_fmt_status(d['status']):<10}  "
            f"{_short(d.get('session_id')):<9}  "
            f"{_job_elapsed(d, now):<12}  "
            f"{d['created_at']}"
        )
    hidden = []
    if len(matching) > len(shown):
        hidden.append(f"{len(matching) - len(shown)} older (-n N or --all)")
    if len(jobs) > len(matching):
        hidden.append(f"{len(jobs) - len(matching)} of other types (--type all)")
    if hidden:
        print(_c(f"\n  showing the {len(shown)} most recent; hidden: "
                 + ", ".join(hidden), _DIM))
    print()


def cmd_peripherals(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    try:
        catalog = _client.peripheral_catalog(api_key, api_url)
    except _client.PeripheralsUnsupported as exc:
        sys.exit(f"error: {exc}")
    except requests.HTTPError as exc:
        _request_failed(exc)
    if args.json:
        print(json.dumps(catalog, indent=2))
        return
    offered = catalog["peripherals"]
    standard = ", ".join(
        f"{s['kind']} ({s['part']}, {s['header']})" for s in catalog["standard"]
    )
    if standard:
        print(f"\n  Standard on every board (no need to ask): {standard}")
    if not offered:
        print("\n  No board has any peripherals right now.\n")
        return
    header = f"  {'NAME':<12}  {'KIND':<10}  {'BUS':<6}  {'AVAILABLE NOW'}"
    print()
    print(_c(header, _BOLD))
    print(_c("  " + "─" * (len(header) - 2), _DIM))
    for p in offered:
        bus = p.get("bus") or "-"
        now = _client.peripheral_available(p)
        print(
            f"  {p['name']:<12}  {p['kind']:<10}  {bus:<6}  "
            + (_c("yes", _GREEN) if now else _c("no (a build waits for one)", _YELLOW))
        )
        details = []
        if p.get("address"):
            details.append(f"address {p['address']}")
        if p.get("io_voltage"):
            details.append(f"{p['io_voltage']} I/O")
        if details:
            print(_c(f"      {', '.join(details)}", _DIM))
        for signal, pin in sorted((p.get("pins") or {}).items()):
            where = pin.get("site", "?")
            if pin.get("header_pin"):
                where += f"  ({pin['header_pin']})"
            print(_c(f"      {signal:<8} {where}", _DIM))
        if p.get("notes"):
            print(_c(f"      {p['notes']}", _DIM))
    print(
        "\n  Ask for one with App(..., peripherals=[\"NAME\"]) or "
        "'mrg run --peripheral NAME'.\n"
        "  Without one you get a board that has none, unless only boards "
        "with peripherals are free.\n"
    )


def _job_id(args: argparse.Namespace, api_key: str, api_url: str) -> str:
    """The full job id for ``args.job_id``, which may be the short form
    ``mrg jobs`` prints (a unique prefix)."""
    try:
        return _client.resolve_job_id(args.job_id, api_key, api_url)
    except ValueError as exc:
        sys.exit(f"error: {exc}.\n  'mrg jobs' lists your jobs.")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            sys.exit(
                "error: a short job id needs you to be signed in; pass the "
                "full id or run 'mrg login'."
            )
        raise


def cmd_job(args: argparse.Namespace) -> None:
    api_key, api_url = _creds_optional(args)
    d = _without_board(
        _client.get_job(_job_id(args, api_key, api_url), api_key, api_url)
    )
    if args.json:
        print(json.dumps(d, indent=2))
        return
    session_id = d.get("session_id")
    session_display = (
        session_id if session_id else _c("- (not on a board yet)", _DIM)
    )
    print(f"\n  {'job_id:':<14} {d['job_id']}")
    print(f"  {'session:':<14} {session_display}")
    print(f"  {'type:':<14} {d['type']}")
    print(f"  {'status:':<14} {_fmt_status(d['status'])}")
    print(f"  {'created at:':<14} {d['created_at']}")
    print(f"  {'updated at:':<14} {d['updated_at']}")
    print(f"  {'elapsed:':<14} {_job_elapsed(d, datetime.now(UTC))}")
    if isinstance(d.get("design_clock_hz"), int | float):
        mhz = d["design_clock_hz"] / 1e6
        print(f"  {'design clock:':<14} {mhz:.6f} MHz (achieved)")
    if d.get("solve_cycle_counter") is not None:
        on = "on (words 10-11)" if d["solve_cycle_counter"] else "off"
        print(f"  {'cycle counter:':<14} {on}")
    print()


def cmd_logs(args: argparse.Namespace) -> None:
    api_key, api_url = _creds_optional(args)
    text = _client.get_logs(_job_id(args, api_key, api_url), api_key, api_url)
    print(text)


def cmd_cancel(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    job_id = _job_id(args, api_key, api_url)
    try:
        _client.cancel_job(job_id, api_key, api_url)
    except requests.HTTPError as exc:
        sys.exit(_cancel_refused(exc, job_id, api_key, api_url))
    print(f"cancelled {job_id}")


def _cancel_refused(
    exc: requests.HTTPError, job_id: str, api_key: str, api_url: str
) -> str:
    """The ``error:`` text for a cancel the server refused. A job past
    cancelling (409: being flashed, or finished) may hold a board: then say
    how to release it. Anything that isn't one of the server's refusals
    keeps its traceback."""
    status = exc.response.status_code if exc.response is not None else None
    if status == 401:
        return (
            "error: this needs you to be signed in.\n"
            "  run 'mrg login', set $MRG_API_KEY, or pass --api-key"
        )
    refusal = _client.server_refusal(exc.response)
    if refusal is None:
        raise exc
    status, code, message = refusal
    text = f"error: {message} ({status} {code})"
    if status != 409:
        return text
    try:
        job = _client.get_job(job_id, api_key, api_url)
    except (requests.RequestException, ValueError):
        job = {}
    session = job.get("session_id")
    if job.get("status") in ("failed", "cancelled"):
        return text
    if session and _session_live(session, api_key, api_url):
        return (
            f"{text}\n  its board is still yours; release it with: "
            f"mrg reset --session {session}"
        )
    if session:
        return text  # flashed, and that session has ended: nothing held
    return (
        f"{text}\n  it is being flashed; once it is, release its board with "
        "'mrg reset --session ID' (see 'mrg status')"
    )


def _session_live(session_id: str, api_key: str, api_url: str) -> bool:
    """True unless the server says the session is over (404); an error
    counts as live, so the hint to release it is never dropped wrongly."""
    try:
        _client.get_session(session_id, api_key, api_url)
    except requests.HTTPError as exc:
        return exc.response is None or exc.response.status_code != 404
    except requests.RequestException:
        return True
    return True


def cmd_reset(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    if getattr(args, "session", None) is None:
        args.session = getattr(args, "legacy_board", None)  # `mrg reset <id>`
    target = _target(args, api_key, api_url)
    try:
        d = _client.reset_session(target, api_key, api_url)
    except requests.HTTPError as exc:
        _request_failed(exc)
    print(f"reset job queued: {d['job_id']}")


def _no_board_numbers(args: argparse.Namespace, usage: str) -> None:
    """``mrg read 3 0x0`` / ``mrg write 3 0x0 1``: the old forms, which led
    with a board number."""
    if getattr(args, "extra", None) is not None:
        sys.exit(
            "error: boards aren't addressed by number any more.\n"
            f"  usage: {usage}  (acts on your session; --session ID to pick one)"
        )


def cmd_read(args: argparse.Namespace) -> None:
    _no_board_numbers(args, "mrg read ADDRESS [--count N]")
    api_key, api_url = _creds(args)
    data = _one_call(
        args, api_key, api_url, lambda t: t.read(args.address, args.count)
    )
    for i, word in enumerate(data):
        print(f"  {hex(args.address + i * 4)}: {word:#010x}")


def cmd_write(args: argparse.Namespace) -> None:
    _no_board_numbers(args, "mrg write ADDRESS VALUE")
    api_key, api_url = _creds(args)
    _one_call(args, api_key, api_url, lambda t: t.write(args.address, [args.value]))
    print(f"  {hex(args.address)} ← {args.value:#010x}")


def _one_call(args: argparse.Namespace, api_key: str, api_url: str, call):
    """Open a transport to your session (or an admin's --board), make one
    call, always close it."""
    target = _target(args, api_key, api_url)
    try:
        transport = _transport.open_transport(
            args.transport, target, api_key, api_url
        )
    except ValueError as exc:  # a bad $MRG_TRANSPORT
        sys.exit(f"error: {exc}")
    try:
        return call(transport)
    except ConnectionError as exc:
        sys.exit(f"error: {exc}")
    finally:
        transport.close()


# ── admin: board availability ────────────────────────────────────────────────

def _admin_call(call):
    """Run an admin API call, turning the expected refusals into clean exits."""
    try:
        return call()
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 401:
            sys.exit("error: not logged in -- run 'mrg login'")
        if status == 403:
            sys.exit("error: 'mrg admin' is for admins only")
        if status == 404:
            try:
                detail = e.response.json()["detail"]["message"]
            except (ValueError, KeyError, TypeError):
                detail = "this server doesn't support board online/offline yet"
            sys.exit(f"error: {detail}")
        raise


def _cell(plain: str, width: int, *codes: str) -> str:
    """``plain`` padded to ``width`` columns, then colored (so ANSI codes never
    throw off the alignment)."""
    return _c(plain.ljust(width), *codes)


def _tick(value: bool | None) -> tuple[str, str]:
    if value is None:
        return "-", _DIM
    return ("✓", _GREEN) if value else ("✗", _RED)


def _print_stack(boards: list[dict]) -> None:
    """Draw the boards as they sit in the physical stack, top first."""
    rows = []
    for d in boards:
        online = d.get("online", True)
        jtag, jtag_color = _tick(d.get("jtag_present"))
        net, net_color = _tick(d.get("network_up"))
        # absent from a server that doesn't count errors yet
        errors = d.get("errors_last_3_days")
        rows.append(
            " "
            + _cell(f"FPGA {d['fpga_id']}", 8, _BOLD)
            + _cell("● online" if online else "○ OFFLINE", 10,
                    _GREEN if online else _RED)
            + _cell(d["state"], 12, _STATE_COLOR.get(d["state"], ""))
            + "jtag " + _cell(jtag, 3, jtag_color)
            + "net " + _cell(net, 3, net_color)
            + "errors 3d "
            + _cell(
                "-" if errors is None else str(errors),
                6,
                _YELLOW if errors else _DIM,
            )
            + _cell((d.get("owner") or "")[:12], 12, _DIM)
        )
    inner = 1 + 8 + 10 + 12 + 5 + 3 + 4 + 3 + 10 + 6 + 12
    print()
    print(_c("  FPGA stack (top → bottom)", _BOLD))
    print("  ┌" + "─" * inner + "┐")
    for i, row in enumerate(rows):
        print(f"  │{row}│")
        if i < len(rows) - 1:
            print("  ├" + "─" * inner + "┤")
    print("  └" + "─" * inner + "┘")
    offline = [str(d["fpga_id"]) for d in boards if not d.get("online", True)]
    if offline:
        print(_c(f"  offline (no new builds): {', '.join(offline)}", _DIM))
    print()


def _set_online_and_report(
    fpga_id: int, online: bool, api_key: str, api_url: str, reason: str | None = None
) -> None:
    d = _admin_call(
        lambda: _client.set_fpga_online(
            fpga_id, online, api_key, api_url, reason=reason
        )
    )
    if online:
        print(f"  FPGA {fpga_id} is {_c('online', _GREEN)}: back in the build rotation")
    else:
        busy = d["state"] != "idle"
        note = (
            f" (it's {d['state']}; the current session finishes first)"
            if busy else ""
        )
        print(f"  FPGA {fpga_id} is {_c('offline', _RED)}: no new builds{note}")


def _admin_interactive(api_key: str, api_url: str) -> None:
    """Show the stack and toggle boards until the admin quits."""
    while True:
        boards = _admin_call(lambda: _client.admin_list_fpgas(api_key, api_url))
        _print_stack(boards)
        by_id = {d["fpga_id"]: d for d in boards}
        try:
            choice = input(
                "  FPGA id to toggle online/offline (Enter to refresh, q to quit): "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice in ("q", "quit", "exit"):
            return
        if not choice:
            continue
        if not choice.isdigit() or int(choice) not in by_id:
            print(_c(f"  no FPGA {choice!r} in the stack", _YELLOW))
            continue
        fpga_id = int(choice)
        online = not by_id[fpga_id].get("online", True)
        verb = "Bring FPGA {} online" if online else "Take FPGA {} offline"
        try:
            ok = input(f"  {verb.format(fpga_id)}? [y/N] ").strip().lower() == "y"
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not ok:
            continue
        try:
            reason = input("  Note for the audit log (optional): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        _set_online_and_report(fpga_id, online, api_key, api_url, reason or None)


def cmd_admin(args: argparse.Namespace) -> None:
    api_key, api_url = _creds(args)
    if args.action in ("online", "offline"):
        if not args.fpga_ids:
            sys.exit(f"error: 'mrg admin {args.action}' needs at least one FPGA id")
        reason = (getattr(args, "reason", None) or "").strip() or None
        for fpga_id in args.fpga_ids:
            _set_online_and_report(
                fpga_id, args.action == "online", api_key, api_url, reason
            )
        return
    if args.fpga_ids:
        sys.exit("error: FPGA ids go after 'online' or 'offline'")
    if getattr(args, "reason", None):
        sys.exit("error: --reason goes with 'online' or 'offline'")
    if args.json:
        boards = _admin_call(lambda: _client.admin_list_fpgas(api_key, api_url))
        print(json.dumps(boards, indent=2))
    elif sys.stdin.isatty() and sys.stdout.isatty():
        _admin_interactive(api_key, api_url)
    else:
        _print_stack(_admin_call(lambda: _client.admin_list_fpgas(api_key, api_url)))


def _local_report(mode: str, args: argparse.Namespace) -> None:
    """Run a local synth/pnr build and print the JSON report on stdout."""
    from . import _docker, _local_build

    try:
        if mode == "synth":
            rep = _local_build.synth(
                args.design, top=args.top, platform=args.build_platform
            )
        else:
            rep = _local_build.pnr(
                args.design,
                top=args.top,
                target_mhz=args.target_mhz,
                sys_clk_mhz=args.sys_clk_mhz,
                timing_target_mhz=args.timing_target_mhz,
                platform=args.build_platform,
            )
    except (
        _local_build.SandboxUnavailableError, _docker.NoPlatformVariantError
    ) as exc:
        sys.exit(f"error: {exc}")
    print(rep.to_json())
    sys.exit(0 if rep.ok else 1)


_PLATFORM_HELP = (
    "Docker platform for the local build, e.g. linux/amd64 to match the cloud "
    "build exactly (default: $MRG_BUILD_PLATFORM, else this machine's native "
    "platform, whose Fmax and bitstream can differ from the cloud's)"
)


def cmd_synth(args: argparse.Namespace) -> None:
    _local_report("synth", args)


def cmd_pnr(args: argparse.Namespace) -> None:
    _local_report("pnr", args)


# ── parser ───────────────────────────────────────────────────────────────────

def _package_version() -> str:
    from . import __version__

    return __version__


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--api-key", default=None, metavar="KEY",
                        help="API key (default: $MRG_API_KEY)")
    common.add_argument("--api-url", default=None, metavar="URL",
                        help=f"orchestrator URL (default: {_client.DEFAULT_API_URL})")
    transport_opt = argparse.ArgumentParser(add_help=False)
    transport_opt.add_argument(
        "--transport", choices=_transport.TRANSPORTS, default=None,
        help="how read/write reach the board: websocket, or http (slower; for "
             "networks that block WebSockets). Default: $MRG_TRANSPORT, else "
             "websocket",
    )

    parser = argparse.ArgumentParser(
        prog="mrg",
        description="Manhattan Reasoning Gym — program and control FPGAs from the CLI.",
    )
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {_package_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # login
    login_p = sub.add_parser(
        "login", parents=[common],
        help="log in (open a link and approve) and store an API key",
    )
    login_p.add_argument(
        "--github-token", default=None, dest="github_token", metavar="TOKEN",
        help="use this GitHub PAT instead of the browser flow (or $GITHUB_TOKEN)",
    )
    login_p.add_argument(
        "--client-id", default=None, dest="client_id", metavar="ID",
        help="use GitHub's device flow with this OAuth App client id "
             "instead of the link (needs github.com)",
    )
    login_p.add_argument(
        "--no-browser", action="store_true", dest="no_browser",
        help="print the login link without opening a browser",
    )
    login_p.add_argument(
        "--wait", action="store_true",
        help="wait for approval even without a terminal (by default, without "
             "one, mrg login prints the link and exits; then 'mrg login --wait' "
             "finishes as soon as it's approved)",
    )

    # logout
    sub.add_parser(
        "logout", parents=[common],
        help="revoke and delete the stored API key",
    )

    # run
    run_p = sub.add_parser("run", parents=[common, transport_opt],
                           help="program the FPGA and run @app.local_entrypoint()")
    run_p.add_argument("--include-dir", default=None,
                       help="directory of supporting sources, relative to "
                            "the design folder")
    run_p.add_argument("--source", action="append", dest="sources", default=None,
                       help="explicit source relative to --include-dir or the design "
                            "folder; disables discovery (repeatable)")
    run_p.add_argument("file", help="Python file defining an App")
    run_p.add_argument("--session", default=None, metavar="ID",
                       help="reconnect to this session you hold instead of "
                            "building (implies --no-program)")
    # Removed: kept only to say so instead of argparse's "unrecognized".
    run_p.add_argument("--fpga-id", type=int, default=None, dest="fpga_id",
                       help=argparse.SUPPRESS)
    where = run_p.add_mutually_exclusive_group()
    where.add_argument("--local", action="store_const", const=True,
                       default=None, dest="local",
                       help="build the bitstream on this machine (Docker, "
                            "pinned build image) and upload it; fail if that "
                            "can't be done. Default: $MRG_BUILD "
                            "(local|cloud|auto), else auto: local when Docker "
                            "is usable, else an error (the cloud builds only "
                            "with --cloud)")
    where.add_argument("--cloud", action="store_const", const=False,
                       dest="local",
                       help="build the bitstream on the build server")
    run_p.add_argument("--build-dir", default=None, dest="build_dir",
                       metavar="DIR",
                       help="local builds: where to put design.bit and the "
                            "build logs (default: $MRG_BUILD_DIR, else "
                            "./build/<app name>/)")
    run_p.add_argument("--build-timeout", type=lambda s: int(float(s)),
                       default=None, dest="build_timeout", metavar="SECONDS",
                       help="local builds: how long the gateware stage may "
                            "take (default: $MRG_BUILD_TIMEOUT, else no limit)")
    run_p.add_argument("--platform", default=None, dest="build_platform",
                       metavar="PLATFORM", help=_PLATFORM_HELP)
    run_p.add_argument("--rebuild", action="store_true", dest="rebuild",
                       help="local builds: build again even if the design "
                            "and build settings are unchanged since the last "
                            "build in the build folder (default: reuse it; "
                            "$MRG_REBUILD=1 always builds)")
    run_p.add_argument("--no-program", action="store_true", dest="no_program",
                       help="skip programming: reconnect to the session you "
                            "hold (its board already has the design)")
    run_p.add_argument("--sys-clk", type=lambda s: int(float(s)), default=None,
                       dest="sys_clk_freq", metavar="HZ",
                       help="override the SoC compute clock in Hz, e.g. 90e6 "
                            "(default: build server's 50 MHz)")
    run_p.add_argument("--timing-target-mhz", type=float, default=None,
                       dest="timing_target_mhz", metavar="MHZ",
                       help="override the PnR/grading timing target in MHz "
                            "(default: the sys clock)")
    run_p.add_argument("--top", default=None,
                       help="override the Verilog top-module disambiguator "
                            "set in the file (ignored for an Amaranth design)")
    run_p.add_argument("--solve-cycle-counter", action="store_true",
                       dest="solve_cycle_counter",
                       help="build the SoC with the FPSAT solve-cycle counter "
                            "(words 10-11 answered by the SoC; read it with "
                            "app.solve_cycles(), divide by app.design_clock_hz)")
    run_p.add_argument("--view", action="store_true",
                       help="open a live view of the design's framebuffer "
                            "(an mrw_vga_adapter; see examples/vga_pong) in "
                            "your browser, with your keys sent to the design, "
                            "while the entrypoint runs; it stays open after "
                            "until Ctrl-C ($MRG_NO_BROWSER=1: print the link "
                            "only)")
    run_p.add_argument("--view-mode", choices=("full", "dirty"), default="dirty",
                       dest="view_mode",
                       help="--view: read only the pages that changed (dirty, "
                            "the default) or every page each frame (full)")
    run_p.add_argument("--share", action="store_true",
                       help="with --view: instead of a local view, make a "
                            "public share link as soon as the board is up, "
                            "print it and open it ($MRG_NO_BROWSER=1: print "
                            "only). Anyone with the link can watch; the game "
                            "stays up until 'mrg reset' or the session limit")
    run_p.add_argument("--share-mode", choices=_share.MODES, default=None,
                       dest="share_mode",
                       help="--share: watch (the default for a new link) or "
                            "play (viewers' keys reach the design)")
    run_p.add_argument("--flash-image", dest="flash_image", default=None,
                       metavar="FILE",
                       help="write FILE (at most 15 MiB) to the board's SPI "
                            "flash at offset 0x100000 before the bitstream "
                            "is loaded; erased when the session ends "
                            "(overrides App(flash_image=...))")
    run_p.add_argument("--peripheral", action="append", dest="peripherals",
                       default=None, metavar="NAME",
                       help="get a board with this peripheral wired to it "
                            "('mrg peripherals' lists them; repeatable). "
                            "Without it you get a board with none, or one "
                            "with peripherals only when no other is free")

    # synth <design.py|design.v>  — local, no cloud
    synth_p = sub.add_parser(
        "synth", help="local synthesis report (resource util) — no cloud/board"
    )
    synth_p.add_argument(
        "design", help="user Amaranth design.py or plain Verilog design.v"
    )
    synth_p.add_argument(
        "--top", default=None,
        help="Verilog-only top-module disambiguator (ignored for Amaranth); "
        "only needed when the file has more than one module exposing the "
        "Wishbone contract — otherwise auto-detected",
    )

    synth_p.add_argument("--platform", default=None, dest="build_platform",
                         metavar="PLATFORM", help=_PLATFORM_HELP)

    # pnr <design.py|design.v>  — local, no cloud
    pnr_p = sub.add_parser(
        "pnr", help="local full-SoC place-and-route report (Fmax/timing/util)"
    )
    pnr_p.add_argument(
        "design", help="user Amaranth design.py or plain Verilog design.v"
    )
    pnr_p.add_argument(
        "--top", default=None,
        help="Verilog-only top-module disambiguator (ignored for Amaranth); "
        "only needed when the file has more than one module exposing the "
        "Wishbone contract — otherwise auto-detected",
    )
    pnr_p.add_argument("--platform", default=None, dest="build_platform",
                       metavar="PLATFORM", help=_PLATFORM_HELP)
    pnr_p.add_argument("--target-mhz", type=float, default=None, dest="target_mhz",
                       help="legacy alias: sets both the SoC clock and timing target")
    pnr_p.add_argument("--sys-clk-mhz", type=float, default=None, dest="sys_clk_mhz",
                       help="SoC compute clock (PLL output) in MHz")
    pnr_p.add_argument("--timing-target-mhz", type=float, default=None,
                       dest="timing_target_mhz",
                       help="timing constraint PnR optimizes against and timing_met "
                            "is graded on (default: the sys clock)")

    # Admin-only: name a physical board (the server refuses anyone else).
    board_opt = argparse.ArgumentParser(add_help=False)
    board_opt.add_argument("--board", type=int, default=None, metavar="N",
                           help="operators only: act on board N by number")
    session_opt = argparse.ArgumentParser(add_help=False)
    session_opt.add_argument("--session", default=None, metavar="ID",
                             help="which of your sessions (id or its first 8 "
                                  "characters); default: the one you hold")

    # status [session]
    st_p = sub.add_parser("status", parents=[common, board_opt],
                          help="show your sessions (all, or one if given)")
    st_p.add_argument("session_arg", nargs="?", default=None, metavar="SESSION",
                      help="session id or its first 8 characters "
                           "(omit for all of yours)")
    st_p.add_argument("--session", default=None, metavar="ID",
                      help="same as SESSION")
    st_p.add_argument("--boards", action="store_true",
                      help="operators only: every board, by number")
    st_p.add_argument("--json", action="store_true",
                      help="print the raw orchestrator response as JSON")

    # peripherals [--json]
    per_p = sub.add_parser(
        "peripherals", parents=[common],
        help="list the peripherals wired to some boards (an IMU, ...) "
             "that you can ask for, with their pins",
    )
    per_p.add_argument("--json", action="store_true",
                       help="print the raw orchestrator response as JSON")

    # jobs [--status] [--type] [-n N | --all] [--json]
    jobs_p = sub.add_parser(
        "jobs", parents=[common],
        help="list your most recent builds (newest first) -- a build in "
             "flight has no board yet, so this is the only way to find its "
             "job_id",
    )
    jobs_p.add_argument(
        "--status", default=None,
        choices=["queued", "running", "complete", "failed", "cancelled"],
        help="only show jobs in this status (e.g. running = currently in "
             "flight, building or flashing)",
    )
    jobs_p.add_argument(
        "--type", default="build", choices=sorted(_JOB_TYPES),
        help="which jobs to list (default: build). Every HTTP app.read()/"
             "write() is a 'run' job, so 'all' is mostly those",
    )
    count = jobs_p.add_mutually_exclusive_group()
    count.add_argument(
        "-n", "--limit", type=int, default=_DEFAULT_JOBS_LIMIT, metavar="N",
        help=f"show the N most recent (default: {_DEFAULT_JOBS_LIMIT})",
    )
    count.add_argument("--all", action="store_true",
                       help="show every matching job, not just the most recent")
    jobs_p.add_argument("--json", action="store_true",
                        help="print the raw orchestrator response as JSON "
                             "(unfiltered: ignores --type/-n/--all)")

    # job <job_id>
    job_p = sub.add_parser("job", parents=[common], help="show job status and metadata")
    job_p.add_argument("job_id", help="full id or the short id from 'mrg jobs'")
    job_p.add_argument("--json", action="store_true",
                       help="print the raw orchestrator response as JSON")

    # logs <job_id>
    log_p = sub.add_parser("logs", parents=[common], help="print build logs for a job")
    log_p.add_argument("job_id", help="full id or the short id from 'mrg jobs'")

    # cancel <job_id>
    can_p = sub.add_parser("cancel", parents=[common], help="cancel a job")
    can_p.add_argument("job_id", help="full id or the short id from 'mrg jobs'")

    # reset [session]
    res_p = sub.add_parser(
        "reset", parents=[common, board_opt, session_opt],
        help="end your session and wipe its board (reflashes base SoC)",
    )
    res_p.add_argument("legacy_board", nargs="?", default=None, metavar="SESSION",
                       help="same as --session")

    # share [--play | --watch | --revoke]
    share_p = sub.add_parser(
        "share", parents=[common, session_opt],
        help="make (or show) a public link where anyone can watch, or play, "
             "your session's live view and keyboard in a browser",
        description="Make a share link for your session's live view and "
                    "keyboard (an mrw_vga_adapter), or show the one it "
                    "has. Anyone with the link can watch it in a browser, "
                    "no account needed. "
                    "The link ends with the session ('mrg reset' or its "
                    "time limit), or with --revoke.",
    )
    share_mode = share_p.add_mutually_exclusive_group()
    share_mode.add_argument("--play", action="store_const", const="play",
                            dest="mode", default=None,
                            help="let viewers play: their keys reach the "
                                 "design's virtual keyboard")
    share_mode.add_argument("--watch", action="store_const", const="watch",
                            dest="mode",
                            help="viewers only watch (the default for a new "
                                 "link)")
    share_mode.add_argument("--revoke", action="store_true",
                            help="end the link; the session goes on")
    share_p.add_argument("--json", action="store_true",
                         help="print the raw orchestrator response as JSON")

    def _int0(s: str) -> int:
        return int(s, 0)

    # read <addr>
    read_p = sub.add_parser("read", parents=[common, transport_opt, board_opt,
                                             session_opt],
                            help="read 32-bit word(s) from your board")
    read_p.add_argument("address", type=_int0,
                        help="byte address (hex or decimal)")
    read_p.add_argument("extra", nargs="?", default=None, help=argparse.SUPPRESS)
    read_p.add_argument("--count", type=int, default=1)

    # write <addr> <value>
    wr_p = sub.add_parser("write", parents=[common, transport_opt, board_opt,
                                            session_opt],
                          help="write a 32-bit word to your board")
    wr_p.add_argument("address", type=_int0,
                      help="byte address (hex or decimal)")
    wr_p.add_argument("value", type=_int0,
                      help="32-bit value (hex or decimal)")
    wr_p.add_argument("extra", nargs="?", default=None, help=argparse.SUPPRESS)

    # admin [online|offline <fpga_id>...]
    adm_p = sub.add_parser(
        "admin", parents=[common],
        help="(admins only) show the physical FPGA stack and take boards "
             "online/offline",
        description="Show every board as it sits in the physical stack (top "
                    "first) and toggle it in or out of the build rotation. An "
                    "offline board finishes any session already on it but gets "
                    "no new builds. With no action, runs interactively.",
    )
    adm_p.add_argument("action", nargs="?", choices=["online", "offline"],
                       help="bring the given boards online, or take them offline")
    adm_p.add_argument("fpga_ids", nargs="*", type=int, metavar="FPGA_ID")
    adm_p.add_argument("--reason", "--note", dest="reason", metavar="TEXT",
                       help="with online/offline: a note kept with the change "
                            "in the server's audit log (why it was taken "
                            "offline, what was checked before bringing it back)")
    adm_p.add_argument("--json", action="store_true",
                       help="print the stack as raw JSON instead")

    args = parser.parse_args()

    dispatch = {
        "login":  cmd_login,
        "logout": cmd_logout,
        "run":    cmd_run,
        "status": cmd_status,
        "jobs":   cmd_jobs,
        "peripherals": cmd_peripherals,
        "job":    cmd_job,
        "logs":   cmd_logs,
        "cancel": cmd_cancel,
        "reset":  cmd_reset,
        "share":  cmd_share,
        "read":   cmd_read,
        "write":  cmd_write,
        "synth":  cmd_synth,
        "pnr":    cmd_pnr,
        "admin":  cmd_admin,
    }
    try:
        dispatch[args.cmd](args)
    except KeyboardInterrupt:
        # Ctrl-C: whatever had to be undone (a build container, a job, a
        # board) was undone, and said so, on the way out. App code used from
        # a user's own script still raises KeyboardInterrupt to it; only the
        # mrg command turns it into one line.
        print("mrg: interrupted", file=sys.stderr, flush=True)
        sys.exit(130)


if __name__ == "__main__":
    main()
