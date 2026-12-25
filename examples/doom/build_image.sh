#!/bin/bash
# Build build/doom.img, the session flash image for examples/doom:
#   1. download Freedoom (Phase 1) from its GitHub release and check the zip
#      against the release's checksum file and a pinned sha256;
#   2. strip it to episode 1 without sound and pack it as the MRGWAD01 region
#      (tools/wadtool.py);
#   3. fetch doomgeneric at a pinned commit, apply engine/doomgeneric.patch,
#      add the port and libc, and compile the engine for RV32IM in the
#      mrg-sandbox image (riscv64-unknown-elf-gcc);
#   4. build the map pack from the region and the engine's info.c
#      (tools/mappack.py) and lay everything out (tools/mkimage.py).
# Needs: bash, curl, unzip, git, python3, docker. Everything lands in build/.
# Nothing downloaded is committed: Freedoom and doomgeneric are fetched here.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
B="$HERE/build"
VER=0.13.0
ZIP_SHA256=3f9b264f3e3ce503b4fb7f6bdcb1f419d93c7b546f4df3e874dd878db9688f59
URL="https://github.com/freedoom/freedoom/releases/download/v$VER"
DG_REPO=https://github.com/ozkl/doomgeneric
DG_COMMIT=e257a09527062bfb986b6e5e0780839b6cbd5b71
IMAGE="${MRG_SANDBOX_IMAGE:-ghcr.io/manhattanreasoning/mrg-sandbox:1b82941daa94}"
mkdir -p "$B/dl" "$B/wad"

# ---- 1. Freedoom
Z="$B/dl/freedoom-$VER.zip"
[ -f "$Z" ] || curl -sSfL -o "$Z" "$URL/freedoom-$VER.zip"
[ -f "$B/dl/freedoom-$VER-CHECKSUM" ] || curl -sSfL -o "$B/dl/freedoom-$VER-CHECKSUM" "$URL/freedoom-$VER-CHECKSUM"
got=$(python3 -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$Z")
grep -q "SHA256 (freedoom-$VER.zip) = $got" "$B/dl/freedoom-$VER-CHECKSUM" || { echo "freedoom zip does not match the release checksum file"; exit 1; }
[ "$got" = "$ZIP_SHA256" ] || { echo "freedoom zip sha256 $got, expected $ZIP_SHA256"; exit 1; }
(cd "$B/dl" && unzip -o -q "freedoom-$VER.zip" "freedoom-$VER/freedoom1.wad" "freedoom-$VER/COPYING.txt" "freedoom-$VER/CREDITS.txt")
echo "freedoom $VER: sha256 ok"

# ---- 2. WAD region
MAPS=E1M1,E1M2,E1M3,E1M4,E1M5,E1M6,E1M7,E1M8,E1M9
python3 -I "$HERE/tools/wadtool.py" strip "$B/dl/freedoom-$VER/freedoom1.wad" "$B/wad/freedoom1-e1.wad" \
    --maps "$MAPS" --report "$B/wad/strip-report.json"
python3 -I "$HERE/tools/wadtool.py" pack "$B/wad/freedoom1-e1.wad" "$B/wad/wad_region.bin" --region-size 0xB00000
python3 -I "$HERE/tools/wadtool.py" verify "$B/wad/wad_region.bin" --maps "$MAPS" > "$B/wad/verify-region.json"

# ---- 3. Engine
E="$B/engine"
if [ ! -d "$B/dl/doomgeneric/.git" ]; then
    git clone -q "$DG_REPO" "$B/dl/doomgeneric"
fi
git -C "$B/dl/doomgeneric" checkout -q "$DG_COMMIT"
rm -rf "$E" && mkdir -p "$E/src/doom"
while read -r f; do cp "$B/dl/doomgeneric/doomgeneric/$f" "$E/src/doom/"; done < "$HERE/engine/keep.txt"
(cd "$E/src/doom" && patch -s -p1 < "$HERE/engine/doomgeneric.patch" && patch -s -p1 < "$HERE/engine/mrw_speed.patch")
cp -R "$HERE/engine/port" "$HERE/engine/libc" "$E/src/"
cp "$HERE/engine/Makefile" "$E/"
docker run --rm -v "$E:/w" -w /w "$IMAGE" make -s -j8 > "$E/make.log" 2>&1 || { tail -20 "$E/make.log"; exit 1; }
echo "engine: $(wc -c < "$E/out/program.bin") bytes"

# ---- 4. Map pack and image
python3 -I "$HERE/tools/mappack.py" "$B/wad/wad_region.bin" "$E/src/doom/info.c" "$B/wad/mappack.bin"
python3 -I "$HERE/tools/mkimage.py" "$B/doom.img" --program "$E/out/program.bin" \
    --pack "$B/wad/mappack.bin" --wad "$B/wad/wad_region.bin"
