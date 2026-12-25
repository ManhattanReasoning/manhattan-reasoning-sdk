"""Share links: a public page where anyone with the link uses one of your
sessions' **channels**, with no account.

A channel is one way of talking to the design. Its **kind** says how the
server talks to the board: ``region`` (a block of memory read over and
over), ``fifo`` (words drained from, or pushed to, a data port) or
``input`` (viewer values packed into register words). Its **view** is a
hint for the page (``image``, ``keys``, ...); the server never uses it.
Today the server finds the channels itself, from a preset: a design with
the live-view adapter gets a region "screen" (view ``image``) and an input
"keys" (view ``keys``). This module assumes no kind or view:
``ShareLink.channels`` holds the server's descriptors as given, including
kinds and views this SDK doesn't know yet.

A link belongs to one session and ends with it. Your own connection to the
board keeps working while a link is open: the server relays it next to the
share page, with priority. Making or ending a link moves it (close code
4412) after the server has answered everything it forwarded; the
transport reconnects and re-sends what was unanswered (see
``_transport._CLOSE_MOVED``).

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

#: The channel kinds the server knows today. A descriptor with another kind
#: is kept as given (``Channel.kind``), not dropped.
KINDS = ("region", "fifo", "input")

_HINTS = {
    "no_channels": (
        "This design has nothing to share: no live view adapter found "
        "(an mrw_vga_adapter at byte 0x300; see examples/vga_pong)."
    ),
    "share_unavailable": (
        "Sharing isn't available on this server right now."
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
    (``no_channels``, ``session_not_found``, ``share_not_found``,
    ``board_unavailable``, ``share_unavailable``, ...), ``status`` the HTTP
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


@dataclass(frozen=True)
class Channel:
    """One channel of a share link: the server's public descriptor.

    ``id`` prefixes the channel's messages on the share page's stream;
    ``name`` is its label, unique within the link (``"screen"``,
    ``"keys"``); ``kind`` is ``"region"``, ``"fifo"`` or ``"input"``;
    ``view`` is the page's hint (``"image"``, ``"keys"``, ..., or None);
    ``sharing`` is ``"broadcast"`` or ``"turns"`` for viewer-to-board
    channels (None otherwise). Every other field the server sent (a
    region's ``bytes``, ``width``/``height``/``format`` for an image, an
    input's ``fields``, ...) is in ``raw``, and ``channel["width"]`` /
    ``channel.get("width")`` read it. Kinds and views this SDK doesn't know
    are kept as given.
    """

    id: int | None
    name: str
    kind: str | None
    view: str | None = None
    sharing: str | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: dict) -> Channel:
        cid = data.get("id")
        name, kind = data.get("name"), data.get("kind")
        view, sharing = data.get("view"), data.get("sharing")
        return cls(
            id=cid if isinstance(cid, int) and not isinstance(cid, bool) else None,
            name=name if isinstance(name, str) else "",
            kind=kind if isinstance(kind, str) else None,
            view=view if isinstance(view, str) else None,
            sharing=sharing if isinstance(sharing, str) else None,
            raw=dict(data),
        )

    def __getitem__(self, key: str):
        return self.raw[key]

    def get(self, key: str, default=None):
        return self.raw.get(key, default)


@dataclass
class ShareLink:
    """A share link of one of your sessions.

    ``url`` is the page to send people; anyone who has it can open it.
    ``mode`` is ``"watch"`` (viewers get the design's output, their input is
    ignored) or ``"play"`` (their input reaches the design too, for example
    keys to its virtual keyboard; all players share it). ``channels`` is
    what the link shares: a list of ``Channel`` (``.id``, ``.name``,
    ``.kind``, ``.view``, and the server's descriptor in ``.raw``);
    ``channel(name)`` finds one. ``channels_from`` says where they came
    from: ``"detected"`` (a preset, such as the live-view adapter),
    ``"build"`` or ``"request"``. ``url`` and ``token`` are None if the
    server can no longer rebuild them (its signing secret changed). ``ends_at``
    is the latest the link can last, the session's own limit (None when the
    server doesn't know it); ``mrg reset`` or releasing the session ends it
    sooner. ``viewers``/``max_viewers`` are as of the last call.
    """

    url: str | None
    mode: str
    session_id: str
    channels: list[Channel] = field(default_factory=list)
    channels_from: str | None = None
    token: str | None = field(default="", repr=False)
    created_at: datetime | None = None
    ends_at: datetime | None = None
    viewers: int = 0
    max_viewers: int | None = None
    _api_key: str = field(default="", repr=False, compare=False)
    _api_url: str = field(default="", repr=False, compare=False)

    @classmethod
    def from_json(
        cls, data: dict, session_id: str, api_key: str, api_url: str,
    ) -> ShareLink:
        return cls(
            url=data.get("url"),
            mode=data.get("mode", "watch"),
            session_id=session_id,
            channels=[Channel.from_json(c) for c in data.get("channels") or []
                      if isinstance(c, dict)],
            channels_from=data.get("channels_from"),
            token=data.get("token"),
            created_at=_parse_time(data.get("created_at")),
            ends_at=_parse_time(data.get("ends_at")),
            viewers=int(data.get("viewers") or 0),
            max_viewers=data.get("max_viewers"),
            _api_key=api_key,
            _api_url=api_url,
        )

    def _update(self, data: dict) -> None:
        fresh = ShareLink.from_json(
            data, self.session_id, self._api_key, self._api_url
        )
        for name in ("url", "mode", "channels", "channels_from", "token",
                     "created_at", "ends_at", "viewers", "max_viewers"):
            setattr(self, name, getattr(fresh, name))

    def channel(self, name: str) -> Channel | None:
        """The channel called ``name`` (``"screen"``, ``"keys"``, ...), or
        None if the link has none by that name."""
        return next((c for c in self.channels if c.name == name), None)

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
        return revoke(self.session_id, self._api_key, self._api_url)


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
