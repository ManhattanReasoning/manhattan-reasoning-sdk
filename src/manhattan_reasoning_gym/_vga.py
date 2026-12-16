"""Live framebuffer reads: ``App.frames()``, the ``VgaLayout`` of a design's
framebuffer, ``Frame``, and the virtual keyboard's key codes.

A design shows a framebuffer the way ``examples/vga_pong``'s
``mrw_vga_adapter.v`` does: a register block (magic, geometry, page register,
key register, dirty bitmap) and a 256-word window onto one page of pixels.
Reading a frame means writing each page number and reading the window.

With firmware that has the bulk-read ops (protocol version 2; see
``App.firmware_info()``), a whole frame is one request (OP_SWEEP), and in
``"dirty"`` mode only the pages the design changed since the last read come
back (OP_SWEEP_DIRTY). Two frames are kept in flight, so the round trip to
the server overlaps the transfer. Older firmware gets the same frames from
pipelined page reads (two requests per page), just more slowly.
"""

from __future__ import annotations

import struct
import time
import zlib
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import _wire

if TYPE_CHECKING:
    from ._app import App

#: The adapter's magic word ("MVGA") at its register block's base.
ADAPTER_MAGIC = 0x4D564741
#: Default byte address of the adapter's register block.
ADAPTER_BASE = 0x300
#: Pixel formats (the adapter's FORMAT register).
FORMAT_RGB332 = 1

#: Key codes the viewer sends to the design's virtual keyboard: printable
#: ASCII as typed (letters in lower case), plus these.
KEY_CODES = {
    "Backspace": 0x08,
    "Tab": 0x09,
    "Enter": 0x0D,
    "Escape": 0x1B,
    "ArrowUp": 0x11,
    "ArrowDown": 0x12,
    "ArrowLeft": 0x13,
    "ArrowRight": 0x14,
}
_KEY_ALIASES = {
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
    "right": "ArrowRight", "enter": "Enter", "return": "Enter",
    "esc": "Escape", "escape": "Escape", "backspace": "Backspace",
    "tab": "Tab", "space": " ",
}
#: Written to the key register: release every key.
KEY_RELEASE_ALL = 0x200


def key_code(key: str | int) -> int:
    """The virtual-keyboard code for ``key``: a code (int), a single
    character (``"a"``, ``" "``), or a name (``"left"``, ``"ArrowLeft"``,
    ``"enter"``, ``"space"``, ...)."""
    if isinstance(key, int):
        if not 0 <= key < 128:
            raise ValueError(f"key code out of range: {key}")
        return key
    name = _KEY_ALIASES.get(key.lower(), key) if len(key) > 1 else key
    if name in KEY_CODES:
        return KEY_CODES[name]
    if len(name) == 1 and 0x20 <= ord(name) < 0x7F:
        return ord(name.lower())
    raise ValueError(f"no key code for {key!r}")


@dataclass(frozen=True)
class VgaLayout:
    """Where a design's framebuffer lives on its bus (byte addresses).

    The defaults are ``mrw_vga_adapter.v``'s at its default base;
    ``VgaLayout.detect(app)`` reads the real ones from the adapter.
    Pixels are RGB332, four per word, pixel ``4k + i`` in bits ``8i+7..8i``
    of word ``k``, row-major from the top left; page ``p`` holds words
    ``p * words_per_page`` onwards.

    ``dirty_base`` is the first word of the dirty bitmap (one bit per page,
    cleared by reading), or None if the design has none: then every frame is
    read whole. ``key_reg`` takes virtual-keyboard events (None: no keyboard).
    """

    width: int = 160
    height: int = 120
    window: int = 0x400
    page_reg: int = ADAPTER_BASE + 0x18
    dirty_base: int | None = ADAPTER_BASE + 0x40
    key_reg: int | None = ADAPTER_BASE + 0x1C
    words_per_page: int = 256
    pixel_format: int = FORMAT_RGB332

    def __post_init__(self) -> None:
        if self.pixel_format != FORMAT_RGB332:
            raise ValueError(f"unsupported pixel format {self.pixel_format}")
        if not (0 < self.width and 0 < self.height):
            raise ValueError("width and height must be positive")
        if not 0 < self.words_per_page <= 512:
            raise ValueError("words_per_page must be 1..512")

    @property
    def words(self) -> int:
        """Words of pixels in one frame."""
        return (self.width * self.height + 3) // 4

    @property
    def pages(self) -> int:
        return -(-self.words // self.words_per_page)

    @property
    def dirty_words(self) -> int:
        return -(-self.pages // 32)

    @classmethod
    def detect(cls, app: App, base: int = ADAPTER_BASE) -> VgaLayout:
        """Read the layout from an ``mrw_vga_adapter`` at byte ``base``.

        Raises ``LookupError`` if no adapter answers there.
        """
        words = app.read(base, 6)
        magic, version, geometry, fmt, layout, window = words
        if magic != ADAPTER_MAGIC:
            raise LookupError(
                f"no mrw_vga_adapter at {base:#x} (read {magic:#010x}, expected "
                f"{ADAPTER_MAGIC:#010x}). Pass a VgaLayout(...) describing your "
                "framebuffer, or the adapter's base address."
            )
        if version < 1:
            raise LookupError(f"unsupported mrw_vga_adapter version {version}")
        return cls(
            width=geometry >> 16,
            height=geometry & 0xFFFF,
            window=window,
            page_reg=base + 0x18,
            dirty_base=base + 0x40,
            key_reg=base + 0x1C,
            words_per_page=layout & 0xFFFF,
            pixel_format=fmt,
        )


@dataclass
class Frame:
    """One frame of a design's framebuffer.

    ``pixels`` is ``width * height`` bytes of RGB332 (``rrrgggbb``),
    row-major. ``changed`` lists the pages that differ from the previous
    frame's read (every page for the first frame or a full read); a dirty
    read with nothing changed gives a frame with ``changed == ()``.
    """

    seq: int
    width: int
    height: int
    pixels: bytes
    changed: tuple[int, ...] = ()
    time: float = field(default_factory=time.monotonic)

    def pixel(self, x: int, y: int) -> int:
        """The RGB332 colour at (x, y)."""
        return self.pixels[y * self.width + x]

    def rgb(self) -> bytes:
        """The frame as 8-bit RGB, 3 bytes per pixel."""
        return _rgb(self.pixels)

    def checksum(self) -> int:
        """CRC-32 of the pixels: compare two frames cheaply."""
        return zlib.crc32(self.pixels)

    def png(self, scale: int = 1) -> bytes:
        """The frame as a PNG image, each pixel ``scale`` x ``scale``."""
        return encode_png(self.rgb(), self.width, self.height, scale)

    def save_png(self, path, scale: int = 1) -> None:
        """Write the frame to ``path`` as a PNG."""
        with open(path, "wb") as f:
            f.write(self.png(scale))


# RGB332 -> 8-bit channels.
_R = bytes(((c >> 5) & 7) * 255 // 7 for c in range(256))
_G = bytes(((c >> 2) & 7) * 255 // 7 for c in range(256))
_B = bytes((c & 3) * 255 // 3 for c in range(256))


def _rgb(pixels: bytes) -> bytes:
    out = bytearray(3 * len(pixels))
    out[0::3] = pixels.translate(_R)
    out[1::3] = pixels.translate(_G)
    out[2::3] = pixels.translate(_B)
    return bytes(out)


def encode_png(rgb: bytes, width: int, height: int, scale: int = 1) -> bytes:
    """A minimal 8-bit RGB PNG (no dependencies)."""
    if scale < 1:
        raise ValueError("scale must be at least 1")
    stride = 3 * width
    rows = []
    for y in range(height):
        row = rgb[y * stride : (y + 1) * stride]
        if scale > 1:
            wide = bytearray(3 * width * scale)
            for k in range(scale):
                for c in range(3):
                    wide[3 * k + c :: 3 * scale] = row[c::3]
            row = bytes(wide)
        rows.extend([b"\x00" + row] * scale)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    header = struct.pack(">IIBBBBB", width * scale, height * scale, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))


def _word_pixels(raw: bytes) -> bytes:
    """Big-endian wire words -> pixel bytes (pixel 4k+i is byte i of word k)."""
    out = bytearray(len(raw))
    out[0::4] = raw[3::4]
    out[1::4] = raw[2::4]
    out[2::4] = raw[1::4]
    out[3::4] = raw[0::4]
    return bytes(out)


#: frames() starts again after this many moves of the board connection
#: (``StreamMoved``) within 10 s, then gives up and raises.
_MAX_MOVES = 3


def frames(
    app: App,
    layout: VgaLayout | None = None,
    *,
    mode: str = "dirty",
    depth: int | None = None,
    count: int | None = None,
    max_fps: float | None = None,
) -> Iterator[Frame]:
    """The generator behind ``App.frames``; see there."""
    from ._transport import StreamMoved, WebSocketTransport

    if mode not in ("dirty", "full"):
        raise ValueError("mode must be 'dirty' or 'full'")
    if depth is not None and depth < 1:
        raise ValueError("depth must be at least 1")
    app._ensure_programmed()
    conn = app._open_connection()
    if not isinstance(conn, WebSocketTransport):
        raise RuntimeError(
            "frames() needs the WebSocket transport (the default); "
            "it isn't available with transport='http'"
        )
    if layout is None:
        layout = VgaLayout.detect(app)
    info = app.firmware_info()
    if depth is None:
        depth = default_depth(conn)
    dirty = mode == "dirty" and layout.dirty_base is not None
    sweep = info.sweep and (not dirty or info.sweep_dirty) and (
        not dirty or layout.pages <= info.dirty_max_pages
    )

    def start(remaining):
        make = _sweep_frames if sweep else _paged_frames
        return make(conn, layout, dirty, depth, remaining)

    buf = bytearray(4 * layout.pages * layout.words_per_page)
    npix = layout.width * layout.height
    seq = 0
    min_gap = 1.0 / max_fps if max_fps else 0.0
    last = 0.0
    moves: list[float] = []
    source = start(count)
    try:
        while True:
            try:
                updates = next(source)
            except StopIteration:
                return
            except StreamMoved:
                # The server moved the board connection (a share link was made
                # or ended). Frame reads only read, so start again on the new
                # socket: its first sweep reads every page. Give up if it keeps
                # happening.
                now = time.monotonic()
                moves = [t for t in moves if now - t < 10.0] + [now]
                if len(moves) > _MAX_MOVES:
                    raise
                source = start(None if count is None else count - seq)
                continue
            changed = []
            for page, data in updates:
                if page < layout.pages:
                    off = 4 * page * layout.words_per_page
                    buf[off : off + len(data)] = data
                    changed.append(page)
            pixels = _word_pixels(bytes(buf[: 4 * layout.words]))[:npix]
            yield Frame(seq, layout.width, layout.height, pixels, tuple(changed))
            seq += 1
            if min_gap:
                wait = last + min_gap - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last = time.monotonic()
    finally:
        source.close()


#: Frames requested ahead by default through a relay that pipelines
#: (``WebSocketTransport.relay_pipeline`` > 1). The round trip to the board
#: can take longer than several frames; with fewer frames in flight the
#: board would sit idle for it. More
#: than needed costs only latency, and only while the board or the link is
#: the bottleneck (then each extra frame waits its turn).
PIPELINED_DEPTH = 6
#: Through a relay that forwards one request at a time, extra requests only
#: queue there (adding latency, not frames): keep one ahead, as before.
UNPIPELINED_DEPTH = 2


def default_depth(conn) -> int:
    """How many frames ``frames()`` requests ahead when not told."""
    relay = getattr(conn, "relay_pipeline", 1)
    if relay > 1:
        return min(PIPELINED_DEPTH, relay)
    return UNPIPELINED_DEPTH


def _all_pages(body: bytes, layout: VgaLayout) -> list[tuple[int, bytes]]:
    step = 4 * layout.words_per_page
    return [(p, body[p * step : (p + 1) * step]) for p in range(layout.pages)]


def _sweep_frames(conn, layout: VgaLayout, dirty: bool, depth: int, count):
    """One request per frame (OP_SWEEP / OP_SWEEP_DIRTY), ``depth`` in flight."""
    full = _wire.sweep_request(
        layout.window, layout.page_reg, 0, layout.pages, layout.words_per_page
    )
    changed = (
        _wire.sweep_dirty_request(
            layout.window, layout.page_reg, layout.dirty_base, layout.pages,
            layout.words_per_page,
        )
        if dirty else full
    )
    kinds: deque[bytes] = deque()

    def requests():
        n = 0
        while count is None or n < count:
            req = full if n == 0 else changed
            kinds.append(req)
            yield req
            n += 1

    for raw in conn.iter_many(requests(), depth):
        req = kinds.popleft()
        body = _wire.response_body(raw)
        if req is full:
            yield _all_pages(body, layout)
        else:
            yield _wire.split_dirty_body(body, layout.words_per_page)


def _paged_frames(conn, layout: VgaLayout, dirty: bool, depth: int, count):
    """Firmware without the bulk-read ops: per page, write the page register
    and read the window, pipelined. In dirty mode the bitmap is read first
    (one round trip), then only the pages it marks."""
    wpp = layout.words_per_page
    read_window = _wire.WishboneRequest(
        op=_wire.WishboneOp.READ, address=layout.window, count=wpp
    ).to_bytes()

    def page_requests(pages):
        for p in pages:
            yield _wire.WishboneRequest(
                op=_wire.WishboneOp.WRITE, address=layout.page_reg, data=[p]
            ).to_bytes()
            yield read_window

    # Enough requests in flight to cover a round trip of ~8 server calls.
    pipe = max(2, min(32, 8 * depth))
    n = 0
    while count is None or n < count:
        if dirty and n > 0:
            bits = _wire.response_body(conn.transact_raw(
                _wire.WishboneRequest(
                    op=_wire.WishboneOp.READ, address=layout.dirty_base,
                    count=layout.dirty_words,
                ).to_bytes(), "the dirty bitmap read"))
            words = struct.unpack(f">{len(bits) // 4}I", bits)
            pages = [p for p in range(layout.pages) if words[p // 32] >> (p % 32) & 1]
        else:
            pages = list(range(layout.pages))
        replies = conn.transact_many(page_requests(pages), pipe)
        updates = []
        for i, p in enumerate(pages):
            ack, data = replies[2 * i], replies[2 * i + 1]
            _wire.response_body(ack)
            updates.append((p, _wire.response_body(data)))
        yield updates
        n += 1
