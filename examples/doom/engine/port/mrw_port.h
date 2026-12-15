// mrw_port.h: glue between the Doom engine and the MRW platform layer.
// GPLv2 or later.
#ifndef MRW_PORT_H
#define MRW_PORT_H

#include <stddef.h>
#include <stdint.h>

// Zone heap region (target: between the end of .bss and the stack; host:
// a buffer of the size given on the command line).
unsigned char *mrw_zone_region(int *size);

// Statistics hook, called once per displayed frame.
void mrw_stats_frame(void);

// RAM accounting by game phase: prints the zone peak since the previous
// mark (tagged with the phase that is ending) and restarts the peak.
void mrw_phase(const char *ending);

// Direct-to-framebuffer mode: called when the palette changes.
void R_MRW_PaletteChanged(void);
extern unsigned char mrw_pal332[256];
extern unsigned mrw_pal_serial;   // bumped on every palette change

// Frame gate (i_video_mrw.c): wait, before drawing, while a host that asked
// for the last finished frame is still copying it.
void mrw_gate_wait(void);
// Marks the FRAME register 'drawing' (bit 31) until the frame is finished.
void mrw_draw_start(void);

// malloc family, routed into the zone (see i_system_mrw.c).
void *mrw_malloc(size_t n);
void *mrw_calloc(size_t n, size_t m);
void *mrw_realloc(void *p, size_t n);
void  mrw_free(void *p);
char *mrw_strdup(const char *s);

// Built-in command line (no OS): MRW_ARGS, space separated.
extern int mrw_argc;
extern char **mrw_argv;

#endif
