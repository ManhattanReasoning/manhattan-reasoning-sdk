// mrw_pack.c: finding and checking the map pack (see mrw_pack.h).
// GPLv2 or later.
#include <stdio.h>
#include <string.h>

#include "doomtype.h"
#include "i_system.h"
#include "mrw_hw.h"
#include "mrw_pack.h"

#ifdef MRW_HOST
const uint8_t *mrw_pack;                         // set by the host harness
#else
const uint8_t *mrw_pack = (const uint8_t *)MRW_PACK_ADDR;
#endif

static const mrw_packhdr_t *hdr;

void MRW_PackInit(void)
{
    const mrw_packhdr_t *h = (const mrw_packhdr_t *)mrw_pack;
    uint32_t wad_crc = ((const uint32_t *)mrw_wad_image)[3];

    if (h == NULL || memcmp(h->magic, "MRGPAK01", 8) != 0)
        I_Error("MRW_PackInit: no map pack (MRGPAK01) at %p", (const void *)h);
    if (h->version != MRW_PACK_VERSION)
        I_Error("MRW_PackInit: map pack version %u, engine wants %u",
                (unsigned)h->version, MRW_PACK_VERSION);
    if (h->wad_crc32 != wad_crc)
        I_Error("MRW_PackInit: map pack built for WAD crc %08x, flash has %08x",
                (unsigned)h->wad_crc32, (unsigned)wad_crc);
    hdr = h;
    printf("MRW_PackInit: map pack at %p, %u bytes, %u maps\n", (const void *)h,
           (unsigned)h->length, (unsigned)h->nmaps);
}

const mrw_packmap_t *MRW_PackMap(const char *name)
{
    const mrw_packmapdir_t *d = MRW_PACKPTR(hdr->mapdir);
    uint32_t i;
    for (i = 0; i < hdr->nmaps; ++i)
        if (!strncasecmp(d[i].name, name, 8))
            return MRW_PACKPTR(d[i].offset);
    I_Error("MRW_PackMap: %s is not in the map pack", name);
    return NULL;
}

const char *MRW_PackArgs(void)
{
    const char *a = (const char *)mrw_pack + MRW_PACK_ARGS_OFF;
    if (memcmp(mrw_pack, "MRGPAK01", 8) != 0)
        return "";
    return a;
}
