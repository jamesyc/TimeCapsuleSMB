/* planner.c on a simulated clock: every transition in planner.h. */
#include "planner.h"
#include <assert.h>

static struct tc_attempt next(struct tc_planner *p, long now, int requests) {
    return planner_next(p, now, requests, 0);
}

/* Which facts an attempt may keep: the cells of planner.h's table, each
 * asserted exactly, so one cannot stand in for another. test_payload.c's
 * test_planned_reads checks what each does on a device (whether it forks
 * acp). */
static const struct tc_facts_reuse READ = {0, 0};
static const struct tc_facts_reuse OUTAGE = {TC_FACTS_REUSE_SECONDS, 1};
static const struct tc_facts_reuse EXTRA = {TC_INTERVAL_SECONDS, 0};
static const struct tc_facts_reuse ANY = {TC_FACTS_FOREVER, 0};
static int same(struct tc_facts_reuse a, struct tc_facts_reuse b) {
    return a.max_age == b.max_age && a.complete_only == b.complete_only;
}

/* requests is what was asked when the attempt was planned; the planner
 * learns nothing from it afterwards (planner_due takes what waits then). */
static void finish(struct tc_planner *p, long now, const struct tc_attempt *a, enum tc_outcome outcome, int requests) {
    (void)requests;
    planner_finished(p, now, a, outcome);
}

/* Runs the attempt due at now with the given outcome; returns its kind. */
static enum tc_attempt_kind run(struct tc_planner *p, long now, int requests, enum tc_outcome outcome) {
    struct tc_attempt a = planner_next(p, now, requests, 0);
    if (a.kind != TC_ATTEMPT_NONE) finish(p, now, &a, outcome, requests);
    return a.kind;
}

static void boot_and_schedule(void) {
    struct tc_planner p;
    struct tc_attempt a;
    long t = 0;
    planner_init(&p, 900, 0);
    /* The first heartbeat is the boot one, due at once, read afresh. */
    a = next(&p, 100, 0);
    assert(a.kind == TC_ATTEMPT_BOOT && !strcmp(a.reason, "boot") && same(a.facts, READ));
    /* An undelivered boot heartbeat retries with doubling delays and stays
     * a boot heartbeat. */
    assert(run(&p, 100, 0, TC_OUTCOME_NETWORK) == TC_ATTEMPT_BOOT);
    assert(!p.boot_sent && planner_due(&p, 0, 0) == 100 + TC_HEARTBEAT_RETRY_SECONDS);
    assert(next(&p, 100 + TC_HEARTBEAT_RETRY_SECONDS - 1, 0).kind == TC_ATTEMPT_NONE);
    assert(next(&p, 100 + TC_HEARTBEAT_RETRY_SECONDS, 0).kind == TC_ATTEMPT_BOOT);
    run(&p, 200, 0, TC_OUTCOME_SERVER);
    assert(planner_due(&p, 0, 0) == 200 + 2 * TC_HEARTBEAT_RETRY_SECONDS);
    run(&p, 400, 0, TC_OUTCOME_NETWORK);
    assert(planner_due(&p, 0, 0) == 400 + 4 * TC_HEARTBEAT_RETRY_SECONDS);
    /* The back-off stops at six hours, half the normal interval. */
    for (int i = 0; i < 40; i++) {
        t = planner_due(&p, 0, 0);
        assert(run(&p, t, 0, TC_OUTCOME_NETWORK) == TC_ATTEMPT_BOOT);
    }
    assert(TC_PLANNER_NET_RETRY_MAX_SECONDS == 6 * 3600 && TC_PLANNER_NET_RETRY_MAX_SECONDS < TC_INTERVAL_SECONDS);
    assert(p.net_delay == TC_PLANNER_NET_RETRY_MAX_SECONDS && planner_due(&p, 0, 0) == t + TC_PLANNER_NET_RETRY_MAX_SECONDS);
    assert(p.delivery.failed == 43 && p.delivery.since == 100 && p.delivery.network == 42);
    /* Delivery marks boot sent, clears the back-off and the failure record,
     * and returns to the normal interval. */
    t = planner_due(&p, 0, 0);
    assert(run(&p, t, 0, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_BOOT);
    assert(p.boot_sent && planner_due(&p, 0, 0) == 0 && p.net_delay == 0 && !p.delivery.failed && !p.delivery.since);
    assert(next(&p, t + TC_INTERVAL_SECONDS - 1, 0).kind == TC_ATTEMPT_NONE);
    a = next(&p, t + TC_INTERVAL_SECONDS, 0);
    assert(a.kind == TC_ATTEMPT_SCHEDULED && !strcmp(a.reason, "scheduled") && same(a.facts, READ));
    /* A later failed scheduled heartbeat starts the back-off from the base. */
    t += TC_INTERVAL_SECONDS;
    run(&p, t, 0, TC_OUTCOME_NETWORK);
    assert(p.boot_sent && planner_due(&p, 0, 0) == t + TC_HEARTBEAT_RETRY_SECONDS);
}

static void local_failures(void) {
    struct tc_planner p;
    struct tc_attempt a;
    int i;
    planner_init(&p, 900, 0);
    run(&p, 0, 0, TC_OUTCOME_DELIVERED);
    /* A full process table: retry every minute, ten times, then every five
     * minutes, without reading acp afresh. */
    for (i = 1; i <= TC_PLANNER_LOCAL_RETRIES + 2; i++) {
        long now = TC_INTERVAL_SECONDS + i * 1000;
        a = next(&p, now, 0);
        assert(a.kind == TC_ATTEMPT_SCHEDULED && same(a.facts, i == 1 ? READ : ANY));
        finish(&p, now, &a, TC_OUTCOME_LOCAL_RESOURCE, 0);
        assert(planner_due(&p, 0, 0) == now + (i <= TC_PLANNER_LOCAL_RETRIES ? TC_HEARTBEAT_RETRY_SECONDS
                                                                         : TC_PLANNER_LOCAL_LATER_SECONDS));
        /* A request does not shorten the local schedule. */
        assert(planner_due(&p, 1, 0) == planner_due(&p, 0, 0));
    }
    assert(p.delivery.local_resource == TC_PLANNER_LOCAL_RETRIES + 2 && p.net_delay == 0);
    /* A delivery ends the run: the next local failure retries in a minute
     * again, not at the later rate. */
    {
        struct tc_planner q = p;
        long now = planner_due(&q, 0, 0);
        assert(run(&q, now, 0, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_SCHEDULED && q.local_count == 0);
        now += TC_INTERVAL_SECONDS;
        assert(run(&q, now, 0, TC_OUTCOME_LOCAL_RESOURCE) == TC_ATTEMPT_SCHEDULED);
        assert(planner_due(&q, 0, 0) == now + TC_HEARTBEAT_RETRY_SECONDS && q.local_count == 1);
    }
    /* A network failure ends the local run (and reads afresh again) without
     * borrowing its count; the next local failure starts at a minute. */
    run(&p, 100000, 0, TC_OUTCOME_NETWORK);
    assert(p.local_count == 0 && p.net_delay == TC_HEARTBEAT_RETRY_SECONDS && p.last_failure != TC_OUTCOME_LOCAL_RESOURCE);
    assert(same(next(&p, 100000 + TC_HEARTBEAT_RETRY_SECONDS, 0).facts, OUTAGE));
    run(&p, 100100, 0, TC_OUTCOME_LOCAL_RESOURCE);
    assert(planner_due(&p, 0, 0) == 100100 + TC_HEARTBEAT_RETRY_SECONDS && p.local_count == 1);
    /* ... and a local failure leaves the network delay where it was. */
    run(&p, 100200, 0, TC_OUTCOME_NETWORK);
    assert(p.net_delay == 2 * TC_HEARTBEAT_RETRY_SECONDS && p.local_count == 0);
}

static void cancelled_changes_nothing(void) {
    struct tc_planner p;
    planner_init(&p, 900, 0);
    run(&p, 10, 0, TC_OUTCOME_NETWORK);
    {
        struct tc_planner before = p;
        struct tc_attempt a = {TC_ATTEMPT_BOOT, "boot", {0, 0}};
        finish(&p, 300, &a, TC_OUTCOME_CANCELLED, 0);
        assert(!memcmp(&before, &p, sizeof(p)));
    }
}

static void extra_heartbeats(void) {
    struct tc_planner p;
    struct tc_attempt a;
    long t;
    planner_init(&p, 900, 0);
    /* Nothing extra before the boot heartbeat is in: boot carries it. */
    a = next(&p, 10, 1);
    assert(a.kind == TC_ATTEMPT_BOOT);
    finish(&p, 10, &a, TC_OUTCOME_DELIVERED, 1);
    /* Requested: resource_high at once, keeping facts under 12 hours old. */
    a = next(&p, 20, 1);
    assert(a.kind == TC_ATTEMPT_EXTRA && !strcmp(a.reason, "resource_high") && same(a.facts, EXTRA));
    finish(&p, 20, &a, TC_OUTCOME_DELIVERED, 0);
    /* Any delivered heartbeat restarts the 12-hour schedule. */
    assert(p.next_scheduled == 20 + TC_INTERVAL_SECONDS);
    /* The next waits an hour, then 2, 4, 8 and at most 12. */
    t = 20;
    for (long spacing = TC_EXTRA_SPACING_SECONDS; spacing <= TC_EXTRA_SPACING_MAX_SECONDS; spacing *= 2) {
        assert(next(&p, t + spacing - 1, 1).kind == TC_ATTEMPT_NONE);
        t += spacing;
        assert(run(&p, t, 1, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_EXTRA);
    }
    assert(p.spacing == TC_EXTRA_SPACING_MAX_SECONDS);
    t += TC_EXTRA_SPACING_MAX_SECONDS;
    assert(run(&p, t, 1, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_EXTRA);
    assert(p.next_extra_at == t + TC_EXTRA_SPACING_MAX_SECONDS);
    /* A device that keeps retriggering never gets a quiet day: still 12 h. */
    assert(p.spacing == TC_EXTRA_SPACING_MAX_SECONDS);
    /* After a quiet day, a new episode starts again at an hour. */
    t += TC_EXTRA_QUIET_SECONDS + 5;
    assert(run(&p, t, 1, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_EXTRA);
    assert(p.next_extra_at == t + TC_EXTRA_SPACING_SECONDS && p.spacing == 2 * TC_EXTRA_SPACING_SECONDS);
    /* While requested, a network back-off waits at most the spacing after
     * the failure, however far the delay itself has grown. */
    t += 2 * TC_EXTRA_SPACING_SECONDS;
    for (int i = 0; i < 20; i++) {
        assert(run(&p, t, 1, TC_OUTCOME_NETWORK) == TC_ATTEMPT_EXTRA);
        assert(planner_due(&p, 1, 0) - p.failed_at <= p.spacing);
        t = planner_due(&p, 1, 0);
    }
    assert(p.net_delay == TC_PLANNER_NET_RETRY_MAX_SECONDS && planner_due(&p, 1, 0) == p.failed_at + p.spacing);
    /* Spacing past six hours (8, then 12) still retries within six. */
    p.spacing = TC_EXTRA_SPACING_MAX_SECONDS;
    assert(planner_due(&p, 1, 0) == p.failed_at + TC_PLANNER_NET_RETRY_MAX_SECONDS);
    p.spacing = 2 * TC_EXTRA_SPACING_SECONDS;
    /* A scheduled heartbeat due while requested goes as resource_high: one
     * attempt, which also counts as the scheduled one. */
    t = planner_due(&p, 1, 0);
    p.next_scheduled = t;
    a = next(&p, t, 1);
    /* After network failures it still keeps facts under 12 hours old. */
    assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, EXTRA));
    finish(&p, t, &a, TC_OUTCOME_DELIVERED, 0);
    assert(p.next_scheduled == t + TC_INTERVAL_SECONDS && next(&p, t + 1, 0).kind == TC_ATTEMPT_NONE);
}

static void what_waits_caps_the_back_off_when_planned(void) {
    /* Scheduled heartbeats fail until the back-off is six hours. A health
     * request that comes during the wait is capped from the failure by the
     * spacing then, not by what waited when the failure happened. */
    struct tc_planner p;
    struct tc_attempt a;
    long t = TC_INTERVAL_SECONDS, failed;
    planner_init(&p, 900, 0);
    run(&p, 0, 0, TC_OUTCOME_DELIVERED);
    while (p.net_delay < TC_PLANNER_NET_RETRY_MAX_SECONDS) {
        assert(run(&p, t, 0, TC_OUTCOME_NETWORK) == TC_ATTEMPT_SCHEDULED);
        t = planner_due(&p, 0, 0);
    }
    failed = p.failed_at;
    assert(planner_due(&p, 0, 0) == failed + TC_PLANNER_NET_RETRY_MAX_SECONDS);
    assert(next(&p, failed + 5 * 3600, 0).kind == TC_ATTEMPT_NONE);
    /* Five hours in, an hour past the cap: it goes at once. */
    a = next(&p, failed + 5 * 3600, 1);
    assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, EXTRA));
    /* Ten minutes in, it waits until an hour after the failure. */
    assert(planner_due(&p, 1, 0) == failed + TC_EXTRA_SPACING_SECONDS);
    assert(next(&p, failed + 600, 1).kind == TC_ATTEMPT_NONE);
    assert(next(&p, failed + TC_EXTRA_SPACING_SECONDS, 1).kind == TC_ATTEMPT_EXTRA);
    /* With the request gone the wait is six hours again; the delay itself
     * was never cut. */
    assert(planner_due(&p, 0, 0) == failed + TC_PLANNER_NET_RETRY_MAX_SECONDS);
    /* A hold still holds: nothing before it, request or not. */
    planner_init(&p, 900, 1000);
    assert(planner_due(&p, 1, 0) == 1000 && next(&p, 999, 1).kind == TC_ATTEMPT_NONE);
}

static void reports(void) {
    /* A report the manager handed over: wanted alone, after the boot
     * heartbeat and before everything else, keeping facts as resource_high
     * does, with its own back-off cap. */
    struct tc_planner p;
    struct tc_attempt a;
    long t, failed;
    planner_init(&p, 900, 100);
    /* The hold covers it, and each daemon start sends its boot heartbeat
     * first. */
    assert(planner_next(&p, 99, 1, 1).kind == TC_ATTEMPT_NONE);
    a = planner_next(&p, 100, 1, 1);
    assert(a.kind == TC_ATTEMPT_BOOT);
    finish(&p, 100, &a, TC_OUTCOME_DELIVERED, 1);
    /* Before resource_high and an overdue scheduled heartbeat; its reason
     * is the caller's (the manager's). */
    p.next_scheduled = 100;
    a = planner_next(&p, 100, 1, 1);
    assert(a.kind == TC_ATTEMPT_REPORT && a.reason == NULL && same(a.facts, EXTRA));
    assert(planner_next(&p, 100, 1, 0).kind == TC_ATTEMPT_EXTRA);
    /* Delivered: the schedule restarts (the report was a heartbeat), and
     * the boot mark and the extra spacing stay as they were. */
    finish(&p, 100, &a, TC_OUTCOME_DELIVERED, 1);
    assert(p.boot_sent && p.next_scheduled == 100 + TC_INTERVAL_SECONDS);
    assert(p.spacing == TC_EXTRA_SPACING_SECONDS && p.next_extra_at == 0 && p.last_extra_at == -1);
    /* Wanted with nothing else due. */
    assert(planner_next(&p, 101, 0, 1).kind == TC_ATTEMPT_REPORT);
    assert(planner_next(&p, 101, 0, 0).kind == TC_ATTEMPT_NONE);
    /* After failures it keeps facts as resource_high does. */
    a = planner_next(&p, 101, 0, 1);
    finish(&p, 101, &a, TC_OUTCOME_NETWORK, 0);
    a = planner_next(&p, planner_due(&p, 0, 1), 0, 1);
    assert(a.kind == TC_ATTEMPT_REPORT && same(a.facts, EXTRA));
    finish(&p, planner_due(&p, 0, 1), &a, TC_OUTCOME_ACP_UNAVAILABLE, 0);
    a = planner_next(&p, planner_due(&p, 0, 1), 0, 1);
    assert(a.kind == TC_ATTEMPT_REPORT && same(a.facts, READ));
    finish(&p, planner_due(&p, 0, 1), &a, TC_OUTCOME_LOCAL_RESOURCE, 0);
    a = planner_next(&p, planner_due(&p, 0, 1), 0, 1);
    assert(a.kind == TC_ATTEMPT_REPORT && same(a.facts, ANY));

    /* Its cap: a back-off grown to six hours with nothing held, then a
     * report handed over during it waits at most TC_REPORT_RETRY_MAX_SECONDS
     * from the failure, the smaller cap winning over a request's. */
    planner_init(&p, 900, 0);
    run(&p, 0, 0, TC_OUTCOME_DELIVERED);
    t = TC_INTERVAL_SECONDS;
    while (p.net_delay < TC_PLANNER_NET_RETRY_MAX_SECONDS) {
        assert(run(&p, t, 0, TC_OUTCOME_NETWORK) == TC_ATTEMPT_SCHEDULED);
        t = planner_due(&p, 0, 0);
    }
    failed = p.failed_at;
    assert(TC_REPORT_RETRY_MAX_SECONDS == 600 && TC_REPORT_RETRY_MAX_SECONDS < TC_EXTRA_SPACING_SECONDS);
    assert(planner_due(&p, 0, 0) == failed + TC_PLANNER_NET_RETRY_MAX_SECONDS);
    assert(planner_due(&p, 0, 1) == failed + TC_REPORT_RETRY_MAX_SECONDS);
    assert(planner_due(&p, 1, 1) == failed + TC_REPORT_RETRY_MAX_SECONDS);
    assert(planner_next(&p, failed + TC_REPORT_RETRY_MAX_SECONDS - 1, 0, 1).kind == TC_ATTEMPT_NONE);
    a = planner_next(&p, failed + TC_REPORT_RETRY_MAX_SECONDS, 0, 1);
    assert(a.kind == TC_ATTEMPT_REPORT);
    /* Failing again, it keeps that pace; the delay itself stays at six
     * hours for whatever comes after the report. */
    finish(&p, failed + TC_REPORT_RETRY_MAX_SECONDS, &a, TC_OUTCOME_SERVER, 0);
    assert(planner_due(&p, 0, 1) == failed + 2 * TC_REPORT_RETRY_MAX_SECONDS);
    assert(planner_due(&p, 0, 0) == failed + TC_REPORT_RETRY_MAX_SECONDS + TC_PLANNER_NET_RETRY_MAX_SECONDS);
}

static void chronic_requests_still_refresh(void) {
    /* A health event that never clears: forty days of extra heartbeats at
     * the 12-hour cap, every one delivered. Each keeps only facts under the
     * interval old, so acp is still read at least every 12 hours
     * (test_payload.c's test_planned_reads runs that against the facts). */
    struct tc_planner p;
    long t, attempts = 0;
    planner_init(&p, 900, 0);
    run(&p, 0, 1, TC_OUTCOME_DELIVERED);
    for (t = 1; t < 40L * 86400; t++) {
        struct tc_attempt a = next(&p, t, 1);
        if (a.kind == TC_ATTEMPT_NONE) continue;
        assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, EXTRA));
        attempts++;
        finish(&p, t, &a, TC_OUTCOME_DELIVERED, 1);
    }
    assert(attempts > 75);
}

/* A failure at monotonic 0 still records when the failures began (0
 * means none). */
static void failure_at_time_zero(void) {
    struct tc_planner p;
    planner_init(&p, 900, 0);
    assert(run(&p, 0, 0, TC_OUTCOME_NETWORK) == TC_ATTEMPT_BOOT);
    assert(p.delivery.failed == 1 && p.delivery.since == 1);
}

static void setup_failures(void) {
    /* Out of descriptors or memory before the heartbeat is built is the
     * device short of resources; anything else keeps its old meaning. */
    assert(tc_setup_outcome(ENFILE) == TC_OUTCOME_LOCAL_RESOURCE);
    assert(tc_setup_outcome(EMFILE) == TC_OUTCOME_LOCAL_RESOURCE);
    assert(tc_setup_outcome(ENOMEM) == TC_OUTCOME_LOCAL_RESOURCE);
    assert(tc_setup_outcome(EAGAIN) == TC_OUTCOME_SERVER);
    assert(tc_setup_outcome(ENOENT) == TC_OUTCOME_SERVER);
}

static void one_attempt_per_slot(void) {
    /* After a failure, one stream of attempts: never two in one slot, even
     * with a scheduled heartbeat overdue and an extra one requested. */
    struct tc_planner p;
    long t, attempts = 0, last = -1000;
    planner_init(&p, 900, 0);
    run(&p, 0, 0, TC_OUTCOME_DELIVERED);
    p.next_scheduled = 1000;
    for (t = 1000; t < 1000 + 30 * 60; t++) {
        struct tc_attempt a = next(&p, t, 1);
        if (a.kind == TC_ATTEMPT_NONE) continue;
        assert(t - last >= TC_HEARTBEAT_RETRY_SECONDS);
        last = t;
        attempts++;
        finish(&p, t, &a, TC_OUTCOME_LOCAL_RESOURCE, 1);
    }
    /* In 30 minutes: the first and ten retries a minute apart (to 1600 s),
     * then at 1900, 2200 and 2500. */
    assert(attempts == 14);
}

static void boot_hold(void) {
    /* The daemon starts at 40 and holds its boot heartbeat to 100. */
    struct tc_planner p;
    struct tc_attempt a;
    long t;
    planner_init(&p, 900, 100);
    for (t = 40; t < 100; t++) {
        /* A health request does not cut the hold short: the boot heartbeat
         * carries what it saw. */
        assert(next(&p, t, 0).kind == TC_ATTEMPT_NONE && next(&p, t, 1).kind == TC_ATTEMPT_NONE);
    }
    /* The hold counts as nothing: no failure, no back-off. */
    assert(!p.delivery.failed && !p.delivery.since && !p.net_delay && !p.boot_sent);
    a = next(&p, 100, 1);
    assert(a.kind == TC_ATTEMPT_BOOT && same(a.facts, READ));
    /* A failure after it backs off from the base, as without a hold. */
    finish(&p, 100, &a, TC_OUTCOME_NETWORK, 0);
    assert(planner_due(&p, 0, 0) == 100 + TC_HEARTBEAT_RETRY_SECONDS && p.delivery.failed == 1 && p.delivery.since == 100);
    assert(run(&p, 100 + TC_HEARTBEAT_RETRY_SECONDS, 0, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_BOOT && p.boot_sent);
    /* No hold: the boot heartbeat goes at once. */
    planner_init(&p, 900, 0);
    assert(next(&p, 0, 0).kind == TC_ATTEMPT_BOOT);
}

static void reuse_after_network_failures(void) {
    struct tc_planner p;
    struct tc_attempt a;
    planner_init(&p, 900, 0);
    /* The first attempt has nothing to reuse. */
    a = next(&p, 0, 0);
    assert(same(a.facts, READ));
    /* Network and server failures: acp answered, so the retry may reuse. */
    finish(&p, 0, &a, TC_OUTCOME_NETWORK, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    assert(a.kind == TC_ATTEMPT_BOOT && same(a.facts, OUTAGE));
    finish(&p, planner_due(&p, 0, 0), &a, TC_OUTCOME_SERVER, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    assert(same(a.facts, OUTAGE));
    /* No router ID (acp did not answer well enough) reads afresh. */
    a = next(&p, planner_due(&p, 0, 0), 0);
    finish(&p, planner_due(&p, 0, 0), &a, TC_OUTCOME_ACP_UNAVAILABLE, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    assert(same(a.facts, READ));
    /* A local failure forks nothing on its retry, reuse or not. */
    finish(&p, planner_due(&p, 0, 0), &a, TC_OUTCOME_NETWORK, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    finish(&p, planner_due(&p, 0, 0), &a, TC_OUTCOME_LOCAL_RESOURCE, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    assert(same(a.facts, ANY));
    /* Delivery clears it; the next scheduled heartbeat reads afresh. */
    finish(&p, 5000, &a, TC_OUTCOME_NETWORK, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    finish(&p, 6000, &a, TC_OUTCOME_DELIVERED, 0);
    a = next(&p, 6000 + TC_INTERVAL_SECONDS, 0);
    assert(a.kind == TC_ATTEMPT_SCHEDULED && same(a.facts, READ));
}

static void extra_after_no_router_id(void) {
    /* An extra heartbeat that found no router ID (no serial, no hardware
     * address) reads acp on its retry even though its facts are under the
     * interval old: the kept facts would fail the same way. */
    struct tc_planner p;
    struct tc_attempt a;
    planner_init(&p, 900, 0);
    run(&p, 0, 0, TC_OUTCOME_DELIVERED);
    a = next(&p, 100, 1);
    assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, EXTRA));
    finish(&p, 100, &a, TC_OUTCOME_ACP_UNAVAILABLE, 1);
    a = next(&p, planner_due(&p, 1, 0), 1);
    assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, READ));
    /* Once that read finds an ID and only the POST fails, the extra keeps
     * facts under the interval old again. */
    finish(&p, planner_due(&p, 1, 0), &a, TC_OUTCOME_NETWORK, 1);
    a = next(&p, planner_due(&p, 1, 0), 1);
    assert(a.kind == TC_ATTEMPT_EXTRA && same(a.facts, EXTRA));
    /* A boot heartbeat after it reads too. */
    planner_init(&p, 900, 0);
    a = next(&p, 0, 0);
    finish(&p, 0, &a, TC_OUTCOME_ACP_UNAVAILABLE, 0);
    a = next(&p, planner_due(&p, 0, 0), 0);
    assert(a.kind == TC_ATTEMPT_BOOT && same(a.facts, READ));
}

static void delivery_record(void) {
    /* Each counted failure lands in its class; cancelled in none;
     * a delivery empties the record the next payload sends. */
    struct tc_planner p;
    static const enum tc_outcome order[] = {TC_OUTCOME_LOCAL_RESOURCE, TC_OUTCOME_ACP_UNAVAILABLE, TC_OUTCOME_NETWORK,
                                            TC_OUTCOME_SERVER, TC_OUTCOME_SERVER, TC_OUTCOME_CANCELLED};
    size_t i;
    planner_init(&p, 900, 0);
    for (i = 0; i < sizeof(order) / sizeof(order[0]); i++)
        assert(run(&p, i ? planner_due(&p, 0, 0) : 500, 0, order[i]) == TC_ATTEMPT_BOOT);
    assert(p.delivery.failed == 5 && p.delivery.since == 500);
    assert(p.delivery.local_resource == 1 && p.delivery.acp_unavailable == 1 && p.delivery.network == 1 &&
           p.delivery.server == 2);
    assert(run(&p, planner_due(&p, 0, 0), 0, TC_OUTCOME_DELIVERED) == TC_ATTEMPT_BOOT);
    {
        static const struct tc_delivery none;
        assert(!memcmp(&p.delivery, &none, sizeof(none)));
    }
}

static void arming(void) {
    struct tc_planner p;
    planner_init(&p, 900, 0);
    assert(!planner_armed(&p, 899) && planner_armed(&p, 900));
    run(&p, 50, 0, TC_OUTCOME_DELIVERED);
    assert(planner_armed(&p, 51));
}

int main(void) {
    boot_and_schedule();
    local_failures();
    cancelled_changes_nothing();
    extra_heartbeats();
    what_waits_caps_the_back_off_when_planned();
    reports();
    one_attempt_per_slot();
    chronic_requests_still_refresh();
    setup_failures();
    failure_at_time_zero();
    boot_hold();
    reuse_after_network_failures();
    extra_after_no_router_id();
    delivery_record();
    arming();
    return 0;
}
