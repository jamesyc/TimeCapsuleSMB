#include "storage_schedule.h"
#include <string.h>

void tc_storage_schedule_init(struct tc_storage_schedule *s) {
    memset(s, 0, sizeof(*s));
    /* The first inventory starts the first full pass. */
    s->dirty = 1;
    s->absent_since = -1;
    s->listed = s->serving_listed = -1;
}

void tc_storage_listed(struct tc_storage_schedule *s, long long started) {
    s->listed = started;
}

void tc_storage_invalidate(struct tc_storage_schedule *s, long long now) {
    s->generation++;
    s->dirty = 1;
    s->at = now;
    memset(&s->retry, 0, sizeof(s->retry));
}

void tc_storage_reload(struct tc_storage_schedule *s, long long now, int pending) {
    if (pending || s->dirty) {
        s->retry.at = now;
        s->at = now;
    }
}

void tc_storage_hold(struct tc_storage_schedule *s, long long until) {
    s->at = until;
}

/* Whether a recheck, once its time comes, has a list that may confirm it. */
static int recheck_ready(const struct tc_storage_schedule *s) {
    return s->recheck_at && s->listed >= s->absent_since;
}

void tc_storage_tick(struct tc_storage_schedule *s, long long now, int running) {
    if (recheck_ready(s) && now >= s->recheck_at && !running) {
        s->recheck_at = 0;
        s->dirty = 1;
        /* A disk still settling, or a pass that could not start, holds it. */
        if (s->at < now)
            s->at = now;
    }
}

static long long earliest(long long a, long long b) {
    return a < 0 ? b : b < 0 || a < b ? a : b;
}

long long tc_storage_due(const struct tc_storage_schedule *s, int pending) {
    long long due = -1;
    if (s->dirty)
        due = s->at;
    else if (pending)
        due = s->retry.at > s->at ? s->retry.at : s->at;
    return recheck_ready(s) ? earliest(due, s->recheck_at) : due;
}

int tc_storage_started(struct tc_storage_schedule *s) {
    s->serving = s->generation;
    s->serving_listed = s->listed;
    s->full = s->dirty;
    return s->full;
}

int tc_storage_current(const struct tc_storage_schedule *s) {
    return s->serving == s->generation;
}

enum tc_storage_outcome tc_storage_finished(struct tc_storage_schedule *s, long long now, int ok, int pending,
                                            int absent, long long recheck_ms) {
    if (s->serving != s->generation)
        return TC_STORAGE_SUPERSEDED;
    if (!ok) {
        tc_storage_retry_finish(&s->retry, now, TC_RETRY_FAILED);
        s->at = s->retry.at;
        return TC_STORAGE_FAILED;
    }
    s->dirty = 0;
    s->at = 0;
    tc_storage_retry_finish(&s->retry, now, pending ? TC_RETRY_FAILED : TC_RETRY_NONE);
    if (!absent) {
        s->absent_since = -1;
        s->recheck_at = 0;
    } else if (s->absent_since < 0) {
        s->absent_since = now;
        s->recheck_at = now + recheck_ms;
    }
    if (!absent)
        s->missing = 0;
    else if (s->full && s->serving_listed >= s->absent_since)
        s->missing = now >= s->absent_since + recheck_ms;
    /* A pass that started before the recheck and ended after it reached the
     * verdict: the recheck has nothing left to confirm. */
    if (s->missing)
        s->recheck_at = 0;
    return TC_STORAGE_DONE;
}
