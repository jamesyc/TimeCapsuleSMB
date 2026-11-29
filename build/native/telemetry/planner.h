#ifndef TC_TELEMETRY_PLANNER_H
#define TC_TELEMETRY_PLANNER_H
#include "telemetry.h"

/* When the daemon sends a heartbeat, and why: one machine for the boot
 * heartbeat, the scheduled one every TC_INTERVAL_SECONDS, the extra
 * "resource_high" one that health events request, and the report the
 * manager handed over (main.c). Times are seconds on the monotonic clock
 * (NetBSD's starts at boot). Pure: tests drive it with their own clock.
 *
 * A heartbeat is wanted while the boot one is not delivered, while a report
 * is held, once the next scheduled one is due, or (after boot) while health
 * requests one and the extra spacing has passed. It is allowed once
 * planner_due has passed. The first wanted of boot, report, resource_high
 * and scheduled goes: "boot" until the boot heartbeat is in (each daemon
 * start sends one, before any report), then the report under the manager's
 * reason, then "resource_high", else "scheduled". A delivered report or
 * resource_high is also the scheduled one: every delivery restarts the
 * schedule.
 *
 * Nothing outranks a held report for long: no failure hits one kind and
 * not another (every kind builds the same payload and posts it the same
 * way; a held workspace no longer holds a heartbeat back; manager reasons
 * stay under the server's 64 characters), so a report that keeps failing
 * means every heartbeat would.
 *
 * Which acp facts it may keep instead of reading acp (tc_attempt.facts,
 * struct tc_facts_reuse: a maximum age, and whether only a complete
 * collection counts) follows from last_failure, the latest counted failure
 * since a delivery, and the kind:
 *
 *   last failure      boot, scheduled         resource_high, report
 *   none              read                    under 12 h
 *   acp_unavailable   read                    read
 *   network, server   under 1 h, complete     under 12 h
 *   local_resource    any                     any
 *
 *   read             {0, 0}: a heartbeat on its own schedule reads afresh.
 *   acp_unavailable  the facts it kept name no router, so keeping them
 *                    fails the same way, whatever the kind.
 *   1 h, complete    {TC_FACTS_REUSE_SECONDS, 1}: acp is not what failed
 *                    (the POST, the server's answer, the nonce or building
 *                    the payload did), so a complete collection under an
 *                    hour old serves the retry instead of forking acp for
 *                    every retry of an outage; an outage that outlasts it
 *                    reads again on its next retry.
 *   12 h             {TC_INTERVAL_SECONDS, 0}: resource_high usually means
 *                    the device is short of processes, and a report comes
 *                    when it is in trouble (a stuck process, a buffer
 *                    stall, a disk that will not mount), so it forks no acp
 *                    while the last collection, complete or not, is under
 *                    the interval old. Every delivered heartbeat restarts
 *                    the schedule, so without the limit a chronic health
 *                    event's extras would keep the boot-time identity and
 *                    plan forever.
 *   any              {TC_FACTS_FOREVER, 0}: a device short of processes
 *                    forks no acp child while it has facts that name a
 *                    router; with none it tries once per retry, unless the
 *                    table is near full then (heartbeat_facts.h: no child).
 * Ages count from the last collection, whichever attempt made it, so the
 * planner keeps no clock of its own for them.
 *
 * Nothing goes before hold_until: the daemon holds its boot heartbeat
 * TC_BOOT_HOLD_SECONDS from its start. Early in boot ACPd's waMA holds a
 * placeholder and the network is often not up yet; a minute later the one
 * collection the boot heartbeat makes usually finds the hardware address
 * and its first POST goes through. The hold is not a failure: nothing is counted, and health
 * events noted meanwhile go out with the boot heartbeat. A restart that is
 * not a boot waits too; a minute does not matter there.
 *
 * After an attempt:
 *   delivered        clear every retry and the failure record; the next
 *                    scheduled heartbeat is TC_INTERVAL_SECONDS away, after
 *                    any heartbeat (the server hears from the device at
 *                    least that often). After resource_high: the spacing
 *                    goes back to TC_EXTRA_SPACING_SECONDS when a full
 *                    TC_EXTRA_QUIET_SECONDS passed since the last one; the
 *                    next waits the spacing, which then doubles up to
 *                    TC_EXTRA_SPACING_MAX_SECONDS.
 *   cancelled        nothing changes (the process is stopping)
 *   local_resource   the device is short of processes, descriptors or
 *                    memory, which free up within minutes: retry after
 *                    TC_HEARTBEAT_RETRY_SECONDS, TC_PLANNER_LOCAL_RETRIES
 *                    times in a row, then every TC_PLANNER_LOCAL_LATER_SECONDS
 *   acp_unavailable,
 *   network, server  back off: TC_HEARTBEAT_RETRY_SECONDS doubling up to
 *                    TC_PLANNER_NET_RETRY_MAX_SECONDS. What waits caps it
 *                    when the next attempt is planned, not when the failure
 *                    happened (planner_due): while health requests a
 *                    heartbeat the wait is at most the extra spacing, and
 *                    while a report is held at most
 *                    TC_REPORT_RETRY_MAX_SECONDS, from the failure, so a
 *                    request or report that comes during a long outage
 *                    shortens the wait at once.
 * Facts that name no router are never kept, whatever the row says
 * (tc_heartbeat_facts_reusable), so every attempt after one reads acp
 * again: a device short of processes whose last read lost its identity
 * stays local_resource and on the local schedule, instead of failing
 * acp_unavailable on kept facts and growing the network back-off.
 * Every counted failure sets last_failure; delivery clears it; cancelled
 * leaves it. A held or uncleanable workspace is no failure: the daemon
 * sends the heartbeat without the lock (main.c, cycle_without_lock).
 * The two back-offs keep their own counters: a local failure does not reset
 * the network delay, any other failure ends the local run. Every failure but
 * cancelled is counted, by kind, until a heartbeat is delivered;
 * the heartbeat carries the count ("delivery"). Health crossings count only
 * once armed: after the boot heartbeat or TC_ARM_AFTER_SECONDS of uptime,
 * whichever comes first (a daemon restarted later in a boot is armed from
 * its start). */
#ifndef TC_FACTS_REUSE_SECONDS
#define TC_FACTS_REUSE_SECONDS 3600
#endif
#define TC_PLANNER_LOCAL_RETRIES 10
#define TC_PLANNER_LOCAL_LATER_SECONDS 300
#ifndef TC_PLANNER_NET_RETRY_MAX_SECONDS
#define TC_PLANNER_NET_RETRY_MAX_SECONDS 21600
#endif
#ifndef TC_EXTRA_SPACING_SECONDS
#define TC_EXTRA_SPACING_SECONDS 3600
#endif
#define TC_EXTRA_SPACING_MAX_SECONDS 43200
#define TC_EXTRA_QUIET_SECONDS 86400
#ifndef TC_BOOT_HOLD_SECONDS
#define TC_BOOT_HOLD_SECONDS 60
#endif
#ifndef TC_ARM_AFTER_SECONDS
#define TC_ARM_AFTER_SECONDS 900
#endif
/* A held report's back-off cap: the manager's reports used to retry every
 * minute; doubling to ten minutes costs a DNS lookup and a POST a try. */
#ifndef TC_REPORT_RETRY_MAX_SECONDS
#define TC_REPORT_RETRY_MAX_SECONDS 600
#endif

enum tc_attempt_kind { TC_ATTEMPT_NONE, TC_ATTEMPT_BOOT, TC_ATTEMPT_SCHEDULED, TC_ATTEMPT_EXTRA, TC_ATTEMPT_REPORT };
struct tc_attempt {
    enum tc_attempt_kind kind;
    const char *reason;
    struct tc_facts_reuse facts;
};

struct tc_planner {
    int boot_sent;
    enum tc_outcome last_failure; /* the latest counted failure since a delivery; DELIVERED: none */
    long next_scheduled, hold_until;
    long failed_at, net_delay; /* when last_failure happened; the uncapped network back-off */
    unsigned local_count;
    long spacing, next_extra_at, last_extra_at; /* last_extra_at < 0: none yet */
    long arm_after;
    struct tc_delivery delivery; /* the counted failures since the last delivery; every payload sends it */
};

/* hold_until: no attempt before it (0: none). */
void planner_init(struct tc_planner *p, long arm_after, long hold_until);
/* requests: health requests a heartbeat now (it wants resource_high, and
 * caps the back-off); report: the daemon holds a manager report (wanted,
 * and caps the back-off). A report attempt's reason is NULL: the caller
 * sends the report's own. */
struct tc_attempt planner_next(const struct tc_planner *p, long now, int requests, int report);
/* The earliest time an attempt may go: hold_until, or the last failure's
 * back-off as what waits now caps it. */
long planner_due(const struct tc_planner *p, int requests, int report);
void planner_finished(struct tc_planner *p, long now, const struct tc_attempt *a, enum tc_outcome outcome);
int planner_armed(const struct tc_planner *p, long now);
/* The outcome of a failure before the heartbeat is built: taking the
 * workspace lock or reading the nonce. Out of descriptors or memory is
 * local_resource; anything else is server (for the lock the daemon sends
 * without it instead, so only the nonce reaches that). */
enum tc_outcome tc_setup_outcome(int error);
#endif
