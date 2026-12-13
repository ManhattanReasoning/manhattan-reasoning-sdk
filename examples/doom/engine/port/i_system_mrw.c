// i_system_mrw.c: system layer for the MRW Doom port (no OS).
// Based on doomgeneric's i_system.c (GPLv2 or later).

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "config.h"
#include "doomtype.h"
#include "d_ticcmd.h"
#include "i_system.h"
#include "m_argv.h"
#include "m_misc.h"
#include "z_zone.h"
#include "mrw_hw.h"
#include "mrw_port.h"

void I_AtExit(atexit_func_t func, boolean run_on_error) { (void)func; (void)run_on_error; }
void I_Tactile(int on, int off, int total) { (void)on; (void)off; (void)total; }

byte *I_ZoneBase(int *size)
{
    byte *zone = mrw_zone_region(size);
    printf("zone memory: %p, 0x%x bytes\n", (void *)zone, *size);
    return zone;
}

void I_PrintBanner(char *msg) { printf("%s\n", msg); }
void I_PrintDivider(void) { printf("----------------------------------------\n"); }
void I_PrintStartupBanner(char *gamedescription)
{
    I_PrintDivider();
    I_PrintBanner(gamedescription);
    I_PrintDivider();
}
boolean I_ConsoleStdout(void) { return true; }
void I_Init(void) {}
void I_BindVariables(void) {}

void I_Quit(void)
{
    printf("I_Quit\n");
    mrw_exit(0);
}

void I_Error(char *error, ...)
{
    va_list argptr;
    static int already;
    if (already++)
        mrw_exit(3);
    va_start(argptr, error);
    printf("\nI_Error: ");
    vprintf(error, argptr);
    printf("\n");
    va_end(argptr);
    printf("zone: in use %d, peak %d, peak end %d\n", z_inuse, z_peak, z_peak_end);
    mrw_exit(2);
}

// Read Access Violation emulation (from PrBoom+ via Chocolate Doom), DOS 6.22.
static const unsigned char mem_dump_dos622[10] = {
  0x57, 0x92, 0x19, 0x00, 0xF4, 0x06, 0x70, 0x00, 0x16, 0x00};

boolean I_GetMemoryValue(unsigned int offset, void *value, int size)
{
    switch (size)
    {
    case 1:
        *((unsigned char *)value) = mem_dump_dos622[offset];
        return true;
    case 2:
        *((unsigned short *)value) = mem_dump_dos622[offset]
                                   | (mem_dump_dos622[offset + 1] << 8);
        return true;
    case 4:
        *((unsigned int *)value) = mem_dump_dos622[offset]
                                 | (mem_dump_dos622[offset + 1] << 8)
                                 | (mem_dump_dos622[offset + 2] << 16)
                                 | (mem_dump_dos622[offset + 3] << 24);
        return true;
    }
    return false;
}

// ---- malloc family on top of the zone ---------------------------------------
#undef malloc
#undef calloc
#undef realloc
#undef free
#undef strdup

void *mrw_malloc(size_t n)
{
    Z_Init();   // idempotent (MRW change): malloc may run before D_DoomMain's Z_Init
    return Z_Malloc((int)(n ? n : 1), PU_STATIC, NULL);
}

void *mrw_calloc(size_t n, size_t m)
{
    void *p = mrw_malloc(n * m);
    memset(p, 0, n * m);
    return p;
}

void mrw_free(void *p)
{
    if (p)
        Z_Free(p);
}

void *mrw_realloc(void *p, size_t n)
{
    void *q;
    int old;
    if (p == NULL)
        return mrw_malloc(n);
    old = Z_BlockSize(p);
    if ((int)n <= old)
        return p;
    q = mrw_malloc(n);
    memcpy(q, p, old);
    Z_Free(p);
    return q;
}

char *mrw_strdup(const char *s)
{
    size_t n = strlen(s) + 1;
    char *p = mrw_malloc(n);
    memcpy(p, s, n);
    return p;
}
