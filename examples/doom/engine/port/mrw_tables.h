// mrw_tables.h: the renderer's lookup tables, read through pointers that
// point at the flash copies or, while a level is loaded and the zone has room,
// at copies in RAM (mrw_tables.c).
//
// The tables are read-only and the RAM copies are byte-for-byte the same, so
// where a table lives never changes a frame. Flash reads go through a 64 KB
// line cache that the textures and map data keep evicting the tables from;
// from RAM they are a short refill of the CPU's data cache.
//
// Included last by the renderer files that read the tables (r_main.c,
// r_segs.c, r_plane.c, r_bsp.c): the macros below then rename the reads in
// those files only, after every declaration they could clash with.
//
// GPLv2 or later, like the engine.
#ifndef MRW_TABLES_H
#define MRW_TABLES_H

#include "doomtype.h"
#include "m_fixed.h"
#include "tables.h"

extern const fixed_t *mrw_t_finesine;      // finesine[5 * FINEANGLES / 4]
extern const fixed_t *mrw_t_finetan_lo;    // finetangent[0 .. FINEANGLES / 4 - 1]
extern const angle_t *mrw_t_tantoangle;    // tantoangle[SLOPERANGE + 1]
extern const short *mrw_t_viewangletox;    // viewangletox[FINEANGLES / 2]
extern const angle_t *mrw_t_xtoviewangle;  // xtoviewangle[SCREENWIDTH + 1]
extern const fixed_t *mrw_t_distscale;     // distscale[SCREENWIDTH]

// finetangent is odd about the middle of its 4096 entries
// (finetangent[i] == -finetangent[4095 - i] for every i, checked at start),
// so only the first half is copied.
static inline fixed_t mrw_finetangent(int i)
{
    return i < FINEANGLES / 4 ? mrw_t_finetan_lo[i]
                              : -mrw_t_finetan_lo[FINEANGLES / 2 - 1 - i];
}

// After P_SetupLevel: copy what fits into the zone (keeping a reserve free).
void MRW_TablesLevelStart(void);
// Before the next level is set up: point back at flash and free the copies.
void MRW_TablesLevelEnd(void);
// Z_Malloc out of room: drop the copies; returns how many bytes it freed.
int MRW_TablesRelease(void);

#ifndef MRW_TABLES_NO_REDIRECT
#undef finecosine
#define finesine     mrw_t_finesine
#define finecosine   (mrw_t_finesine + FINEANGLES / 4)
#define tantoangle   mrw_t_tantoangle
#define viewangletox mrw_t_viewangletox
#define xtoviewangle mrw_t_xtoviewangle
#define distscale    mrw_t_distscale
#endif

#endif
