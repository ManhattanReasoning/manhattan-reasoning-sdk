"""Test frames, beat packing and the reference model for eth_udp_echo.

Pure Python, no SDK: client_sdk.py and the tests both use it.

A frame is the Ethernet frame without FCS (60..1514 bytes). It travels as
64-bit beats, byte 0 in tdata[7:0], tkeep marking the valid bytes of the
last beat. A bad FCS is signalled the AXI way, tuser=1 on the last beat.
"""

import struct
from dataclasses import dataclass

ECHO_IP = bytes([192, 168, 1, 128])
ECHO_PORT = 1234
CLIENT_IP = bytes([10, 0, 0, 7])
CLIENT_PORT = 40000
SERVER_MAC = bytes.fromhex("02000000c0de")
CLIENT_MAC = bytes.fromhex("021122334455")

MIN_FRAME = 60
MAX_FRAME = 1514


@dataclass
class Frame:
    name: str
    data: bytes
    tuser: bool = False  # bad FCS / runt, flagged on the last beat
    gap: int = 0         # idle cycles after this frame (0 = back-to-back)

    @property
    def beats(self) -> int:
        return (len(self.data) + 7) // 8


def _csum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def ipv4_frame(
    l4: bytes,
    proto: int = 17,
    dst_ip: bytes = ECHO_IP,
    src_ip: bytes = CLIENT_IP,
    flags_frag: int = 0x4000,  # DF
    ethertype: int = 0x0800,
) -> bytes:
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(l4), 0x1C46, flags_frag, 64, proto, 0,
        src_ip, dst_ip,
    )
    ip = ip[:10] + struct.pack("!H", _csum(ip)) + ip[12:]
    frame = SERVER_MAC + CLIENT_MAC + struct.pack("!H", ethertype) + ip + l4
    return frame.ljust(MIN_FRAME, b"\0")


def udp_frame(
    payload_len: int,
    dst_port: int = ECHO_PORT,
    src_port: int = CLIENT_PORT,
    seed: int = 0,
    **ip,
) -> bytes:
    payload = bytes((seed * 31 + i * 7 + 1) & 0xFF for i in range(payload_len))
    dst_ip = ip.get("dst_ip", ECHO_IP)
    src_ip = ip.get("src_ip", CLIENT_IP)
    hdr = struct.pack("!HHHH", src_port, dst_port, 8 + payload_len, 0)
    pseudo = src_ip + dst_ip + struct.pack("!BBH", 0, 17, 8 + payload_len)
    csum = _csum(pseudo + hdr + payload) or 0xFFFF
    return ipv4_frame(hdr[:6] + struct.pack("!H", csum) + payload, **ip)


def tcp_frame(payload_len: int, dst_port: int = ECHO_PORT) -> bytes:
    tcp = struct.pack("!HHIIBBHHH", CLIENT_PORT, dst_port, 1, 0, 0x50, 0x18,
                      65535, 0, 0)
    return ipv4_frame(tcp + bytes(payload_len), proto=6)


def max_udp_payload() -> int:
    return MAX_FRAME - 14 - 20 - 8  # 1472


def bench_frames() -> list[Frame]:
    """The frames the example streams through the core, in order."""
    frames = [
        Frame("good_min", udp_frame(18), gap=3),
        Frame("good_256", udp_frame(256, seed=1)),
        Frame("wrong_port", udp_frame(64, dst_port=ECHO_PORT + 1)),
        Frame("wrong_ip", udp_frame(64, dst_ip=bytes([192, 168, 1, 129]))),
        Frame("tcp", tcp_frame(40)),
        Frame("bad_fcs", udp_frame(100, seed=2), tuser=True),
        Frame("fragment", udp_frame(64, flags_frag=0x2000)),  # MF set
        Frame("good_no_df", udp_frame(64, seed=3, flags_frag=0), gap=7),
        Frame("max_1514", udp_frame(max_udp_payload(), seed=4)),
        Frame("max_1514_b2b", udp_frame(max_udp_payload(), seed=5)),
    ]
    # A back-to-back burst of minimum-size frames, good and dropped mixed.
    for i in range(8):
        if i % 3 == 2:
            frames.append(Frame(f"burst{i}_drop", udp_frame(18, dst_port=53)))
        else:
            frames.append(Frame(f"burst{i}_echo", udp_frame(18, seed=10 + i)))
    frames.append(Frame("good_last", udp_frame(31, seed=99)))
    return frames


# --- beats -----------------------------------------------------------------


def to_beats(frame: Frame) -> list[tuple[int, int, bool, bool, int]]:
    """(tdata, tkeep, tlast, tuser, gap_after) per beat."""
    out = []
    n = frame.beats
    for i in range(n):
        chunk = frame.data[8 * i: 8 * i + 8]
        last = i == n - 1
        out.append((
            int.from_bytes(chunk.ljust(8, b"\0"), "little"),
            (1 << len(chunk)) - 1,
            last,
            frame.tuser and last,
            frame.gap if last else 0,
        ))
    return out


def beat_words(beat) -> list[int]:
    """The four window words of one input beat."""
    data, keep, last, user, gap = beat
    return [data & 0xFFFFFFFF, data >> 32,
            keep | (last << 8) | (user << 9), gap]


def from_words(words: list[int]) -> tuple[int, int, bool, bool, int]:
    """One captured output beat: (tdata, tkeep, tlast, tuser, timestamp)."""
    lo, hi, ctl, ts = words
    return lo | (hi << 32), ctl & 0xFF, bool(ctl >> 8 & 1), bool(ctl >> 9 & 1), ts


# --- reference model ---------------------------------------------------------


def should_echo(data: bytes) -> bool:
    """The core's match rule (its README, 'What is echoed and what is dropped')."""
    return (
        data[12:14] == b"\x08\x00"
        and data[14] == 0x45
        and (int.from_bytes(data[20:22], "big") & 0x3FFF) == 0
        and data[23] == 17
        and data[30:34] == ECHO_IP
        and int.from_bytes(data[36:38], "big") == ECHO_PORT
    )


def swapped(data: bytes) -> bytes:
    """Swap MACs, IPs and UDP ports. The core rewrites these bytes on every
    frame it streams (it decides echo-or-abort only at the last beat), so
    dropped frames carry the same rewrite, just with tuser set."""
    d = bytearray(data)
    d[0:6], d[6:12] = data[6:12], data[0:6]
    d[26:30], d[30:34] = data[30:34], data[26:30]
    d[34:36], d[36:38] = data[36:38], data[34:36]
    return bytes(d)


def expected(frame: Frame) -> tuple[bytes, bool]:
    """(bytes the core emits, whether the frame is aborted with tuser)."""
    return swapped(frame.data), frame.tuser or not should_echo(frame.data)


@dataclass
class FrameResult:
    name: str
    length: int
    expect_echo: bool
    got_echo: bool | None
    latency: int | None
    errors: list[str]


def check(frames: list[Frame], captured: list, first_in: int) -> list[FrameResult]:
    """Compare captured output beats with the reference model, frame by frame.

    captured: from_words() tuples in capture order. first_in: the cycle the
    first input beat entered the core (FIRST_IN register); with each frame's
    input schedule (beats + gaps) known, it gives the exact cycle each frame
    started, so per-frame latency and bubbles are checked from timestamps.
    """
    results = []
    pos = 0
    in_cycle = first_in
    for f in frames:
        errs = []
        out_bytes, abort = expected(f)
        beats = captured[pos: pos + f.beats]
        pos += f.beats
        if len(beats) < f.beats:
            errs.append(f"only {len(beats)}/{f.beats} beats came out")
            results.append(
                FrameResult(f.name, len(f.data), not abort, None, None, errs)
            )
            in_cycle += f.beats + f.gap
            continue
        got = bytearray()
        for i, (data, keep, last, user, _) in enumerate(beats):
            is_last = i == f.beats - 1
            want_keep = (1 << min(8, len(f.data) - 8 * i)) - 1
            if keep != want_keep:
                errs.append(f"beat {i}: tkeep {keep:#04x}")
            if last != is_last:
                errs.append(f"beat {i}: tlast={int(last)}")
            if user and not is_last:
                errs.append(f"beat {i}: tuser before the last beat")
            n = bin(keep).count("1")
            got += data.to_bytes(8, "little")[:n]
        got_abort = beats[-1][3]
        if bytes(got) != out_bytes:
            bad = next(i for i, (a, b) in enumerate(zip(got, out_bytes)) if a != b) \
                if len(got) == len(out_bytes) else min(len(got), len(out_bytes))
            errs.append(f"bytes differ from the reference model at byte {bad}")
        if got_abort != abort:
            errs.append(
                "aborted, expected echo" if got_abort else "echoed, expected abort"
            )
        ts = [b[4] for b in beats]
        if ts != list(range(ts[0], ts[0] + len(ts))):
            errs.append("bubble inside the output frame")
        latency = ts[0] - in_cycle
        results.append(FrameResult(f.name, len(f.data), not abort, not got_abort,
                                   latency, errs))
        in_cycle += f.beats + f.gap
    return results
