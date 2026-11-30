#ifndef TC_SERVICE_AUDIT_SCHEDULE_H
#define TC_SERVICE_AUDIT_SCHEDULE_H

/* When the manager's next audit is due: one explicit schedule in place of
 * writes to a single time from every place that wants an audit (README,
 * "Audit schedule"). Nothing overwrites another's wish, so no event can push
 * an audit later, and a wish made while an audit runs is kept for the next.
 *
 *   input                                          kind
 *   last start + the period                        built in
 *   an event: "audit by this time"                 tc_audit_request (kept until an audit starts at or after it)
 *   standing wishes, worked out live each pass     the caller's standing argument
 *   a failed or lost audit                         a retry at now + its retry, and no audit before it
 *
 * The next audit is due at the earliest of the period, the requests and the
 * standing wishes, but not before the retry after a failure. A failed audit
 * asks for its own retry: the requests it was to serve were due by its start,
 * so the retry serves them as soon as it may. Times are milliseconds; -1 is
 * none. Pure: no I/O, the caller passes the time. */
struct tc_audit_schedule {
    long long last_start, requested, retry_after;
};

void tc_audit_schedule_init(struct tc_audit_schedule *);
void tc_audit_request(struct tc_audit_schedule *, long long at);
/* An audit job started: it serves the requests due by now; one for later
 * (a second after the stopper signals) stays. */
void tc_audit_started(struct tc_audit_schedule *, long long now);
void tc_audit_succeeded(struct tc_audit_schedule *);
/* An audit that could not start, failed or lost its result: the next one
 * runs retry_ms later, not sooner. */
void tc_audit_failed(struct tc_audit_schedule *, long long now, long long retry_ms);
long long tc_audit_due(const struct tc_audit_schedule *, long long period_ms, long long standing);
#endif
