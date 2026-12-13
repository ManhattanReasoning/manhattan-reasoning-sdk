// libc.c: the small freestanding C library the MRW Doom port needs on the
// board (the toolchain image ships no RV32 libc). Strings, ctype, a compact
// printf family, a minimal sscanf, strtol & co, and stubbed files (no
// filesystem: fopen fails, so Doom runs on defaults and cannot save).
// Console output goes to the CONSOLE register (mrw_putc).
//
// Written for this port; GPLv2 or later like the rest of it.

#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "mrw_hw.h"

int errno;

// ---- memory and strings ------------------------------------------------------

void *memcpy(void *d, const void *s, size_t n)
{
    uint8_t *dp = d;
    const uint8_t *sp = s;
    if ((((uintptr_t)dp | (uintptr_t)sp) & 3) == 0)
    {
        uint32_t *dw = (uint32_t *)dp;
        const uint32_t *sw = (const uint32_t *)sp;
        while (n >= 16)
        {
            uint32_t a = sw[0], b = sw[1], c = sw[2], e = sw[3];
            dw[0] = a; dw[1] = b; dw[2] = c; dw[3] = e;
            dw += 4; sw += 4; n -= 16;
        }
        while (n >= 4) { *dw++ = *sw++; n -= 4; }
        dp = (uint8_t *)dw;
        sp = (const uint8_t *)sw;
    }
    while (n--)
        *dp++ = *sp++;
    return d;
}

void *memmove(void *d, const void *s, size_t n)
{
    uint8_t *dp = d;
    const uint8_t *sp = s;
    if (dp == sp || n == 0)
        return d;
    if (dp < sp || dp >= sp + n)
        return memcpy(d, s, n);
    dp += n; sp += n;
    while (n--)
        *--dp = *--sp;
    return d;
}

void *memset(void *d, int c, size_t n)
{
    uint8_t *dp = d;
    uint32_t w = (uint8_t)c;
    w |= w << 8; w |= w << 16;
    while (n && ((uintptr_t)dp & 3)) { *dp++ = (uint8_t)c; --n; }
    while (n >= 16)
    {
        uint32_t *dw = (uint32_t *)dp;
        dw[0] = w; dw[1] = w; dw[2] = w; dw[3] = w;
        dp += 16; n -= 16;
    }
    while (n >= 4) { *(uint32_t *)dp = w; dp += 4; n -= 4; }
    while (n--)
        *dp++ = (uint8_t)c;
    return d;
}

int memcmp(const void *a, const void *b, size_t n)
{
    const uint8_t *x = a, *y = b;
    for (; n; --n, ++x, ++y)
        if (*x != *y)
            return *x - *y;
    return 0;
}

void *memchr(const void *s, int c, size_t n)
{
    const uint8_t *p = s;
    for (; n; --n, ++p)
        if (*p == (uint8_t)c)
            return (void *)p;
    return NULL;
}

size_t strlen(const char *s) { const char *p = s; while (*p) ++p; return p - s; }
char *strcpy(char *d, const char *s) { char *r = d; while ((*d++ = *s++)) {} return r; }
char *strncpy(char *d, const char *s, size_t n)
{
    char *r = d;
    while (n && *s) { *d++ = *s++; --n; }
    while (n--) *d++ = 0;
    return r;
}
char *strcat(char *d, const char *s) { strcpy(d + strlen(d), s); return d; }
char *strncat(char *d, const char *s, size_t n)
{
    char *e = d + strlen(d);
    while (n-- && *s) *e++ = *s++;
    *e = 0;
    return d;
}
int strcmp(const char *a, const char *b)
{
    while (*a && *a == *b) { ++a; ++b; }
    return (uint8_t)*a - (uint8_t)*b;
}
int strncmp(const char *a, const char *b, size_t n)
{
    for (; n; --n, ++a, ++b)
    {
        if (*a != *b) return (uint8_t)*a - (uint8_t)*b;
        if (!*a) return 0;
    }
    return 0;
}
int strcasecmp(const char *a, const char *b)
{
    int x, y;
    do { x = toupper((uint8_t)*a++); y = toupper((uint8_t)*b++); } while (x && x == y);
    return x - y;
}
int strncasecmp(const char *a, const char *b, size_t n)
{
    int x = 0, y = 0;
    while (n--)
    {
        x = toupper((uint8_t)*a++); y = toupper((uint8_t)*b++);
        if (x != y || !x) break;
    }
    return x - y;
}
char *strchr(const char *s, int c)
{
    for (;; ++s)
    {
        if (*s == (char)c) return (char *)s;
        if (!*s) return NULL;
    }
}
char *strrchr(const char *s, int c)
{
    const char *r = NULL;
    for (;; ++s)
    {
        if (*s == (char)c) r = s;
        if (!*s) return (char *)r;
    }
}
char *strstr(const char *h, const char *n)
{
    size_t l = strlen(n);
    if (!l) return (char *)h;
    for (; *h; ++h)
        if (*h == *n && !strncmp(h, n, l))
            return (char *)h;
    return NULL;
}
char *strerror(int e) { (void)e; return "error"; }

// ---- numbers -------------------------------------------------------------------

unsigned long strtoul(const char *s, char **end, int base)
{
    unsigned long v = 0;
    while (isspace((uint8_t)*s)) ++s;
    if (*s == '+') ++s;
    if ((base == 0 || base == 16) && s[0] == '0' && (s[1] | 32) == 'x') { s += 2; base = 16; }
    else if (base == 0 && s[0] == '0') base = 8;
    else if (base == 0) base = 10;
    for (;; ++s)
    {
        int d;
        if (isdigit((uint8_t)*s)) d = *s - '0';
        else if (isalpha((uint8_t)*s)) d = (*s | 32) - 'a' + 10;
        else break;
        if (d >= base) break;
        v = v * base + d;
    }
    if (end) *end = (char *)s;
    return v;
}
long strtol(const char *s, char **end, int base)
{
    int neg = 0;
    while (isspace((uint8_t)*s)) ++s;
    if (*s == '-') { neg = 1; ++s; }
    else if (*s == '+') ++s;
    long v = (long)strtoul(s, end, base);
    return neg ? -v : v;
}
int atoi(const char *s) { return (int)strtol(s, NULL, 10); }
long atol(const char *s) { return strtol(s, NULL, 10); }
double atof(const char *s)
{
    double v = 0, f = 0.1;
    int neg = 0;
    while (isspace((uint8_t)*s)) ++s;
    if (*s == '-') { neg = 1; ++s; }
    while (isdigit((uint8_t)*s)) v = v * 10 + (*s++ - '0');
    if (*s == '.')
        for (++s; isdigit((uint8_t)*s); f /= 10) v += (*s++ - '0') * f;
    return neg ? -v : v;
}
int abs(int x) { return x < 0 ? -x : x; }
long labs(long x) { return x < 0 ? -x : x; }

static unsigned long rand_state = 1;
int rand(void) { rand_state = rand_state * 1103515245 + 12345; return (rand_state >> 16) & RAND_MAX; }
void srand(unsigned s) { rand_state = s; }

void qsort(void *base, size_t n, size_t sz, int (*cmp)(const void *, const void *))
{
    // insertion sort: only used on tiny arrays, if at all
    uint8_t *b = base, tmp[64];
    size_t i, j;
    if (sz > sizeof(tmp)) return;
    for (i = 1; i < n; ++i)
        for (j = i; j > 0 && cmp(b + (j - 1) * sz, b + j * sz) > 0; --j)
        {
            memcpy(tmp, b + j * sz, sz);
            memcpy(b + j * sz, b + (j - 1) * sz, sz);
            memcpy(b + (j - 1) * sz, tmp, sz);
        }
}

double floor(double x) { long i = (long)x; return (double)(i > x ? i - 1 : i); }

// ---- formatted output ------------------------------------------------------------

typedef struct { char *buf; size_t pos, cap; int console; } out_t;

static void out_c(out_t *o, char c)
{
    if (o->console)
        mrw_putc(c);
    else if (o->pos + 1 < o->cap)
        o->buf[o->pos] = c;
    o->pos++;
}

static void out_pad(out_t *o, char c, int n) { while (n-- > 0) out_c(o, c); }

static int fmt_core(out_t *o, const char *fmt, va_list ap)
{
    for (; *fmt; ++fmt)
    {
        char tmp[24], *s;
        int left = 0, zero = 0, plus = 0, space = 0, alt = 0, width = 0, prec = -1, lng = 0, len, neg = 0;
        unsigned long long u;
        int base = 10, upper = 0;

        if (*fmt != '%') { out_c(o, *fmt); continue; }
        ++fmt;
        for (;; ++fmt)
        {
            if (*fmt == '-') left = 1;
            else if (*fmt == '0') zero = 1;
            else if (*fmt == '+') plus = 1;
            else if (*fmt == ' ') space = 1;
            else if (*fmt == '#') alt = 1;
            else break;
        }
        if (*fmt == '*') { width = va_arg(ap, int); if (width < 0) { left = 1; width = -width; } ++fmt; }
        else while (isdigit((uint8_t)*fmt)) width = width * 10 + (*fmt++ - '0');
        if (*fmt == '.')
        {
            ++fmt; prec = 0;
            if (*fmt == '*') { prec = va_arg(ap, int); ++fmt; }
            else while (isdigit((uint8_t)*fmt)) prec = prec * 10 + (*fmt++ - '0');
        }
        while (*fmt == 'l' || *fmt == 'h' || *fmt == 'z' || *fmt == 't' || *fmt == 'j')
        {
            if (*fmt == 'l') ++lng;
            ++fmt;
        }
        switch (*fmt)
        {
        case 'c':
            out_pad(o, ' ', left ? 0 : width - 1);
            out_c(o, (char)va_arg(ap, int));
            out_pad(o, ' ', left ? width - 1 : 0);
            continue;
        case 's':
            s = va_arg(ap, char *);
            if (!s) s = "(null)";
            len = strlen(s);
            if (prec >= 0 && len > prec) len = prec;
            out_pad(o, ' ', left ? 0 : width - len);
            for (int i = 0; i < len; ++i) out_c(o, s[i]);
            out_pad(o, ' ', left ? width - len : 0);
            continue;
        case '%':
            out_c(o, '%');
            continue;
        case 'f': case 'g': case 'e':
        {
            double d = va_arg(ap, double);
            long ip;
            int fd = prec < 0 ? 6 : prec;
            if (d < 0) { out_c(o, '-'); d = -d; }
            ip = (long)d;
            d -= ip;
            u = ip;
            s = tmp + sizeof(tmp);
            *--s = 0;
            do { *--s = '0' + u % 10; u /= 10; } while (u);
            while (*s) out_c(o, *s++);
            if (fd) out_c(o, '.');
            while (fd--) { d *= 10; ip = (long)d; out_c(o, '0' + ip); d -= ip; }
            continue;
        }
        case 'd': case 'i':
        {
            long long v = lng >= 2 ? va_arg(ap, long long) : lng ? va_arg(ap, long) : va_arg(ap, int);
            if (v < 0) { neg = 1; u = -(unsigned long long)v; } else u = v;
            break;
        }
        case 'p':
            u = (uintptr_t)va_arg(ap, void *); base = 16; alt = 1;
            break;
        case 'X': upper = 1; /* fall through */
        case 'x': base = 16; goto unsig;
        case 'o': base = 8; goto unsig;
        case 'u':
        unsig:
            u = lng >= 2 ? va_arg(ap, unsigned long long) : lng ? va_arg(ap, unsigned long) : va_arg(ap, unsigned int);
            break;
        default:
            out_c(o, '%');
            if (*fmt) out_c(o, *fmt); else --fmt;
            continue;
        }
        // integer output
        s = tmp + sizeof(tmp);
        *--s = 0;
        len = 0;
        if (u == 0 && prec != 0) { *--s = '0'; len = 1; }
        while (u) { int dgt = u % base; *--s = dgt < 10 ? '0' + dgt : (upper ? 'A' : 'a') + dgt - 10; u /= base; ++len; }
        {
            int zeros = prec > len ? prec - len : 0;
            const char *pfx = neg ? "-" : plus ? "+" : space ? " " : "";
            const char *pfx2 = (alt && base == 16) ? (upper ? "0X" : "0x") : "";
            int tot = len + zeros + strlen(pfx) + strlen(pfx2);
            if (zero && !left && prec < 0) { zeros += width - tot; tot = width; }
            if (!left) out_pad(o, ' ', width - tot);
            while (*pfx) out_c(o, *pfx++);
            while (*pfx2) out_c(o, *pfx2++);
            out_pad(o, '0', zeros);
            while (*s) out_c(o, *s++);
            if (left) out_pad(o, ' ', width - tot);
        }
    }
    if (!o->console && o->cap)
        o->buf[o->pos < o->cap ? o->pos : o->cap - 1] = 0;
    return (int)o->pos;
}

int vsnprintf(char *buf, size_t n, const char *fmt, va_list ap)
{
    out_t o = { buf, 0, n, 0 };
    return fmt_core(&o, fmt, ap);
}
int vsprintf(char *buf, const char *fmt, va_list ap) { return vsnprintf(buf, (size_t)-1 >> 1, fmt, ap); }
int snprintf(char *buf, size_t n, const char *fmt, ...)
{
    va_list ap; int r;
    va_start(ap, fmt); r = vsnprintf(buf, n, fmt, ap); va_end(ap);
    return r;
}
int sprintf(char *buf, const char *fmt, ...)
{
    va_list ap; int r;
    va_start(ap, fmt); r = vsprintf(buf, fmt, ap); va_end(ap);
    return r;
}
int vprintf(const char *fmt, va_list ap)
{
    out_t o = { NULL, 0, 0, 1 };
    return fmt_core(&o, fmt, ap);
}
int printf(const char *fmt, ...)
{
    va_list ap; int r;
    va_start(ap, fmt); r = vprintf(fmt, ap); va_end(ap);
    return r;
}

struct _mrw_file { int dummy; };
static struct _mrw_file f_in, f_out, f_err;
FILE *stdin = &f_in, *stdout = &f_out, *stderr = &f_err;

int vfprintf(FILE *f, const char *fmt, va_list ap)
{
    if (f == stdout || f == stderr) return vprintf(fmt, ap);
    return -1;
}
int fprintf(FILE *f, const char *fmt, ...)
{
    va_list ap; int r;
    va_start(ap, fmt); r = vfprintf(f, fmt, ap); va_end(ap);
    return r;
}
int putchar(int c) { mrw_putc(c); return c; }
int puts(const char *s) { while (*s) mrw_putc(*s++); mrw_putc('\n'); return 0; }
int fputc(int c, FILE *f) { if (f == stdout || f == stderr) mrw_putc(c); return c; }
int fputs(const char *s, FILE *f) { while (*s) fputc(*s++, f); return 0; }

// ---- minimal sscanf: literals, whitespace, %d %i %u %x %o %s ---------------------

int sscanf(const char *str, const char *fmt, ...)
{
    va_list ap;
    int n = 0;
    va_start(ap, fmt);
    while (*fmt)
    {
        if (isspace((uint8_t)*fmt)) { while (isspace((uint8_t)*str)) ++str; ++fmt; continue; }
        if (*fmt != '%') { if (*str != *fmt) break; ++str; ++fmt; continue; }
        ++fmt;
        {
            char *end;
            int base;
            switch (*fmt++)
            {
            case 'd': base = 10; goto num;
            case 'u': base = 10; goto num;
            case 'i': base = 0; goto num;
            case 'x': base = 16; goto num;
            case 'o': base = 8;
            num:
                while (isspace((uint8_t)*str)) ++str;
                {
                    long v = strtol(str, &end, base);
                    if (end == str) goto done;
                    *va_arg(ap, int *) = (int)v;
                    str = end; ++n;
                }
                break;
            case 's':
            {
                char *d = va_arg(ap, char *);
                while (isspace((uint8_t)*str)) ++str;
                if (!*str) goto done;
                while (*str && !isspace((uint8_t)*str)) *d++ = *str++;
                *d = 0; ++n;
                break;
            }
            default:
                goto done;
            }
        }
    }
done:
    va_end(ap);
    return n;
}

// ---- no filesystem ---------------------------------------------------------------

FILE *fopen(const char *path, const char *mode) { (void)path; (void)mode; errno = ENOENT; return NULL; }
int fclose(FILE *f) { (void)f; return 0; }
size_t fread(void *p, size_t sz, size_t n, FILE *f) { (void)p; (void)sz; (void)n; (void)f; return 0; }
size_t fwrite(const void *p, size_t sz, size_t n, FILE *f) { (void)p; (void)sz; (void)f; return n; }
int fseek(FILE *f, long off, int whence) { (void)f; (void)off; (void)whence; return -1; }
long ftell(FILE *f) { (void)f; return -1; }
int fflush(FILE *f) { (void)f; return 0; }
int feof(FILE *f) { (void)f; return 1; }
int ferror(FILE *f) { (void)f; return 0; }
char *fgets(char *s, int n, FILE *f) { (void)s; (void)n; (void)f; return NULL; }
int fgetc(FILE *f) { (void)f; return EOF; }
int remove(const char *path) { (void)path; return -1; }
int rename(const char *a, const char *b) { (void)a; (void)b; return -1; }
int stat(const char *path, struct stat *st) { (void)path; (void)st; return -1; }
int mkdir(const char *path, mode_t mode) { (void)path; (void)mode; return -1; }
int access(const char *path, int mode) { (void)path; (void)mode; return -1; }
int usleep(unsigned us) { (void)us; return 0; }
char *getenv(const char *name) { (void)name; return NULL; }
int system(const char *cmd) { (void)cmd; return -1; }

void exit(int code) { mrw_exit(code); for (;;) {} }
void abort(void) { mrw_exit(134); for (;;) {} }
void __mrw_assert(const char *e, const char *f, int l)
{
    printf("assert %s at %s:%d\n", e, f, l);
    abort();
}
