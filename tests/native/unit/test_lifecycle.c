/* Every row of lifecycle.h's tables, with the device timings: the clock is a
 * number the test moves, never the host's. */
#include "service/lifecycle.h"
#include <assert.h>

#define BOTH 3u
#define IPV4 1u
#define IPV6 2u
#define MIN 60000LL
#define HOUR (60 * MIN)
#define NONE TC_LIFE_CLIENTS_NONE
#define SOME TC_LIFE_CLIENTS_SOME
#define UNKNOWN TC_LIFE_CLIENTS_UNKNOWN

static struct tc_lifecycle judged(void) {
    struct tc_lifecycle s;
    tc_lifecycle_init(&s, 1);
    return s;
}

static struct tc_lifecycle serving_at(long long t) {
    struct tc_lifecycle s = judged();
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t) == TC_LIFE_KEEP && s.state == TC_LIFE_SERVING);
    return s;
}

/* A program not judged by its listeners runs until it exits or is stopped. */
static void plain_role(void) {
    struct tc_lifecycle s;
    tc_lifecycle_init(&s, 0);
    assert(tc_lifecycle_may_start(&s, 0));
    tc_lifecycle_started(&s, 0);
    assert(s.state == TC_LIFE_RUNNING && !tc_lifecycle_answers(&s) && tc_lifecycle_poll_at(&s, 0) == -1);
    assert(tc_lifecycle_observe(&s, 0, BOTH, NONE, 10 * HOUR) == TC_LIFE_KEEP && s.state == TC_LIFE_RUNNING);
    assert(tc_lifecycle_unobserved(&s, NONE, 10 * HOUR) == TC_LIFE_KEEP && s.state == TC_LIFE_RUNNING);
}

/* The launch gate: exits back off, doubling, and a long run starts the count
 * over; a refused launch and the manager's own stop add nothing. */
static void gate(void) {
    struct tc_lifecycle s;
    long long t = 0;
    unsigned i, waits[] = {2, 4, 8, 16, 32, 64, 64};
    tc_lifecycle_init(&s, 0);
    tc_lifecycle_launch_failed(&s, t);
    assert(!tc_lifecycle_may_start(&s, t + 4999) && tc_lifecycle_may_start(&s, t + 5000));
    for (i = 0; i < sizeof(waits) / sizeof(waits[0]); i++) {
        tc_lifecycle_started(&s, t);
        assert(!tc_lifecycle_may_start(&s, t + HOUR)); /* running */
        tc_lifecycle_leader_exited(&s);
        assert(!tc_lifecycle_answers(&s));
        assert(tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + 10) == TC_LIFE_EXITED);
        assert(s.retry_at == t + 10 + waits[i] * 1000LL);
        t = s.retry_at;
    }
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + TC_ROLE_RAN_LONG_MS) == TC_LIFE_EXITED);
    assert(s.failures == 1 && s.retry_at == t + TC_ROLE_RAN_LONG_MS + 2000);

    t = s.retry_at;
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_reaped(&s, TC_LIFE_REFUSED, t + 7) == TC_LIFE_REFUSED);
    assert(s.retry_at == t + 7 && s.failures == 1);

    tc_lifecycle_started(&s, t + 10);
    tc_lifecycle_stop(&s);
    assert(!tc_lifecycle_may_start(&s, t + HOUR)); /* its group still drains */
    assert(tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + 20) == TC_LIFE_STOPPED_AS_ASKED);
    assert(s.retry_at == t + 7 && s.failures == 1 && tc_lifecycle_may_start(&s, t + 20));

    /* A crash, then a stop while its group drains, is still a crash. */
    tc_lifecycle_started(&s, t + 30);
    tc_lifecycle_leader_exited(&s);
    tc_lifecycle_stop(&s);
    assert(tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + 40) == TC_LIFE_EXITED && s.failures == 2);
}

/* The start window doubles per restart for missing listeners, up to the cap. */
static void windows(void) {
    assert(tc_lifecycle_window(0) == 2 * MIN);
    assert(tc_lifecycle_window(1) == 4 * MIN);
    assert(tc_lifecycle_window(4) == 32 * MIN);
    assert(tc_lifecycle_window(5) == HOUR);
    assert(tc_lifecycle_window(40) == HOUR);
}

/* What each state tells the caller: advertised while it answers; its
 * clients counted while a deadline or a wait for them can read them. */
static void answers(void) {
    struct tc_lifecycle s = judged();
    static const struct {
        enum tc_life_state state;
        int answers, needs_clients;
    } cases[] = {{TC_LIFE_STOPPED, 0, 0}, {TC_LIFE_RUNNING, 0, 0}, {TC_LIFE_SILENT, 0, 1},
                 {TC_LIFE_PARTIAL, 1, 1}, {TC_LIFE_SERVING, 1, 0}, {TC_LIFE_DEFERRED, 1, 1}};
    unsigned i;
    for (i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        s.state = cases[i].state;
        assert(tc_lifecycle_answers(&s) == cases[i].answers);
        assert(tc_lifecycle_needs_clients(&s) == cases[i].needs_clients);
    }
}

/* A start: silent, partial with the same deadline, complete; at the deadline
 * a silent one restarts, not a millisecond before, and stops as asked. */
static void starting(void) {
    struct tc_lifecycle s = judged();
    long long t = 1000;
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t) == TC_LIFE_KEEP && s.state == TC_LIFE_STOPPED);
    tc_lifecycle_started(&s, t);
    assert(s.state == TC_LIFE_SILENT && s.cause == TC_LIFE_BY_START && s.deadline == t + 2 * MIN);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + 2) == TC_LIFE_KEEP && s.state == TC_LIFE_PARTIAL);
    assert(tc_lifecycle_observe(&s, 0, BOTH, NONE, t + 3) == TC_LIFE_KEEP && s.state == TC_LIFE_SILENT);
    assert(s.deadline == t + 2 * MIN);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 2 * MIN - 1) == TC_LIFE_KEEP);
    assert(s.state == TC_LIFE_SERVING && s.misses == 0);

    s = judged();
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, 0, BOTH, NONE, t + 2 * MIN - 1) == TC_LIFE_KEEP);
    /* It answers nothing: clients do not hold it. */
    assert(tc_lifecycle_observe(&s, 0, BOTH, SOME, t + 2 * MIN) == TC_LIFE_RESTART_MISSING);
    assert(s.state == TC_LIFE_STOPPED && s.misses == 1 && s.stop_requested && s.retry_at == t + 2 * MIN + 5000);
    assert(tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + 3 * MIN) == TC_LIFE_STOPPED_AS_ASKED && s.failures == 0);
    /* A listener the program does not need does not make up for one it does. */
    s = judged();
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, 4u | IPV4, BOTH, NONE, t) == TC_LIFE_KEEP && s.state == TC_LIFE_PARTIAL);
    assert(tc_lifecycle_observe(&s, 4u, BOTH, NONE, t) == TC_LIFE_KEEP && s.state == TC_LIFE_SILENT);
}

/* A program that keeps missing a listener is restarted at 2, 4, 8, 16, 32
 * minutes, then hourly; an exit in between leaves the count alone. */
static void backoff(void) {
    struct tc_lifecycle s = judged();
    long long t = 0, waits[] = {2, 4, 8, 16, 32, 60, 60, 60};
    unsigned i;
    for (i = 0; i < sizeof(waits) / sizeof(waits[0]); i++) {
        tc_lifecycle_started(&s, t);
        assert(s.deadline - t == waits[i] * MIN);
        assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, s.deadline - 1) == TC_LIFE_KEEP);
        t = s.deadline;
        assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t) == TC_LIFE_RESTART_MISSING);
        tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t);
        t = s.retry_at;
    }
    assert(s.misses == 5);
    tc_lifecycle_started(&s, t);
    tc_lifecycle_leader_exited(&s);
    tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t + 1);
    assert(s.misses == 5);
}

/* A complete program that loses a listener: the grace is READY from the loss
 * whatever the count; one that comes back serves again; losing every
 * listener makes it silent with the same deadline. */
static void losses(void) {
    struct tc_lifecycle s = judged();
    long long t = 0;
    s.misses = 3; /* its start window was 16 minutes */
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 10) == TC_LIFE_KEEP);
    t += MIN;
    assert(tc_lifecycle_observe(&s, IPV6, BOTH, NONE, t) == TC_LIFE_KEEP);
    assert(s.state == TC_LIFE_PARTIAL && s.cause == TC_LIFE_BY_LOSS && s.deadline == t + 2 * MIN);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + MIN) == TC_LIFE_KEEP);
    assert(s.state == TC_LIFE_SERVING && s.serving_since == t + MIN);
    t += 2 * MIN;
    assert(tc_lifecycle_observe(&s, 0, BOTH, NONE, t) == TC_LIFE_KEEP);
    assert(s.state == TC_LIFE_SILENT && s.deadline == t + 2 * MIN);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + MIN) == TC_LIFE_KEEP && s.state == TC_LIFE_PARTIAL);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + 2 * MIN) == TC_LIFE_RESTART_MISSING && s.misses == 4);
}

/* At its deadline a partial program with clients waits for them, and stays
 * advertised; it restarts once they are gone, after DEFER_MAX of them, or
 * once it answers nothing. Clients it could not count count as clients. */
static void deferral(void) {
    struct tc_lifecycle s = judged();
    long long t = 0;
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, t + 2 * MIN) == TC_LIFE_KEEP);
    assert(s.state == TC_LIFE_DEFERRED && tc_lifecycle_answers(&s) && s.misses == 0);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, UNKNOWN, t + 90 * MIN) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + 91 * MIN) == TC_LIFE_RESTART_IDLE && s.misses == 1);

    tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t);
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, s.deadline) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, s.deferred_since + TC_ROLE_DEFER_MAX_MS - 1) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, s.deferred_since + TC_ROLE_DEFER_MAX_MS) ==
           TC_LIFE_RESTART_CEILING);

    tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t);
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, s.deadline) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, 0, BOTH, SOME, s.deadline + 1) == TC_LIFE_RESTART_SILENT);

    tc_lifecycle_reaped(&s, TC_LIFE_EXITED, t);
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, UNKNOWN, s.deadline) == TC_LIFE_KEEP && s.state == TC_LIFE_DEFERRED);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, SOME, s.deadline + 1) == TC_LIFE_KEEP && s.state == TC_LIFE_SERVING);
}

/* An audit that read the clients but not the listeners: only a deadline or
 * the wait for clients acts; a complete program is never demoted. */
static void unobserved(void) {
    struct tc_lifecycle s = judged();
    long long t = 0;
    assert(tc_lifecycle_unobserved(&s, NONE, t) == TC_LIFE_KEEP && s.state == TC_LIFE_STOPPED);
    s = serving_at(t);
    assert(tc_lifecycle_unobserved(&s, NONE, t + 10 * HOUR) == TC_LIFE_KEEP && s.state == TC_LIFE_SERVING);

    s = judged();
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_unobserved(&s, NONE, t + 2 * MIN - 1) == TC_LIFE_KEEP && s.state == TC_LIFE_SILENT);
    assert(tc_lifecycle_unobserved(&s, SOME, t + 2 * MIN) == TC_LIFE_RESTART_UNREAD && s.misses == 1);

    s = judged();
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t) == TC_LIFE_KEEP);
    assert(tc_lifecycle_unobserved(&s, UNKNOWN, t + 2 * MIN) == TC_LIFE_KEEP && s.state == TC_LIFE_DEFERRED);
    assert(tc_lifecycle_unobserved(&s, SOME, t + 3 * MIN) == TC_LIFE_KEEP);
    assert(tc_lifecycle_unobserved(&s, NONE, t + 4 * MIN) == TC_LIFE_RESTART_IDLE);
}

/* Audits FAST_POLL after the last one for READY after a wait began, then
 * at the deadline; a deferred one at its ceiling; none early for one
 * stopped or complete. Each time is the last audit's start plus a wait, so
 * it comes due however late the caller asks. */
static void polls(void) {
    struct tc_lifecycle s = judged();
    long long t = 10 * MIN;
    assert(tc_lifecycle_poll_at(&s, t) == -1);
    s.misses = 3;
    tc_lifecycle_started(&s, t); /* a 16-minute window */
    assert(tc_lifecycle_poll_at(&s, -1) == 0);              /* never audited: at once */
    assert(tc_lifecycle_poll_at(&s, t - MIN) == t - MIN + 1000); /* audited before the start: at once */
    assert(tc_lifecycle_poll_at(&s, t) == t + 1000);
    assert(tc_lifecycle_poll_at(&s, t + 2 * MIN - 1001) == t + 2 * MIN - 1);
    assert(tc_lifecycle_poll_at(&s, t + 2 * MIN - 1000) == t + 16 * MIN); /* the fast phase is over */
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + 3 * MIN) == TC_LIFE_KEEP);
    assert(tc_lifecycle_poll_at(&s, t + 3 * MIN) == t + 16 * MIN); /* partial keeps the start's wait */
    assert(tc_lifecycle_poll_at(&s, t + 16 * MIN) == t + 16 * MIN + 1000); /* past it: once per FAST_POLL */
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 4 * MIN) == TC_LIFE_KEEP);
    assert(tc_lifecycle_poll_at(&s, t + 4 * MIN) == -1);
    t += 5 * MIN;
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t) == TC_LIFE_KEEP); /* a loss starts a new wait */
    assert(tc_lifecycle_poll_at(&s, t) == t + 1000);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, SOME, t + 2 * MIN) == TC_LIFE_KEEP && s.state == TC_LIFE_DEFERRED);
    assert(tc_lifecycle_poll_at(&s, t + 2 * MIN) == t + 2 * MIN + TC_ROLE_DEFER_MAX_MS);
}

/* Ten minutes of complete serving clears the count; less does not; a loss
 * starts that over. */
static void steady(void) {
    struct tc_lifecycle s = judged();
    long long t = 0;
    s.misses = 3;
    tc_lifecycle_started(&s, t);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 10 * MIN - 1) == TC_LIFE_KEEP && s.misses == 3);
    assert(tc_lifecycle_observe(&s, IPV4, BOTH, NONE, t + 11 * MIN) == TC_LIFE_KEEP); /* partial for a minute */
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 12 * MIN) == TC_LIFE_KEEP);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 21 * MIN) == TC_LIFE_KEEP && s.misses == 3);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, t + 22 * MIN) == TC_LIFE_KEEP && s.misses == 0);
}

/* The leader's exit: whatever it answered, it answers nothing now. */
static void leader_exit(void) {
    struct tc_lifecycle s = serving_at(0);
    tc_lifecycle_leader_exited(&s);
    assert(s.state == TC_LIFE_STOPPED && !tc_lifecycle_answers(&s) && !s.running);
    assert(tc_lifecycle_observe(&s, BOTH, BOTH, NONE, 1) == TC_LIFE_KEEP && s.state == TC_LIFE_STOPPED);
}

int main(void) {
    plain_role();
    gate();
    windows();
    answers();
    starting();
    backoff();
    losses();
    deferral();
    unobserved();
    polls();
    steady();
    leader_exit();
    return 0;
}
