// r_textures_mrw.c: wall textures for the MRW Doom port, in a few KB of RAM.
//
// Vanilla R_InitTextures builds, for every texture in TEXTURE1/2, a texture_t
// copy plus a 4-byte-per-column lookup (lump, offset) up front: ~250 KB for
// Freedoom's 397 textures. Here (an idea from rp2040-doom, done the cheap
// way):
//   - the definitions stay in flash; RAM holds 16 bytes per texture
//     (definition pointer, lazy lookup, lazy composite, width mask);
//   - the column lookup of a texture is built on first use, in the zone with
//     PU_CACHE, so it can be purged and rebuilt;
//   - composites (columns covered by more than one patch) are built on
//     first use exactly as in vanilla, also PU_CACHE;
//   - sprite sizes are read from the patch headers (see r_state.h);
//   - name lookup scans the definitions (no hash table).
// Rendering results are identical to vanilla R_GetColumn.
//
// Based on Chocolate Doom / doomgeneric r_data.c (GPLv2 or later).

#include <stdio.h>
#include <string.h>
#include <ctype.h>

#include "deh_main.h"
#include "doomdef.h"
#include "i_swap.h"
#include "i_system.h"
#include "m_misc.h"
#include "r_local.h"
#include "r_data.h"
#include "w_wad.h"
#include "z_zone.h"
#include "doomstat.h"
#include "v_video.h"
#include "mrw_port.h"

int numtextures;
#ifndef MRW_PACK
mrw_texture_t *mrw_textures;
static short *patchlookup;      // PNAMES index -> lump number
#endif
extern int *texturetranslation; // r_data.c

extern int firstspritelump, lastspritelump, numspritelumps;

#ifdef MRW_TEXTURE_CACHE
// Columns covered by exactly one patch point straight into that patch (in
// flash); the others into the composite. Entry: lump (int16, -1 =
// composite) | offset << 16. Entry 0 holds the composite size.
static void R_GenerateLookup(int texnum)
{
    mrw_texture_t *t = &mrw_textures[texnum];
    const mrw_maptexture_t *def = t->def;
    int width = SHORT(def->width), height = SHORT(def->height);
    int i, x, x1, x2, compsize = 0;
    unsigned int *cols;
    byte *count;

    count = Z_Malloc(width, PU_STATIC, NULL);
    memset(count, 0, width);
    cols = Z_Malloc((width + 1) * sizeof(*cols), PU_STATIC, &t->cols);

    for (i = 0; i < SHORT(def->patchcount); ++i)
    {
        const mrw_mappatch_t *mp = &def->patches[i];
        int lump = patchlookup[SHORT(mp->patch)];
        const patch_t *realpatch = W_CacheLumpNum(lump, PU_CACHE);
        x1 = SHORT(mp->originx);
        x2 = x1 + SHORT(realpatch->width);
        x = x1 < 0 ? 0 : x1;
        if (x2 > width)
            x2 = width;
        for (; x < x2; x++)
        {
            count[x]++;
            cols[1 + x] = (unsigned short)lump
                        | ((unsigned int)(LONG(realpatch->columnofs[x - x1]) + 3) << 16);
        }
    }
    for (x = 0; x < width; x++)
    {
        // Vanilla prints "column without a patch" and leaves such columns
        // undefined; here they come from the (zeroed) composite.
        if (count[x] != 1)
        {
            if (compsize > 0x10000 - height)
                I_Error("R_GenerateLookup: texture %i is >64k", texnum);
            cols[1 + x] = 0xffffu | ((unsigned int)compsize << 16);
            compsize += height;
        }
    }
    cols[0] = compsize;
    Z_Free(count);
    Z_ChangeTag(cols, PU_CACHE);
}

#endif

static void R_DrawColumnInCache(const column_t *patch, byte *cache, int originy, int cacheheight)
{
    while (patch->topdelta != 0xff)
    {
        const byte *source = (const byte *)patch + 3;
        int count = patch->length;
        int position = originy + patch->topdelta;
        if (position < 0)
        {
            count += position;
            position = 0;
        }
        if (position + count > cacheheight)
            count = cacheheight - position;
        if (count > 0)
            memcpy(cache + position, source, count);
        patch = (const column_t *)((const byte *)patch + patch->length + 4);
    }
}

#ifdef MRW_TEXTURE_CACHE
static void R_GenerateComposite(int texnum)
{
    mrw_texture_t *t = &mrw_textures[texnum];
    const mrw_maptexture_t *def = t->def;
    int width = SHORT(def->width), height = SHORT(def->height);
    int i, x, x1, x2;
    byte *block;

    Z_ChangeTag(t->cols, PU_STATIC);          // keep the lookup while we use it
    block = Z_Malloc(t->cols[0] ? t->cols[0] : 1, PU_STATIC, &t->composite);
    memset(block, 0, t->cols[0]);
    for (i = 0; i < SHORT(def->patchcount); ++i)
    {
        const mrw_mappatch_t *mp = &def->patches[i];
        const patch_t *realpatch = W_CacheLumpNum(patchlookup[SHORT(mp->patch)], PU_CACHE);
        x1 = SHORT(mp->originx);
        x2 = x1 + SHORT(realpatch->width);
        x = x1 < 0 ? 0 : x1;
        if (x2 > width)
            x2 = width;
        for (; x < x2; x++)
        {
            unsigned int e = t->cols[1 + x];
            if ((e & 0xffff) != 0xffff)
                continue;
            R_DrawColumnInCache((const column_t *)((const byte *)realpatch
                                    + LONG(realpatch->columnofs[x - x1])),
                                block + (e >> 16), SHORT(mp->originy), height);
        }
    }
    Z_ChangeTag(block, PU_CACHE);
    Z_ChangeTag(t->cols, PU_CACHE);
}

#endif


#ifdef MRW_PACK
// everything about textures is precomputed in the map pack:
// mrw_ptex[t] gives the definition (in the WAD), the masked width and the
// height, plus a table with, for every column, the WAD offset of
//   - the column data when exactly one patch covers it (returned directly,
//     as vanilla does; below 16 MB),
//   - or the column composited by mappack.py (zero or several patches),
//     stored in the pack, which lies below the WAD: the offset wraps, so it
//     is at or above MRW_PRECOMP_MIN,
//   - or 0xffffffff for a composite column the pack had no room for:
//     composited here, per call, from the patches.
// A composite is always returned in colbuf, filled exactly as compositing
// at run time fills it (its first `height` bytes), so the bytes past the
// height, which R_DrawColumn reads for a texture shorter than 128 (vanilla's
// tiling quirk), are what they would have been: precompositing never changes
// a frame.
// RAM: texturetranslation only.
#include "mrw_pack.h"
extern const byte *mrw_wad_base;
const mrw_packtex_t *mrw_ptex;
static const short *ppnames;     // PNAMES index -> lump number (in the pack)
#define TEXDEF(t) ((const mrw_maptexture_t *)(mrw_wad_base + mrw_ptex[t].def))
#define MRW_COLBUF 256
#define MRW_PRECOMP_MIN 0xff000000u
static byte colbuf[MRW_COLBUF] __attribute__((aligned(4)));

byte *R_GetColumn(int tex, int col)
{
    const mrw_packtex_t *pt = &mrw_ptex[tex];
    unsigned int e;
    const mrw_maptexture_t *def;
    const mrw_mappatch_t *mp;
    int i, n, height;

    col &= pt->widthmask;
    e = ((const unsigned int *)(mrw_pack + pt->cols))[col];
    if (e < MRW_PRECOMP_MIN)
        return (byte *)mrw_wad_base + e;

    height = (short)pt->height;
    if (height > MRW_COLBUF)
        height = MRW_COLBUF;
    if (e != 0xffffffffu)
    {
        if (height > 0)
            memcpy(colbuf, mrw_wad_base + e, height);
        return colbuf;
    }

    // composite this one column
    def = TEXDEF(tex);
    n = SHORT(def->patchcount);
    memset(colbuf, 0, height);
    for (i = 0, mp = def->patches; i < n; i++, mp++)
    {
        const patch_t *p = W_CacheLumpNum(ppnames[SHORT(mp->patch)], PU_CACHE);
        int x1 = SHORT(mp->originx);
        if (col >= x1 && col < x1 + SHORT(p->width))
            R_DrawColumnInCache((const column_t *)((const byte *)p + LONG(p->columnofs[col - x1])),
                                colbuf, SHORT(mp->originy), height);
    }
    return colbuf;
}

void R_InitTextures(void)
{
    const mrw_packhdr_t *h = (const mrw_packhdr_t *)mrw_pack;
    int i;

    numtextures = h->ntextures;
    mrw_ptex = MRW_PACKPTR(h->texdir);
    ppnames = MRW_PACKPTR(h->pnames);
    texturetranslation = Z_Malloc((numtextures + 1) * sizeof(*texturetranslation), PU_STATIC, 0);
    for (i = 0; i < numtextures; i++)
        texturetranslation[i] = i;
}

int R_CheckTextureNumForName(char *name)
{
    union { char c[8]; unsigned int w[2]; } key;
    int i;

    if (name[0] == '-')      // "NoTexture" marker
        return 0;
    for (i = 0; i < 8 && name[i]; ++i)
        key.c[i] = toupper((unsigned char)name[i]);
    for (; i < 8; ++i)
        key.c[i] = 0;
    for (i = 0; i < numtextures; ++i)
    {
        const unsigned int *n = (const unsigned int *)TEXDEF(i)->name;
        if (n[0] == key.w[0] && n[1] == key.w[1])
            return i;
    }
    return -1;
}
#else /* !MRW_PACK */
#ifndef MRW_TEXTURE_CACHE
// Default: no texture cache at all. A column covered by exactly one patch
// is returned straight from the patch in flash (as vanilla does); a column
// covered by several patches (or none) is composited into a single column
// buffer on every call, instead of vanilla's per-texture composite kept in
// RAM. Callers draw the column before asking for the next one (as in
// vanilla, where a later Z_Malloc could purge the composite too).
#define MRW_COLBUF 256
static byte colbuf[MRW_COLBUF];

byte *R_GetColumn(int tex, int col)
{
    const mrw_maptexture_t *def = mrw_textures[tex].def;
    const mrw_mappatch_t *mp = def->patches;
    int i, n = SHORT(def->patchcount), covering = 0, height;
    const patch_t *single = NULL;
    int singlecol = 0;

    col &= mrw_textures[tex].widthmask;
    for (i = 0; i < n; i++, mp++)
    {
        const patch_t *p = W_CacheLumpNum(patchlookup[SHORT(mp->patch)], PU_CACHE);
        int x1 = SHORT(mp->originx);
        if (col >= x1 && col < x1 + SHORT(p->width))
        {
            if (++covering > 1)
                break;
            single = p;
            singlecol = col - x1;
        }
    }
    if (covering == 1)
        return (byte *)single + LONG(single->columnofs[singlecol]) + 3;

    // composite this one column
    height = SHORT(def->height);
    if (height > MRW_COLBUF)
        height = MRW_COLBUF;
    memset(colbuf, 0, height);
    for (i = 0, mp = def->patches; i < n; i++, mp++)
    {
        const patch_t *p = W_CacheLumpNum(patchlookup[SHORT(mp->patch)], PU_CACHE);
        int x1 = SHORT(mp->originx);
        if (col >= x1 && col < x1 + SHORT(p->width))
            R_DrawColumnInCache((const column_t *)((const byte *)p + LONG(p->columnofs[col - x1])),
                                colbuf, SHORT(mp->originy), height);
    }
    return colbuf;
}
#else
byte *R_GetColumn(int tex, int col)
{
    mrw_texture_t *t = &mrw_textures[tex];
    unsigned int e;
    int lump;

    if (!t->cols)
        R_GenerateLookup(tex);
    col &= t->widthmask;
    e = t->cols[1 + col];
    lump = (short)(e & 0xffff);
    if (lump > 0)
        return (byte *)W_CacheLumpNum(lump, PU_CACHE) + (e >> 16);
    if (!t->composite)
        R_GenerateComposite(tex);
    return t->composite + (e >> 16);
}
#endif /* MRW_TEXTURE_CACHE */

void R_InitTextures(void)
{
    const int *maptex1, *maptex2 = NULL;
    const char *names;
    int nummappatches, numtextures1, numtextures2 = 0, i, lower = 0;

    // PNAMES -> lump numbers (int16)
    names = W_CacheLumpName(DEH_String("PNAMES"), PU_STATIC);
    nummappatches = LONG(*(const int *)names);
    patchlookup = Z_Malloc(nummappatches * sizeof(*patchlookup), PU_STATIC, NULL);
    for (i = 0; i < nummappatches; i++)
    {
        char name[9];
        M_StringCopy(name, names + 4 + i * 8, sizeof(name));
        patchlookup[i] = W_CheckNumForName(name);
    }

    maptex1 = W_CacheLumpName(DEH_String("TEXTURE1"), PU_STATIC);
    numtextures1 = LONG(*maptex1);
    if (W_CheckNumForName(DEH_String("TEXTURE2")) != -1)
    {
        maptex2 = W_CacheLumpName(DEH_String("TEXTURE2"), PU_STATIC);
        numtextures2 = LONG(*maptex2);
    }
    numtextures = numtextures1 + numtextures2;

    mrw_textures = Z_Malloc(numtextures * sizeof(*mrw_textures), PU_STATIC, 0);
    memset(mrw_textures, 0, numtextures * sizeof(*mrw_textures));
    texturetranslation = Z_Malloc((numtextures + 1) * sizeof(*texturetranslation), PU_STATIC, 0);

    for (i = 0; i < numtextures; i++)
    {
        const int *maptex = i < numtextures1 ? maptex1 : maptex2;
        int idx = i < numtextures1 ? i : i - numtextures1;
        int offset = LONG(maptex[1 + idx]), j, w;
        const mrw_maptexture_t *def = (const mrw_maptexture_t *)((const byte *)maptex + offset);

        if (offset & 3)
            I_Error("R_InitTextures: texture %d not 4-byte aligned", i);
        for (j = 0; j < SHORT(def->patchcount); j++)
            if (patchlookup[SHORT(def->patches[j].patch)] == -1)
                I_Error("R_InitTextures: Missing patch in texture %.8s", def->name);
        for (j = 0; j < 8 && def->name[j]; j++)
            if (islower((unsigned char)def->name[j]))
                ++lower;
        w = SHORT(def->width);
        j = 1;
        while (j * 2 <= w)
            j <<= 1;
        mrw_textures[i].def = def;
        mrw_textures[i].widthmask = j - 1;
        texturetranslation[i] = i;
    }
    if (lower)
        printf("R_InitTextures: WARNING: %d lower-case texture name chars\n", lower);
}

// Texture names in TEXTURE1/2 are upper case; compare 8 bytes as two words
// against the upper-cased query. First match wins, like vanilla.
int R_CheckTextureNumForName(char *name)
{
    union { char c[8]; unsigned int w[2]; } key;
    int i;

    if (name[0] == '-')      // "NoTexture" marker
        return 0;
    for (i = 0; i < 8 && name[i]; ++i)
        key.c[i] = toupper((unsigned char)name[i]);
    for (; i < 8; ++i)
        key.c[i] = 0;
    for (i = 0; i < numtextures; ++i)
    {
        const unsigned int *n = (const unsigned int *)mrw_textures[i].def->name;
        if (n[0] == key.w[0] && n[1] == key.w[1])
            return i;
    }
    return -1;
}

#endif /* MRW_PACK */

int R_TextureNumForName(char *name)
{
    int i = R_CheckTextureNumForName(name);
    if (i == -1)
        I_Error("R_TextureNumForName: %.8s not found", name);
    return i;
}

void R_InitSpriteLumps(void)
{
    firstspritelump = W_GetNumForName(DEH_String("S_START")) + 1;
    lastspritelump = W_GetNumForName(DEH_String("S_END")) - 1;
    numspritelumps = lastspritelump - firstspritelump + 1;
}

void R_PrecacheLevel(void) {}

// ---- light tables (colormaps) ---------------------------------------------
//
// With MRW_DIRECT_FB the renderer writes RGB332 straight into the
// framebuffer: the COLORMAP lump (palette index -> palette index per light
// level) is composed with the current palette (-> RGB332) into this RAM
// copy, rebuilt whenever the palette changes (damage/pickup flashes). Every
// existing colormap pointer (zlight, scalelight, fixedcolormap) stays valid.

#ifdef MRW_DIRECT_FB
#define MRW_COLORMAP_BYTES (34 * 256)
static const byte *raw_colormaps;
static int raw_colormaps_len;
static byte colormaps_rgb332[MRW_COLORMAP_BYTES] __attribute__((aligned(256)));
byte mrw_fuzz332[256];

void R_InitColormaps(void)
{
    int lump = W_GetNumForName(DEH_String("COLORMAP"));
    raw_colormaps = W_CacheLumpNum(lump, PU_STATIC);
    raw_colormaps_len = W_LumpLength(lump);
    if (raw_colormaps_len > MRW_COLORMAP_BYTES)
        raw_colormaps_len = MRW_COLORMAP_BYTES;
    colormaps = colormaps_rgb332;
    R_MRW_PaletteChanged();
}

void R_MRW_PaletteChanged(void)
{
    int i;
    if (raw_colormaps == NULL)
        return;
    for (i = 0; i < raw_colormaps_len; ++i)
        colormaps_rgb332[i] = mrw_pal332[raw_colormaps[i]];
    // Spectre fuzz: about colormap 6 of 32 (~80% brightness), on RGB332.
    for (i = 0; i < 256; ++i)
    {
        int r = (i >> 5) & 7, g = (i >> 2) & 7, b = i & 3;
        r = (r * 13 + 8) >> 4;
        g = (g * 13 + 8) >> 4;
        b = (b * 13 + 8) >> 4;
        mrw_fuzz332[i] = (byte)((r << 5) | (g << 2) | b);
    }
}
#else
void R_MRW_PaletteChanged(void) {}
#endif
