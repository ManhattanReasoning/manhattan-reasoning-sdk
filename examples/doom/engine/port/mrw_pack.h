// mrw_pack.h: the MRW Doom "map pack" (MRGPAK01), read-only data built
// offline from the WAD by tools/mappack.py and used in place from flash
// (flash offset 0x300000, CPU 0x20200000). All offsets are bytes from the
// start of the pack; all fields little-endian. GPLv2 or later.
#ifndef MRW_PACK_H
#define MRW_PACK_H

#include <stdint.h>

#define MRW_PACK_VERSION 2
#define MRW_PACK_ARGS_OFF 128
#define MRW_PACK_ARGS_LEN 128

typedef struct
{
    char     magic[8];          // "MRGPAK01"
    uint32_t version;           // MRW_PACK_VERSION
    uint32_t length;
    uint32_t crc32;             // of the pack with this field zero
    uint32_t wad_crc32;         // must match the MRGWAD01 header
    uint32_t wad_length;
    uint32_t nmaps, mapdir;     // mrw_packmapdir_t[nmaps]
    uint32_t nsprites, spritedir;   // mrw_packsprite_t[nsprites]
    uint32_t ntextures, texdir; // mrw_packtex_t[ntextures]
    uint32_t npnames, pnames;   // int16 lump number per PNAMES entry
} mrw_packhdr_t;

typedef struct
{
    char     name[8];
    uint32_t offset;            // mrw_packmap_t
} mrw_packmapdir_t;

typedef struct
{
    uint32_t numvertexes, vertexes;     // vertex_t (fixed_t x, y)
    uint32_t numlines, lines;           // line_t (r_defs.h, MRW_PACK)
    uint32_t numsides, sides;           // side_t
    uint32_t numsectors, sectors;       // sector_static_t
    uint32_t seclines, numseclines;     // uint16 line numbers
    uint32_t numsubsectors, subsectors; // subsector_t
    uint32_t numdyn;                    // sides with a RAM copy (side_dyn_t)
    uint32_t lumpnum;                   // map marker lump the pack was built from
    uint32_t reserved[2];
} mrw_packmap_t;

typedef struct
{
    uint32_t numframes;
    uint32_t frames;            // spriteframe_t[numframes]
} mrw_packsprite_t;

typedef struct
{
    uint32_t def;               // maptexture_t, offset from the WAD start
    uint32_t cols;              // uint32[widthmask+1]: WAD offset of the
                                // column data, or 0xffffffff (composite)
    uint16_t widthmask;
    uint16_t height;
} mrw_packtex_t;

extern const uint8_t *mrw_pack;
#define MRW_PACKPTR(off) ((const void *)(mrw_pack + (off)))

void MRW_PackInit(void);
const mrw_packmap_t *MRW_PackMap(const char *name);
const char *MRW_PackArgs(void);

#endif
