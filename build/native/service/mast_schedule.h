#ifndef TC_SERVICE_MAST_SCHEDULE_H
#define TC_SERVICE_MAST_SCHEDULE_H

/* When the manager reads MaSt, the disk table diskd reports through ACPd: one
 * explicit schedule in place of a time that the read in flight overwrote
 * (README, "MaSt schedule"). Pure: no I/O, the caller passes the time, in
 * milliseconds.
 *
 *   event                               effect
 *   tc_mast_request(now)                a disk event, SIGHUP or a new diskd owner asks
 *                                       for a read now; while one runs, for the next as
 *                                       soon as it ends
 *   tc_mast_soon(at)                    a read no later than `at` (a disk change that
 *                                       waits to be confirmed)
 *   tc_mast_started(now)                a read started
 *   tc_mast_start_failed(now, retry)    it could not start: the next one `retry` later
 *   tc_mast_finished(now, outcome,      it ended. Read: the next one `interval` after
 *                    interval, retry)   this one started, so a slow read does not push
 *                                       the polls apart. Failed: `retry` after it
 *                                       ended. Stopped by a diskd owner change: at once
 *                                       (the read waits for the new owner to be ready).
 *                                       A request while it ran makes the next one due
 *                                       at once, whatever the outcome.
 *
 * tc_mast_due is -1 while a read runs: its end decides the next. */
enum tc_mast_outcome { TC_MAST_READ, TC_MAST_FAILED, TC_MAST_OWNER_CHANGED };
struct tc_mast_schedule {
    long long at;      /* the next read is due then */
    long long started; /* the read in flight started then; -1: none */
    int requested;     /* a read was asked for while one ran */
};
void tc_mast_init(struct tc_mast_schedule *);
void tc_mast_request(struct tc_mast_schedule *, long long now);
void tc_mast_soon(struct tc_mast_schedule *, long long at);
void tc_mast_started(struct tc_mast_schedule *, long long now);
void tc_mast_start_failed(struct tc_mast_schedule *, long long now, long long retry_ms);
void tc_mast_finished(struct tc_mast_schedule *, long long now, enum tc_mast_outcome, long long interval_ms,
                      long long retry_ms);
long long tc_mast_due(const struct tc_mast_schedule *);
#endif
