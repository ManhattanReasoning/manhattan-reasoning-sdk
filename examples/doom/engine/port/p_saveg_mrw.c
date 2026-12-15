// p_saveg_mrw.c: save games for the MRW Doom port. The board has no storage
// (fopen always fails, so G_DoSaveGame/G_DoLoadGame stop before archiving);
// these replace p_saveg.c so the shrunken RAM structures need no
// serialisation code. GPLv2 or later.
#include <stdio.h>
#include "doomtype.h"
#include "i_system.h"
#include "p_saveg.h"

FILE *save_stream;
boolean savegame_error;

char *P_TempSaveGameFile(void) { return "temp.dsg"; }
char *P_SaveGameFile(int slot) { static char n[16]; snprintf(n, sizeof(n), "doomsav%d.dsg", slot); return n; }
boolean P_ReadSaveGameHeader(void) { return false; }
void P_WriteSaveGameHeader(char *description) { (void)description; savegame_error = true; }
boolean P_ReadSaveGameEOF(void) { return false; }
void P_WriteSaveGameEOF(void) { savegame_error = true; }
static void nosave(void) { I_Error("save games are not supported on this board"); }
void P_ArchivePlayers(void) { nosave(); }
void P_UnArchivePlayers(void) { nosave(); }
void P_ArchiveWorld(void) { nosave(); }
void P_UnArchiveWorld(void) { nosave(); }
void P_ArchiveThinkers(void) { nosave(); }
void P_UnArchiveThinkers(void) { nosave(); }
void P_ArchiveSpecials(void) { nosave(); }
void P_UnArchiveSpecials(void) { nosave(); }
