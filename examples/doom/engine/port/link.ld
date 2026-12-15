/* link.ld: MRW Doom port. Code + read-only data execute in place from the
 * flash window (CPU 0x20000000 = flash offset 0x100000, 4 MB max); data,
 * bss, the zone heap and the stack live in BRAM at 0x10000000. */
OUTPUT_ARCH(riscv)
ENTRY(_start)

/* RAM_SIZE and STACK_SIZE come from --defsym (Makefile.rv) */

MEMORY
{
    FLASH (rx)  : ORIGIN = 0x20000000, LENGTH = 2M   /* the map pack follows at 0x20200000 */
    RAM   (rwx) : ORIGIN = 0x10000000, LENGTH = 1M
}

SECTIONS
{
    .text : ALIGN(4)
    {
        KEEP(*(.text.start))
        *(.text .text.*)
    } > FLASH

    .rodata : ALIGN(4)
    {
        *(.rodata .rodata.*)
        *(.srodata .srodata.*)
        . = ALIGN(4);
    } > FLASH

    .data : ALIGN(4)
    {
        _data_start = .;
        *(.ramtext .ramtext.*)
        *(.data .data.*)
        . = ALIGN(8);
        __global_pointer$ = . + 0x800;
        *(.sdata .sdata.*)
        . = ALIGN(4);
        _data_end = .;
    } > RAM AT > FLASH
    _data_lma = LOADADDR(.data);

    .bss (NOLOAD) : ALIGN(4)
    {
        _bss_start = .;
        *(.sbss .sbss.*)
        *(.bss .bss.*)
        *(COMMON)
        . = ALIGN(16);
        _bss_end = .;
    } > RAM

    _heap_start   = _bss_end;
    _stack_top    = ORIGIN(RAM) + RAM_SIZE;
    _stack_bottom = _stack_top - STACK_SIZE;
    _heap_end     = _stack_bottom;
    _flash_image_end = _data_lma + (_data_end - _data_start);

    ASSERT(_heap_end > _heap_start + 4096, "RAM_SIZE too small: no room for the zone heap")
    ASSERT(_flash_image_end <= 0x20200000, "program image exceeds its 2 MB flash slot (map pack at 0x20200000)")

    /DISCARD/ : { *(.comment) *(.note*) *(.riscv.attributes) }
}
