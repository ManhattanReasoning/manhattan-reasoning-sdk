# Doom engine for the doom_soc CPU (RV32IM, VexRiscv): XIP from the session's
# flash image at CPU 0x20000000, the renderer's hottest functions copied to RAM.
# build_image.sh runs it in the mrg-sandbox image (riscv64-unknown-elf-gcc) in a
# tree of src/doom (doomgeneric + doomgeneric.patch), src/port and src/libc.
# GPLv2 or later, like the engine.
CROSS   ?= riscv64-unknown-elf-
CC      := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
SIZE    := $(CROSS)size
OUT     ?= out
RAM_SIZE   ?= 237568
STACK_SIZE ?= 3072
MRW_ARGS   ?=
EXTRA_DEFS ?= -DMRW_DIRECT_FB=1
DOOM_SRC := $(filter-out src/doom/m_config.c src/doom/s_sound.c src/doom/sounds.c src/doom/i_sound.c src/doom/p_saveg.c,$(wildcard src/doom/*.c))
PORT_SRC := src/port/i_video_mrw.c src/port/i_system_mrw.c src/port/w_wad_mrw.c src/port/mrw_main.c src/port/mrw_checks.c src/port/r_textures_mrw.c src/port/m_config_mrw.c src/port/s_sound_mrw.c src/port/r_viewtables_mrw.c src/port/mrw_pack.c src/port/p_saveg_mrw.c src/port/mrw_tables.c
DEFS    := -DMRW -DDOOMGENERIC_RESX=320 -DDOOMGENERIC_RESY=200 '-DMRW_ARGS="$(MRW_ARGS)"' $(EXTRA_DEFS)
ARCH    := -march=rv32im -mabi=ilp32
OPT     ?= -O2
CFLAGS  := $(ARCH) $(OPT) -g -MMD -MP -std=gnu99 -ffreestanding -fno-common -ffunction-sections -fdata-sections \
           -w -Isrc/libc/include -Isrc/doom -Isrc/port $(DEFS)
ENGINE_CFLAGS := $(CFLAGS) -include src/port/mrw_compat.h
LDFLAGS := $(ARCH) -nostdlib -nostartfiles -Wl,--gc-sections -Wl,-T,src/port/link.ld \
           -Wl,--defsym,RAM_SIZE=$(RAM_SIZE) -Wl,--defsym,STACK_SIZE=$(STACK_SIZE) -Wl,-Map,$(OUT)/doom.map
OBJS := $(patsubst src/%.c,$(OUT)/%.o,$(DOOM_SRC) $(PORT_SRC)) \
        $(OUT)/port/mrw_start.o $(OUT)/libc/libc.o $(OUT)/port/crt0.o

all: $(OUT)/program.bin $(OUT)/bootrom.bin

$(OUT)/doom/%.o: src/doom/%.c
	@mkdir -p $(dir $@)
	$(CC) $(ENGINE_CFLAGS) -c $< -o $@
$(OUT)/port/%.o: src/port/%.c
	@mkdir -p $(dir $@)
	$(CC) $(ENGINE_CFLAGS) -c $< -o $@
$(OUT)/libc/%.o: src/libc/%.c
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -c $< -o $@
$(OUT)/port/crt0.o: src/port/crt0.S
	@mkdir -p $(dir $@)
	$(CC) $(ARCH) -c $< -o $@

$(OUT)/program.bin: $(OUT)/doom.elf
	$(OBJCOPY) -O binary -j .text -j .rodata -j .data $< $@
	@ls -l $@

$(OUT)/bootrom.bin: src/port/bootrom.S
	$(CC) $(ARCH) -nostdlib -Wl,-Ttext=0 $< -o $(OUT)/bootrom.elf
	$(OBJCOPY) -O binary $(OUT)/bootrom.elf $@

# Hot code in RAM: the renderer's hottest functions (by flash instruction-miss
# cycles in a cache model) and libgcc's __divdi3 get .ramtext sections, which
# link.ld places in .data (copied to RAM by crt0).
HOT ?= R_StoreWallRange R_RenderSegLoop R_GetColumn R_AddLine FixedDiv FixedMul R_Subsector R_CheckPlane \
       R_CheckBBox R_MapPlane R_PointToDist R_RenderBSPNode R_FindPlane R_PointToAngle R_ProjectSprite R_DrawColumn \
       R_SegBackSector R_VPAllocColumn R_DrawSpan R_PointOnSide R_ScaleFromGlobalAngle R_ClipPassWallSegment \
       R_ClipSolidWallSegment R_DrawMaskedColumn memcpy memset P_CrossSubsector P_CrossBSPNode R_MakeSpans \
       W_CacheLumpNum SlopeDiv
RENAMES := $(foreach f,$(HOT),--rename-section .text.$(f)=.ramtext.$(f))
LIBGCC := $(shell $(CC) $(ARCH) -print-libgcc-file-name)

$(OUT)/divdi3_ram.o:
	@mkdir -p $(OUT)
	cd $(OUT) && $(CROSS)ar x $(LIBGCC) _divdi3.o && \
	  $(OBJCOPY) --rename-section .text=.ramtext.__divdi3 _divdi3.o divdi3_ram.o && rm _divdi3.o

$(OUT)/ramtext.stamp: $(OBJS)
	for o in $(OBJS); do $(OBJCOPY) $(RENAMES) $$o; done
	touch $@

$(OUT)/doom.elf: $(OBJS) $(OUT)/ramtext.stamp $(OUT)/divdi3_ram.o src/port/link.ld
	$(CC) $(LDFLAGS) $(OBJS) $(OUT)/divdi3_ram.o -lgcc -o $@
	$(SIZE) -A $@ | grep -E "^\.(text|rodata|data|bss)|Total"

clean:
	rm -rf $(OUT)
-include $(OBJS:.o=.d)
