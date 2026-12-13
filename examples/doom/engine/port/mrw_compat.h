// mrw_compat.h: force-included into every engine file (-include).
// Routes the malloc family into Doom's zone allocator so all RAM use is
// accounted in one place. GPLv2 or later.
#ifndef MRW_COMPAT_H
#define MRW_COMPAT_H
#include <stddef.h>
void *mrw_malloc(size_t n);
void *mrw_calloc(size_t n, size_t m);
void *mrw_realloc(void *p, size_t n);
void  mrw_free(void *p);
char *mrw_strdup(const char *s);
#define malloc  mrw_malloc
#define calloc  mrw_calloc
#define realloc mrw_realloc
#define free    mrw_free
#define strdup  mrw_strdup

// level data from the map pack in flash (r_defs.h, mrw_pack.h).
#define MRW_PACK 1

// Renderer limits (RAM). Vanilla: 128 visplanes (full width), openings
// 320*64, 256 drawsegs, 128 vissprites. An earlier version trimmed these to fit RAM;
// there is room now, so visplanes, drawsegs and vissprites are back to
// the vanilla limits (round-1 limits overflowed on E1M5/E1M6/E1M8 at UV).
// Openings stay bounded (overflows degrade gracefully and are counted).
// Round-2 ISS maxima over all E1 maps (UV, stress script): 96+ visplanes
// (limit hit at 96), 160+ pages, 2705 openings, 160+ drawsegs, 64+ vissprites.
#ifndef MAXVISPLANES
#define MAXVISPLANES 128
#endif
#ifndef MRW_VP_PAGES
#define MRW_VP_PAGES 256
#endif
#ifndef MAXOPENINGS
#define MAXOPENINGS 4096
#endif
#ifndef MAXDRAWSEGS
#define MAXDRAWSEGS 256
#endif
#ifndef MAXVISSPRITES
#define MAXVISSPRITES 128
#endif
#endif
