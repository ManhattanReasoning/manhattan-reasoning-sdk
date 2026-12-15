/* bootrom.S: the boot ROM at CPU address 0: jump to the program in flash. */
    .text
    .globl _start
_start:
    li  t0, 0x20000000
    jr  t0
