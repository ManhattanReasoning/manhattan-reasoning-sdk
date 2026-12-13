# Builds test.bin (XIP image for flash 0x100000 / CPU 0x20000000).
# Run inside the mrg-sandbox image (riscv64-unknown-elf-gcc).
CROSS ?= riscv64-unknown-elf-
CFLAGS = -march=rv32im -mabi=ilp32 -Os -ffreestanding -nostdlib -fno-builtin \
         -Wall -I. -ffunction-sections
all: test.bin test.lst
test.elf: crt0.S test.c link.ld
	$(CROSS)gcc $(CFLAGS) -T link.ld -Wl,--gc-sections -o $@ crt0.S test.c -lgcc
test.bin: test.elf
	$(CROSS)objcopy -O binary $< $@
test.lst: test.elf
	$(CROSS)objdump -d $< > $@
clean:
	rm -f test.elf test.bin test.lst
