#ifndef TC_STORAGE_SETTLE_H
#define TC_STORAGE_SETTLE_H
#include "mast.h"

/* Host tests shorten these; tests/native/unit/test_storage_settle.c pins the
 * device values. */
#ifndef TC_STORAGE_SETTLE_MS
#define TC_STORAGE_SETTLE_MS 5000
#endif
#ifndef TC_STORAGE_RETRY_MS
#define TC_STORAGE_RETRY_MS 5000
#endif
struct tc_storage_settle {
    struct tc_inventory stable, candidate;
    int initialized, pending;
    long long confirm_at;
};
/* Feed only successful MaSt parses. An unavailable read is not an empty NAS.
 * Returns 1 on first inventory or a confirmed topology change. */
int tc_storage_observe(struct tc_storage_settle *, const struct tc_inventory *, long long now);
/* The longest wait before a disk that could not return a file is read again. */
#ifndef TC_UNREADABLE_MAX_MS
#define TC_UNREADABLE_MAX_MS 86400000LL
#endif
/* What the next try waits for. */
enum tc_retry {
    TC_RETRY_NONE,       /* nothing: the wait starts over */
    TC_RETRY_FAILED,     /* 1x, 3x, then 12x TC_STORAGE_RETRY_MS each time */
    TC_RETRY_UNREADABLE  /* a disk that could not return a file, or not in time:
                            1x, 3x and 12x as well, then each wait doubles, up
                            to TC_UNREADABLE_MAX_MS. Every try reads a failing
                            disk while its files wait to be copied off, and one
                            that recovers is still found. */
};
/* at: no try before it (0 for none); failures: how far the wait has grown;
 * unreadable: the last wait at or past 12x for TC_RETRY_UNREADABLE, which the
 * next one doubles (0 before that). */
struct tc_storage_retry { long long at; unsigned failures; long long unreadable; };
void tc_storage_retry_finish(struct tc_storage_retry *, long long now, enum tc_retry);
#endif
