// m_config_mrw.c: no configuration files on the board. Every setting keeps
// its compiled-in default (the variables' initial values), which is what
// vanilla uses when no config file exists. Replaces m_config.c and saves
// its ~5 KB variable table. GPLv2 or later.

#include <stddef.h>
#include <string.h>
#include "doomtype.h"
#include "m_config.h"

char *configdir = "";

void M_LoadDefaults(void) {}
void M_SaveDefaults(void) {}
void M_SaveDefaultsAlternate(char *main, char *extra) { (void)main; (void)extra; }
void M_SetConfigDir(char *dir) { (void)dir; }
void M_BindVariable(char *name, void *variable) { (void)name; (void)variable; }
boolean M_SetVariable(char *name, char *value) { (void)name; (void)value; return false; }
int M_GetIntVariable(char *name) { (void)name; return 0; }
const char *M_GetStrVariable(char *name) { (void)name; return NULL; }
float M_GetFloatVariable(char *name) { (void)name; return 0; }
void M_SetConfigFilenames(char *main_config, char *extra_config) { (void)main_config; (void)extra_config; }
char *M_GetSaveGameDir(char *iwadname) { (void)iwadname; return ""; }
