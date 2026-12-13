#ifndef _MRW_UNISTD_H
#define _MRW_UNISTD_H
#include <sys/types.h>
int access(const char *path, int mode);
int usleep(unsigned us);
#define F_OK 0
#define R_OK 4
#define W_OK 2
#endif
