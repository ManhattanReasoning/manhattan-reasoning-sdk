#!/bin/bash
# gen_vexriscv.sh: regenerate rtl/doom_vexriscv.v, the example's VexRiscv core.
#
# The core is LiteX's VexRiscv generator (GenCoreDefault) from
# pythondata-cpu-vexriscv at commit 63430af (VexRiscv b6118e5, SpinalHDL
# 1.9.4), with two options that file does not have by default: --iWays and
# --dWays (cache associativity; tools/vexriscv_ways.patch adds them). Options:
#
#   I$ 8 KB direct mapped, D$ 16 KB 2-way, single-cycle multiply,
#   dynamic branch target prediction, no MMU, no debug, no interrupts used.
#
# After generation the script prefixes every module with doom_ (so the
# design never clashes with the platform's own VexRiscv), names the top
# doom_VexRiscv and puts the register file and the cache tags in distributed
# RAM (block RAM is all taken by the caches, the RAM and the line cache).
#
# Needs docker and network access (sbt fetches SpinalHDL). Usage:
#   examples/doom/tools/gen_vexriscv.sh [OUT.v]       (default: rtl/doom_vexriscv.v)
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$HERE/rtl/doom_vexriscv.v}
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
OPTS="--iCacheSize 8192 --dCacheSize 16384 --dWays 2 --prediction dynamic_target"
SBT_IMAGE=sbtscala/scala-sbt:eclipse-temurin-jammy-8u402-b06_1.9.9_2.12.19

git clone -q https://github.com/litex-hub/pythondata-cpu-vexriscv "$W/pd"
git -C "$W/pd" checkout -q 63430af
git -C "$W/pd" submodule -q update --init --recursive
G=$W/pd/pythondata_cpu_vexriscv/verilog
patch -s -d "$G" -p1 < "$HERE/tools/vexriscv_ways.patch"
mkdir -p "$G/out"
docker run --rm -v "$G:/g" -w /g "$SBT_IMAGE" \
    sbt -batch compile "runMain vexriscv.GenCoreDefault $OPTS --outputFile out/core" > "$W/gen.log" 2>&1 \
    || { grep -v "^\[info\]" "$W/gen.log" | tail -30; exit 1; }
python3 - "$G/out/core.v" "$OUT" <<'PY'
import re, sys
s = open(sys.argv[1]).read()
for m in sorted(re.findall(r'^module (\w+)', s, re.M), key=len, reverse=True):
    s = re.sub(r'\b%s\b' % m, 'doom_' + m, s)
s = re.sub(r'\bdoom_core\b', 'doom_VexRiscv', s)
s = s.replace('ram_style = "block" *) reg [31:0] RegFilePlugin_regFile',
              'ram_style = "distributed" *) reg [31:0] RegFilePlugin_regFile')
s = re.sub(r'ram_style = "block" \*\) (reg \[\d+:0\] ways_\d+_tags)', r'ram_style = "distributed" *) \1', s)
open(sys.argv[2], 'w').write(s)
PY
echo "wrote $OUT"
