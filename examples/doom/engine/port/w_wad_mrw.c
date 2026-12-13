// w_wad_mrw.c: WAD access for the MRW Doom port. Replaces w_wad.c, w_file.c,
// w_main.c and w_checksum.c.
//
// The WAD lives in memory-mapped flash (CPU 0x20400000): a 16-byte header
// "MRGWAD01", u32 length, u32 crc32, then the WAD itself. Nothing is copied:
// the lump directory is used in place (lumpinfo points into it) and
// W_CacheLumpNum returns pointers into flash. Lumps must therefore never be
// written to (they are read-only memory on the board and on the host
// harness), and lumps read as 16/32-bit fields must be 4-byte aligned in the
// image (the WAD stream pads them; W_AddFile counts violations).
//
// Based on Chocolate Doom / doomgeneric w_wad.c (GPLv2 or later).

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "doomtype.h"
#include "i_swap.h"
#include "i_system.h"
#include "m_misc.h"
#include "w_wad.h"
#include "w_main.h"
#include "sha1.h"
#include "w_checksum.h"
#include "z_zone.h"
#include "mrw_hw.h"

typedef struct
{
    char identification[4];
    int numlumps;
    int infotableofs;
} PACKEDATTR wadinfo_t;

lumpinfo_t *lumpinfo;
unsigned int numlumps = 0;
static const byte *wad_base;
const byte *mrw_wad_base;     // WAD start (for offsets in the map pack)
static wad_file_t the_wad;

unsigned int W_LumpNameHash(const char *s)
{
    unsigned int result = 5381;
    unsigned int i;
    for (i = 0; i < 8 && s[i] != '\0'; ++i)
        result = ((result << 5) ^ result) ^ toupper((int)s[i]);
    return result;
}

wad_file_t *W_AddFile(char *filename)
{
    const byte *img = mrw_wad_image;
    const wadinfo_t *header;
    unsigned int i, misaligned = 0, lower = 0;

    if (wad_base != NULL)
    {
        printf(" W_AddFile: only the built-in WAD is supported (%s)\n", filename);
        return NULL;
    }
    if (memcmp(img, "MRGWAD01", 8) != 0)
        I_Error("W_AddFile: no WAD image at %p (bad magic)", (void *)img);

    wad_base = img + 16;
    mrw_wad_base = wad_base;
    header = (const wadinfo_t *)wad_base;
    if (strncmp(header->identification, "IWAD", 4)
     && strncmp(header->identification, "PWAD", 4))
        I_Error("W_AddFile: WAD image has no IWAD/PWAD id");

    numlumps = LONG(header->numlumps);
    if (LONG(header->infotableofs) & 3)
        I_Error("W_AddFile: WAD directory is not 4-byte aligned");
    lumpinfo = (lumpinfo_t *)(wad_base + LONG(header->infotableofs));

    for (i = 0; i < numlumps; ++i)
    {
        int j;
        if (lumpinfo[i].size > 0 && (lumpinfo[i].position & 3))
            ++misaligned;
        for (j = 0; j < 8 && lumpinfo[i].name[j]; ++j)
            if (islower((unsigned char)lumpinfo[i].name[j]))
                ++lower;
    }
    printf(" W_AddFile: %u lumps at %p", numlumps, (void *)wad_base);
    if (misaligned)
        printf(", WARNING: %u lumps not 4-byte aligned", misaligned);
    if (lower)
        printf(", WARNING: %u lower-case name chars", lower);
    printf("\n");

    the_wad.mapped = (byte *)wad_base;
    the_wad.length = LONG(((const unsigned int *)img)[2]);
    return &the_wad;
}

int W_NumLumps(void) { return numlumps; }

// Lump names in the directory are compared as two 32-bit words against the
// upper-cased query (IWAD names are upper case; the WAD stream ensures it).
int W_CheckNumForName(char *name)
{
    union { char c[8]; uint32_t w[2]; } key;
    int i;
    for (i = 0; i < 8 && name[i]; ++i)
        key.c[i] = toupper((unsigned char)name[i]);
    for (; i < 8; ++i)
        key.c[i] = 0;
    for (i = numlumps - 1; i >= 0; --i)
    {
        const uint32_t *n = (const uint32_t *)lumpinfo[i].name;
        if (n[0] == key.w[0] && n[1] == key.w[1])
            return i;
    }
    return -1;
}

int W_GetNumForName(char *name)
{
    int i = W_CheckNumForName(name);
    if (i < 0)
        I_Error("W_GetNumForName: %s not found!", name);
    return i;
}

int W_LumpLength(unsigned int lump)
{
    if (lump >= numlumps)
        I_Error("W_LumpLength: %i >= numlumps", lump);
    return lumpinfo[lump].size;
}

void W_ReadLump(unsigned int lump, void *dest)
{
    if (lump >= numlumps)
        I_Error("W_ReadLump: %i >= numlumps", lump);
    memcpy(dest, wad_base + lumpinfo[lump].position, lumpinfo[lump].size);
}

void *W_CacheLumpNum(int lumpnum, int tag)
{
    (void)tag;
    if ((unsigned)lumpnum >= numlumps)
        I_Error("W_CacheLumpNum: %i >= numlumps", lumpnum);
    return (void *)(wad_base + lumpinfo[lumpnum].position);
}

void *W_CacheLumpName(char *name, int tag)
{
    return W_CacheLumpNum(W_GetNumForName(name), tag);
}

void W_ReleaseLumpNum(int lumpnum) { (void)lumpnum; }
void W_ReleaseLumpName(char *name) { (void)name; }
void W_GenerateHashTable(void) {}
void W_CheckCorrectIWAD(GameMission_t mission) { (void)mission; }
boolean W_ParseCommandLine(void) { return false; }
void W_Checksum(sha1_digest_t digest) { memset(digest, 0, sizeof(sha1_digest_t)); }
