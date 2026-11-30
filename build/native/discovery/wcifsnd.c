#include "wcifsnd.h"
#include "../common/log.h"
#include "../service/inspect.h"

/* Only test builds may substitute a fake child/port or shorten deadlines. */
#ifndef TC_NATIVE_TEST
#undef WCIFSND_PATH
#undef WCIFSND_FALLBACK_PATH
#undef WCIFSND_PORT
#undef WCIFSND_START_MS
#undef WCIFSND_INSPECT_MS
#undef WCIFSND_REPLY_MS
#undef WCIFSND_FIRST_REPLY_MS
#undef WCIFSND_STOP_MS
#undef WCIFSND_RETRY_MS
#endif
/* boot.sh replaces /sbin/wcifsnd with a guard that exits at once, so ACPd's
 * own starts never take the NBNS ports from this child; its hard link to
 * Apple's binary at /usr/libexec/wcifsnd runs the daemon. /sbin/wcifsnd is
 * still Apple's binary where that link is missing: boot.sh could not make it,
 * or a boot.sh from before the guard started this runtime (an interrupted
 * deploy). */
#ifndef WCIFSND_PATH
#define WCIFSND_PATH "/usr/libexec/wcifsnd"
#endif
#ifndef WCIFSND_FALLBACK_PATH
#define WCIFSND_FALLBACK_PATH "/sbin/wcifsnd"
#endif
#ifndef WCIFSND_PORT
#define WCIFSND_PORT 922
#endif
#ifndef WCIFSND_START_MS
#define WCIFSND_START_MS 5000
#endif
#ifndef WCIFSND_INSPECT_MS
#define WCIFSND_INSPECT_MS 5000
#endif
/* Apple's own client (wcifsfs) gives each name 20 attempts of 5 s. A
 * registration normally completes in ~2 s, ~24 s through WINS. */
#ifndef WCIFSND_REPLY_MS
#define WCIFSND_REPLY_MS 100000
#endif
/* Apple's client resends every 5 s; ours sends each add once, because adds
 * are reference-counted. After a reboot the first add often gets no reply at
 * all, even with ACPd's own wcifsnd starts guarded off, and the replacement
 * child then registers in seconds. So an add waits this long until one reply
 * wait has timed out, then WCIFSND_REPLY_MS, which still allows a WINS server
 * that answers slower than this, until a child registers with every reply
 * inside this wait. A lease replaced soon after boot restarts the child, so a
 * reply lost at boot must not leave the next child on the long wait. */
#ifndef WCIFSND_FIRST_REPLY_MS
#define WCIFSND_FIRST_REPLY_MS 30000
#endif
#ifndef WCIFSND_STOP_MS
#define WCIFSND_STOP_MS 2000
#endif
/* Base of the doubling retry backoff after a failed child. */
#ifndef WCIFSND_RETRY_MS
#define WCIFSND_RETRY_MS 1000
#endif

static unsigned get16(const unsigned char *p) { return ((unsigned)p[0] << 8) | p[1]; }
static void put16(unsigned char *p, unsigned n) { p[0] = n >> 8; p[1] = n; }

static long long reply_ms(const struct wcifsnd *w) {
    return w->patient ? WCIFSND_REPLY_MS : WCIFSND_FIRST_REPLY_MS;
}

static void request_name(struct wcifsnd *w) {
    unsigned char name[16];
    const char *text = w->record == 1 ? "WORKGROUP" : w->name;
    size_t i;
    memset(name, ' ', 15);
    memcpy(name, text, strlen(text));
    name[15] = w->record == 2 ? 0x20 : 0;
    memset(w->request, 0, sizeof(w->request));
    put16(w->request, ++w->transaction);
    put16(w->request + 2, 0x2900);
    w->request[5] = w->request[11] = 1;
    w->request[12] = 32;
    for (i = 0; i < 16; i++) {
        w->request[13 + 2*i] = 'A' + (name[i] >> 4);
        w->request[14 + 2*i] = 'A' + (name[i] & 15);
    }
    put16(w->request + 46, 32); put16(w->request + 48, 1);
    put16(w->request + 50, 0xc00c);
    put16(w->request + 52, 32); put16(w->request + 54, 1);
    w->request[59] = 5;
    /* Apple private IPC: rdlength is little endian, PID is big endian.
     * This intentionally differs from public NBNS address registration. */
    w->request[60] = 6;
    if (w->record == 1) w->request[62] = 0x80;
    for (i = 0; i < 4; i++) w->request[64+i] = (unsigned long)getpid() >> (24-8*i);
    w->last_reply = -1;
}

/* Log label of the current record: machine<00>, WORKGROUP<00>, machine<20>. */
static const char *record_label(const struct wcifsnd *w, char *out, size_t size) {
    snprintf(out, size, "%s<%s>", w->record == 1 ? "WORKGROUP" : w->name, w->record == 2 ? "20" : "00");
    return out;
}

/* 0 = another transaction, 1 = success, -1 = not final. Apple's wcifsnd only
 * ever answers an add with 0xa800 or 0xa803 (rcode 3: a LAN defender objected
 * to one broadcast). 0xa803 changes no daemon state: the registration still
 * completes and 0xa800 follows on the same transaction, so anything but
 * success is provisional and only the deadline ends the wait. */
static int response(const struct wcifsnd *w, const unsigned char *p, size_t n) {
    if (n < 2 || get16(p) != w->transaction) return 0;
    return n == 62 && !memcmp(p + 12, w->request + 12, 34) &&
           get16(p + 4) == 0 && get16(p + 6) == 1 && !get16(p + 8) && !get16(p + 10) &&
           get16(p + 46) == 32 && get16(p + 48) == 1 && get16(p + 54) == 6 &&
           (get16(p + 2) & 0xf800) == 0xa800 && !(get16(p + 2) & 15) ? 1 : -1;
}

static struct sockaddr_in endpoint(unsigned port) {
    struct sockaddr_in a;
    memset(&a, 0, sizeof(a)); a.sin_family = AF_INET;
    a.sin_port = htons(port); a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    return a;
}

static void stop_child(struct wcifsnd *w, long long now) {
    if (w->fd >= 0) { close(w->fd); w->fd = -1; }
    if (w->inspection.group) tc_child_stop(&w->inspection, now, 1);
    if (w->phase == WC_STOPPING) return;
    if (w->child > 0) {
        (void)kill(w->child, SIGTERM);
        w->phase = WC_STOPPING; w->killed = 0;
        w->deadline = now + WCIFSND_STOP_MS; w->wake = now;
    } else w->phase = WC_OFF;
}

/* Ends the current child's generation. A child that stayed registered for a
 * minute resets the backoff, however its generation ends. */
static void end_generation(struct wcifsnd *w, long long now) {
    if (w->active_since >= 0 && now - w->active_since >= 60000) w->failures = 0;
    w->active_since = -1;
    stop_child(w, now);
}

/* Once a failed generation's child is gone. Apple adds are reference-counted
 * and survive client exit, so a lost ACK must never cause another add to
 * that native child: it is reaped first, and the next child starts with
 * empty native registration state. Bonjour keeps its independent
 * mDNSResponder connections. */
static void schedule_retry(struct wcifsnd *w, long long now) {
    w->failed = 0;
    if (w->failures < 6) w->failures++;
    w->wake = now + ((long long)WCIFSND_RETRY_MS << w->failures);
    timestamped_fprintf(stderr, "wcifsnd: retry in %lld ms\n", w->wake - now);
}

static void fail(struct wcifsnd *w, const char *why, long long now) {
    if (w->failed) return;
    timestamped_fprintf(stderr, "wcifsnd: %s; replacing native child\n", why);
    end_generation(w, now);
    if (w->phase == WC_OFF) schedule_retry(w, now);  /* no child left to reap */
    else w->failed = 1;
}

static int addr_order(const void *a, const void *b) {
    const struct nbns_addr *x = a, *y = b;
    uint32_t p = ntohl(x->addr.s_addr), q = ntohl(y->addr.s_addr);
    if (p != q) return p < q ? -1 : 1;
    return x->prefix < y->prefix ? -1 : x->prefix > y->prefix;
}

/* Fills out with the addresses a child started now would read, from every
 * interface. Returns how many are on SMB links: only those make native NBNS
 * wanted. */
static size_t plan_nbns_addrs(struct nbns_addrs *out, const struct device_plan *p) {
    size_t i, j, smb = 0;
    memset(out, 0, sizeof(*out));
    for (i = 0; i < p->link_count; i++) {
        const struct link_plan *link = &p->links[i];
        for (j = 0; j < link->addr_count && out->count < TC_MAX_ADDRS; j++) {
            if (!addr_is_nbns_address(link->link.flags, link->addrs, link->addr_count, j)) continue;
            out->at[out->count].addr = link->addrs[j].v4;
            out->at[out->count++].prefix = link->addrs[j].prefix;
            if (link->mask & SVC_SMB) smb++;
        }
    }
    qsort(out->at, out->count, sizeof(out->at[0]), addr_order);
    return smb;
}

static int same_addrs(const struct nbns_addrs *a, const struct nbns_addrs *b) {
    return a->count == b->count && !memcmp(a->at, b->at, a->count * sizeof(a->at[0]));
}

/* For the log: "none", or up to three addresses and how many more. A public
 * address (a NAT-mode WAN lease) shows as "public": users paste this log into
 * issues, and doctor sends its tail with failure reports. */
static const char *addrs_text(const struct nbns_addrs *s, char *out, size_t size) {
    size_t i, used = 0;
    snprintf(out, size, "none");
    for (i = 0; i < s->count && i < 3 && used < size; i++) {
        char text[INET_ADDRSTRLEN];
        if (addr4_kind(s->at[i].addr.s_addr) == ADDR_GLOBAL) snprintf(text, sizeof(text), "public");
        else if (!inet_ntop(AF_INET, &s->at[i].addr, text, sizeof(text))) snprintf(text, sizeof(text), "invalid");
        used += (size_t)snprintf(out + used, size - used, "%s%s/%u", i ? ", " : "", text, (unsigned)s->at[i].prefix);
    }
    if (s->count > 3 && used < size)
        snprintf(out + used, size - used, " and %lu more", (unsigned long)(s->count - 3));
    return out;
}

static int live(const struct wcifsnd *w) { return w->phase != WC_OFF && w->phase != WC_STOPPING; }

/* Moves the child toward what the last plan wants. It runs before the child
 * is reaped, while its PID cannot be reused: a child the plan no longer
 * wants, or one whose addresses changed, is stopped, not failed, even when
 * it has just exited, and gets no backoff. */
static void reconcile(struct wcifsnd *w, long long now) {
    if (!w->desired) {
        /* Not logged at shutdown, which keeps the addresses; a diskless
         * discovery never starts a child. */
        if (live(w) && !w->eligible) {
            char had[128];
            timestamped_fprintf(stderr, "wcifsnd: no SMB link has an address Apple's wcifsnd answers on "
                                "(the child started with %s); stopping native child\n",
                                addrs_text(&w->child_addrs, had, sizeof(had)));
        }
        /* A later start is a new boot of native NBNS. */
        w->failed = 0; w->failures = 0; w->patient = 0; w->active_since = -1;
        stop_child(w, now);
        if (w->phase == WC_OFF) w->wake = 0;
    } else if (live(w) && w->validated && !same_addrs(&w->child_addrs, &w->plan_addrs)) {
        /* Apple's child keeps the addresses it started with: a SIGHUP adds
         * new ones but never drops a gone one, and with the address it
         * started with gone it answers nothing or lists the gone address
         * (F22). ACPd starts wcifsnd again when the LAN address changes;
         * this does so for any interface, since the child read them all.
         * Not a failure: the next child starts at once, and nothing more is
         * sent to this one. */
        char from[128], to[128];
        addrs_text(&w->child_addrs, from, sizeof(from));
        addrs_text(&w->plan_addrs, to, sizeof(to));
        /* The texts match when only a public address, or one past the first
         * three, changed. */
        if (strcmp(from, to))
            timestamped_fprintf(stderr, "wcifsnd: NBNS addresses changed from %s to %s; restarting native child\n", from, to);
        else
            timestamped_fprintf(stderr, "wcifsnd: NBNS addresses changed (a public address, or one past the first "
                                "three, now %s); restarting native child\n", to);
        end_generation(w, now);
    }
}

void wcifsnd_init(struct wcifsnd *w, const char *name) {
    size_t i;
    memset(w, 0, sizeof(*w)); w->fd = -1; w->active_since = -1;
    w->inspection.lifetime = w->inspection.output = -1;
    snprintf(w->name, sizeof(w->name), "%s", name);
    for (i = 0; w->name[i]; i++) w->name[i] = toupper((unsigned char)w->name[i]);
    if (!strcmp(w->name, "WORKGROUP"))
        timestamped_fprintf(stderr, "wcifsnd: machine name matches WORKGROUP; omitting duplicate group name\n");
}

void wcifsnd_apply_plan(struct wcifsnd *w, const struct device_plan *p) {
    w->eligible = plan_nbns_addrs(&w->plan_addrs, p) > 0;
    /* Apple native NBNS is automatic; only live service eligibility gates it.
     * Apple's wcifsnd answers on no address of a device whose SMB links hold
     * only 169.254 beside 0.0.0.0 (no DHCP server), so none is started. */
    w->desired = w->name[0] && !p->options.diskless && w->eligible;
    /* Incomplete facts may retain a live native child, but every start and
     * restart must pass the validated-plan gate. */
    w->validated = p->status.validated;
}

void wcifsnd_prepare(struct wcifsnd *w, fd_set *reads, int *maxfd, long long *deadline) {
    if (w->inspection.group) {
        tc_child_prepare(&w->inspection, reads, maxfd, deadline);
        /* A retry cannot start until the old inspection has exited. Its
         * expired wake must not turn the shared discovery select into a spin. */
        if (w->phase == WC_OFF) return;
    }
    if (w->fd >= 0 && w->sent && w->phase == WC_REGISTERING) {
        FD_SET(w->fd, reads); if (w->fd > *maxfd) *maxfd = w->fd;
    }
    if ((w->phase != WC_OFF || (w->desired && w->validated)) && (*deadline < 0 || w->wake < *deadline))
        *deadline = w->wake;
}

static void spawn_child(struct wcifsnd *w, long long now) {
    int limit = getdtablesize();
    pid_t child = fork();
    if (child == 0) {
        int fd;
        sigset_t mask;
        sigemptyset(&mask); sigprocmask(SIG_SETMASK, &mask, NULL);
        signal(SIGTERM, SIG_DFL); signal(SIGINT, SIG_DFL); signal(SIGPIPE, SIG_DFL);
        signal(SIGHUP, SIG_DFL); signal(SIGCHLD, SIG_DFL); signal(SIGALRM, SIG_DFL);
        alarm(0);
        fd = open("/dev/null", O_RDWR);
        if (fd < 0 || dup2(fd, 0) < 0 || dup2(fd, 1) < 0 || dup2(fd, 2) < 0) _exit(126);
        /* The dns_sd stub does not mark all IPC sockets CLOEXEC. Closing
         * all inherited descriptors prevents a child retaining Bonjour refs. */
        for (fd = 3; fd < limit; fd++) close(fd);
        execl(WCIFSND_PATH, "wcifsnd", (char *)NULL);
        execl(WCIFSND_FALLBACK_PATH, "wcifsnd", (char *)NULL);
        _exit(127);
    }
    if (child < 0) { fail(w, "fork failed", now); return; }
    w->child = child; w->phase = WC_STARTING; w->child_addrs = w->plan_addrs;
    w->deadline = now + WCIFSND_START_MS; w->wake = now + 100; w->inspect_ms = 100;
    w->record = 0; w->sent = 0; w->slow = 0; w->active_since = -1;
}

/* The registration client: an ephemeral port connected to the child's
 * control port, opened once the child owns that port. */
static int open_client(struct wcifsnd *w) {
    struct sockaddr_in a = endpoint(0);
    w->fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (w->fd < 0 || w->fd >= FD_SETSIZE) return -1;
    if (fcntl(w->fd, F_SETFD, FD_CLOEXEC) || fcntl(w->fd, F_SETFL, O_NONBLOCK) ||
        bind(w->fd, (struct sockaddr *)&a, sizeof(a))) return -1;
    a = endpoint(WCIFSND_PORT);
    return connect(w->fd, (struct sockaddr *)&a, sizeof(a));
}

static int observe_child(struct wcifsnd *w, long long now) {
    int status;
    pid_t child = w->child, got;
    char reason[160];
    if (child <= 0) return 0;
    got = waitpid(child, &status, WNOHANG);
    if (got == 0 || (got < 0 && errno == EINTR)) return 0;
    if (got < 0 && errno != ECHILD) {
        timestamped_fprintf(stderr, "wcifsnd: waitpid failed; cannot safely replace child\n");
        return -1;
    }
    int stopping = w->phase == WC_STOPPING;
    w->child = 0; w->phase = WC_OFF; w->wake = 0;
    if (stopping) {
        if (w->failed) schedule_retry(w, now);
    } else {
        if (got == child && WIFEXITED(status) && !WEXITSTATUS(status))
            snprintf(reason, sizeof(reason), "child %ld exited with status 0 (Apple wcifsnd exits 0 when UDP 137/138/922/923 is already bound)", (long)child);
        else if (got == child && WIFEXITED(status))
            snprintf(reason, sizeof(reason), "child %ld exited with status %d", (long)child, WEXITSTATUS(status));
        else if (got == child && WIFSIGNALED(status))
            snprintf(reason, sizeof(reason), "child %ld killed by signal %d", (long)child, WTERMSIG(status));
        else
            snprintf(reason, sizeof(reason), "child %ld disappeared without wait status", (long)child);
        fail(w, reason, now);
    }
    return 1;
}

int wcifsnd_dispatch(struct wcifsnd *w, const fd_set *reads, long long now) {
    reconcile(w, now);
    if (observe_child(w, now) < 0) return -1;
    if (w->inspection.group) {
        if (tc_child_poll(&w->inspection, now)) {
            int inspected = !w->inspection.stopping && tc_child_ok(&w->inspection);
            int owned = 0;
            if (inspected) {
                w->inspection_output[w->inspection.used] = 0;
                owned = tc_native_nbns_sockets_present(w->inspection_output, w->child, WCIFSND_PORT);
            }
            tc_child_close(&w->inspection);
            if (w->phase == WC_INSPECTING) {
                if (!inspected) {
                    fail(w, "native socket ownership inspection failed", now);
                } else if (!owned) {
                    /* A starting child may not have bound every port yet.
                     * The doubling wait bounds how many fstats a slow start
                     * costs; the last inspection falls on the deadline. On
                     * a port another process holds, Apple's child exits. */
                    if (now >= w->deadline) {
                        fail(w, "native child did not bind UDP 137/138/922 before the start deadline", now);
                    } else {
                        w->phase = WC_STARTING; w->inspect_ms *= 2; w->wake = now + w->inspect_ms;
                        if (w->wake > w->deadline) w->wake = w->deadline;
                    }
                } else {
                    if (observe_child(w, now) < 0) return -1;
                    if (w->phase == WC_INSPECTING) {
                        if (open_client(w)) { fail(w, "registration socket unavailable", now); return 0; }
                        w->phase = WC_REGISTERING; w->deadline = now + reply_ms(w);
                        w->wake = now; request_name(w);
                    }
                }
            }
        } else if (now >= w->inspection_limit) {
            timestamped_fprintf(stderr, "wcifsnd: native socket inspection did not stop; replacing discovery generation\n");
            return -1;
        }
    }
    if (w->phase == WC_OFF) {
        if (!w->inspection.group && w->desired && w->validated && now >= w->wake) spawn_child(w, now);
        return 0;
    }
    if (w->phase == WC_STOPPING) {
        if (now >= w->deadline) {
            if (w->killed) {
                timestamped_fprintf(stderr, "wcifsnd: child did not exit after SIGKILL; replacing discovery generation\n");
                return -1;
            }
            (void)kill(w->child, SIGKILL); w->killed = 1;
            w->deadline = now + WCIFSND_STOP_MS;
        }
        w->wake = now + 100;
        return 0;
    }
    if (w->phase == WC_STARTING && now >= w->wake) {
        /* The child is ready once fstat shows it owns UDP 137, 138 and the
         * control port; a bound control port alone may belong to ACPd's
         * wcifsnd. Binding the control port to test it would hold the port
         * for an instant, and a child binding then fails (Apple's exits 0).
         * Inspect in our process group without blocking Bonjour's loop,
         * again until the start deadline. */
        char pid[32];
        char *argv[] = {TC_FSTAT_PATH, "-p", pid, NULL};
        snprintf(pid, sizeof(pid), "%ld", (long)w->child);
        if (tc_command_exec(&w->inspection, argv, w->inspection_output,
                            sizeof(w->inspection_output) - 1)) {
            fail(w, "native socket ownership inspection failed", now);
            return 0;
        }
        w->inspection.deadline = now + WCIFSND_INSPECT_MS;
        w->inspection_limit = now + WCIFSND_INSPECT_MS + TC_CHILD_GRACE_MS + 3000;
        w->phase = WC_INSPECTING;
        return 0;
    }
    if (w->phase == WC_INSPECTING) { w->wake = now + 100; return 0; }
    if (w->phase == WC_REGISTERING) {
        if (now >= w->deadline) {
            char why[160], label[24], last[48];
            if (w->last_reply < 0) snprintf(last, sizeof(last), "no reply");
            else if (w->last_reply > 15) snprintf(last, sizeof(last), "unexpected reply");
            else snprintf(last, sizeof(last), "reply rcode %d", w->last_reply);
            snprintf(why, sizeof(why), "registration of %s timed out after %lld ms (last %s)",
                     record_label(w, label, sizeof(label)), reply_ms(w), last);
            fail(w, why, now);
            /* Set after the log line above, which names the wait that just
             * expired: later adds wait WCIFSND_REPLY_MS until a child
             * registers with no slow reply. */
            w->patient = 1;
            return 0;
        }
        if (!w->sent && now >= w->wake) {
            ssize_t n = send(w->fd, w->request, sizeof(w->request), 0);
            if (n == (ssize_t)sizeof(w->request)) w->sent = 1;
            else if (n >= 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)) {
                fail(w, "registration send failed", now); return 0;
            }
        }
        if (w->sent && reads && FD_ISSET(w->fd, reads)) {
            unsigned char reply[512];
            ssize_t n = recv(w->fd, reply, sizeof(reply), 0);
            int result;
            if (n < 0) {
                if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) fail(w, "registration receive failed", now);
                return 0;
            }
            result = response(w, reply, (size_t)n);
            if (result < 0) {
                /* Logged once per record on purpose; the timeout message
                 * carries the last reply. Never resend: a later add to this
                 * child would add a reference once the name is registered. */
                unsigned flags = n >= 4 ? get16(reply + 2) : 0;
                int rcode = n == 62 && (flags & 0xf800) == 0xa800 && (flags & 15) ? (int)(flags & 15) : 16;
                char label[24];
                if (w->last_reply < 0) {
                    if (rcode < 16)
                        timestamped_fprintf(stderr, "wcifsnd: %s reply rcode %d; waiting for registration\n",
                                            record_label(w, label, sizeof(label)), rcode);
                    else
                        timestamped_fprintf(stderr, "wcifsnd: %s unexpected reply (%ld bytes, flags 0x%04x); waiting for registration\n",
                                            record_label(w, label, sizeof(label)), (long)n, flags);
                }
                w->last_reply = rcode;
            } else if (result > 0) {
                /* The add went out reply_ms before its deadline: patient
                 * cannot change while a child registers. */
                if (now - (w->deadline - reply_ms(w)) >= WCIFSND_FIRST_REPLY_MS) w->slow = 1;
                w->record++;
                if (w->record == 1 && !strcmp(w->name, "WORKGROUP")) w->record++;
                if (w->record == 3) {
                    w->phase = WC_ACTIVE; w->active_since = now;
                    if (!w->slow) w->patient = 0;
                    timestamped_fprintf(stderr, "wcifsnd: registered %s with Apple's native NetBIOS daemon\n", w->name);
                } else { request_name(w); w->sent = 0; w->deadline = now + reply_ms(w); }
            }
        }
        w->wake = now + (w->sent ? 1000 : 100);
        if (w->wake > w->deadline) w->wake = w->deadline;
    } else if (w->phase == WC_ACTIVE) w->wake = now + 1000;
    return 0;
}

void wcifsnd_shutdown(struct wcifsnd *w) {
    int i;
    w->desired = 0;  /* the next dispatch stops the child */
    for (i = 0; (w->child > 0 || w->inspection.group) && i < 50; i++) {
        struct timeval pause = {0, 100000};
        if (wcifsnd_dispatch(w, NULL, acp_monotonic_ms()) < 0) break;
        if (w->child > 0 || w->inspection.group) select(0, NULL, NULL, NULL, &pause);
    }
    if (w->inspection.group && w->inspection.pid > 0) {
        (void)kill(w->inspection.pid, SIGKILL);
        for (i = 0; w->inspection.group && i < 20; i++) {
            struct timeval pause = {0, 100000};
            if (tc_child_poll(&w->inspection, acp_monotonic_ms())) tc_child_close(&w->inspection);
            if (w->inspection.group) select(0, NULL, NULL, NULL, &pause);
        }
    }
}

const char *wcifsnd_readiness(const struct wcifsnd *w, int diskless) {
    if (w->phase == WC_ACTIVE) return "ready";
    if (w->phase != WC_OFF) return "starting";
    if (diskless) return "disabled";
    if (w->validated && !w->eligible) return "none";
    return "waiting";
}
