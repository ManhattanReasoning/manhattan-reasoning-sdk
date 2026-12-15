#ifndef _MRW_ASSERT_H
#define _MRW_ASSERT_H
void __mrw_assert(const char *e, const char *f, int l);
#ifdef NDEBUG
#define assert(e) ((void)0)
#else
#define assert(e) ((e) ? (void)0 : __mrw_assert(#e, __FILE__, __LINE__))
#endif
#endif
