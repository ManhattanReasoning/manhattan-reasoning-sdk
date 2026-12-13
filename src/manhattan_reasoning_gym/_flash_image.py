"""Per-session flash data: ``App(..., flash_image="data.bin")``.

The board's 16 MB SPI flash is yours for the session: the file you give is
sent with your build (cloud or local), written to the flash of the board you
get and checked by reading it back, all before your bitstream is loaded, so
the design can read it from its first cycle. When the session ends the
server erases it again; nothing is kept for the next user.

Byte 0 of the file lands at flash byte ``FLASH_OFFSET`` (0x100000, 1 MiB);
the first 1 MiB is never written, so a board never boots from your data.
The file may be up to ``MAX_FLASH_IMAGE_BYTES`` (15 MiB, the rest of the
flash). Writing takes about 10 s per MiB when the session starts.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

#: Flash byte offset where the file's first byte is written.
FLASH_OFFSET = 0x100000
#: The flash's size (ECP5-5G EVN boards: 128 Mbit).
FLASH_SIZE = 16 * 1024 * 1024
#: The largest file: everything above FLASH_OFFSET, 15 MiB.
MAX_FLASH_IMAGE_BYTES = FLASH_SIZE - FLASH_OFFSET


class FlashImageError(ValueError):
    """The flash image can't be used: missing, empty or too big."""


class FlashImageUnsupported(RuntimeError):
    """The server doesn't take flash images (it predates them)."""


@dataclass(frozen=True)
class FlashImage:
    """A flash image file, read and hashed once."""

    path: Path
    data: bytes = field(repr=False)
    sha256: str

    @property
    def size(self) -> int:
        return len(self.data)

    def declaration(self) -> dict:
        """What ``POST /builds/local`` is told before the build."""
        return {"bytes": self.size, "sha256": self.sha256}

    def part(self) -> tuple[str, bytes, str]:
        """The multipart file part."""
        return (self.path.name, self.data, "application/octet-stream")


def load(path: str | os.PathLike) -> FlashImage:
    """Read and check a flash image file.

    Raises:
        FlashImageError: the file is missing, empty, or over 15 MiB.
    """
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise FlashImageError(f"flash image {str(p)!r}: {exc.strerror}") from None
    if size > MAX_FLASH_IMAGE_BYTES:
        raise FlashImageError(
            f"flash image {str(p)!r} is {size} bytes; at most "
            f"{MAX_FLASH_IMAGE_BYTES} (15 MiB) fit above flash offset "
            f"{FLASH_OFFSET:#x}"
        )
    if size == 0:
        raise FlashImageError(f"flash image {str(p)!r} is empty")
    data = p.read_bytes()
    if len(data) > MAX_FLASH_IMAGE_BYTES:  # grew while we looked
        raise FlashImageError(f"flash image {str(p)!r} is over 15 MiB")
    return FlashImage(path=p, data=data, sha256=hashlib.sha256(data).hexdigest())


def confirmed(body: object, image: FlashImage) -> bool:
    """Whether a server reply acknowledges ``image`` (its ``flash_image``
    carries the same sha256). A server from before flash images ignores the
    upload and sends no ``flash_image``."""
    info = body.get("flash_image") if isinstance(body, dict) else None
    return isinstance(info, dict) and info.get("sha256") == image.sha256


UNSUPPORTED = (
    "this server does not take flash images yet; nothing was flashed. Run "
    "without flash_image, or try again once the server is updated"
)
