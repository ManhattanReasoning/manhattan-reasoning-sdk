// mrw_checks.c: compile-time checks that the WAD structures, used unpacked
// (see doomtype.h), have exactly their on-disk sizes. GPLv2 or later.
#include "doomtype.h"
#include "doomdata.h"
#include "v_patch.h"
_Static_assert(sizeof(mapvertex_t) == 4, "mapvertex_t");
_Static_assert(sizeof(mapsidedef_t) == 30, "mapsidedef_t");
_Static_assert(sizeof(maplinedef_t) == 14, "maplinedef_t");
_Static_assert(sizeof(mapsector_t) == 26, "mapsector_t");
_Static_assert(sizeof(mapsubsector_t) == 4, "mapsubsector_t");
_Static_assert(sizeof(mapseg_t) == 12, "mapseg_t");
_Static_assert(sizeof(mapnode_t) == 28, "mapnode_t");
_Static_assert(sizeof(mapthing_t) == 10, "mapthing_t");
_Static_assert(sizeof(patch_t) == 40, "patch_t");
_Static_assert(sizeof(post_t) == 2, "post_t");
