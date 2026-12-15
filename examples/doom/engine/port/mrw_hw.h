// mrw_hw.h: the hardware the Doom port runs on (Manhattan Reasoning cloud
// FPGA user design), and the only place that knows the addresses.
//
// CPU memory map (byte addresses):
//   0x00000000  boot ROM (BRAM), jumps to 0x20000000
//   0x10000000  RAM (BRAM): .data, .bss, zone heap, stack
//   0x20000000  SPI flash, execute/read in place (flash offset 0x100000 = CPU
//               0x20000000; program.bin at 0x20000000 (2 MB max), the map
//               pack at 0x20200000 = flash 0x300000 (2 MB max); the WAD image
//               at flash 0x500000 = CPU 0x20400000)
//   0x30000000  framebuffer: 320x200 bytes, RGB332 (rrrgggbb), row-major,
//               stride 320, shared with the SDK's mrw_vga_adapter
//   0x30100000  control registers, see MRW_REG_* below
//
// The host test harness (host/) and the instruction-set simulator (iss/)
// provide the same interface, so the engine code is identical everywhere.
//
// This file is part of the MRW Doom port (GPLv2, like doomgeneric).

#ifndef MRW_HW_H
#define MRW_HW_H

#include <stdint.h>

#define MRW_SCREEN_W   320
#define MRW_SCREEN_H   200

// Register block at 0x30100000 (word registers, byte offsets):
#define MRW_REG_ID        0x00  // R  0x4D524744 "MRGD" (optional; not relied on)
#define MRW_REG_TIME_US   0x04  // R  free-running microsecond counter (wraps at 2^32)
#define MRW_REG_KEY_EVENT 0x0C  // R  pops the key event FIFO: bit31 valid, bit8 pressed, 7..0 code
#define MRW_REG_KEYS0     0x10  // R  key_down[31:0]   (the SDK virtual keyboard,
#define MRW_REG_KEYS1     0x14  // R  key_down[63:32]   bit n = key code n held;
#define MRW_REG_KEYS2     0x18  // R  key_down[95:64]   same codes as the adapter's
#define MRW_REG_KEYS3     0x1C  // R  key_down[127:96]  KEYS registers)
#define MRW_REG_FRAME     0x20  // W  frame counter: written after each finished frame;
                                //    frame | 0x80000000 while the next one is drawn
#define MRW_REG_CONSOLE   0x24  // W  debug console: low byte = one character (may be a no-op)
#define MRW_REG_EXIT      0x28  // W  simulation only: stop with this exit code
#define MRW_REG_HOST_MBOX 0x3C  // R  word written by the host (doom_soc host 0x01C): frame gate requests
#define MRW_REG_CPU_MBOX  0x40  // W  word the host reads (doom_soc host 0x020): frame gate state

#define MRW_WAD_IMAGE_ADDR 0x20400000u   // "MRGWAD01" header, then the WAD
#define MRW_PACK_ADDR      0x20200000u   // flash 0x300000: map pack "MRGPAK01" (mrw_pack.h)

#ifdef MRW_HOST
// Host builds (native harness): implemented in host/host_main.c
uint32_t mrw_time_us(void);
void     mrw_keys(uint32_t k[4]);
void     mrw_frame_done(uint32_t n);
void     mrw_putc(int c);
void     mrw_exit(int code);
static inline uint32_t mrw_key_event(void) { return 0; }   // host: bitmap only
static inline uint32_t mrw_host_mbox(void) { return 0; }   // host: no frame gate
static inline void     mrw_cpu_mbox(uint32_t v) { (void)v; }
extern uint8_t *mrw_fb;
extern const uint8_t *mrw_wad_image;
#else
#define MRW_FB_ADDR   0x30000000u
#define MRW_REG_BASE  0xB0100000u  // uncached alias (doom_soc: the D-cache would serve 0x30100000 stale)
#define MRW_REG(off) (*(volatile uint32_t *)(MRW_REG_BASE + (off)))
#define mrw_fb ((uint8_t *)MRW_FB_ADDR)
#define mrw_wad_image ((const uint8_t *)MRW_WAD_IMAGE_ADDR)
static inline uint32_t mrw_time_us(void) { return MRW_REG(MRW_REG_TIME_US); }
static inline void mrw_keys(uint32_t k[4])
{
    k[0] = MRW_REG(MRW_REG_KEYS0); k[1] = MRW_REG(MRW_REG_KEYS1);
    k[2] = MRW_REG(MRW_REG_KEYS2); k[3] = MRW_REG(MRW_REG_KEYS3);
}
static inline void mrw_frame_done(uint32_t n) { MRW_REG(MRW_REG_FRAME) = n; }
static inline uint32_t mrw_key_event(void) { return MRW_REG(MRW_REG_KEY_EVENT); }
static inline uint32_t mrw_host_mbox(void) { return MRW_REG(MRW_REG_HOST_MBOX); }
static inline void mrw_cpu_mbox(uint32_t v) { MRW_REG(MRW_REG_CPU_MBOX) = v; }
static inline void mrw_putc(int c) { MRW_REG(MRW_REG_CONSOLE) = (uint8_t)c; }
static inline void mrw_exit(int code) { MRW_REG(MRW_REG_EXIT) = code; for (;;) {} }
#endif

#endif
