/* audit_schedule.h's table on a simulated clock. */
#include "service/audit_schedule.h"
#include <assert.h>

#define PERIOD 30000LL
#define RETRY 5000LL

static struct tc_audit_schedule fresh(void) {
    struct tc_audit_schedule s;
    tc_audit_schedule_init(&s);
    return s;
}

/* A manager that never audited audits at once; then every period. */
static void period(void) {
    struct tc_audit_schedule s = fresh();
    assert(tc_audit_due(&s, PERIOD, -1) == 0);
    tc_audit_started(&s, 1000);
    tc_audit_succeeded(&s);
    assert(tc_audit_due(&s, PERIOD, -1) == 31000);
}

/* Requests and standing wishes bring it forward, never push it back. */
static void earliest(void) {
    struct tc_audit_schedule s = fresh();
    tc_audit_started(&s, 0);
    tc_audit_request(&s, 20000);
    tc_audit_request(&s, 40000); /* a later wish does not undo an earlier one */
    assert(tc_audit_due(&s, PERIOD, -1) == 20000);
    assert(tc_audit_due(&s, PERIOD, 15000) == 15000);
    assert(tc_audit_due(&s, PERIOD, 25000) == 20000);
}

/* A request made while an audit runs is kept for the next one; one due by
 * its start is served by it, and one for later stays. */
static void requests_while_running(void) {
    struct tc_audit_schedule s = fresh();
    tc_audit_request(&s, 500);
    tc_audit_started(&s, 1000);
    assert(tc_audit_due(&s, PERIOD, -1) == 31000);
    tc_audit_request(&s, 1200); /* the audit started at 1000 may not see what changed at 1200 */
    tc_audit_succeeded(&s);
    assert(tc_audit_due(&s, PERIOD, -1) == 1200);

    s = fresh();
    tc_audit_request(&s, 3000); /* a second after the stopper signals */
    tc_audit_started(&s, 2000);
    tc_audit_succeeded(&s);
    assert(tc_audit_due(&s, PERIOD, -1) == 3000);
}

/* A failed audit is retried after its retry, not at the period, and nothing
 * audits sooner, not even a request or a deadline; a success lifts the
 * floor. */
static void retry(void) {
    struct tc_audit_schedule s = fresh();
    tc_audit_started(&s, 0);
    tc_audit_succeeded(&s);
    tc_audit_started(&s, 30000);
    tc_audit_failed(&s, 30100, RETRY);
    assert(tc_audit_due(&s, PERIOD, -1) == 35100);
    tc_audit_request(&s, 30200);
    assert(tc_audit_due(&s, PERIOD, 30300) == 35100);
    tc_audit_started(&s, 35100);
    tc_audit_succeeded(&s);
    assert(tc_audit_due(&s, PERIOD, -1) == 65100);
    assert(tc_audit_due(&s, PERIOD, 36000) == 36000);
    /* An audit that could not start: the requests it was to serve wait for
     * its retry, and the period still counts from the last one that ran. */
    tc_audit_request(&s, 37000);
    tc_audit_failed(&s, 37000, RETRY);
    assert(tc_audit_due(&s, PERIOD, -1) == 42000);
}

int main(void) {
    period();
    earliest();
    requests_while_running();
    retry();
    return 0;
}
