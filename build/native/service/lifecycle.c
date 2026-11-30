#include "lifecycle.h"
#include <string.h>

void tc_lifecycle_init(struct tc_lifecycle *s, int judged) {
    memset(s, 0, sizeof(*s));
    s->judged = judged;
}

long long tc_lifecycle_window(unsigned misses) {
    long long window = TC_ROLE_READY_MS;
    while (misses-- && window < TC_ROLE_READY_MAX_MS)
        window *= 2;
    return window < TC_ROLE_READY_MAX_MS ? window : TC_ROLE_READY_MAX_MS;
}

int tc_lifecycle_may_start(const struct tc_lifecycle *s, long long now) {
    return s->state == TC_LIFE_STOPPED && !s->running && now >= s->retry_at;
}

void tc_lifecycle_launch_failed(struct tc_lifecycle *s, long long now) {
    s->retry_at = now + TC_ROLE_RELAUNCH_MS;
}

void tc_lifecycle_started(struct tc_lifecycle *s, long long now) {
    s->running = 1;
    s->stop_requested = 0;
    s->started = now;
    if (!s->judged) {
        s->state = TC_LIFE_RUNNING;
        return;
    }
    s->state = TC_LIFE_SILENT;
    s->cause = TC_LIFE_BY_START;
    s->waiting_since = now;
    s->deadline = now + tc_lifecycle_window(s->misses);
}

void tc_lifecycle_stop(struct tc_lifecycle *s) {
    if (s->running)
        s->stop_requested = 1;
    s->state = TC_LIFE_STOPPED;
}

void tc_lifecycle_leader_exited(struct tc_lifecycle *s) {
    s->running = 0;
    s->state = TC_LIFE_STOPPED;
}

enum tc_life_end tc_lifecycle_reaped(struct tc_lifecycle *s, enum tc_life_end end, long long now) {
    if (s->stop_requested)
        end = TC_LIFE_STOPPED_AS_ASKED;
    else if (end == TC_LIFE_REFUSED)
        s->retry_at = now;
    else {
        if (now - s->started >= TC_ROLE_RAN_LONG_MS)
            s->failures = 0;
        if (s->failures < 6)
            s->failures++;
        s->retry_at = now + ((long long)TC_ROLE_RETRY_MS << s->failures);
    }
    s->stop_requested = 0;
    s->running = 0;
    s->state = TC_LIFE_STOPPED;
    return end;
}

/* A restart for listeners: the next start waits longer, until the window
 * reaches its cap, where the count stops growing. */
static enum tc_life_restart restart(struct tc_lifecycle *s, enum tc_life_restart why, long long now) {
    if (tc_lifecycle_window(s->misses) < TC_ROLE_READY_MAX_MS)
        s->misses++;
    tc_lifecycle_stop(s);
    s->retry_at = now + TC_ROLE_RELAUNCH_MS;
    return why;
}

/* At its deadline a partial program with clients waits for them; anything
 * else restarts. */
static enum tc_life_restart deadline_passed(struct tc_lifecycle *s, enum tc_life_clients clients,
                                            enum tc_life_restart why, long long now) {
    if (s->state == TC_LIFE_PARTIAL && clients != TC_LIFE_CLIENTS_NONE) {
        s->state = TC_LIFE_DEFERRED;
        s->deferred_since = now;
        return TC_LIFE_KEEP;
    }
    return restart(s, why, now);
}

static enum tc_life_restart waiting_for_clients(struct tc_lifecycle *s, enum tc_life_clients clients,
                                                long long now) {
    if (clients == TC_LIFE_CLIENTS_NONE)
        return restart(s, TC_LIFE_RESTART_IDLE, now);
    if (now - s->deferred_since >= TC_ROLE_DEFER_MAX_MS)
        return restart(s, TC_LIFE_RESTART_CEILING, now);
    return TC_LIFE_KEEP;
}

static int judging(const struct tc_lifecycle *s) {
    return s->state == TC_LIFE_SILENT || s->state == TC_LIFE_PARTIAL || s->state == TC_LIFE_SERVING ||
           s->state == TC_LIFE_DEFERRED;
}

enum tc_life_restart tc_lifecycle_observe(struct tc_lifecycle *s, unsigned present, unsigned required,
                                          enum tc_life_clients clients, long long now) {
    unsigned have = present & required;
    if (!judging(s))
        return TC_LIFE_KEEP;
    if (have == required) {
        if (s->state != TC_LIFE_SERVING)
            s->serving_since = now;
        else if (now - s->serving_since >= TC_ROLE_STEADY_MS)
            s->misses = 0;
        s->state = TC_LIFE_SERVING;
        return TC_LIFE_KEEP;
    }
    switch (s->state) {
    case TC_LIFE_SERVING:
        s->state = have ? TC_LIFE_PARTIAL : TC_LIFE_SILENT;
        s->cause = TC_LIFE_BY_LOSS;
        s->waiting_since = now;
        s->deadline = now + TC_ROLE_READY_MS;
        return TC_LIFE_KEEP;
    case TC_LIFE_DEFERRED:
        return have ? waiting_for_clients(s, clients, now) : restart(s, TC_LIFE_RESTART_SILENT, now);
    default:
        s->state = have ? TC_LIFE_PARTIAL : TC_LIFE_SILENT;
        return now < s->deadline ? TC_LIFE_KEEP : deadline_passed(s, clients, TC_LIFE_RESTART_MISSING, now);
    }
}

enum tc_life_restart tc_lifecycle_unobserved(struct tc_lifecycle *s, enum tc_life_clients clients, long long now) {
    switch (s->state) {
    case TC_LIFE_SILENT:
    case TC_LIFE_PARTIAL:
        return now < s->deadline ? TC_LIFE_KEEP : deadline_passed(s, clients, TC_LIFE_RESTART_UNREAD, now);
    case TC_LIFE_DEFERRED:
        return waiting_for_clients(s, clients, now);
    default:
        return TC_LIFE_KEEP;
    }
}

long long tc_lifecycle_poll_at(const struct tc_lifecycle *s, long long last_audit) {
    /* An audit before the wait began leaves the next one due at once. */
    long long next = last_audit < 0 ? 0 : last_audit + TC_ROLE_FAST_POLL_MS, at;
    switch (s->state) {
    case TC_LIFE_SILENT:
    case TC_LIFE_PARTIAL:
        if (next < s->waiting_since + TC_ROLE_READY_MS)
            return next;
        at = s->deadline;
        break;
    case TC_LIFE_DEFERRED:
        at = s->deferred_since + TC_ROLE_DEFER_MAX_MS;
        break;
    default:
        return -1;
    }
    return next > at ? next : at;
}
