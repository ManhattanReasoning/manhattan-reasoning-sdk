#!/usr/bin/env python3
# ruff: noqa: UP031, E741  (printf-style reports, Doom's short field names)
"""wadtool.py - strip Freedoom Phase 1 down to an episode-1-only, sound-free IWAD
and package it as the MRGWAD01 flash region image.

Usage:
  wadtool.py strip   <in.wad> <out.wad> [--maps E1M1,E1M2,...] [--report out.json]
  wadtool.py pack    <in.wad> <out.bin> [--region-size 0xB00000]
  wadtool.py verify  <stripped.wad | region.bin>
  wadtool.py list    <file.wad>

Only the Python standard library is used.  Written for this project; MIT-style,
do what you like with it.  The *data* it produces is Freedoom (BSD-3-Clause).
"""

import argparse
import hashlib
import json
import re
import struct
import sys
import zlib

MAP_LUMPS = (
    "THINGS",
    "LINEDEFS",
    "SIDEDEFS",
    "VERTEXES",
    "SEGS",
    "SSECTORS",
    "NODES",
    "SECTORS",
    "REJECT",
    "BLOCKMAP",
)
MAP_RE = re.compile(r"^E(\d)M(\d)$")
MAGIC = b"MRGWAD01"
HDR_LEN = 16
ALIGN = 4  # every lump starts on a 4-byte boundary (XIP-safe for
# direct pointer casts to short/int on RV32)

# Doom engine tables that name textures directly (p_switch.c / p_spec.c / r_sky).
SWITCHES = [  # (off, on, episode)
    ("SW1BRCOM", "SW2BRCOM", 1),
    ("SW1BRN1", "SW2BRN1", 1),
    ("SW1BRN2", "SW2BRN2", 1),
    ("SW1BRNGN", "SW2BRNGN", 1),
    ("SW1BROWN", "SW2BROWN", 1),
    ("SW1COMM", "SW2COMM", 1),
    ("SW1COMP", "SW2COMP", 1),
    ("SW1DIRT", "SW2DIRT", 1),
    ("SW1EXIT", "SW2EXIT", 1),
    ("SW1GRAY", "SW2GRAY", 1),
    ("SW1GRAY1", "SW2GRAY1", 1),
    ("SW1METAL", "SW2METAL", 1),
    ("SW1PIPE", "SW2PIPE", 1),
    ("SW1SLAD", "SW2SLAD", 1),
    ("SW1STARG", "SW2STARG", 1),
    ("SW1STON1", "SW2STON1", 1),
    ("SW1STON2", "SW2STON2", 1),
    ("SW1STONE", "SW2STONE", 1),
    ("SW1STRTN", "SW2STRTN", 1),
    ("SW1BLUE", "SW2BLUE", 2),
    ("SW1CMT", "SW2CMT", 2),
    ("SW1GARG", "SW2GARG", 2),
    ("SW1GSTON", "SW2GSTON", 2),
    ("SW1HOT", "SW2HOT", 2),
    ("SW1LION", "SW2LION", 2),
    ("SW1SATYR", "SW2SATYR", 2),
    ("SW1SKIN", "SW2SKIN", 2),
    ("SW1VINE", "SW2VINE", 2),
    ("SW1WOOD", "SW2WOOD", 2),
]
ANIM_TEXTURES = [  # (end, start) from p_spec.c animdefs, wall textures only
    ("BLODGR4", "BLODGR1"),
    ("SLADRIP3", "SLADRIP1"),
    ("BLODRIP4", "BLODRIP1"),
    ("FIREWALL", "FIREWALA"),
    ("GSTFONT3", "GSTFONT1"),
    ("FIRELAVA", "FIRELAV3"),
    ("FIREMAG3", "FIREMAG1"),
    ("FIREBLU2", "FIREBLU1"),
    ("ROCKRED3", "ROCKRED1"),
    ("BFALL4", "BFALL1"),
    ("SFALL4", "SFALL1"),
    ("WFALL4", "WFALL1"),
    ("DBRAIN4", "DBRAIN1"),
]
SKIES = ("SKY1", "SKY2", "SKY3", "SKY4")  # tiny cost; keeps registered/retail mode safe

# Whole lumps that are never used on the boards (no audio) or only by other
# episodes / other engines.  Patterns are full-match regexes on the lump name.
DROP_RULES = [
    (r"DMXGUS", "GUS patch mapping (no audio on board)"),
    (r"VICTORY2", "episode 2 ending picture"),
    (r"PFUB[12]|END[0-6]", "episode 3 ending bunny/animation"),
    (r"ENDPIC", "episode 4 ending picture"),
    (r"BOSSBACK", "Doom II cast-call background"),
    (r"WIMAP[12]|WIA[12]\d{4}", "episode 2/3 intermission map + animations"),
    (r"WILV[1-3]\d", "episode 2-4 level-name graphics"),
    (
        r"PRBOOM|M_(GENERL|SETUP|KEYBND|WEAP|STAT|AUTO|ENEM|MESS|CHAT|HORSEN|VERSEN|LOKSEN|"
        r"ACCEL|ABOUT|CHATM|COMPAT|DEMOS|DMFLAG|ETCOPT|FEAT|GSET|HUD|JOYSET|LDSV|MENUS|MOUSE|"
        r"MULTI|PLAYER|SERIAL|SOUND|STATUS|TCPIP|VIDEO|WAD|WADOPT|CRISPY)",
        "PrBoom+/Crispy-only menu graphics (not used by vanilla/doomgeneric)",
    ),
]


# Sound/music lumps are replaced (not removed) by one shared silent stub each:
# s_sound.c S_ChangeMusic() does W_GetNumForName("D_xxx") even when no music
# module is compiled in, so the *names* must exist.  Stubs are valid formats.
# MUS: header "MUS\x1a", scorelen=1, scorestart=16, 0 primary/secondary channels,
# 0 instruments, then a single "score end" event (0x60).
STUB_MUS = b"MUS\x1a" + struct.pack("<HHHHHH", 1, 16, 0, 0, 0, 0) + b"\x60" + b"\0" * 3
# DMX digital sound: format 3, 11025 Hz, 64 samples of silence (0x80); >48
# samples so Chocolate/doomgeneric's sound module would accept it.
STUB_DS = struct.pack("<HHI", 3, 11025, 64) + b"\x80" * 64
# PC speaker: format 0, 1 tone, tone 0 (silence).
STUB_DP = struct.pack("<HH", 0, 1) + b"\0" + b"\0" * 3
STUB_RULES = [
    (
        r"D_.*",
        STUB_MUS,
        "music -> silent MUS stub (name kept: S_ChangeMusic looks it up)",
    ),
    (r"DS.*", STUB_DS, "sound effect -> silent DMX stub (name kept)"),
    (r"DP.*", STUB_DP, "PC-speaker sound -> silent stub (name kept)"),
]


# ----------------------------------------------------------------------------- WAD I/O
def read_wad(data):
    ident, n, dirofs = struct.unpack_from("<4sii", data, 0)
    if ident not in (b"IWAD", b"PWAD"):
        raise ValueError(f"not a WAD: {ident!r}")
    if dirofs < 12 or dirofs + 16 * n > len(data):
        raise ValueError("directory out of range")
    lumps = []
    for i in range(n):
        pos, size, name = struct.unpack_from("<ii8s", data, dirofs + 16 * i)
        name = name.split(b"\0", 1)[0].decode("ascii")
        if size < 0 or (size and (pos < 12 or pos + size > len(data))):
            raise ValueError("lump %d %s out of range" % (i, name))
        lumps.append([name, data[pos : pos + size], pos])
    return ident, lumps


def write_wad(lumps, ident=b"IWAD"):
    """lumps: list of (name, bytes).  Identical payloads are stored once
    (directory entries may share data; that is legal WAD and the engine never
    writes into lumps it got from W_CacheLump of an IWAD)."""
    out = bytearray(12)
    seen = {}
    entries = []
    for name, payload in lumps:
        if len(payload) == 0:
            entries.append((len(out) if not entries else entries[-1][0], 0, name))
            continue
        key = hashlib.sha256(payload).digest()
        if key in seen:
            entries.append((seen[key], len(payload), name))
            continue
        while len(out) % ALIGN:
            out.append(0)
        seen[key] = len(out)
        entries.append((len(out), len(payload), name))
        out += payload
    while len(out) % ALIGN:
        out.append(0)
    dirofs = len(out)
    for pos, size, name in entries:
        nb = name.encode("ascii")
        assert len(nb) <= 8, name
        out += struct.pack("<ii8s", pos, size, nb)
    struct.pack_into("<4sii", out, 0, ident, len(entries), dirofs)
    return bytes(out)


# ----------------------------------------------------------------------------- textures
def parse_pnames(b):
    (n,) = struct.unpack_from("<i", b, 0)
    return [
        b[4 + 8 * i : 12 + 8 * i].split(b"\0", 1)[0].decode("ascii").upper()
        for i in range(n)
    ]


def parse_textures(b):
    (n,) = struct.unpack_from("<i", b, 0)
    offs = struct.unpack_from("<%di" % n, b, 4)
    tex = []
    for o in offs:
        name, masked, w, h, coldir, pc = struct.unpack_from("<8siHHih", b, o)
        patches = [
            list(struct.unpack_from("<hhhhh", b, o + 22 + 10 * k)) for k in range(pc)
        ]
        tex.append(
            {
                "name": name.split(b"\0", 1)[0].decode("ascii").upper(),
                "masked": masked,
                "w": w,
                "h": h,
                "coldir": coldir,
                "patches": patches,
            }
        )
    return tex


def build_textures(tex):
    hdr = struct.pack("<i", len(tex))
    body = bytearray()
    offs = []
    base = 4 + 4 * len(tex)
    for t in tex:
        while (
            base + len(body)
        ) % 4:  # keep maptexture_t int fields 4-aligned for XIP reads
            body.append(0)
        offs.append(base + len(body))
        body += struct.pack(
            "<8siHHih",
            t["name"].encode("ascii"),
            t["masked"],
            t["w"],
            t["h"],
            t["coldir"],
            len(t["patches"]),
        )
        for p in t["patches"]:
            body += struct.pack("<hhhhh", *p)
    return hdr + struct.pack("<%di" % len(offs), *offs) + bytes(body)


def build_pnames(names):
    return struct.pack("<i", len(names)) + b"".join(
        n.encode("ascii").ljust(8, b"\0") for n in names
    )


def sidedef_textures(b):
    used = set()
    for i in range(len(b) // 30):
        for k in range(3):
            nm = (
                b[30 * i + 4 + 8 * k : 30 * i + 12 + 8 * k]
                .split(b"\0", 1)[0]
                .decode("ascii")
                .upper()
            )
            if nm and nm != "-":
                used.add(nm)
    return used


def sector_flats(b):
    used = set()
    for i in range(len(b) // 26):
        for k in range(2):
            used.add(
                b[26 * i + 4 + 8 * k : 26 * i + 12 + 8 * k]
                .split(b"\0", 1)[0]
                .decode("ascii")
                .upper()
            )
    return used


# ----------------------------------------------------------------------------- strip
def group_maps(lumps):
    """Return dict mapname -> (start_index, end_index_exclusive)."""
    maps = {}
    i = 0
    while i < len(lumps):
        if MAP_RE.match(lumps[i][0]):
            j = i + 1
            while j < len(lumps) and lumps[j][0] in MAP_LUMPS:
                j += 1
            maps[lumps[i][0]] = (i, j)
            i = j
        else:
            i += 1
    return maps


def strip(data, keep_maps, report):
    ident, lumps = read_wad(data)
    names = [l[0] for l in lumps]
    maps = group_maps(lumps)
    dropped = {}

    def drop(name, size, why):
        d = dropped.setdefault(why, {"lumps": 0, "bytes": 0, "names": []})
        d["lumps"] += 1
        d["bytes"] += size
        d["names"].append(name)

    # textures used by kept maps
    used_tex, used_flats = set(), set()
    for m in keep_maps:
        if m not in maps:
            raise SystemExit(f"map {m} not in WAD")
        a, b = maps[m]
        for nm, payload, _ in lumps[a:b]:
            if nm == "SIDEDEFS":
                used_tex |= sidedef_textures(payload)
            elif nm == "SECTORS":
                used_flats |= sector_flats(payload)

    pnames = parse_pnames(lumps[names.index("PNAMES")][1])
    tex = parse_textures(lumps[names.index("TEXTURE1")][1])
    if "TEXTURE2" in names:
        tex += parse_textures(lumps[names.index("TEXTURE2")][1])
    tex_index = {t["name"]: i for i, t in enumerate(tex)}
    missing = sorted(t for t in used_tex if t not in tex_index)
    if missing:
        raise SystemExit(f"maps reference textures not in TEXTURE1/2: {missing}")

    need = set(used_tex) | set(SKIES)
    for off, on, ep in SWITCHES:
        need |= {off, on}
    keep_idx = {0}  # texture 0 is the engine's "no texture" placeholder; keep it first
    for n in need:
        if n in tex_index:
            keep_idx.add(tex_index[n])
    for end, start in ANIM_TEXTURES:
        if start in tex_index and end in tex_index:
            lo, hi = tex_index[start], tex_index[end]
            if any(lo <= i <= hi for i in keep_idx):
                keep_idx |= set(
                    range(lo, hi + 1)
                )  # engine animates by texture index range
    kept_tex = [tex[i] for i in sorted(keep_idx)]

    # rebuild PNAMES with only referenced patches, remap
    new_pn, remap = [], {}
    for t in kept_tex:
        for p in t["patches"]:
            old = p[2]
            if old not in remap:
                remap[old] = len(new_pn)
                new_pn.append(pnames[old])
    for t in kept_tex:
        t["patches"] = [[p[0], p[1], remap[p[2]], p[3], p[4]] for p in t["patches"]]
    kept_patch_names = set(new_pn)

    # walk the directory
    out = []
    section = None
    keep_map_ranges = [maps[m] for m in keep_maps]
    drop_map_ranges = [(m, r) for m, r in maps.items() if m not in keep_maps]
    demo1 = lumps[names.index("DEMO1")][1] if "DEMO1" in names else None
    demo_info = {}
    for i, (nm, payload, _) in enumerate(lumps):
        if any(a <= i < b for _, (a, b) in drop_map_ranges):
            drop(nm, len(payload), "maps outside episode 1 / not selected")
            continue
        if any(a <= i < b for a, b in keep_map_ranges):
            out.append((nm, payload))
            continue
        if nm in (
            "S_START",
            "SS_START",
            "P_START",
            "P1_START",
            "P2_START",
            "P3_START",
            "F_START",
            "FF_START",
            "F1_START",
            "F2_START",
            "F3_START",
        ):
            section = nm[0]
            out.append((nm, payload))
            continue
        if nm.endswith("_END") and nm[0] in "SPF":
            section = (
                None
                if nm in ("S_END", "SS_END", "P_END", "F_END", "FF_END")
                else section
            )
            out.append((nm, payload))
            continue
        if section == "P":
            if nm.upper() in kept_patch_names:
                out.append((nm, payload))
            else:
                drop(
                    nm, len(payload), "wall patches not referenced by any kept texture"
                )
            continue
        if section in ("S", "F"):
            out.append((nm, payload))  # all sprites and all flats kept (see README)
            continue
        if nm == "TEXTURE1":
            out.append((nm, build_textures(kept_tex)))
            continue
        if nm == "TEXTURE2":
            drop(nm, len(payload), "TEXTURE2 merged into TEXTURE1")
            continue
        if nm == "PNAMES":
            out.append((nm, build_pnames(new_pn)))
            continue
        if re.fullmatch(r"DEMO\d", nm):
            ep, mp = payload[2], payload[3]
            if payload[0] == 109 and ep == 1 and "E1M%d" % mp in keep_maps:
                out.append((nm, payload))
                demo_info[nm] = "kept (E%dM%d)" % (ep, mp)
            else:
                # the attract loop unconditionally plays DEMO1..3 (DEMO4 in retail);
                # a missing lump or a demo on a missing map is an I_Error.
                out.append((nm, demo1))
                demo_info[nm] = "was E%dM%d -> aliased to DEMO1 data" % (ep, mp)
                drop(
                    nm,
                    len(payload),
                    "demo on a dropped map (directory entry kept, aliased to DEMO1)",
                )
            continue
        stub = None
        for pat, sb, reason in STUB_RULES:
            if re.fullmatch(pat, nm):
                stub = (sb, reason)
                break
        if stub:
            out.append((nm, stub[0]))
            drop(nm, len(payload) - len(stub[0]), stub[1])
            continue
        why = None
        for pat, reason in DROP_RULES:
            if re.fullmatch(pat, nm):
                why = reason
                break
        if why:
            drop(nm, len(payload), why)
            continue
        out.append((nm, payload))

    wad = write_wad(out, ident)
    report.update(
        {
            "kept_maps": keep_maps,
            "textures_kept": len(kept_tex),
            "textures_total": len(tex),
            "pnames_kept": len(new_pn),
            "pnames_total": len(pnames),
            "flats_used_by_kept_maps": sorted(used_flats),
            "demos": demo_info,
            "dropped": {
                k: {"lumps": v["lumps"], "bytes": v["bytes"], "names": v["names"]}
                for k, v in dropped.items()
            },
            "lumps_in": len(lumps),
            "lumps_out": len(out),
            "bytes_in": len(data),
            "bytes_out": len(wad),
        }
    )
    return wad


# ----------------------------------------------------------------------------- verify
REQUIRED = (
    [
        "PLAYPAL",
        "COLORMAP",
        "ENDOOM",
        "TEXTURE1",
        "PNAMES",
        "TITLEPIC",
        "INTERPIC",
        "HELP1",
        "HELP2",
        "CREDIT",
        "M_DOOM",
        "STBAR",
        "STARMS",
        "STTMINUS",
        "STTPRCNT",
        "WIMAP0",
        "M_EPISOD",
        "M_EPI1",
        "M_EPI2",
        "M_EPI3",
        "M_NGAME",
        "M_SKILL",
        "M_SKULL1",
        "M_SKULL2",
        "M_OPTION",
        "M_PAUSE",
        "M_THERML",
        "M_THERMM",
        "M_THERMR",
        "M_THERMO",
        "BRDR_TL",
        "BRDR_B",
        "WIENTER",
        "WIF",
        "WIOSTK",
        "WIOSTI",
        "WIPCNT",
        "WIMINUS",
        "WICOLON",
        "WISPLAT",
        "WIURH0",
        "WIURH1",
        "STDISK",
        "DEMO1",
        "DEMO2",
        "DEMO3",
        "D_INTRO",
        "D_INTER",
        "D_VICTOR",
        "GENMIDI",
        "S_START",
        "S_END",
        "F_START",
        "F_END",
        "P_START",
        "P_END",
        "F_SKY1",
        # flats/textures named directly in engine code
        "FLOOR4_8",
        "SFLR6_1",
        "MFLR8_4",
        "MFLR8_3",
        "FLOOR7_2",
        "GRNROCK",
    ]
    + ["STTNUM%d" % i for i in range(10)]
    + ["STGNUM%d" % i for i in range(10)]
    + ["STYSNUM%d" % i for i in range(10)]
    + ["STKEYS%d" % i for i in range(6)]
    + ["WINUM%d" % i for i in range(10)]
    + ["STCFN%03d" % i for i in range(33, 96)]
    + ["WILV0%d" % i for i in range(9)]
    + ["STFST%d%d" % (a, b) for a in range(5) for b in range(3)]
    + ["D_E1M%d" % i for i in range(1, 10)]
    + ["STFGOD0", "STFDEAD0"]
    + ["STFB%d" % i for i in range(4)]
    + ["STPB%d" % i for i in range(4)]
)
ENGINE_TEXTURES = list(SKIES[:1]) + [s for sw in SWITCHES if sw[2] == 1 for s in sw[:2]]


def patch_ok(b):
    """Validate a Doom picture (patch_t) lump."""
    if len(b) < 8:
        return False
    w, h, lo, to = struct.unpack_from("<hhhh", b, 0)
    if not (0 < w <= 4096 and 0 < h <= 4096) or len(b) < 8 + 4 * w:
        return False
    for c in struct.unpack_from("<%di" % w, b, 8):
        if c < 8 + 4 * w or c >= len(b):
            return False
        p = c
        while True:
            if p >= len(b):
                return False
            top = b[p]
            if top == 0xFF:
                break
            ln = b[p + 1]
            p += 4 + ln
    return True


def verify(path, expect_maps=None):
    data = open(path, "rb").read()
    info = {}
    if data[:8] == MAGIC:
        ln, crc = struct.unpack_from("<II", data, 8)
        wad = data[HDR_LEN : HDR_LEN + ln]
        if len(wad) != ln:
            raise SystemExit("region truncated")
        if zlib.crc32(wad) & 0xFFFFFFFF != crc:
            raise SystemExit("CRC mismatch")
        pad = data[HDR_LEN + ln :]
        if len(data) % 4096 or any(x != 0xFF for x in pad):
            raise SystemExit("bad padding")
        info["region_bytes"] = len(data)
        info["crc32"] = f"{crc:08x}"
        data = wad
    ident, lumps = read_wad(data)
    names = [l[0] for l in lumps]
    errs = []
    nameset = set(names)
    for r in REQUIRED:
        if r not in nameset:
            errs.append("missing required lump " + r)
    for nm, payload, pos in lumps:
        if payload and pos % ALIGN:
            errs.append("lump %s not %d-byte aligned" % (nm, ALIGN))
    # markers balanced and ordered
    for a, b in (("S_START", "S_END"), ("P_START", "P_END"), ("F_START", "F_END")):
        if a in nameset and b in nameset and names.index(a) > names.index(b):
            errs.append(f"marker order {a}/{b}")
    # maps
    maps = group_maps(lumps)
    for m, (a, b) in maps.items():
        got = [l[0] for l in lumps[a + 1 : b]]
        if got != list(MAP_LUMPS):
            errs.append(f"{m} has lumps {got}")
    if expect_maps:
        for m in expect_maps:
            if m not in maps:
                errs.append("missing map " + m)
    # textures -> patches
    pn = parse_pnames(lumps[names.index("PNAMES")][1])
    tex = parse_textures(lumps[names.index("TEXTURE1")][1])
    if "TEXTURE2" in nameset:
        tex += parse_textures(lumps[names.index("TEXTURE2")][1])
    texnames = {t["name"] for t in tex}
    t1 = lumps[names.index("TEXTURE1")][1]
    for o in struct.unpack_from("<%di" % len(tex), t1, 4)[
        : struct.unpack_from("<i", t1, 0)[0]
    ]:
        if o % 4:
            errs.append("TEXTURE1 entry at offset %d not 4-aligned" % o)
    upper = {n.upper(): i for i, n in enumerate(names)}
    p0 = names.index("P_START")
    p1 = names.index("P_END")
    for i, p in enumerate(pn):
        if p not in upper:
            errs.append(f"PNAMES entry {p} has no lump")
        elif not patch_ok(lumps[upper[p]][1]):
            errs.append(f"patch {p} malformed")
    for t in tex:
        if not t["patches"]:
            errs.append("texture {} has no patches".format(t["name"]))
        for p in t["patches"]:
            if not 0 <= p[2] < len(pn):
                errs.append("texture %s bad patch index %d" % (t["name"], p[2]))
    for t in ENGINE_TEXTURES:
        if t not in texnames:
            errs.append(f"engine-referenced texture {t} missing")
    # flats
    f0, f1 = names.index("F_START"), names.index("F_END")
    flats = {n.upper() for n, p, _ in lumps[f0 + 1 : f1] if p}
    for n, p, _ in lumps[f0 + 1 : f1]:
        if p and len(p) != 4096:
            errs.append("flat %s size %d" % (n, len(p)))
    for m, (a, b) in maps.items():
        for nm, payload, _ in lumps[a:b]:
            if nm == "SIDEDEFS":
                for t in sidedef_textures(payload):
                    if t not in texnames:
                        errs.append(f"{m} uses missing texture {t}")
            if nm == "SECTORS":
                for f in sector_flats(payload):
                    if f not in flats:
                        errs.append(f"{m} uses missing flat {f}")
    # sprites
    s0, s1 = names.index("S_START"), names.index("S_END")
    nspr = 0
    for n, p, _ in lumps[s0 + 1 : s1]:
        if p:
            nspr += 1
            if not patch_ok(p):
                errs.append(f"sprite {n} malformed")
    # graphics outside sections that are pictures
    for n in ("TITLEPIC", "STBAR", "M_DOOM", "WIMAP0", "HELP1", "CREDIT", "INTERPIC"):
        if n in upper and not patch_ok(lumps[upper[n]][1]):
            errs.append(f"picture {n} malformed")
    pp = lumps[upper["PLAYPAL"]][1]
    if len(pp) != 14 * 768:
        errs.append("PLAYPAL size")
    if len(lumps[upper["COLORMAP"]][1]) < 34 * 256:
        errs.append("COLORMAP size")
    for d in ("DEMO1", "DEMO2", "DEMO3", "DEMO4"):
        if d in upper:
            b = lumps[upper[d]][1]
            if "E%dM%d" % (b[2], b[3]) not in maps:
                errs.append(
                    "%s plays map E%dM%d which is not present" % (d, b[2], b[3])
                )

    def has(x):
        return x in nameset

    info.update(
        {
            "ident": ident.decode(),
            "lumps": len(lumps),
            "wad_bytes": len(data),
            "maps": sorted(maps),
            "textures": len(tex),
            "pnames": len(pn),
            "patch_lumps": len([1 for n, p, _ in lumps[p0 + 1 : p1] if p]),
            "flats": len(flats),
            "sprite_lumps": nspr,
            "sound_lumps": len([n for n in names if n[:2] in ("DS", "DP")]),
            "music_lumps": len([n for n in names if n.startswith("D_")]),
            "gamemode_guess": "retail"
            if has("E4M1")
            else "registered"
            if has("E3M1")
            else "shareware",
            "sha256": hashlib.sha256(data).hexdigest(),
            "errors": errs,
        }
    )
    return info


# ----------------------------------------------------------------------------- pack
def pack(wad, region_size):
    body = MAGIC + struct.pack("<II", len(wad), zlib.crc32(wad) & 0xFFFFFFFF) + wad
    padded = (len(body) + 4095) // 4096 * 4096
    body += b"\xff" * (padded - len(body))
    if len(body) > region_size:
        raise SystemExit("region image %d > region %d" % (len(body), region_size))
    return body


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("strip")
    a.add_argument("inp")
    a.add_argument("out")
    a.add_argument("--maps", default=",".join("E1M%d" % i for i in range(1, 10)))
    a.add_argument("--report")
    a = sp.add_parser("pack")
    a.add_argument("inp")
    a.add_argument("out")
    a.add_argument("--region-size", type=lambda s: int(s, 0), default=0xB00000)
    a = sp.add_parser("verify")
    a.add_argument("inp")
    a.add_argument("--maps")
    a = sp.add_parser("list")
    a.add_argument("inp")
    args = ap.parse_args()
    if args.cmd == "strip":
        rep = {}
        wad = strip(open(args.inp, "rb").read(), args.maps.split(","), rep)
        open(args.out, "wb").write(wad)
        if args.report:
            json.dump(rep, open(args.report, "w"), indent=1)
        print(
            "%d -> %d bytes, %d -> %d lumps"
            % (rep["bytes_in"], rep["bytes_out"], rep["lumps_in"], rep["lumps_out"])
        )
    elif args.cmd == "pack":
        reg = pack(open(args.inp, "rb").read(), args.region_size)
        open(args.out, "wb").write(reg)
        print(
            "region image %d bytes (0x%x), %d bytes free of 0x%x"
            % (len(reg), len(reg), args.region_size - len(reg), args.region_size)
        )
    elif args.cmd == "verify":
        info = verify(args.inp, args.maps.split(",") if args.maps else None)
        print(json.dumps(info, indent=1))
        if info["errors"]:
            sys.exit(1)
    elif args.cmd == "list":
        _, lumps = read_wad(open(args.inp, "rb").read())
        for i, (n, p, pos) in enumerate(lumps):
            print("%5d %-8s %8d @%d" % (i, n, len(p), pos))


if __name__ == "__main__":
    main()
