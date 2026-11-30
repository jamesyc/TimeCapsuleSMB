#ifndef TC_SERVICE_LIFECYCLE_H
#define TC_SERVICE_LIFECYCLE_H

/* A supervised program's lifecycle: one explicit state machine for every
 * role the manager runs (README, "Program lifecycle"). It decides when the
 * program may start (its launch gate) and, for a program judged by its
 * listeners (smbd and rsync), what clients can reach and when a missing
 * listener restarts it. It does no I/O; the caller passes the time and what
 * it saw.
 *
 * Launch gate, every role:
 *
 *   event                                  retry_at                  failures
 *   launch failed (fork)                   now + RELAUNCH            -
 *   exited, ran under RAN_LONG             now + RETRY << failures   +1, up to 6
 *   exited, ran RAN_LONG or more           now + RETRY << 1          1
 *   refused (its RAM copy is damaged)      now (the image's wait)    -
 *   stopped as the manager asked           -                         -
 *   restarted for its listeners            now + RELAUNCH            -
 *
 * Readiness, a program judged by its listeners. It answers once it has any
 * required listener, and is advertised, reloaded and lock-checked while it
 * does; what is missing decides when it is restarted:
 *
 *   state     event                                    next
 *   STOPPED   started                                  SILENT (deadline: the start window)
 *   running   every required listener                  SERVING
 *   SILENT    some                                     PARTIAL (same deadline)
 *   PARTIAL   none                                     SILENT (same deadline)
 *   SERVING   some or none                             PARTIAL or SILENT (deadline: READY, by loss)
 *   SILENT    none, at the deadline                    restart (missing)
 *   PARTIAL   some, at the deadline, no clients        restart (missing)
 *   PARTIAL   some, at the deadline, clients           DEFERRED
 *   DEFERRED  no clients left                          restart (idle)
 *   DEFERRED  clients, DEFER_MAX after deferring       restart (ceiling)
 *   DEFERRED  none                                     restart (silent)
 *   any       the leader exited, or stop               STOPPED
 *
 * The start window is READY, doubled for each restart for missing listeners
 * up to READY_MAX: a program that keeps missing one (another program holds
 * the port for one family, or an rsync built without IPv6) restarts at 2, 4,
 * 8 minutes and so on, then hourly, and is advertised for the family it
 * answers meanwhile. A complete program that loses a listener gets READY
 * whatever the count. STEADY of SERVING clears the count. Clients are the
 * program's established TCP connections on its port (inspect.h
 * tc_tcp_clients): a restart waits for them, up to DEFER_MAX, as a Mac keeps
 * a mounted share's connection for days. An audit that read the clients
 * but not the listeners passes them to tc_lifecycle_unobserved, which acts
 * only at a deadline or on a wait for clients; an audit that did not run
 * changes nothing. */

/* How long a started smbd or rsync first has to bind its listeners, and how
 * long a lost one is waited for. smbd writes its log to the data disk as it
 * starts, and on an HFS volume with under about 2 GiB free each new block
 * takes 10 s (2 TB, NetBSD 4) to 29 s (4 TB, NetBSD 6), apparently a scan of
 * the whole allocation bitmap. A start with debug logging off allocates one
 * or two blocks; one with it on took 31-49 s on that 2 TB disk. Deploy and
 * Activate wait 200 s and doctor 180 s for smbd, so keep this below both: a
 * fresh manager starts with no count, and only later starts get the longer
 * windows. */
#ifndef TC_ROLE_READY_MS
#define TC_ROLE_READY_MS 120000
#endif
#ifndef TC_ROLE_READY_MAX_MS
#define TC_ROLE_READY_MAX_MS 3600000
#endif
#ifndef TC_ROLE_STEADY_MS
#define TC_ROLE_STEADY_MS 600000
#endif
/* How often a program is looked at for READY after its wait began (a start
 * or a loss): a start or a returning listener is seen within a second. Past
 * that, the caller's normal audits and the deadline. */
#ifndef TC_ROLE_FAST_POLL_MS
#define TC_ROLE_FAST_POLL_MS 1000
#endif
/* The longest a restart for a missing listener waits for clients. */
#ifndef TC_ROLE_DEFER_MAX_MS
#define TC_ROLE_DEFER_MAX_MS 86400000
#endif
/* The exit backoff's unit, doubled per exit; a program that ran RAN_LONG
 * before it exited starts the count over. */
#ifndef TC_ROLE_RETRY_MS
#define TC_ROLE_RETRY_MS 1000
#endif
#define TC_ROLE_RAN_LONG_MS 60000
/* The wait before starting again after a failed launch or a restart for
 * listeners. */
#ifndef TC_ROLE_RELAUNCH_MS
#define TC_ROLE_RELAUNCH_MS 5000
#endif

enum tc_life_state {
    TC_LIFE_STOPPED,
    TC_LIFE_RUNNING, /* running, not judged by listeners */
    TC_LIFE_SILENT,
    TC_LIFE_PARTIAL,
    TC_LIFE_SERVING,
    TC_LIFE_DEFERRED
};
/* What began the current wait for listeners. */
enum tc_life_cause { TC_LIFE_BY_START, TC_LIFE_BY_LOSS };
enum tc_life_clients { TC_LIFE_CLIENTS_NONE, TC_LIFE_CLIENTS_SOME, TC_LIFE_CLIENTS_UNKNOWN };
enum tc_life_restart {
    TC_LIFE_KEEP,
    TC_LIFE_RESTART_MISSING, /* its deadline passed with a listener missing */
    TC_LIFE_RESTART_UNREAD,  /* its deadline passed with its listeners unread */
    TC_LIFE_RESTART_IDLE,    /* it waited for its clients, and they are gone */
    TC_LIFE_RESTART_CEILING, /* it waited DEFER_MAX for its clients */
    TC_LIFE_RESTART_SILENT   /* waiting for its clients, it lost every listener */
};
/* How a reaped program ended, as the caller saw it, and as the gate took it. */
enum tc_life_end { TC_LIFE_EXITED, TC_LIFE_REFUSED, TC_LIFE_STOPPED_AS_ASKED };

struct tc_lifecycle {
    enum tc_life_state state;
    int judged;  /* by its listeners */
    int running; /* its leader is alive */
    /* The launch gate. */
    long long retry_at, started;
    unsigned failures;
    int stop_requested;
    /* Readiness. */
    enum tc_life_cause cause;
    long long waiting_since, deadline, serving_since, deferred_since;
    /* Restarts for missing listeners since the last steady SERVING. */
    unsigned misses;
};

void tc_lifecycle_init(struct tc_lifecycle *, int judged);
/* The start window after misses restarts. */
long long tc_lifecycle_window(unsigned misses);
int tc_lifecycle_may_start(const struct tc_lifecycle *, long long now);
void tc_lifecycle_launch_failed(struct tc_lifecycle *, long long now);
void tc_lifecycle_started(struct tc_lifecycle *, long long now);
/* The manager stops it. */
void tc_lifecycle_stop(struct tc_lifecycle *);
/* Its leader exited; its process group may still drain. */
void tc_lifecycle_leader_exited(struct tc_lifecycle *);
/* Its whole group is gone. end is EXITED or REFUSED as the exit status says;
 * returns how the gate took it (STOPPED_AS_ASKED when the manager stopped
 * it). */
enum tc_life_end tc_lifecycle_reaped(struct tc_lifecycle *, enum tc_life_end, long long now);
/* present and required are listener bit masks (inspect.h's families). A
 * restart leaves it STOPPED with its stop requested: the caller stops the
 * child. */
enum tc_life_restart tc_lifecycle_observe(struct tc_lifecycle *, unsigned present, unsigned required,
                                          enum tc_life_clients, long long now);
/* An audit that read its clients but could not read its listeners. */
enum tc_life_restart tc_lifecycle_unobserved(struct tc_lifecycle *, enum tc_life_clients, long long now);
/* When it next needs an audit, given when the last one started (-1 for
 * none), or -1 for the caller's normal cadence: FAST_POLL after the last one
 * for READY after its wait began, then its deadline or its wait's ceiling,
 * never sooner than FAST_POLL after the last one. Anchored to the last audit,
 * not the current time, so it comes due. */
long long tc_lifecycle_poll_at(const struct tc_lifecycle *, long long last_audit);
/* Whether its next judgment can read its clients: one that may meet its
 * deadline or waits for them. The audit counts them only then. */
static inline int tc_lifecycle_needs_clients(const struct tc_lifecycle *s) {
    return s->state == TC_LIFE_SILENT || s->state == TC_LIFE_PARTIAL || s->state == TC_LIFE_DEFERRED;
}
/* Whether clients can reach it: advertise it, reload it, check its locks. */
static inline int tc_lifecycle_answers(const struct tc_lifecycle *s) {
    return s->state == TC_LIFE_PARTIAL || s->state == TC_LIFE_SERVING || s->state == TC_LIFE_DEFERRED;
}
#endif
