// i_video_mrw.c: video and keyboard for the MRW Doom port.
//
// Video: Doom draws 8-bit palette indices into I_VideoBuffer. Two modes:
//   MRW_DIRECT_FB=0: I_VideoBuffer is a 64000-byte buffer in RAM, and
//     I_FinishUpdate converts it to RGB332 into the framebuffer at
//     0x30000000 through a 256-entry palette -> RGB332 table.
//   MRW_DIRECT_FB=1: (RAM saving) I_VideoBuffer *is* the framebuffer; the
//     renderer's colormaps are pre-composed with the palette so it writes
//     RGB332 directly (see r_data.c / v_video.c MRW changes).
// Keyboard: the adapter's key event FIFO (16 entries) is drained every tic,
//   so a press shorter than one frame still reaches the menus and cheats; the
//   key_down[127:0] bitmap is then used to repair the state (FIFO overflow,
//   the viewer's release-all, the host harness which has no FIFO).
// Frame gate (tear-free capture): see mrw_gate_* below.
//
// Copyright (C) 1993-1996 id Software, Inc.; doomgeneric authors;
// MRW port changes. GPLv2 or later (see LICENSE.doomgeneric).

#include <string.h>
#include <limits.h>

#include "config.h"
#include "doomtype.h"
#include "d_event.h"
#include "doomkeys.h"
#include "i_video.h"
#include "i_system.h"
#include "v_video.h"
#include "tables.h"
#include "z_zone.h"
#include "m_argv.h"
#include "w_wad.h"
#include "mrw_hw.h"
#include "mrw_port.h"

#ifndef MRW_DIRECT_FB
#define MRW_DIRECT_FB 0
#endif

byte *I_VideoBuffer = NULL;
boolean screensaver_mode = false;
boolean screenvisible = true;
int usemouse = 0;
float mouse_acceleration = 2.0;
int mouse_threshold = 10;
int usegamma = 0;
int vanilla_keyboard_mapping = 1;

// Current palette, as RGB332, and the raw PLAYPAL entry (for I_GetPaletteIndex).
byte mrw_pal332[256];
static const byte *cur_palette;
static uint32_t frame_no;
unsigned mrw_pal_serial;     // bumped on every palette change (am_map.c)

// ---- Frame gate ------------------------------------------------------------
//
// The framebuffer is the only screen (no RAM for a second one), so a reader
// that copies it while the engine draws sees a mix of two frames. A host
// that wants a whole frame asks through the mailboxes, one request at a time:
//
//   host -> HOST_MBOX  0x4752ssss  'GR' request s (s != the last one served)
//   engine, at the end of the next finished frame (I_FinishUpdate):
//            CPU_MBOX  0x48ffssss  'H' holding: frame f (low 8 bits) is
//                                   complete and stays untouched
//   host reads the framebuffer (one dirty sweep), then
//   host -> HOST_MBOX  0x5245ssss  'RE' release s
//   engine   CPU_MBOX  0x4400ssss  'D' done (0x5400ssss 'T' if it gave up
//                                   waiting after 500 ms)
//
// The engine runs the next tics' game logic while the host reads; it only
// waits (mrw_gate_wait, at the top of D_Display) before it draws again. A
// host that never asks costs one uncached register read per frame.
#define GATE_REQ     0x47520000u
#define GATE_REL     0x52450000u
#define GATE_HOLD    0x48000000u
#define GATE_DONE    0x44000000u
#define GATE_TIMEOUT 0x54000000u
static uint32_t gate_last = 0xFFFFFFFFu, gate_seq, gate_t0;
static int gate_holding;

static void mrw_gate_frame_done(uint32_t frame)
{
    uint32_t h = mrw_host_mbox();
    if ((h & 0xFFFF0000u) == GATE_REQ && (h & 0xFFFFu) != gate_last)
    {
        gate_seq = h & 0xFFFFu;
        gate_holding = 1;
        gate_t0 = mrw_time_us();
        mrw_cpu_mbox(GATE_HOLD | ((frame & 0xFFu) << 16) | gate_seq);
    }
}

void mrw_gate_wait(void)
{
    if (!gate_holding)
        return;
    for (;;)
    {
        if (mrw_host_mbox() == (GATE_REL | gate_seq))
        {
            mrw_cpu_mbox(GATE_DONE | gate_seq);
            break;
        }
        if (mrw_time_us() - gate_t0 > 500000u)
        {
            mrw_cpu_mbox(GATE_TIMEOUT | gate_seq);
            break;
        }
    }
    gate_last = gate_seq;
    gate_holding = 0;
}

// Called at the top of D_Display, after mrw_gate_wait: the FRAME register
// reads frame_no | 0x80000000 while the engine draws the next frame, and
// frame_no + 1 once it is finished (I_FinishUpdate). A reader that sees the
// same value without bit 31 before and after copying the framebuffer knows
// the copy did not overlap any drawing.
void mrw_draw_start(void)
{
#ifndef MRW_HOST
    mrw_frame_done(frame_no | 0x80000000u);
#endif
}

#if !MRW_DIRECT_FB
static byte video_buffer[MRW_SCREEN_W * MRW_SCREEN_H] __attribute__((aligned(4)));
#endif

static inline byte rgb_to_332(int r, int g, int b)
{
    int r3 = (r * 7 + 127) / 255;
    int g3 = (g * 7 + 127) / 255;
    int b2 = (b * 3 + 127) / 255;
    return (byte)((r3 << 5) | (g3 << 2) | b2);
}

// -framecrc: a running hash of every finished frame, printed every 256
// frames ("[crc] frame N hash H"). A timedemo draws the same frames at any
// clock, so two runs (say, an overclock and the rated clock) must print the
// same hashes. Off by default: it reads the whole framebuffer each frame.
static int frame_crc_on;
static uint32_t frame_crc = 2166136261u;

static void frame_crc_update(void)
{
    // the uncached alias (bit 31): the hash must not evict the data cache
    const volatile uint32_t *p = (const volatile uint32_t *)((uintptr_t)mrw_fb | 0x80000000u);
    uint32_t h = frame_crc;
    int n = MRW_SCREEN_W * MRW_SCREEN_H / 4;
    while (n--)
        h = (h ^ *p++) * 16777619u;
    frame_crc = h;
    if ((frame_no & 255) == 0)
        printf("[crc] frame %u hash %08x\n", (unsigned)frame_no, (unsigned)h);
}

void I_InitGraphics(void)
{
    frame_crc_on = M_CheckParm("-framecrc") > 0;
#if MRW_DIRECT_FB
    I_VideoBuffer = (byte *)mrw_fb;
#else
    I_VideoBuffer = video_buffer;
#endif
    memset(I_VideoBuffer, 0, MRW_SCREEN_W * MRW_SCREEN_H);
    screenvisible = true;
    I_SetPalette(W_CacheLumpName("PLAYPAL", PU_CACHE));
}

void I_ShutdownGraphics(void) {}
void I_StartFrame(void) {}
void I_UpdateNoBlit(void) {}

void I_FinishUpdate(void)
{
#if !MRW_DIRECT_FB
    const uint32_t *in = (const uint32_t *)I_VideoBuffer;
    uint32_t *out = (uint32_t *)mrw_fb;
    const byte *t = mrw_pal332;
    int n = MRW_SCREEN_W * MRW_SCREEN_H / 4;
    while (n--)
    {
        uint32_t p = *in++;
        *out++ = (uint32_t)t[p & 0xff]
               | ((uint32_t)t[(p >> 8) & 0xff] << 8)
               | ((uint32_t)t[(p >> 16) & 0xff] << 16)
               | ((uint32_t)t[p >> 24] << 24);
    }
#endif
    mrw_frame_done(++frame_no);
    if (frame_crc_on)
        frame_crc_update();
    mrw_gate_frame_done(frame_no);
    mrw_stats_frame();
}

void I_ReadScreen(byte *scr)
{
    memcpy(scr, I_VideoBuffer, MRW_SCREEN_W * MRW_SCREEN_H);
}

void I_SetPalette(byte *palette)
{
    int i;
    cur_palette = palette;
    ++mrw_pal_serial;
    for (i = 0; i < 256; ++i)
    {
        mrw_pal332[i] = rgb_to_332(gammatable[usegamma][palette[0]],
                                   gammatable[usegamma][palette[1]],
                                   gammatable[usegamma][palette[2]]);
        palette += 3;
    }
#if MRW_DIRECT_FB
    R_MRW_PaletteChanged();
#endif
}

int I_GetPaletteIndex(int r, int g, int b)
{
    int best = 0, best_diff = INT_MAX, i;
    if (cur_palette == NULL)
        return 0;
    for (i = 0; i < 256; ++i)
    {
        int dr = r - cur_palette[i * 3], dg = g - cur_palette[i * 3 + 1],
            db = b - cur_palette[i * 3 + 2];
        int diff = dr * dr + dg * dg + db * db;
        if (diff < best_diff)
        {
            best = i;
            best_diff = diff;
            if (diff == 0)
                break;
        }
    }
    return best;
}

void I_BeginRead(void) {}
void I_EndRead(void) {}
void I_SetWindowTitle(char *title) { (void)title; }
void I_GraphicsCheckCommandLine(void) {}
void I_SetGrabMouseCallback(grabmouse_callback_t func) { (void)func; }
void I_EnableLoadingDisk(void) {}
void I_BindVideoVariables(void) {}
void I_DisplayFPSDots(boolean dots_on) { (void)dots_on; }
void I_CheckIsScreensaver(void) {}
void I_InitWindowTitle(void) {}
void I_InitWindowIcon(void) {}

// ---- Keyboard --------------------------------------------------------------
//
// The SDK viewer sends: printable ASCII (letters lower case), Enter 0x0D,
// Escape 0x1B, Backspace 0x08, Tab 0x09, Up 0x11, Down 0x12, Left 0x13,
// Right 0x14. The viewer has no Ctrl/Alt/Shift, so:
//   f or x      fire (Doom's Ctrl)      space or e   use / open
//   w / s       forward / back          a / d        strafe left / right
//   arrows      turn and move           q            run (Doom's Shift)
//   Tab         automap                 Enter/Esc/y/n  menus
//   1..7        weapons                 - =          screen size / zoom

static int translate_key(int code)
{
    switch (code)
    {
    case 0x11: return KEY_UPARROW;
    case 0x12: return KEY_DOWNARROW;
    case 0x13: return KEY_LEFTARROW;
    case 0x14: return KEY_RIGHTARROW;
    case 0x0D: return KEY_ENTER;
    case 0x1B: return KEY_ESCAPE;
    case 0x08: return KEY_BACKSPACE;
    case 0x09: return KEY_TAB;
    case 'f': case 'x': return KEY_FIRE;
    case 'e': return KEY_USE;
    case 'w': return KEY_UPARROW;
    case 's': return KEY_DOWNARROW;
    case 'a': return KEY_STRAFE_L;
    case 'd': return KEY_STRAFE_R;
    case 'q': return KEY_RSHIFT;
    default:
        if (code >= 0x20 && code < 0x7f)
            return code;
        return 0;
    }
}

static uint32_t keys_down[4];   // what the engine has been told is held
static uint32_t keys_defer[4];  // pressed and released within one call

static void post_key(int code, int down)
{
    event_t ev;
    int key = translate_key(code);
    if (key == 0)
        return;
    ev.type = down ? ev_keydown : ev_keyup;
    ev.data1 = key;
    ev.data2 = (code >= 0x20 && code < 0x7f) ? code : 0;
    ev.data3 = ev.data2;
    D_PostEvent(&ev);
}

void I_StartTic(void)
{
    uint32_t k[4], fresh[4] = {0, 0, 0, 0}, e;
    int w, n;

    // Releases held back from the previous call: the key was pressed and
    // released between two calls, keep it down for one tic so the game
    // (not only the menus) sees it.
    for (w = 0; w < 4; ++w)
    {
        uint32_t d = keys_defer[w];
        keys_defer[w] = 0;
        while (d)
        {
            int b = __builtin_ctz(d);
            d &= d - 1;
            if (keys_down[w] >> b & 1)
                post_key(w * 32 + b, 0);
            keys_down[w] &= ~(1u << b);
        }
    }

    // The event FIFO, in order.
    for (n = 0; n < 64 && ((e = mrw_key_event()) & 0x80000000u); ++n)
    {
        int code = e & 0x7F, down = (e >> 8) & 1;
        uint32_t bit = 1u << (code & 31);
        w = code >> 5;
        if (down)
        {
            keys_defer[w] &= ~bit;
            if (!(keys_down[w] & bit))
                post_key(code, 1);
            keys_down[w] |= bit;
            fresh[w] |= bit;
        }
        else if (fresh[w] & bit)
            keys_defer[w] |= bit;
        else
        {
            if (keys_down[w] & bit)
                post_key(code, 0);
            keys_down[w] &= ~bit;
        }
    }

    // Repair from the key_down bitmap (FIFO overflow, release-all, host).
    mrw_keys(k);
    for (w = 0; w < 4; ++w)
    {
        uint32_t diff = (k[w] ^ keys_down[w]) & ~keys_defer[w];
        while (diff)
        {
            int b = __builtin_ctz(diff);
            diff &= diff - 1;
            post_key(w * 32 + b, (k[w] >> b) & 1);
        }
        keys_down[w] = (keys_down[w] & keys_defer[w]) | (k[w] & ~keys_defer[w]);
    }
}

void I_InitInput(void) {}
void I_ShutdownInput(void) {}
