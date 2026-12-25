// mrw_tables.c: RAM copies of the renderer's lookup tables (see mrw_tables.h).
//
// After a level is set up, the tables are copied into the zone in order of
// flash traffic saved per byte, as long as RESERVE bytes stay free for what
// the level allocates while it is played (projectiles, puffs, corpses...).
// On the largest maps only the small tables fit; that is fine, the others
// stay in flash. Should the zone run out anyway, Z_Malloc calls
// MRW_TablesRelease and tries again, so the copies can never make a level
// fail: the renderer does not allocate, so no draw is using a copy when it
// goes away.
//
// GPLv2 or later, like the engine.
#include <string.h>

#define MRW_TABLES_NO_REDIRECT
#include "mrw_tables.h"
#include "doomdef.h"
#include "i_system.h"
#include "r_state.h"
#include "r_plane.h"
#include "z_zone.h"

#define RESERVE (16 * 1024)

const fixed_t *mrw_t_finesine = finesine;
const fixed_t *mrw_t_finetan_lo = finetangent;
const angle_t *mrw_t_tantoangle = tantoangle;
const short *mrw_t_viewangletox = viewangletox;
const angle_t *mrw_t_xtoviewangle = xtoviewangle;
const fixed_t *mrw_t_distscale = distscale;

typedef struct
{
    const void **ptr;   // the pointer the renderer reads through
    const void *flash;  // the table in flash
    int bytes;          // how much of it is copied
    void *copy;         // its zone block, or NULL
} mrw_table_t;

// Most flash traffic saved per byte first (measured on the E1M6 demo).
static mrw_table_t tables[] = {
    {(const void **)&mrw_t_xtoviewangle, xtoviewangle, (SCREENWIDTH + 1) * sizeof(angle_t)},
    {(const void **)&mrw_t_distscale, distscale, SCREENWIDTH * sizeof(fixed_t)},
    {(const void **)&mrw_t_finetan_lo, finetangent, FINEANGLES / 4 * sizeof(fixed_t)},
    {(const void **)&mrw_t_tantoangle, tantoangle, (SLOPERANGE + 1) * sizeof(angle_t)},
    {(const void **)&mrw_t_viewangletox, viewangletox, FINEANGLES / 2 * sizeof(short)},
    {(const void **)&mrw_t_finesine, finesine, 5 * FINEANGLES / 4 * sizeof(fixed_t)},
};
#define NTABLES ((int)(sizeof(tables) / sizeof(tables[0])))

static int checked;

void MRW_TablesLevelStart(void)
{
    int i, used = 0, n = 0;
    if (!checked)
    {
        // mrw_finetangent folds the second half onto the first
        for (i = 0; i < FINEANGLES / 2; ++i)
            if (finetangent[i] != -finetangent[FINEANGLES / 2 - 1 - i])
                I_Error("MRW_TablesLevelStart: finetangent is not odd at %d", i);
        checked = 1;
    }
    MRW_TablesLevelEnd();
    for (i = 0; i < NTABLES; ++i)
    {
        mrw_table_t *t = &tables[i];
        if (Z_FreeMemory() - t->bytes - 64 < RESERVE)   // 64: block header and alignment
            continue;
        Z_Malloc(t->bytes, PU_STATIC, &t->copy);
        memcpy(t->copy, t->flash, t->bytes);
        *t->ptr = t->copy;
        used += t->bytes;
        ++n;
    }
    printf("[mrw] tables: %d of %d in RAM (%d bytes)\n", n, NTABLES, used);
}

int MRW_TablesRelease(void)
{
    int i, freed = 0;
    for (i = 0; i < NTABLES; ++i)
    {
        mrw_table_t *t = &tables[i];
        if (t->copy == NULL)
            continue;
        *t->ptr = t->flash;
        Z_Free(t->copy);     // clears t->copy (its user pointer)
        freed += t->bytes;
    }
    return freed;
}

void MRW_TablesLevelEnd(void)
{
    MRW_TablesRelease();
}
