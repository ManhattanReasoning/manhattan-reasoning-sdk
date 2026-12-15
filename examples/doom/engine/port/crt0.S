/* crt0.S: start-up for the MRW Doom port. The image executes in place from
 * flash at 0x20000000 (flash offset 0x100000); the boot ROM at 0 jumps here.
 * Copies .data (and .ramtext, hot code kept in RAM) from flash, clears .bss,
 * paints the stack (for the high-water measurement), and calls mrw_start().
 * GPLv2 or later. */
    .section .text.start, "ax"
    .globl _start
_start:
    .option push
    .option norelax
    la   gp, __global_pointer$
    .option pop
    la   sp, _stack_top
    /* copy .data (+ .ramtext) from flash */
    la   a0, _data_lma
    la   a1, _data_start
    la   a2, _data_end
1:  bgeu a1, a2, 2f
    lw   t0, 0(a0)
    sw   t0, 0(a1)
    addi a0, a0, 4
    addi a1, a1, 4
    j    1b
2:  /* clear .bss */
    la   a1, _bss_start
    la   a2, _bss_end
3:  bgeu a1, a2, 4f
    sw   zero, 0(a1)
    addi a1, a1, 4
    j    3b
4:  /* paint the stack region with 0x5AFE5AFE (stack high-water measurement) */
    la   a1, _stack_bottom
    la   a2, _stack_top
    li   t0, 0x5AFE5AFE
5:  bgeu a1, a2, 6f
    sw   t0, 0(a1)
    addi a1, a1, 4
    j    5b
6:  call mrw_start
7:  j    7b
