/* mast_schedule.h's table on a simulated clock. */
#include "service/mast_schedule.h"
#include <assert.h>

#define INTERVAL 10000LL
#define RETRY 5000LL

static struct tc_mast_schedule fresh(void) {
    struct tc_mast_schedule s;
    tc_mast_init(&s);
    return s;
}

/* The first read is due at once; nothing is due while it runs. */
static void first_read(void) {
    struct tc_mast_schedule s = fresh();
    assert(tc_mast_due(&s) == 0);
    tc_mast_started(&s, 100);
    assert(tc_mast_due(&s) == -1);
}

/* A read schedules the next one from its start: a slow read does not push the
 * polls apart, and one slower than the interval is followed at once. */
static void cadence_from_the_start(void) {
    struct tc_mast_schedule s = fresh();
    tc_mast_started(&s, 1000);
    tc_mast_finished(&s, 1200, TC_MAST_READ, INTERVAL, RETRY);
    assert(tc_mast_due(&s) == 11000);
    tc_mast_started(&s, 11000);
    tc_mast_finished(&s, 29000, TC_MAST_READ, INTERVAL, RETRY);
    assert(tc_mast_due(&s) == 21000);
}

/* A failed read retries after the retry time; a start that failed too. */
static void failures_retry(void) {
    struct tc_mast_schedule s = fresh();
    tc_mast_started(&s, 1000);
    tc_mast_finished(&s, 3000, TC_MAST_FAILED, INTERVAL, RETRY);
    assert(tc_mast_due(&s) == 3000 + RETRY);
    tc_mast_started(&s, 8000);
    tc_mast_start_failed(&s, 8000, RETRY);
    assert(tc_mast_due(&s) == 8000 + RETRY);
}

/* A read a diskd owner change stopped: the new owner's is due at once. */
static void owner_change(void) {
    struct tc_mast_schedule s = fresh();
    tc_mast_started(&s, 1000);
    tc_mast_finished(&s, 1500, TC_MAST_OWNER_CHANGED, INTERVAL, RETRY);
    assert(tc_mast_due(&s) == 1500);
}

/* A disk event while a read runs: the next read is due as soon as it ends,
 * whether it read, failed or was stopped, and only once. */
static void request_during_a_read(void) {
    enum tc_mast_outcome outcomes[] = {TC_MAST_READ, TC_MAST_FAILED, TC_MAST_OWNER_CHANGED};
    unsigned i;
    for (i = 0; i < sizeof(outcomes) / sizeof(outcomes[0]); i++) {
        struct tc_mast_schedule s = fresh();
        tc_mast_started(&s, 1000);
        tc_mast_request(&s, 1400);
        assert(tc_mast_due(&s) == -1);
        tc_mast_finished(&s, 3000, outcomes[i], INTERVAL, RETRY);
        assert(tc_mast_due(&s) == 3000);
        tc_mast_started(&s, 3000);
        tc_mast_finished(&s, 3100, TC_MAST_READ, INTERVAL, RETRY);
        assert(tc_mast_due(&s) == 13000);
    }
}

/* Between reads a request is due now; a sooner read lowers the next one but
 * never pushes it back. */
static void requests_between_reads(void) {
    struct tc_mast_schedule s = fresh();
    tc_mast_started(&s, 1000);
    tc_mast_finished(&s, 1100, TC_MAST_READ, INTERVAL, RETRY);
    tc_mast_soon(&s, 4000);
    assert(tc_mast_due(&s) == 4000);
    tc_mast_soon(&s, 9000);
    assert(tc_mast_due(&s) == 4000);
    tc_mast_request(&s, 2000);
    assert(tc_mast_due(&s) == 2000);
    tc_mast_request(&s, 2500);
    assert(tc_mast_due(&s) == 2000);
}

int main(void) {
    first_read();
    cadence_from_the_start();
    failures_retry();
    owner_change();
    request_during_a_read();
    requests_between_reads();
    return 0;
}
