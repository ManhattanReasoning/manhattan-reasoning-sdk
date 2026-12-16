"""Share links: a public page where anyone with the link uses one of your
sessions' **channels** (phase 1: its live view and keyboard), with no account.

A channel is one way of talking to the design, of a known type
(``framebuffer``, ``keys``; more types later). The server finds the
design's channels itself, serves them to every viewer, and nothing runs on
your machine once the link exists. This module doesn't assume any channel
type: ``ShareLink.channels`` is what the server reports. A link belongs to one
session and ends with it. While it is open, the server keeps the session's
board stream for the share page: your own ``/stream`` (``App.frames()``,
``App.show()``, WebSocket ``read``/``write``) is refused, and HTTP
``read``/``write`` (``/run``) keep working.

Owner endpoints, all under ``/sessions/{session_id}/share``: ``POST``
creates (or returns the existing link), ``GET`` reads, ``PATCH`` changes
the mode, ``DELETE`` revokes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import requests

from . import _client

#: The two things a link can let its viewers do.
MODES = ("watch", "play")

_HINTS = {
    "stream_busy": (
        "Your own live view (or another connection reading frames) is "
        "open on this session, and the share page needs the board's stream. "
        "Close the local viewer (Ctrl-C on 'mrg run --view', or "
        "viewer.close()) and any script reading frames, then share again."
    ),
    "no_channels": (
        "This design has nothing to share: no live view adapter found "
        "(an mrw_vga_adapter at byte 0x300; see examples/vga_pong)."
    ),
    "session_not_found": (
        "No such session, it has ended, or it isn't yours. "
        "'mrg status' lists the sessions you hold."
    ),
    "share_not_found": "This session has no share link.",
    "board_unavailable": (
        "The board can't be reached right now. Try again in a moment."
    ),
}


class ShareError(RuntimeError):
    """The server refused a share-link call. ``code`` is its error code
    (``stream_busy``, ``no_channels``, ``session_not_found``,
    ``share_not_found``, ``board_unavailable``, ...), ``status`` the HTTP
    status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ShareUnsupported(ShareError):
    """The server has no share-link endpoints (it predates them)."""

    def __init__(self, status: int = 404) -> None:
        super().__init__(
            status, "share_unsupported",
            "This server doesn't support share links yet.",
        )


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@dataclass
class ShareLink:
    """A share link of one of your sessions.

    ``url`` is the page to send people; anyone who has it can open it.
    ``mode`` is ``"watch"`` (viewers get the design's output, their input is
    ignored) or ``"play"`` (their input reaches the design too, for example
    keys to its virtual keyboard; all players share it). ``channels`` is
    what the link shares, as the server describes it: a list of dicts with
    at least ``id`` and ``type`` (``"framebuffer"`` with its size and
    format, ``"keys"``, and later other types). ``ends_at``
    is the latest the link can last, the session's own limit (None when the
    server doesn't know it); ``mrg reset`` or releasing the session ends it
    sooner. ``viewers``/``max_viewers`` are as of the last call.
    """

    url: str
    mode: str
    session_id: str
    channels: list[dict] = field(default_factory=list)
    token: str = field(default="", repr=False)
    created_at: datetime | None = None
    ends_at: datetime | None = None
    viewers: int = 0
    max_viewers: int | None = None
    _api_key: str = field(default="", repr=False, compare=False)
    _api_url: str = field(default="", repr=False, compare=False)
    _on_revoke: object = field(default=None, repr=False, compare=False)

    @classmethod
    def from_json(
        cls, data: dict, session_id: str, api_key: str, api_url: str,
        on_revoke=None,
    ) -> ShareLink:
        return cls(
            url=data["url"],
            mode=data.get("mode", "watch"),
            session_id=session_id,
            channels=[c for c in data.get("channels") or []
                      if isinstance(c, dict)],
            token=data.get("token", ""),
            created_at=_parse_time(data.get("created_at")),
            ends_at=_parse_time(data.get("ends_at")),
            viewers=int(data.get("viewers") or 0),
            max_viewers=data.get("max_viewers"),
            _api_key=api_key,
            _api_url=api_url,
            _on_revoke=on_revoke,
        )

    def _update(self, data: dict) -> None:
        fresh = ShareLink.from_json(
            data, self.session_id, self._api_key, self._api_url, self._on_revoke
        )
        for name in ("url", "mode", "channels", "token", "created_at", "ends_at",
                     "viewers", "max_viewers"):
            setattr(self, name, getattr(fresh, name))

    def channel(self, type: str) -> dict | None:
        """The first channel of this ``type`` (``"framebuffer"``,
        ``"keys"``, ...), or None if the link has none."""
        return next((c for c in self.channels if c.get("type") == type), None)

    def set_mode(self, mode: str) -> ShareLink:
        """Switch the link to ``"watch"`` or ``"play"``; viewers already on
        the page switch with it. Returns this link, updated."""
        self._update(set_mode(self.session_id, mode, self._api_key, self._api_url))
        return self

    def refresh(self) -> ShareLink:
        """Read the link again (mode, viewer count). Raises ``ShareError``
        (``share_not_found``) once it has been revoked or its session ended."""
        data = get(self.session_id, self._api_key, self._api_url)
        if data is None:
            raise ShareError(404, "share_not_found", _HINTS["share_not_found"])
        self._update(data)
        return self

    def revoke(self) -> bool:
        """End the link: everyone watching is disconnected and the URL stops
        working. The session goes on. False if it was already gone."""
        gone = revoke(self.session_id, self._api_key, self._api_url)
        if callable(self._on_revoke):
            self._on_revoke()
        return gone


def _check_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"mode must be 'watch' or 'play', not {mode!r}")
    return mode


def _raise(resp) -> None:
    """Raise the ShareError a failed response stands for."""
    status = resp.status_code
    refusal = _client.server_refusal(resp)
    if refusal is None:
        detail = _client._error_detail(resp)
        code = detail.get("error")
        if status in (404, 405) and not code:
            # The route itself is missing: FastAPI's bare {"detail": "Not
            # Found"} (or "Method Not Allowed"), not one of our refusals.
            raise ShareUnsupported(status)
        if status == 401:
            raise ShareError(
                401, "unauthorized",
                "This needs you to be signed in: run 'mrg login', set "
                "$MRG_API_KEY, or pass --api-key.",
            )
        if code:
            raise ShareError(status, code, _HINTS.get(code, detail.get(
                "message", resp.reason or "request failed")))
        resp.raise_for_status()
        raise ShareError(status, "http_error", resp.reason or "request failed")
    status, code, message = refusal
    raise ShareError(status, code, _HINTS.get(code, message))


def _url(api_url: str, session_id: str) -> str:
    return f"{api_url}/sessions/{session_id}/share"


def create(session_id: str, mode: str, api_key: str, api_url: str) -> tuple[dict, bool]:
    """``POST``: the new link, or the session's existing one (whose mode the
    server leaves as it was). Returns ``(link, created)``."""
    resp = requests.post(
        _url(api_url, session_id),
        headers={"X-API-Key": api_key},
        json={"mode": _check_mode(mode)},
        timeout=_client._REQUEST_TIMEOUT,
    )
    if not resp.ok:
        _raise(resp)
    return resp.json(), resp.status_code == 201


def get(session_id: str, api_key: str, api_url: str) -> dict | None:
    """``GET``: the session's link, or None if it has none."""
    resp = requests.get(
        _url(api_url, session_id),
        headers={"X-API-Key": api_key},
        timeout=_client._REQUEST_TIMEOUT,
    )
    if resp.status_code == 404 and (
        _client._error_detail(resp).get("error") == "share_not_found"
    ):
        return None
    if not resp.ok:
        _raise(resp)
    return resp.json()


def set_mode(session_id: str, mode: str, api_key: str, api_url: str) -> dict:
    """``PATCH``: change the mode of the session's link."""
    resp = requests.patch(
        _url(api_url, session_id),
        headers={"X-API-Key": api_key},
        json={"mode": _check_mode(mode)},
        timeout=_client._REQUEST_TIMEOUT,
    )
    if not resp.ok:
        _raise(resp)
    return resp.json()


def revoke(session_id: str, api_key: str, api_url: str) -> bool:
    """``DELETE``: True if a link was revoked, False if there was none."""
    resp = requests.delete(
        _url(api_url, session_id),
        headers={"X-API-Key": api_key},
        timeout=_client._REQUEST_TIMEOUT,
    )
    if resp.status_code == 404 and (
        _client._error_detail(resp).get("error") == "share_not_found"
    ):
        return False
    if not resp.ok:
        _raise(resp)
    return True
