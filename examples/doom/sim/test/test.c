/* doom_soc bring-up test, executed in place from flash.
 *
 * 1. prints a banner on the console FIFO (host reg 0x018);
 * 2. checks the WAD header at 0x20400000 ("MRGWAD01");
 * 3. draws a known pattern into the framebuffer (rows 0-99 with word stores,
 *    rows 100-199 with byte stores) and reads it back;
 * 4. times a 16 KB sequential read from flash and a mul/div check;
 * 5. CPU_MBOX = 0x600D0000 | errors, then loops on key events:
 *    CPU_MBOX = 0x4B000000 | event; 'a' pressed draws a white 16x16 square
 *    at (0,0); 'g' or 'h' runs the frame gate test (gate_test below).
 */
#include <stdint.h>
#include "doom_soc.h"

static void putc_(char c) { DOOM_IO_CONSOLE = (uint8_t)c; }
static void puts_(const char *s) { while (*s) putc_(*s++); }
static void puthex(uint32_t v) {
    for (int i = 7; i >= 0; i--) putc_("0123456789abcdef"[(v >> (4 * i)) & 15]);
}
static void putdec(uint32_t v) {
    char b[11]; int n = 0;
    do { b[n++] = '0' + v % 10; v /= 10; } while (v);
    while (n) putc_(b[--n]);
}

static inline uint8_t pattern(int x, int y) { return (uint8_t)((x + 2 * y) ^ (y << 3)); }

volatile uint32_t data_check = 0x12345678;   /* tests the .data copy */
static uint32_t bss_check;                   /* tests .bss clearing */

/* The engine's frame gate protocol (engine src/port/i_video_mrw.c), with
 * frames 1..6 that fill the whole framebuffer with their number. Ends with
 * CPU_MBOX = 0x47000000 | errors (bit 0: a release timed out). */
static void gate_test(volatile uint32_t *fbw) {
    uint32_t last = 0xFFFFFFFFu, errors = 0;
    for (uint32_t n = 1; n <= 6; n++) {
        DOOM_IO_FRAME = n | 0x80000000u;
        for (int i = 0; i < 16000; i++) fbw[i] = n * 0x01010101u;
        DOOM_IO_FRAME = n;
        uint32_t h = DOOM_IO_HOST_MBOX;
        if ((h >> 16) == 0x4752 && (h & 0xFFFF) != last) {
            uint32_t s = h & 0xFFFF, t0 = DOOM_IO_TIME_US;
            DOOM_IO_CPU_MBOX = 0x48000000u | (n & 0xFF) << 16 | s;
            for (;;) {
                if (DOOM_IO_HOST_MBOX == (0x52450000u | s)) {
                    DOOM_IO_CPU_MBOX = 0x44000000u | s;
                    break;
                }
                if (DOOM_IO_TIME_US - t0 > 500000u) {
                    DOOM_IO_CPU_MBOX = 0x54000000u | s;
                    errors |= 1;
                    break;
                }
            }
            last = s;
        }
    }
    DOOM_IO_CPU_MBOX = 0x47000000u | errors;
}

int main(void) {
    uint32_t errors = 0;
    puts_("doom_soc test\n");
    if (data_check != 0x12345678 || bss_check != 0) { errors |= 1; puts_("data/bss BAD\n"); }

    puts_("flash mode ");
    putdec((DOOM_IO_FLASH_INFO >> 8) & 3);
    puts_("\n");

    const volatile uint8_t *wad = (const volatile uint8_t *)DOOM_WAD_BASE;
    static const char magic[8] = "MRGWAD01";
    for (int i = 0; i < 8; i++)
        if (wad[i] != (uint8_t)magic[i]) errors |= 2;
    uint32_t wlen = *(const volatile uint32_t *)(DOOM_WAD_BASE + 8);
    puts_(errors & 2 ? "WAD header BAD\n" : "WAD header ok, len ");
    if (!(errors & 2)) { putdec(wlen); puts_("\n"); }

    /* Framebuffer pattern */
    volatile uint32_t *fbw = (volatile uint32_t *)DOOM_FB_BASE;
    volatile uint8_t *fbb = (volatile uint8_t *)DOOM_FB_BASE;
    for (int y = 0; y < 100; y++)
        for (int x = 0; x < 320; x += 4)
            fbw[(y * 320 + x) >> 2] = pattern(x, y) | pattern(x + 1, y) << 8 |
                                      pattern(x + 2, y) << 16 | (uint32_t)pattern(x + 3, y) << 24;
    for (int y = 100; y < 200; y++)
        for (int x = 0; x < 320; x++)
            fbb[y * 320 + x] = pattern(x, y);
    const volatile uint8_t *fbu = (const volatile uint8_t *)DOOM_FB_UNCACHED;
    for (int y = 0; y < 200; y += 7)
        for (int x = 0; x < 320; x += 3)
            if (fbb[y * 320 + x] != pattern(x, y) || fbu[y * 320 + x] != pattern(x, y))
                errors |= 4;
    puts_(errors & 4 ? "fb readback BAD\n" : "fb ok\n");

    /* Flash streaming: 16 KB through the data cache */
    uint32_t c0 = DOOM_IO_CYCLES_LO, sum = 0;
    const volatile uint32_t *wp = (const volatile uint32_t *)(DOOM_WAD_BASE + 16);
    for (int i = 0; i < 4096; i++) sum += wp[i];
    uint32_t c1 = DOOM_IO_CYCLES_LO;
    puts_("flash 16KB: sum ");
    puthex(sum);
    puts_(" cycles ");
    putdec(c1 - c0);
    puts_("\n");
    (void)DOOM_IO_HOST_MBOX;

    /* Uncached flash reads (bit 31 alias): single words with skips, going
     * backwards and jumping around, checked against the test WAD pattern
     * (byte i of the WAD = (i * 7 + (i >> 8)) & 0xFF; sim image only). */
    if (wlen == 65536) {
        static const int32_t offs[] = {0, 8, 12, 16, 28, 24, 20, 400, 404, 412, 4, 0,
                                       60000, 60004, 100, 104, 108, 116, 112, 65532};
        for (unsigned j = 0; j < sizeof offs / sizeof offs[0]; j++) {
            uint32_t i = offs[j];
            uint32_t got = *(const volatile uint32_t *)(0x80000000u + DOOM_WAD_BASE + 16 + i);
            uint32_t want = 0;
            for (int k = 3; k >= 0; k--) want = want << 8 | (((i + k) * 7 + ((i + k) >> 8)) & 0xFF);
            if (got != want) errors |= 16;
        }
        puts_(errors & 16 ? "flash random reads BAD\n" : "flash random reads ok\n");
    }

    volatile uint32_t a = 1234567, b = 89, c = 7;
    uint32_t r = a * b / c;
    if (r != 15696637u) errors |= 8;
    puts_(errors & 8 ? "muldiv BAD\n" : "muldiv ok\n");

    if (DOOM_IO_ID != 0x4D524744u) errors |= 32;
    uint32_t u0 = DOOM_IO_TIME_US;
    for (volatile int i = 0; i < 300; i++) ;
    if (DOOM_IO_TIME_US == u0) errors |= 64;
    DOOM_IO_FRAME = 42;
    puts_("ready\n");
    DOOM_IO_CPU_MBOX = 0x600D0000u | errors;

    for (;;) {
        uint32_t ev = DOOM_IO_KEY_EVENT;
        if ((ev & 0x1FF) == (0x100 | 'g') || (ev & 0x1FF) == (0x100 | 'h')) {
            DOOM_IO_CPU_MBOX = 0x4B000000u | (ev & 0x1FF);
            gate_test(fbw);
            continue;
        }
        if (!(ev & 0x80000000u)) continue;
        DOOM_IO_CPU_MBOX = 0x4B000000u | (ev & 0x1FF);
        if ((ev & 0x1FF) == (0x100 | 'a'))
            for (int y = 0; y < 16; y++)
                for (int x = 0; x < 16; x++) fbb[y * 320 + x] = 0xFF;
    }
}
