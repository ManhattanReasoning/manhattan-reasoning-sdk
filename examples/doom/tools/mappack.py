#!/usr/bin/env python3
# ruff: noqa: UP031, E741  (printf-style reports, Doom's short field names)
"""mappack.py: build the MRW Doom "map pack" (MRGPAK01) from the flash WAD
region image, for flash offset 0x300000 (CPU 0x20200000).

The pack holds read-only data that the engine would otherwise build in RAM at
startup or level load, laid out so the engine uses it in place from flash:

  per map E1M1..E1M9:
    vertexes   fixed_t x, y                         (8 bytes each)
    lines      line_t, see mrw_pack.h               (28 bytes each)
    sides      side_t, texture numbers resolved     (14 bytes each)
    sectors    static part: tag, line list, blockbox (16 bytes each)
    seclines   u16 line numbers, per sector, in P_GroupLines order
    subsectors sector number, numlines, firstline   (6 bytes each)
  global:
    sprite frame tables (R_InitSpriteDefs result, spriteframe_t layout)
    texture table + per-texture column table (R_GetColumn single-patch
      columns resolved to WAD offsets; 0xFFFFFFFF = composite column)
    precomposited columns: columns covered by zero or several patches,
      composited here exactly as R_GetColumn does at run time, deduplicated,
      textures used by the maps first, as much as fits; the column table
      points at them like a single-patch column (offsets wrap below the WAD)
    PNAMES -> lump number table

Everything is computed exactly as the engine (doomgeneric + MRW changes)
computes it at run time; the engine checks the pack header (magic, version,
WAD CRC) and refuses a mismatched pack. Output is deterministic.

usage: mappack.py WAD_REGION.bin INFO_C OUT.bin [--json OUT.json] [--args "..."]

GPLv2 or later (part of the MRW Doom port; the algorithms follow
Chocolate Doom's p_setup.c, r_things.c and r_data.c).
"""

import argparse
import hashlib
import json
import re
import struct
import zlib

PACK_MAGIC = b"MRGPAK01"
PACK_VERSION = 2
PACK_CPU_ADDR = 0x20200000  # flash 0x300000
PACK_MAX = 0x200000  # up to flash 0x4FFFFF
WAD_CPU_ADDR = 0x20400000 + 16  # mrw_wad_base: the WAD after the MRGWAD01 header
HDR_SIZE = 256
ARGS_OFF = 128
ARGS_LEN = 128

FRACBITS = 16
FRACUNIT = 1 << FRACBITS
MAXRADIUS = 32 * FRACUNIT
MAPBLOCKSHIFT = FRACBITS + 7
MAXINT = 0x7FFFFFFF
MININT = -0x80000000
BOXTOP, BOXBOTTOM, BOXLEFT, BOXRIGHT = 0, 1, 2, 3
ML_TWOSIDED = 4
ST_HORIZONTAL, ST_VERTICAL, ST_POSITIVE, ST_NEGATIVE = 0, 1, 2, 3


def s32(v):
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v & 0x80000000 else v


def fixed_div(a, b):
    # m_fixed.c FixedDiv
    if (abs(a) >> 14) >= abs(b):
        return MININT if (a ^ b) < 0 else MAXINT
    q = a << 16
    r = abs(q) // abs(b)
    if (q < 0) != (b < 0):
        r = -r
    return s32(r)


class Wad:
    def __init__(self, region):
        if region[:8] != b"MRGWAD01":
            raise SystemExit("not an MRGWAD01 region image")
        self.wad_len, self.wad_crc = struct.unpack_from("<II", region, 8)
        self.w = region[16 : 16 + self.wad_len]
        if zlib.crc32(self.w) & 0xFFFFFFFF != self.wad_crc:
            raise SystemExit("WAD CRC mismatch in region image")
        ident, n, off = struct.unpack_from("<4sii", self.w, 0)
        self.lumps = []
        for i in range(n):
            pos, size, name = struct.unpack_from("<ii8s", self.w, off + 16 * i)
            self.lumps.append((pos, size, name))

    def name(self, i):
        return self.lumps[i][2]

    def check(self, name):
        # W_CheckNumForName: upper-cased key, zero padded, last match wins
        k = name.split(b"\0")[0][:8].upper().ljust(8, b"\0")
        for i in range(len(self.lumps) - 1, -1, -1):
            if self.lumps[i][2] == k:
                return i
        return -1

    def get(self, name):
        i = self.check(name)
        if i < 0:
            raise SystemExit(f"lump {name!r} not found")
        return i

    def data(self, i):
        pos, size, _ = self.lumps[i]
        return self.w[pos : pos + size]


class Pack:
    def __init__(self):
        self.b = bytearray(HDR_SIZE)

    def align(self, a=4):
        while len(self.b) % a:
            self.b.append(0)

    def add(self, data, a=4):
        self.align(a)
        off = len(self.b)
        self.b += data
        return off


def load_textures(wad):
    """R_InitTextures + name lookup (port/r_textures_mrw.c)."""
    names = wad.data(wad.get(b"PNAMES"))
    npn = struct.unpack_from("<i", names, 0)[0]
    pnames = [wad.check(names[4 + 8 * i : 12 + 8 * i]) for i in range(npn)]
    texs = []
    t1 = wad.get(b"TEXTURE1")
    lumps = [t1]
    t2 = wad.check(b"TEXTURE2")
    if t2 != -1:
        lumps.append(t2)
    for li in lumps:
        pos = wad.lumps[li][0]
        d = wad.data(li)
        n = struct.unpack_from("<i", d, 0)[0]
        for i in range(n):
            o = struct.unpack_from("<i", d, 4 + 4 * i)[0]
            if o & 3:
                raise SystemExit("texture %d not 4-byte aligned" % len(texs))
            name = d[o : o + 8]
            w, h = struct.unpack_from("<hh", d, o + 12)
            pc = struct.unpack_from("<h", d, o + 20)[0]
            patches = [
                struct.unpack_from("<hhh", d, o + 22 + 10 * j) for j in range(pc)
            ]
            texs.append(
                dict(name=name, woff=pos + o, width=w, height=h, patches=patches)
            )
    return pnames, texs


def tex_num(texs, name):
    if name[:1] == b"-":
        return 0
    k = name.split(b"\0")[0][:8].upper().ljust(8, b"\0")
    for i, t in enumerate(texs):
        if t["name"] == k:
            return i
    raise SystemExit(f"R_TextureNumForName: {name!r} not found")


def widthmask(w):
    j = 1
    while j * 2 <= w:
        j <<= 1
    return j - 1


def texture_columns(wad, pnames, t):
    """Per masked column: WAD offset of the single covering patch column's
    post data (+3, as R_GetColumn returns), or 0xFFFFFFFF (composite)."""
    out = []
    for col in range(widthmask(t["width"]) + 1):
        cover = 0
        single = None
        for ox, oy, p in t["patches"]:
            lump = pnames[p]
            if lump < 0:
                raise SystemExit("missing patch in texture {!r}".format(t["name"]))
            pd = wad.data(lump)
            pw = struct.unpack_from("<h", pd, 0)[0]
            if ox <= col < ox + pw:
                cover += 1
                if cover > 1:
                    break
                cofs = struct.unpack_from("<i", pd, 8 + 4 * (col - ox))[0]
                single = wad.lumps[lump][0] + cofs + 3
        out.append(single if cover == 1 else 0xFFFFFFFF)
    return out


def composite_column(wad, pnames, t, col):
    """R_GetColumn's run-time composite (port/r_textures_mrw.c): zeroed,
    then each covering patch's posts copied in, clipped to the height (and
    256) exactly as R_DrawColumnInCache clips them (the source is not
    advanced for a post that starts above the top: vanilla behaviour).
    At least 128 bytes, as R_DrawColumn indexes up to 127."""
    h = min(t["height"], 256)
    buf = bytearray(max(h, 128))
    for ox, oy, p in t["patches"]:
        pd = wad.data(pnames[p])
        pw = struct.unpack_from("<h", pd, 0)[0]
        if not ox <= col < ox + pw:
            continue
        o = struct.unpack_from("<i", pd, 8 + 4 * (col - ox))[0]
        while pd[o] != 0xFF:
            n = pd[o + 1]
            pos, count = oy + pd[o], n
            if pos < 0:
                count += pos
                pos = 0
            if pos + count > h:
                count = h - pos
            if count > 0:
                buf[pos : pos + count] = pd[o + 3 : o + 3 + count]
            o += n + 4
    return bytes(buf)


def map_textures(wad, texs, maps):
    """Texture numbers the maps' sidedefs name, most-used first."""
    use = {}
    for mn in maps:
        d = wad.data(wad.get(mn) + 3)  # SIDEDEFS
        for i in range(len(d) // 30):
            for nm in struct.unpack_from("<8s8s8s", d, 30 * i + 4):
                t = tex_num(texs, nm)
                if t:
                    use[t] = use.get(t, 0) + 1
    return sorted(use, key=lambda t: -use[t])


def sprite_defs(wad, sprnames):
    """R_InitSpriteDefs (doom/r_things.c), modifiedgame = false."""
    first = wad.get(b"S_START") + 1
    last = wad.get(b"S_END") - 1
    defs = []
    for sn in sprnames:
        tmp = [dict(rotate=-1, lump=[-1] * 8, flip=[0xFF] * 8) for _ in range(29)]
        maxframe = -1

        def install(l, frame, rot, flipped):
            nonlocal maxframe
            if frame >= 29 or rot > 8 or frame < 0 or rot < 0:
                raise SystemExit("bad frame chars in lump %d" % l)
            maxframe = max(maxframe, frame)
            f = tmp[frame]
            if rot == 0:
                if f["rotate"] in (0, 1):
                    raise SystemExit(
                        "sprite %s frame %c rot=0 conflict" % (sn, 65 + frame)
                    )
                f["rotate"] = 0
                for r in range(8):
                    f["lump"][r] = l - first
                    f["flip"][r] = int(flipped)
                return
            if f["rotate"] == 0:
                raise SystemExit(
                    "sprite %s frame %c rotations and rot=0" % (sn, 65 + frame)
                )
            f["rotate"] = 1
            rot -= 1
            if f["lump"][rot] != -1:
                raise SystemExit(f"sprite {sn} two lumps")
            f["lump"][rot] = l - first
            f["flip"][rot] = int(flipped)

        key = sn.encode().upper()
        for l in range(first, last + 1):
            nm = wad.name(l)
            if nm[:4].upper() == key:
                install(l, nm[4] - 65, nm[5] - 48, False)
                if nm[6]:
                    install(l, nm[6] - 65, nm[7] - 48, True)
        if maxframe == -1:
            defs.append([])
            continue
        frames = tmp[: maxframe + 1]
        for i, f in enumerate(frames):
            if f["rotate"] == -1:
                raise SystemExit("no patches for %s frame %c" % (sn, 65 + i))
            if f["rotate"] == 1 and -1 in f["lump"]:
                raise SystemExit("%s frame %c missing rotations" % (sn, 65 + i))
        defs.append(frames)
    return defs


def parse_sprnames(info_c):
    src = open(info_c).read()
    m = re.search(r"sprnames\[\]\s*=\s*\{(.*?)\}", src, re.S)
    names = re.findall(r'"([A-Z0-9]{4})"', m.group(1))
    return names


def build_map(wad, texs, mapname, stats):
    mi = wad.get(mapname)

    def L(k):
        return mi + k  # ML_ order

    (
        things,
        linedefs,
        sidedefs,
        vertexes,
        segs,
        ssectors,
        nodes,
        sectors,
        reject,
        blockmap,
    ) = [L(k) for k in range(1, 11)]
    for k, want in zip(
        range(1, 11),
        [
            b"THINGS",
            b"LINEDEFS",
            b"SIDEDEFS",
            b"VERTEXES",
            b"SEGS",
            b"SSECTORS",
            b"NODES",
            b"SECTORS",
            b"REJECT",
            b"BLOCKMAP",
        ],
    ):
        if wad.name(mi + k) != want.ljust(8, b"\0"):
            raise SystemExit("%s: lump %d is %r" % (mapname, k, wad.name(mi + k)))
    vd = wad.data(vertexes)
    nv = len(vd) // 4
    verts = [struct.unpack_from("<hh", vd, 4 * i) for i in range(nv)]
    vfix = [(x << FRACBITS, y << FRACBITS) for x, y in verts]

    sd = wad.data(sectors)
    nsec = len(sd) // 26
    secs = [struct.unpack_from("<hh8s8shhh", sd, 26 * i) for i in range(nsec)]

    sdd = wad.data(sidedefs)
    nsides = len(sdd) // 30
    sides = []
    for i in range(nsides):
        xo, yo, top, bot, mid, sec = struct.unpack_from("<hh8s8s8sh", sdd, 30 * i)
        if not 0 <= sec < nsec:
            raise SystemExit("%s: side %d bad sector %d" % (mapname, i, sec))
        sides.append(
            [
                xo,
                yo,
                tex_num(texs, top),
                tex_num(texs, bot),
                tex_num(texs, mid),
                sec,
                0xFFFF,
            ]
        )

    ld = wad.data(linedefs)
    nl = len(ld) // 14
    lines = []
    for i in range(nl):
        v1, v2, flags, special, tag, s0, s1 = struct.unpack_from("<hhhhhhh", ld, 14 * i)
        if not (0 <= v1 < nv and 0 <= v2 < nv):
            raise SystemExit("%s: line %d bad vertex" % (mapname, i))
        dx = s32(vfix[v2][0] - vfix[v1][0])
        dy = s32(vfix[v2][1] - vfix[v1][1])
        if not dx:
            slope = ST_VERTICAL
        elif not dy:
            slope = ST_HORIZONTAL
        else:
            slope = ST_POSITIVE if fixed_div(dy, dx) > 0 else ST_NEGATIVE
        for s in (s0, s1):
            if s != -1 and not 0 <= s < nsides:
                raise SystemExit("%s: line %d bad side %d" % (mapname, i, s))
        if s0 == -1:
            raise SystemExit(
                "%s: line %d has no front side (vanilla would crash)" % (mapname, i)
            )
        front = sides[s0][5]
        back = sides[s1][5] if s1 != -1 else -1
        lines.append(
            dict(
                v1=v1,
                v2=v2,
                flags=flags,
                special=special,
                tag=tag,
                s0=s0,
                s1=s1,
                dx=dx,
                dy=dy,
                slope=slope,
                front=front,
                back=back,
            )
        )

    # dynamic sides: the front side of every line with a special (switch
    # textures, scrolling walls) gets a RAM copy of its mutable fields
    ndyn = 0
    for l in lines:
        if l["special"] and sides[l["s0"]][6] == 0xFFFF:
            sides[l["s0"]][6] = ndyn
            ndyn += 1

    # P_GroupLines: sector line lists, in line order
    seclines = [[] for _ in range(nsec)]
    for i, l in enumerate(lines):
        seclines[l["front"]].append(i)
        if l["back"] != -1 and l["back"] != l["front"]:
            seclines[l["back"]].append(i)

    bm = wad.data(blockmap)
    bmorgx, bmorgy, bmw, bmh = struct.unpack_from("<hhhh", bm, 0)
    bmaporgx, bmaporgy = bmorgx << FRACBITS, bmorgy << FRACBITS
    secstatic = []
    flat = []
    for s in range(nsec):
        box = [MININT, MAXINT, MAXINT, MININT]  # top, bottom, left, right (M_ClearBox)
        for li in seclines[s]:
            l = lines[li]
            for vx, vy in (vfix[l["v1"]], vfix[l["v2"]]):
                if vx < box[BOXLEFT]:
                    box[BOXLEFT] = vx
                elif vx > box[BOXRIGHT]:
                    box[BOXRIGHT] = vx
                if vy < box[BOXBOTTOM]:
                    box[BOXBOTTOM] = vy
                elif vy > box[BOXTOP]:
                    box[BOXTOP] = vy
        bb = [0] * 4
        b = s32(box[BOXTOP] - bmaporgy + MAXRADIUS) >> MAPBLOCKSHIFT
        bb[BOXTOP] = bmh - 1 if b >= bmh else b
        b = s32(box[BOXBOTTOM] - bmaporgy - MAXRADIUS) >> MAPBLOCKSHIFT
        bb[BOXBOTTOM] = 0 if b < 0 else b
        b = s32(box[BOXRIGHT] - bmaporgx + MAXRADIUS) >> MAPBLOCKSHIFT
        bb[BOXRIGHT] = bmw - 1 if b >= bmw else b
        b = s32(box[BOXLEFT] - bmaporgx - MAXRADIUS) >> MAPBLOCKSHIFT
        bb[BOXLEFT] = 0 if b < 0 else b
        for v in bb:
            if not -32768 <= v <= 32767:
                raise SystemExit(f"{mapname}: blockbox out of range")
        secstatic.append((secs[s][6], len(seclines[s]), len(flat), bb))
        flat += seclines[s]

    # subsector -> sector (first seg's side sector)
    sgd = wad.data(segs)
    ssd = wad.data(ssectors)
    nss = len(ssd) // 4
    subs = []
    for i in range(nss):
        n, first = struct.unpack_from("<hh", ssd, 4 * i)
        _, _, _, linedef, side, _ = struct.unpack_from("<hhhhhh", sgd, 12 * first)
        l = lines[linedef]
        sidenum = l["s1"] if side else l["s0"]
        subs.append((sides[sidenum][5], n, first))

    # REJECT must be complete (engine uses it in place)
    if len(wad.data(reject)) < (nsec * nsec + 7) // 8:
        raise SystemExit(f"{mapname}: REJECT too short (engine needs padding support)")

    vb = b"".join(struct.pack("<ii", x, y) for x, y in vfix)
    lb = b"".join(
        struct.pack(
            "<iiHHhhhhhhhBB",
            l["dx"],
            l["dy"],
            l["v1"],
            l["v2"],
            l["flags"],
            l["special"],
            l["tag"],
            l["s0"],
            l["s1"],
            l["front"],
            l["back"],
            l["slope"],
            0,
        )
        for l in lines
    )
    sb = b"".join(struct.pack("<hhhhhhH", *s) for s in sides)
    secb = b"".join(
        struct.pack("<hHIhhhh", tag, cnt, first, *bb)
        for tag, cnt, first, bb in secstatic
    )
    slb = b"".join(struct.pack("<H", x) for x in flat)
    subb = b"".join(struct.pack("<hhh", *s) for s in subs)
    stats[mapname.decode()] = dict(
        vertexes=nv,
        lines=nl,
        sides=nsides,
        sectors=nsec,
        subsectors=nss,
        seclines=len(flat),
        dyn_sides=ndyn,
        bytes=len(vb) + len(lb) + len(sb) + len(secb) + len(slb) + len(subb),
    )
    return (
        mi,
        (nv, vb),
        (nl, lb),
        (nsides, sb),
        (nsec, secb),
        (len(flat), slb),
        (nss, subb),
        ndyn,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("region")
    ap.add_argument("info_c")
    ap.add_argument("out")
    ap.add_argument("--json")
    ap.add_argument(
        "--args", default="", help="extra engine arguments (test packs only)"
    )
    ap.add_argument("--no-precomposite", dest="precomposite", action="store_false",
                    help="leave composite columns to the engine (smaller pack)")
    a = ap.parse_args()

    region = open(a.region, "rb").read()
    wad = Wad(region)
    pnames, texs = load_textures(wad)
    sprn = parse_sprnames(a.info_c)
    pk = Pack()
    stats = {}

    # maps
    maps = [b"E1M%d" % m for m in range(1, 10) if wad.check(b"E1M%d" % m) >= 0]
    recs = []
    for mn in maps:
        mi, *parts, ndyn = build_map(wad, texs, mn, stats)
        offs = []
        for cnt, data in parts:
            offs.append((cnt, pk.add(data)))
        recs.append((mn, mi, offs, ndyn))
    mapdir = b""
    maprecs = []
    for mn, mi, offs, ndyn in recs:
        (nv, ov), (nl, ol), (ns, os_), (nsec, osec), (nsl, osl), (nss, oss) = offs
        r = struct.pack(
            "<16I",
            nv,
            ov,
            nl,
            ol,
            ns,
            os_,
            nsec,
            osec,
            osl,
            nsl,
            nss,
            oss,
            ndyn,
            mi,
            0,
            0,
        )
        maprecs.append((mn, pk.add(r)))
    mapdir = b"".join(struct.pack("<8sI", mn.ljust(8, b"\0"), o) for mn, o in maprecs)
    mapdir_off = pk.add(mapdir)

    # sprites
    defs = sprite_defs(wad, sprn)
    sdir = b""
    for frames in defs:
        fb = b"".join(
            struct.pack("<i8h8B", f["rotate"], *f["lump"], *f["flip"]) for f in frames
        )
        o = pk.add(fb) if frames else 0
        sdir += struct.pack("<II", len(frames), o)
    sdir_off = pk.add(sdir)

    # textures
    allcols = [texture_columns(wad, pnames, t) for t in texs]
    # precomposited columns, in the room left after everything below
    rest = sum(4 * len(c) + 4 for c in allcols) + 12 * len(texs) + 2 * len(pnames) + 64
    budget = PACK_MAX - len(pk.b) - rest if a.precomposite else 0
    used = map_textures(wad, texs, maps)
    order = used + [i for i in range(len(texs)) if i not in set(used)]
    blobs = {}
    pre_cols = 0
    for ti in order:
        t = texs[ti]
        cols = allcols[ti]
        comp = {
            c: composite_column(wad, pnames, t, c)
            for c, e in enumerate(cols)
            if e == 0xFFFFFFFF
        }
        new = sum(len(b) for b in set(comp.values()) if b not in blobs)
        if new > budget:
            continue
        for c, b in comp.items():
            if b not in blobs:
                blobs[b] = pk.add(b)
                budget -= len(b)
            cols[c] = (PACK_CPU_ADDR + blobs[b] - WAD_CPU_ADDR) & 0xFFFFFFFF
            pre_cols += 1
    tdir = b""
    composite_cols = 0
    for t, cols in zip(texs, allcols):
        composite_cols += sum(1 for c in cols if c == 0xFFFFFFFF)
        o = pk.add(struct.pack("<%dI" % len(cols), *cols))
        tdir += struct.pack(
            "<IIHH", t["woff"], o, widthmask(t["width"]), t["height"] & 0xFFFF
        )
    tdir_off = pk.add(tdir)
    pn_off = pk.add(struct.pack("<%dh" % len(pnames), *pnames))
    pk.align(16)

    if len(pk.b) > PACK_MAX:
        raise SystemExit("pack too large: %d > %d" % (len(pk.b), PACK_MAX))
    hdr = struct.pack(
        "<8sIIIIIIIIIIIII",
        PACK_MAGIC,
        PACK_VERSION,
        len(pk.b),
        0,
        wad.wad_crc,
        wad.wad_len,
        len(maps),
        mapdir_off,
        len(defs),
        sdir_off,
        len(texs),
        tdir_off,
        len(pnames),
        pn_off,
    )
    pk.b[0 : len(hdr)] = hdr
    args = a.args.encode()
    if len(args) >= ARGS_LEN:
        raise SystemExit("args too long")
    pk.b[ARGS_OFF : ARGS_OFF + ARGS_LEN] = args.ljust(ARGS_LEN, b"\0")
    crc = zlib.crc32(bytes(pk.b)) & 0xFFFFFFFF
    struct.pack_into("<I", pk.b, 16, crc)
    open(a.out, "wb").write(pk.b)
    info = dict(
        file=a.out,
        bytes=len(pk.b),
        sha256=hashlib.sha256(pk.b).hexdigest(),
        crc32=f"0x{crc:08x}",
        flash_offset="0x300000",
        cpu_address=f"0x{PACK_CPU_ADDR:08x}",
        wad_crc32=f"0x{wad.wad_crc:08x}",
        sprites=len(defs),
        textures=len(texs),
        composite_columns=composite_cols,
        precomposited_columns=pre_cols,
        precomposited_bytes=sum(len(b) for b in blobs),
        maps=stats,
        args=a.args,
    )
    if a.json:
        json.dump(info, open(a.json, "w"), indent=1)
    print("%s: %d bytes, sha256 %s" % (a.out, len(pk.b), info["sha256"]))
    for k, v in stats.items():
        print(" ", k, v)


if __name__ == "__main__":
    main()
