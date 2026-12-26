#ifndef TC_SERVICE_STORAGE_SCHEDULE_H
#define TC_SERVICE_STORAGE_SCHEDULE_H
#include "../storage/settle.h"

/* When the manager's next storage pass is due, and whether the payload is
 * missing: one explicit schedule in place of separate flags and times (README,
 * "Storage schedule"). Pure: no I/O, the caller passes the time. Times are
 * milliseconds.
 *
 *   event                                   effect
 *   tc_storage_invalidate(now)              the inventory, the settings or a disk changed: a
 *                                           full pass is due now; the pass in flight is
 *                                           superseded and the retries start over
 *   tc_storage_reload(now, pending)         SIGHUP: a full pass, or the retries, due now
 *   tc_storage_listed(started)              MaSt gave a disk list; its read began at `started`
 *   tc_storage_hold(until)                  no pass before `until`: a disk that must settle
 *                                           first, or a pass that could not start
 *   tc_storage_tick(now, running)           the payload recheck, once due and no pass runs,
 *                                           asks for a full pass, not before a hold
 *   tc_storage_started()                    a pass started; it serves the generation current now
 *   tc_storage_finished(now, ok, ...)       the pass ended (outcome below)
 *
 * tc_storage_due is the earlier of the payload recheck and the pass due: a
 * full pass at `at`, else the retries the last pass left (`pending`) at their
 * retry time, not before `at`. The recheck only wakes the caller:
 * tc_storage_tick turns it into a full pass, not before a hold. A pass that
 * ended is
 *
 *   superseded  the generation moved on while it ran (an invalidate): nothing
 *               failed, so nothing backs off; the invalidate scheduled the next
 *   failed      it did not finish: its retry waits 1x, 3x, then 12x the retry
 *               time (tc_storage_retry_finish), and no pass starts before it
 *   done        it finished: the full pass is no longer due, the retries it
 *               left wait the next step of the same backoff (none left ends
 *               it: the next failure starts from 1x), and its payload
 *               finding feeds the verdict
 *
 * The payload verdict: missing once two finished passes at least the recheck
 * time apart found no payload (`absent`, a definite absence). The first such
 * pass schedules the recheck. The one that confirms it is a full pass over a
 * disk list whose read began after that: a pass for the retries looks only at
 * the volumes it retries, and an older list may lack a disk that has arrived
 * since. The recheck waits for such a list. A pass sooner than that, for a
 * settings change or a disk event, confirms nothing, and a pass that reaches
 * the verdict leaves no recheck to run. A pass that finds a payload ends the
 * episode. tc_storage_due returns -1 when no pass is due. */
struct tc_storage_schedule {
    int dirty;     /* a full pass is due */
    long long at;  /* no pass before this (a hold, or a failed pass's retry time),
                      until an invalidate or a reload asks for one now */
    struct tc_storage_retry retry;
    unsigned generation, serving; /* serving: the generation the pass in flight serves */
    long long absent_since;       /* the first pass that found no payload; -1: none */
    long long recheck_at;         /* the pass that may confirm it; 0: none */
    int missing;
    long long listed, serving_listed; /* when the latest list's read began, and that of the list the
                                         pass in flight uses; -1: none */
    int full;                         /* the pass in flight is a full one */
};

enum tc_storage_outcome { TC_STORAGE_DONE, TC_STORAGE_FAILED, TC_STORAGE_SUPERSEDED };

void tc_storage_schedule_init(struct tc_storage_schedule *);
void tc_storage_invalidate(struct tc_storage_schedule *, long long now);
void tc_storage_reload(struct tc_storage_schedule *, long long now, int pending);
void tc_storage_listed(struct tc_storage_schedule *, long long started);
void tc_storage_hold(struct tc_storage_schedule *, long long until);
void tc_storage_tick(struct tc_storage_schedule *, long long now, int running);
long long tc_storage_due(const struct tc_storage_schedule *, int pending);
/* Returns whether the pass is a full one (else it serves the retries). */
int tc_storage_started(struct tc_storage_schedule *);
/* The pass in flight serves the current generation: its result may be used. */
int tc_storage_current(const struct tc_storage_schedule *);
/* `ok`: the pass finished with a result; `pending`: retries it left;
 * `absent`: it found no payload, definitely. Returns the outcome. */
enum tc_storage_outcome tc_storage_finished(struct tc_storage_schedule *, long long now, int ok, int pending,
                                            int absent, long long recheck_ms);
#endif
