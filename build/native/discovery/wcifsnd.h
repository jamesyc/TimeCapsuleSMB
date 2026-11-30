#ifndef TC_WCIFSND_H
#define TC_WCIFSND_H
#include "../common/plan.h"
#include "../common/process.h"

/* The IPv4 addresses Apple's wcifsnd reads once, at startup:
 * addr_is_nbns_address over every interface, SMB link or not (a NAT-mode
 * WAN without disk sharing counts too), sorted so equal sets compare equal.
 * While the one it started with is gone, its child answers nothing or lists
 * the gone address (README, F22). ACPd starts it again when the LAN address changes (measured on the
 * bridge); a WAN address goes stale in the child the same way. The prefix
 * counts too: it sets the broadcast address the child read. Links share the
 * interface table's TC_MAX_ADDRS addresses, so a set always holds them all. */
struct nbns_addr { struct in_addr addr; uint32_t prefix; };
struct nbns_addrs {
    size_t count;
    struct nbns_addr at[TC_MAX_ADDRS];
};

/* Names belong to this child generation, not to the UDP client connection.
 * Each add is sent once per child: Apple's registrations are refcounted. A
 * negative reply is provisional (Apple completes the registration anyway);
 * only the reply deadline replaces the child. That deadline is
 * WCIFSND_FIRST_REPLY_MS until one reply wait times out, then
 * WCIFSND_REPLY_MS until a child registers with every reply inside
 * WCIFSND_FIRST_REPLY_MS.
 *
 * wcifsnd_dispatch alone moves the phase; wcifsnd_apply_plan only records
 * what the plan wants.
 *
 *   OFF -> STARTING -> INSPECTING -> REGISTERING -> ACTIVE
 *              ^           |  the child does not own its ports yet
 *              +-----------+
 *
 * OFF starts a child once native NBNS is wanted, the plan is validated, the
 * retry time has come and no inspection is left. A live phase (STARTING to
 * ACTIVE) goes to STOPPING when
 *   - a step fails: once the child is reaped, the next waits a doubling
 *     backoff;
 *   - native NBNS is no longer wanted: once it is reaped, the retry policy
 *     starts over;
 *   - a validated plan's addresses differ from those the child started
 *     with: once it is reaped, the next child starts at once.
 * STOPPING sends TERM, SIGKILL after WCIFSND_STOP_MS, and gives up on the
 * child (dispatch returns -1) WCIFSND_STOP_MS after that. */
enum wcifsnd_phase { WC_OFF, WC_STARTING, WC_INSPECTING, WC_REGISTERING, WC_ACTIVE, WC_STOPPING };
struct wcifsnd {
    enum wcifsnd_phase phase;
    pid_t child;
    struct tc_child inspection;
    int fd, desired, validated, killed, sent, record;
    /* An SMB link has an address Apple's wcifsnd answers NBNS on. Without
     * one no child is wanted. */
    int eligible;
    /* The stopping child failed: once it is reaped, back off. */
    int failed;
    int last_reply;  /* -1 none, 0..15 rcode, 16 malformed; for the timeout log */
    /* Doubles the retry backoff. Cleared when a child that stayed registered
     * for a minute goes, or when native NBNS is no longer wanted. */
    unsigned failures;
    /* A reply wait timed out: wait WCIFSND_REPLY_MS from now on. Cleared when
     * a child registers with no slow reply, or when native NBNS is no longer
     * wanted; how long a child lived says nothing about reply times. */
    int patient;
    /* This child had a reply come WCIFSND_FIRST_REPLY_MS or more after its
     * add. */
    int slow;
    uint16_t transaction;
    /* The wait before re-inspecting a starting child that does not yet own
     * its ports; it doubles each time. */
    long long inspect_ms;
    long long deadline, wake, active_since, inspection_limit;
    /* The addresses the latest plan would give a child, read only while
     * that plan is validated, and those the current child started with
     * (kept after it is reaped until the next one starts). */
    struct nbns_addrs plan_addrs, child_addrs;
    char name[16];
    unsigned char request[68];
    char inspection_output[4096];
};
void wcifsnd_init(struct wcifsnd *w, const char *name);
void wcifsnd_apply_plan(struct wcifsnd *w, const struct device_plan *plan);
void wcifsnd_prepare(struct wcifsnd *w, fd_set *reads, int *maxfd, long long *deadline);
/* Ordinary NBNS failures retry locally. -1 means child cleanup is unsafe and
 * asks the manager to replace the entire discovery generation. */
int wcifsnd_dispatch(struct wcifsnd *w, const fd_set *reads, long long now);
void wcifsnd_shutdown(struct wcifsnd *w);
/* The nbns= state in discovery's process title: ready (names registered),
 * starting (a child is coming up, registering or being replaced), disabled
 * (diskless), none (a validated plan gives Apple's wcifsnd no address to
 * answer on) or waiting (anything else: no plan yet, or between retries). */
const char *wcifsnd_readiness(const struct wcifsnd *w, int diskless);
#endif
