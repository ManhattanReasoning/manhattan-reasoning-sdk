#!/usr/bin/env python3
"""Build the session flash image for Doom (SDK `flash_image=`).

    mkimage.py OUT --program program.bin --pack mappack.bin --wad wad_region.bin
               [--full16 FLASH16.img]

Byte 0 of the image is written at flash 0x100000, which the CPU sees at
0x20000000 (doom_soc FLASH_OFFSET). Layout (image offset / flash / CPU):

    0x000000  0x100000  0x20000000  program (crt0 + XIP code), <= 2 MB
    0x200000  0x300000  0x20200000  map pack "MRGPAK01", <= 2 MB
    0x400000  0x500000  0x20400000  "MRGWAD01" region (header + WAD)

The gaps are 0xFF (erased flash). --full16 also writes a 16 MB image with the
first 1 MB erased, for the simulator.
"""

import argparse
import hashlib
import struct
import zlib

PROG, PACK, WAD = 0x000000, 0x200000, 0x400000
MAX = 15 << 20


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--program", required=True)
    ap.add_argument("--pack", required=True)
    ap.add_argument("--wad", required=True, help="the MRGWAD01 region (wad_region.bin)")
    ap.add_argument("--full16")
    a = ap.parse_args()
    prog = open(a.program, "rb").read()
    pack = open(a.pack, "rb").read()
    wad = open(a.wad, "rb").read()
    assert len(prog) <= PACK - PROG, "program > 2 MB"
    assert pack[:8] == b"MRGPAK01" and len(pack) <= WAD - PACK, "bad pack"
    assert wad[:8] == b"MRGWAD01", "bad WAD region"
    n, crc = struct.unpack_from("<II", wad, 8)
    assert zlib.crc32(wad[16 : 16 + n]) == crc, "WAD region CRC mismatch"
    img = bytearray(b"\xff" * (WAD + len(wad)))
    img[PROG : PROG + len(prog)] = prog
    img[PACK : PACK + len(pack)] = pack
    img[WAD : WAD + len(wad)] = wad
    assert len(img) <= MAX
    open(a.out, "wb").write(img)
    print(f"{a.out}: {len(img)} bytes, sha256 {hashlib.sha256(img).hexdigest()}")
    if a.full16:
        full = bytearray(b"\xff" * (16 << 20))
        full[0x100000 : 0x100000 + len(img)] = img
        open(a.full16, "wb").write(full)


if __name__ == "__main__":
    main()
