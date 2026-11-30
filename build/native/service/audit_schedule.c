#include "audit_schedule.h"

static void earliest(long long *at, long long value) {
    if (value >= 0 && (*at < 0 || value < *at))
        *at = value;
}

void tc_audit_schedule_init(struct tc_audit_schedule *s) {
    s->last_start = s->requested = s->retry_after = -1;
}

void tc_audit_request(struct tc_audit_schedule *s, long long at) {
    earliest(&s->requested, at);
}

void tc_audit_started(struct tc_audit_schedule *s, long long now) {
    s->last_start = now;
    if (s->requested <= now)
        s->requested = -1;
}

void tc_audit_succeeded(struct tc_audit_schedule *s) {
    s->retry_after = -1;
}

void tc_audit_failed(struct tc_audit_schedule *s, long long now, long long retry_ms) {
    s->retry_after = now + retry_ms;
    earliest(&s->requested, s->retry_after);
}

long long tc_audit_due(const struct tc_audit_schedule *s, long long period_ms, long long standing) {
    long long due = s->last_start < 0 ? 0 : s->last_start + period_ms;
    earliest(&due, s->requested);
    earliest(&due, standing);
    return s->retry_after > due ? s->retry_after : due;
}
