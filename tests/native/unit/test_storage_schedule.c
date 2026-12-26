/* storage_schedule.h's table on a simulated clock. */
#include "service/storage_schedule.h"
#include <assert.h>

#define RECHECK 30000LL
#define SETTLE 5000LL

static struct tc_storage_schedule fresh(void) {
    struct tc_storage_schedule s;
    tc_storage_schedule_init(&s);
    return s;
}

/* The first full pass is due at once; a finished one leaves nothing due. */
static void first_pass(void) {
    struct tc_storage_schedule s = fresh();
    assert(tc_storage_due(&s, 0) == 0);
    assert(tc_storage_started(&s));
    assert(tc_storage_current(&s));
    assert(tc_storage_finished(&s, 1000, 1, 0, 0, RECHECK) == TC_STORAGE_DONE);
    assert(tc_storage_due(&s, 0) == -1);
    assert(!s.missing);
}

/* A disk event waits for the disk to settle (the manager's physical_event:
 * invalidate, then hold); a settings change does not. */
static void invalidate(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 0, RECHECK);
    tc_storage_invalidate(&s, 2000);
    tc_storage_hold(&s, 2000 + SETTLE);
    assert(tc_storage_due(&s, 0) == 7000);
    tc_storage_invalidate(&s, 3000);
    assert(tc_storage_due(&s, 0) == 3000);
}

/* A pass the generation moved past while it ran failed nothing: no backoff,
 * and the next pass is when the invalidate said. A real failure backs off. */
static void superseded_is_not_failed(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_invalidate(&s, 4000);
    assert(!tc_storage_current(&s));
    assert(tc_storage_finished(&s, 4500, 0, 0, 0, RECHECK) == TC_STORAGE_SUPERSEDED);
    assert(s.retry.failures == 0);
    assert(tc_storage_due(&s, 0) == 4000);
    /* Even a pass that finished with a result: it is for the old generation. */
    tc_storage_started(&s);
    tc_storage_invalidate(&s, 6000);
    assert(tc_storage_finished(&s, 6100, 1, 0, 1, RECHECK) == TC_STORAGE_SUPERSEDED);
    assert(s.absent_since == -1 && s.dirty);
    /* The pass that follows fails: the first step of the backoff. */
    tc_storage_started(&s);
    assert(tc_storage_finished(&s, 7000, 0, 0, 0, RECHECK) == TC_STORAGE_FAILED);
    assert(s.retry.failures == 1);
    assert(tc_storage_due(&s, 0) == 7000 + TC_STORAGE_RETRY_MS);
}

/* The retries a pass leaves run at their retry time, never before a hold. */
static void retries(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 1, 0, RECHECK);
    assert(tc_storage_due(&s, 1) == 1000 + TC_STORAGE_RETRY_MS);
    assert(tc_storage_due(&s, 0) == -1);
    assert(!tc_storage_started(&s)); /* a retry pass, not a full one */
    tc_storage_finished(&s, 2000, 1, 1, 0, RECHECK);
    assert(tc_storage_due(&s, 1) == 2000 + 3 * TC_STORAGE_RETRY_MS);
    tc_storage_hold(&s, 90000);
    assert(tc_storage_due(&s, 1) == 90000);
    /* SIGHUP: the retries now. */
    tc_storage_reload(&s, 3000, 1);
    assert(tc_storage_due(&s, 1) == 3000);
}

/* Missing only after two passes the recheck time apart found no payload, the
 * second over a list read after the first. */
static void payload_verdict(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 1, RECHECK);
    assert(!s.missing);
    assert(tc_storage_due(&s, 0) == -1); /* no newer list yet */
    tc_storage_listed(&s, 1000);
    assert(tc_storage_due(&s, 0) == 31000);
    /* A disk event's pass sooner than that confirms nothing. */
    tc_storage_invalidate(&s, 2000);
    tc_storage_started(&s);
    tc_storage_finished(&s, 2500, 1, 0, 1, RECHECK);
    assert(!s.missing);
    assert(tc_storage_due(&s, 0) == 31000);
    /* The recheck waits for a pass in flight, then asks for a full pass. */
    tc_storage_tick(&s, 31000, 1);
    assert(!s.dirty);
    tc_storage_tick(&s, 31500, 0);
    assert(s.dirty && tc_storage_due(&s, 0) == 31500);
    tc_storage_started(&s);
    tc_storage_finished(&s, 32000, 1, 0, 1, RECHECK);
    assert(s.missing);
    /* A payload found ends the episode; the next absence starts over. */
    tc_storage_invalidate(&s, 40000);
    tc_storage_started(&s);
    tc_storage_finished(&s, 40000, 1, 0, 0, RECHECK);
    assert(!s.missing && s.absent_since == -1 && tc_storage_due(&s, 0) == -1);
    tc_storage_invalidate(&s, 50000);
    tc_storage_started(&s);
    tc_storage_finished(&s, 50000, 1, 0, 1, RECHECK);
    tc_storage_listed(&s, 52000);
    assert(!s.missing && tc_storage_due(&s, 0) == 80000);
}

/* A pass over a list read before the files were first missed confirms
 * nothing, however late it ends: a disk may have arrived since. Nothing is
 * due, so the manager does not spin, until MaSt answers. */
static void an_older_list_confirms_nothing(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_listed(&s, 500);
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 1, RECHECK);
    assert(tc_storage_due(&s, 0) == -1);
    tc_storage_invalidate(&s, 40000);
    tc_storage_started(&s);
    tc_storage_listed(&s, 40500); /* this pass still uses the older one */
    tc_storage_finished(&s, 41000, 1, 0, 1, RECHECK);
    assert(!s.missing);
    /* The new list is there: the recheck, long due, runs now. */
    tc_storage_tick(&s, 41000, 0);
    assert(s.dirty && tc_storage_due(&s, 0) == 41000);
    tc_storage_started(&s);
    tc_storage_finished(&s, 42000, 1, 0, 1, RECHECK);
    assert(s.missing);
}

/* A pass for the retries does not look at the payload's volume again, so it
 * neither confirms the verdict nor takes it back. */
static void a_retry_pass_confirms_nothing(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 1, 1, RECHECK);
    tc_storage_listed(&s, 20000);
    assert(!tc_storage_started(&s));
    tc_storage_tick(&s, 31000, 1); /* it runs past the recheck time */
    tc_storage_finished(&s, 32000, 1, 1, 1, RECHECK);
    assert(!s.missing);
    tc_storage_tick(&s, 32000, 0);
    assert(tc_storage_started(&s));
    tc_storage_finished(&s, 33000, 1, 1, 1, RECHECK);
    assert(s.missing);
    assert(!tc_storage_started(&s));
    tc_storage_finished(&s, 48000, 1, 1, 1, RECHECK);
    assert(s.missing);
}

/* The recheck asks for its pass no sooner than a hold: a disk event just
 * before it still settles first. */
static void recheck_waits_for_a_hold(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 1, RECHECK);
    tc_storage_listed(&s, 20000);
    tc_storage_invalidate(&s, 30000);
    tc_storage_hold(&s, 30000 + SETTLE);
    tc_storage_tick(&s, 31000, 0);
    assert(s.dirty && tc_storage_due(&s, 0) == 35000);
    /* Without a hold it is due at once. */
    s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 1, RECHECK);
    tc_storage_listed(&s, 20000);
    tc_storage_tick(&s, 31000, 0);
    assert(s.dirty && tc_storage_due(&s, 0) == 31000);
}

/* A pass that started before the recheck time and ended after it confirms the
 * verdict: no recheck pass follows. */
static void a_pass_across_the_recheck_confirms_it(void) {
    struct tc_storage_schedule s = fresh();
    tc_storage_started(&s);
    tc_storage_finished(&s, 1000, 1, 0, 1, RECHECK);
    tc_storage_listed(&s, 20000);
    tc_storage_invalidate(&s, 30000);
    tc_storage_started(&s);
    tc_storage_tick(&s, 31000, 1); /* the pass runs: no recheck yet */
    assert(tc_storage_finished(&s, 32000, 1, 0, 1, RECHECK) == TC_STORAGE_DONE);
    assert(s.missing);
    tc_storage_tick(&s, 32000, 0);
    assert(!s.dirty && tc_storage_due(&s, 0) == -1);
}

int main(void) {
    first_pass();
    invalidate();
    superseded_is_not_failed();
    retries();
    payload_verdict();
    an_older_list_confirms_nothing();
    a_retry_pass_confirms_nothing();
    recheck_waits_for_a_hold();
    a_pass_across_the_recheck_confirms_it();
    return 0;
}
