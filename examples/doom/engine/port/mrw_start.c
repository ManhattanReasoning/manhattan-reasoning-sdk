// mrw_start.c: board-side start (after crt0): built-in command line, the zone
// region between .bss and the stack, and RAM statistics. GPLv2 or later.

#include <stdio.h>
#include <string.h>
#include <stdint.h>

#include "mrw_hw.h"
#include "mrw_port.h"
#include "mrw_pack.h"

#ifndef MRW_ARGS
#define MRW_ARGS ""
#endif

extern char _data_start[], _data_end[], _bss_start[], _bss_end[];
extern char _heap_start[], _heap_end[], _stack_bottom[], _stack_top[];
extern int z_inuse, z_peak, z_peak_end;
extern int mrw_mobjs_max, mrw_mobj_chunks;
extern int mrw_max_visplanes, mrw_max_openings, mrw_overflows, mrw_max_drawsegs, mrw_max_vissprites, mrw_max_vppages;

int mrw_main(int argc, char **argv);

unsigned char *mrw_zone_region(int *size)
{
    *size = (int)(_heap_end - _heap_start);
    return (unsigned char *)_heap_start;
}

static uint32_t stack_used(void)
{
    const uint32_t *p = (const uint32_t *)_stack_bottom;
    while (p < (const uint32_t *)_stack_top && *p == 0x5AFE5AFE)
        ++p;
    return (uint32_t)(_stack_top - (char *)p);
}

extern int gameepisode, gamemap;
void Z_RestartPeak(void);

void mrw_phase(const char *ending)
{
    printf("[mrw] phase %s E%dM%d: zone peak %u (in use now %u) data %u bss %u stack %u/%u\n",
           ending, gameepisode, gamemap, (unsigned)z_peak, (unsigned)z_inuse,
           (unsigned)(_data_end - _data_start), (unsigned)(_bss_end - _bss_start),
           (unsigned)stack_used(), (unsigned)(_stack_top - _stack_bottom));
    Z_RestartPeak();
}

static uint32_t stats_frames;
static int stats_last_peak;

void mrw_stats_frame(void)
{
    int show;
    ++stats_frames;
    // every 256 frames, and whenever the zone peak has grown
    show = stats_frames == 1 || (stats_frames & 255) == 0 || z_peak != stats_last_peak;
    stats_last_peak = z_peak;
    if (show)
        printf("[mrw] frame %u: data %u bss %u zone %u (peak %u, end %u) stack %u/%u\n",
               (unsigned)stats_frames,
               (unsigned)(_data_end - _data_start), (unsigned)(_bss_end - _bss_start),
               (unsigned)(_heap_end - _heap_start), (unsigned)z_peak, (unsigned)z_peak_end,
               (unsigned)stack_used(), (unsigned)(_stack_top - _stack_bottom));
    if (show)
        printf("[mrw] max visplanes %d (pages %d) openings %d drawsegs %d vissprites %d overflows %d mobjs %d\n",
               mrw_max_visplanes, mrw_max_vppages, mrw_max_openings, mrw_max_drawsegs, mrw_max_vissprites, mrw_overflows,
               mrw_mobjs_max);
}

// The built-in MRW_ARGS, then the map pack's args field (empty in the
// flash image; the simulator fills it in for test runs, see rv32sim --args).
static char cmdline[sizeof("doom " MRW_ARGS) + 1 + MRW_PACK_ARGS_LEN] = "doom " MRW_ARGS;
static char *argv_buf[24];

void mrw_start(void)
{
    int argc = 0;
    char *p = cmdline;
    const char *pa = MRW_PackArgs();
    size_t n = strlen(cmdline);
    cmdline[n++] = ' ';
    strncpy(cmdline + n, pa, MRW_PACK_ARGS_LEN - 1);
    while (*p && argc < 23)
    {
        while (*p == ' ') *p++ = 0;
        if (!*p) break;
        argv_buf[argc++] = p;
        while (*p && *p != ' ') ++p;
    }
    argv_buf[argc] = NULL;
    mrw_main(argc, argv_buf);
}
