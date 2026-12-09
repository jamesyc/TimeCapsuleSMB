#include "mast_schedule.h"

void tc_mast_init(struct tc_mast_schedule *s) {
    /* The first read is due at once. */
    s->at = 0;
    s->started = -1;
    s->requested = 0;
}

void tc_mast_request(struct tc_mast_schedule *s, long long now) {
    if (s->started >= 0)
        s->requested = 1;
    else if (now < s->at)
        s->at = now;
}

void tc_mast_soon(struct tc_mast_schedule *s, long long at) {
    if (s->started < 0 && at < s->at)
        s->at = at;
}

void tc_mast_started(struct tc_mast_schedule *s, long long now) {
    s->started = now;
    s->requested = 0;
}

void tc_mast_start_failed(struct tc_mast_schedule *s, long long now, long long retry_ms) {
    s->started = -1;
    s->at = now + retry_ms;
}

void tc_mast_finished(struct tc_mast_schedule *s, long long now, enum tc_mast_outcome outcome, long long interval_ms,
                      long long retry_ms) {
    long long next;
    if (outcome == TC_MAST_READ)
        next = (s->started >= 0 ? s->started : now) + interval_ms;
    else if (outcome == TC_MAST_FAILED)
        next = now + retry_ms;
    else
        next = now;
    if (s->requested && now < next)
        next = now;
    s->at = next;
    s->started = -1;
    s->requested = 0;
}

long long tc_mast_due(const struct tc_mast_schedule *s) {
    return s->started >= 0 ? -1 : s->at;
}
