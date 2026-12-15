// mrw_main.c: entry point and doomgeneric DG_* glue for the MRW Doom port,
// shared by the board build and the host harness. GPLv2 or later.

#include <stdio.h>
#include <string.h>

#include "doomtype.h"
#include "doomgeneric.h"
#include "m_argv.h"
#include "z_zone.h"
#include "mrw_hw.h"
#include "mrw_port.h"
#include "mrw_pack.h"

void D_DoomMain(void);
void M_FindResponseFile(void);

// Milliseconds from the 32-bit microsecond counter, wrap-safe.
static uint32_t last_us, ms_acc, us_rem;

uint32_t DG_GetTicksMs(void)
{
    uint32_t now = mrw_time_us();
    uint32_t d = now - last_us;
    last_us = now;
    d += us_rem;
    ms_acc += d / 1000;
    us_rem = d % 1000;
    return ms_acc;
}

void DG_SleepMs(uint32_t ms)
{
    uint32_t start = mrw_time_us();
    while (mrw_time_us() - start < ms * 1000)
    {
    }
}

void DG_Init(void) {}
void DG_DrawFrame(void) {}
int DG_GetKey(int *pressed, unsigned char *key) { (void)pressed; (void)key; return 0; }
void DG_SetWindowTitle(const char *title) { (void)title; }

void doomgeneric_Tick(void);

int mrw_main(int argc, char **argv)
{
    myargc = argc;
    myargv = argv;
    last_us = mrw_time_us();
    MRW_PackInit();
    D_DoomMain();      // returns after the first tick (doomgeneric D_DoomLoop)
    for (;;)
        doomgeneric_Tick();
    return 0;
}
