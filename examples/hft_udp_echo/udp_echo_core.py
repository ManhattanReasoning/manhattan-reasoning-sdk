"""Fetch the eth_udp_echo core this example tests.

The core comes from github.com/sumit-git-hub-design/HFT (eth_udp_echo/).
That repository has no license, so this SDK does not redistribute the file:
it is downloaded at a pinned commit, checked against a SHA-256, and kept in
third_party/ (git-ignored) next to design.v, where `mrg run` / `mrg synth`
find it like any other local Verilog dependency.

    python examples/hft_udp_echo/udp_echo_core.py      # fetch once

client_sdk.py calls ensure() itself, so `mrg run` needs no extra step.
Set $HFT_UDP_ECHO_CORE to a local copy of eth_udp_echo.v to skip the
download (the hash is still checked).
"""

import hashlib
import os
import shutil
import sys
import urllib.request
from pathlib import Path

REPO = "https://github.com/sumit-git-hub-design/HFT"
COMMIT = "79f997e77484796b2527a6d9c33ca1755bd335ff"
URL = (
    "https://raw.githubusercontent.com/sumit-git-hub-design/HFT/"
    f"{COMMIT}/eth_udp_echo/eth_udp_echo.v"
)
SHA256 = "1273a523d24fcbe4f806495dbe966e862ba53e41215667da31cbb0963e8922ea"
DEST = Path(__file__).resolve().with_name("third_party") / "eth_udp_echo.v"


class CoreUnavailable(RuntimeError):
    pass


def _ok(path: Path) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == SHA256


def ensure(quiet: bool = False) -> Path:
    """Return the path of the pinned core, downloading it if needed."""
    if _ok(DEST):
        return DEST
    DEST.parent.mkdir(exist_ok=True)
    tmp = DEST.with_suffix(".part")
    local = os.environ.get("HFT_UDP_ECHO_CORE")
    try:
        if local:
            shutil.copyfile(local, tmp)
        else:
            if not quiet:
                print(f"fetching eth_udp_echo.v from {REPO} @ {COMMIT[:12]} ...")
            with urllib.request.urlopen(URL, timeout=30) as resp:
                tmp.write_bytes(resp.read())
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise CoreUnavailable(f"could not get eth_udp_echo.v: {exc}") from exc
    if not _ok(tmp):
        tmp.unlink(missing_ok=True)
        raise CoreUnavailable(
            "eth_udp_echo.v does not match the pinned SHA-256; refusing to use it"
        )
    tmp.replace(DEST)
    return DEST


if __name__ == "__main__":
    try:
        print(ensure())
    except CoreUnavailable as exc:
        sys.exit(f"error: {exc}")
