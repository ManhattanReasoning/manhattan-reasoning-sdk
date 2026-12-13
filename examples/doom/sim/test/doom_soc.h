/* doom_soc.h: the CPU-side memory map of the doom_soc user design.
 *
 * The VexRiscv data cache treats addresses with bit 31 set as uncached I/O.
 * Registers must be read through the UNCACHED alias (DOOM_IO_BASE below);
 * reading 0x30100000 directly would return stale cached values.
 */
#ifndef DOOM_SOC_H
#define DOOM_SOC_H

#include <stdint.h>

#define DOOM_ROM_BASE    0x00000000u
#define DOOM_RAM_BASE    0x10000000u   /* RAM_BYTES long (DOOM_IO_RAM_BYTES) */
#define DOOM_FLASH_BASE  0x20000000u   /* = flash byte 0x100000 (the session image), read only */
#define DOOM_WAD_BASE    0x20400000u   /* = flash byte 0x500000: "MRGWAD01", len, crc, WAD */
#define DOOM_FB_BASE     0x30000000u   /* 320x200 bytes, cached (write-through) */
#define DOOM_FB_UNCACHED 0xB0000000u
#define DOOM_IO_BASE     0xB0100000u   /* uncached alias of 0x30100000 */

#define DOOM_FB_WIDTH  320
#define DOOM_FB_HEIGHT 200

#define DOOM_REG(off) (*(volatile uint32_t *)(DOOM_IO_BASE + (off)))

/* Offsets 0x00-0x28 are the engine stream's src/port/mrw_hw.h layout. */
#define DOOM_IO_ID          DOOM_REG(0x000) /* R  0x4D524744 "MRGD" */
#define DOOM_IO_TIME_US     DOOM_REG(0x004) /* R  microseconds since design reset (wraps) */
#define DOOM_IO_TIME_MS     DOOM_REG(0x008) /* R  milliseconds since design reset */
#define DOOM_IO_KEY_EVENT   DOOM_REG(0x00C) /* R  pops: bit31 valid, bit8 pressed, 7..0 code */
#define DOOM_IO_KEYS(n)     DOOM_REG(0x010 + 4 * (n)) /* R key_down[32n+31:32n], n=0..3 */
#define DOOM_IO_FRAME       DOOM_REG(0x020) /* RW frame counter (host reads it at 0x04C) */
#define DOOM_IO_CONSOLE     DOOM_REG(0x024) /* W  byte to the host console; R free bytes */
#define DOOM_IO_EXIT        DOOM_REG(0x028) /* W  exit code (latched, bit 31 set; host 0x050) */
#define DOOM_IO_CYCLES_LO   DOOM_REG(0x02C) /* R  clk cycles; reading LO latches HI */
#define DOOM_IO_CYCLES_HI   DOOM_REG(0x030) /* R  the HI word latched by the last LO read */
#define DOOM_IO_USEC_DIV    DOOM_REG(0x034) /* R  clk cycles per microsecond (host sets it) */
#define DOOM_IO_HOST_MBOX   DOOM_REG(0x03C) /* R  word written by the host (host 0x01C) */
#define DOOM_IO_CPU_MBOX    DOOM_REG(0x040) /* RW word the host reads (host 0x020) */
#define DOOM_IO_FLASH_INFO  DOOM_REG(0x048) /* R  [9:8] flash engine mode 1 single, 2 quad; [7:0] flash status */
#define DOOM_IO_CLK_HZ      DOOM_REG(0x04C) /* R  build-time clock (may differ if re-clocked) */
#define DOOM_IO_RAM_BYTES   DOOM_REG(0x050) /* R  RAM size */

/* Key codes (from the SDK viewer): printable ASCII, letters lower case,
 * Enter 0x0D, Escape 0x1B, Backspace 0x08, Tab 0x09,
 * Up 0x11, Down 0x12, Left 0x13, Right 0x14. */
#define DOOM_KEY_UP    0x11
#define DOOM_KEY_DOWN  0x12
#define DOOM_KEY_LEFT  0x13
#define DOOM_KEY_RIGHT 0x14

#endif
