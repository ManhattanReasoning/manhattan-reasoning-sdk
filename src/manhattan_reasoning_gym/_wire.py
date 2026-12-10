"""Minimal Wishbone wire codec for the WebSocket transport.

Mirrors orchestrator/src/cloud_fpga_orchestrator/workers/protocol.py (the
Manhattan-Reasoning-Cloud repo) so this package doesn't need to depend on the
private orchestrator package for the one thing _transport.WebSocketTransport
needs: encoding requests and decoding responses for the raw byte-passthrough
WebSocket relay at /fpga/{id}/stream.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from enum import IntEnum


class WishboneOp(IntEnum):
    WRITE = 0x01
    READ = 0x02


# OR'd onto the opcode byte for a write: holds the address fixed across the
# burst instead of incrementing it per word. Must match FLAG_FIXED_ADDR in
# the orchestrator's protocol.py and OP_FLAG_FIXED_ADDR in
# firmware/sw/wishbone_tcp.c (mrg-sandbox repo).
FLAG_FIXED_ADDR = 0x80


class ResponseStatus(IntEnum):
    OK = 0x00
    ERROR = 0x01


@dataclass
class WishboneRequest:
    """A single Wishbone bus transaction, framed for the wire.

    Wire format (big-endian):
        Byte 0:     opcode  (1 = write, 2 = read; write may be OR'd with
                    FLAG_FIXED_ADDR)
        Bytes 1-3:  length  (number of 32-bit words that follow)
        Bytes 4-7:  address (Wishbone byte offset)
        Bytes 8+:   data
    """

    op: WishboneOp
    address: int
    data: list[int] = field(default_factory=list)
    count: int = 1
    fixed_address: bool = False

    def to_bytes(self) -> bytes:
        if self.op == WishboneOp.READ:
            length = 1
            words = struct.pack(">I", self.count)
            opcode = int(self.op)
        else:
            length = len(self.data)
            words = struct.pack(f">{length}I", *self.data) if self.data else b""
            opcode = int(self.op) | (FLAG_FIXED_ADDR if self.fixed_address else 0)
        header = (
            struct.pack(">B", opcode)
            + struct.pack(">I", length)[1:]
            + struct.pack(">I", self.address)
        )
        return header + words


@dataclass
class WishboneResponse:
    """The reply packet returned by the FPGA firmware."""

    status: ResponseStatus
    data: list[int]

    @property
    def ok(self) -> bool:
        return self.status == ResponseStatus.OK

    @classmethod
    def from_bytes(cls, raw: bytes) -> WishboneResponse:
        if len(raw) < 4:
            raise ValueError(f"Response too short: {len(raw)} bytes")
        status = ResponseStatus(raw[0])
        length = struct.unpack(">I", b"\x00" + raw[1:4])[0]
        expected = 4 + length * 4
        if len(raw) < expected:
            raise ValueError(
                f"Response truncated: expected {expected} bytes, got {len(raw)}"
            )
        data = list(struct.unpack(f">{length}I", raw[4:expected]))
        return cls(status=status, data=data)


# ---- Bulk reads (firmware protocol version 2) ---------------------------------
#
# Need mrg-sandbox firmware with OP_INFO (firmware/sw/wb_engine.h,
# wb_stream.h). Older firmware answers INFO, SWEEP and SWEEP_DIRTY with an
# error reply, which is how the SDK tells them apart -- but it reads
# OP_READ_FIFO as a plain incrementing read, so never send that without
# checking ``FirmwareInfo.read_fifo`` first. Replies use the normal response
# format, however long.

OP_SWEEP = 0x03
OP_SWEEP_DIRTY = 0x04
OP_INFO = 0x05
OP_READ_FIFO = WishboneOp.READ | FLAG_FIXED_ADDR

INFO_MAGIC = 0x4D524746  # "MRGF"
CAP_READ_FIFO = 1 << 0
CAP_SWEEP = 1 << 1
CAP_SWEEP_DIRTY = 1 << 2


def _head(op: int, length: int, address: int) -> bytes:
    return bytes([op]) + length.to_bytes(3, "big") + struct.pack(">I", address)


def info_request() -> bytes:
    """Ask the firmware which protocol version and ops it has."""
    return _head(OP_INFO, 0, 0)


@dataclass(frozen=True)
class FirmwareInfo:
    """What the board's firmware can do, from its OP_INFO reply.

    ``version`` is 1 for firmware that predates OP_INFO (write and read
    only), which answers the probe with an error.
    """

    version: int = 1
    capabilities: int = 0
    region_words: int = 512
    dirty_max_pages: int = 0
    #: The board's Ethernet link as the firmware set it up (a fifth INFO
    #: word; 0 from firmware that doesn't report it): see link_mbps.
    link_state: int = 0

    @property
    def link_mbps(self) -> int | None:
        """10 or 100, or None if the firmware doesn't say."""
        return {1: 10, 5: 10, 2: 100, 6: 100}.get(self.link_state & 7)

    @property
    def full_duplex(self) -> bool | None:
        code = self.link_state & 7
        return None if code not in (1, 2, 5, 6) else bool(code & 4)

    @property
    def sweep(self) -> bool:
        return bool(self.capabilities & CAP_SWEEP)

    @property
    def sweep_dirty(self) -> bool:
        return bool(self.capabilities & CAP_SWEEP_DIRTY)

    @property
    def read_fifo(self) -> bool:
        return bool(self.capabilities & CAP_READ_FIFO)

    @classmethod
    def from_response(cls, raw: bytes) -> FirmwareInfo:
        resp = WishboneResponse.from_bytes(raw)
        if not resp.ok or len(resp.data) < 4 or resp.data[0] != INFO_MAGIC:
            return cls()  # firmware without OP_INFO
        limits = resp.data[3]
        return cls(
            version=resp.data[1],
            capabilities=resp.data[2],
            region_words=limits & 0xFFFF,
            dirty_max_pages=limits >> 16,
            link_state=resp.data[4] if len(resp.data) > 4 else 0,
        )


def read_fifo_request(address: int, count: int) -> bytes:
    """Read the register at byte ``address`` ``count`` times (a FIFO port)."""
    return _head(OP_READ_FIFO, 1, address) + struct.pack(">I", count)


def sweep_request(
    window: int, page_reg: int, first_page: int, n_pages: int, words_per_page: int
) -> bytes:
    """For each page, write its number to ``page_reg`` and read
    ``words_per_page`` words at ``window`` (byte addresses)."""
    return _head(OP_SWEEP, 4, window) + struct.pack(
        ">4I", page_reg, first_page, n_pages, words_per_page
    )


def sweep_dirty_request(
    window: int, page_reg: int, dirty_base: int, n_pages: int, words_per_page: int
) -> bytes:
    """Like ``sweep_request``, but only the pages set in the design's dirty
    bitmap at ``dirty_base`` (cleared by the read); each page comes as its
    index word followed by its words."""
    return _head(OP_SWEEP_DIRTY, 4, window) + struct.pack(
        ">4I", page_reg, dirty_base, n_pages, words_per_page
    )


def response_body(raw: bytes) -> bytes:
    """The data bytes of an OK reply (big-endian words), without decoding.

    Raises ``ValueError`` for an error reply or a short one.
    """
    if len(raw) < 4:
        raise ValueError(f"Response too short: {len(raw)} bytes")
    length = int.from_bytes(raw[1:4], "big")
    if raw[0] != ResponseStatus.OK:
        raise ValueError("the board refused the request (error reply)")
    if len(raw) < 4 + 4 * length:
        raise ValueError(
            f"Response truncated: expected {4 + 4 * length} bytes, got {len(raw)}"
        )
    return raw[4 : 4 + 4 * length]


def split_dirty_body(body: bytes, words_per_page: int) -> list[tuple[int, bytes]]:
    """Split a dirty-sweep body into ``(page, page_bytes)`` records."""
    rec = 4 * (words_per_page + 1)
    if len(body) % rec:
        raise ValueError("dirty-sweep reply is not whole page records")
    return [
        (int.from_bytes(body[i : i + 4], "big"), body[i + 4 : i + rec])
        for i in range(0, len(body), rec)
    ]
