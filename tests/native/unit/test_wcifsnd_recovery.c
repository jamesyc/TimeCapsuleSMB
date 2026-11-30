#include "../../../build/native/discovery/wcifsnd.h"
#include <assert.h>

/* Drive production dispatch with synthetic time and syscall outcomes. Real
 * process/socket ownership is covered separately by test_wcifsnd.py. */
static int forks, signals, last_signal, wait_error, fork_error, socket_error, sockets;
static pid_t waited;
static pid_t fake_fork(void) { forks++; errno = fork_error; return fork_error ? -1 : 42; }
static pid_t fake_waitpid(pid_t pid, int *status, int options) {
    assert(pid == 42 && options == WNOHANG);
    *status = 0; errno = wait_error;
    return wait_error ? -1 : waited;
}
static int fake_kill(pid_t pid, int sig) {
    /* Never SIGHUP: Apple's refresh adds addresses but never drops one. */
    assert(pid == 42 && sig != SIGHUP); signals++; last_signal = sig; return 0;
}
static int fake_socket(int domain, int type, int protocol) {
    sockets++;
    if (socket_error) { errno = socket_error; return -1; }
    return socket(domain, type, protocol);
}
static int inspection_done, inspections, exec_error, owned;
static int fake_inspection_poll(struct tc_child *child, long long now) {
    (void)now;
    if (inspection_done) child->exited = 1; /* exit status 0 */
    return inspection_done;
}
static int fake_command_exec(struct tc_child *child, char *const argv[], void *out, size_t capacity) {
    (void)argv; (void)out; (void)capacity;
    inspections++;
    if (exec_error) return -1;
    child->group = 77; child->nested = 1;
    return 0;
}
#define fork fake_fork
#define waitpid fake_waitpid
#define kill fake_kill
#define socket fake_socket
#define tc_child_poll fake_inspection_poll
#define tc_command_exec fake_command_exec
#include "../../../build/native/discovery/wcifsnd.c"
#undef tc_child_poll
#undef tc_command_exec

int tc_native_nbns_sockets_present(const char *text, pid_t pid, unsigned control_port) {
    (void)text; (void)pid; (void)control_port;
    return owned;
}

static void init(struct wcifsnd *w) {
    wcifsnd_init(w, "machine");
    w->desired = w->validated = 1;
    forks = signals = last_signal = wait_error = fork_error = socket_error = sockets = 0;
    inspection_done = inspections = exec_error = 0; owned = 1;
    waited = 0;
}

static void retry_deadlines(void) {
    struct wcifsnd w;
    long long now = 100, delay;
    unsigned i;
    init(&w);
    for (i = 1; i <= 8; i++) {
        w.child = 42; w.phase = WC_REGISTERING;
        fail(&w, "injected failure", now);
        fail(&w, "same failure", now); /* One attempt, one increment. */
        assert(w.phase == WC_STOPPING && w.failed && signals == (int)i);
        waited = 42;                   /* the retry waits from the reap */
        assert(!wcifsnd_dispatch(&w, NULL, now));
        waited = 0;
        delay = 1000LL << (i < 6 ? i : 6);
        assert(!w.failed && w.wake == now + delay && w.failures == (i < 6 ? i : 6));
        long long deadline = -1;
        int maxfd = -1;
        fd_set reads;
        FD_ZERO(&reads); wcifsnd_prepare(&w, &reads, &maxfd, &deadline);
        assert(deadline == w.wake && maxfd == -1);
        assert(!wcifsnd_dispatch(&w, NULL, w.wake - 1) && forks == (int)i - 1);
        assert(!wcifsnd_dispatch(&w, NULL, w.wake) && forks == (int)i);
        assert(w.child == 42 && w.phase == WC_STARTING);
        now = w.wake + 1;
    }
    w.child = 0; w.phase = WC_ACTIVE; w.active_since = now - 59999;
    fail(&w, "short-lived success", now);
    assert(!wcifsnd_dispatch(&w, NULL, now) && w.wake == now + 64000);
    w.phase = WC_ACTIVE; w.active_since = now - 60000;
    fail(&w, "healthy interval", now);
    assert(!wcifsnd_dispatch(&w, NULL, now) && w.wake == now + 2000 && w.failures == 1);
}

static void cleanup_before_retry(void) {
    struct wcifsnd w;
    init(&w); w.child = 42; w.phase = WC_ACTIVE;
    fail(&w, "lost acknowledgement", 100);
    assert(w.phase == WC_STOPPING && last_signal == SIGTERM);
    assert(!wcifsnd_dispatch(&w, NULL, 2099) && signals == 1 && !forks);
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && last_signal == SIGKILL && !forks);
    assert(!wcifsnd_dispatch(&w, NULL, 4099) && signals == 2 && !forks);
    assert(wcifsnd_dispatch(&w, NULL, 4100) == -1 && !forks);

    init(&w); w.child = 42; w.phase = WC_REGISTERING;
    fail(&w, "partial registration", 100);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 250));
    assert(w.phase == WC_OFF && w.child == 0 && w.wake == 2250 && !forks);
    waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 2250) && forks == 1);
    assert(w.record == 0 && !w.sent);
}

static void stopped_inspection_defers_retry(void) {
    struct wcifsnd w;
    fd_set reads;
    int maxfd = -1;
    long long deadline = -1;
    init(&w);
    w.child = 42; w.phase = WC_INSPECTING;
    w.inspection.group = 77; w.inspection.nested = 1;
    w.inspection.lifetime = w.inspection.output = -1;
    w.inspection_limit = 20000;
    waited = 42; /* Native child exits while the inspector ignores TERM. */
    assert(!wcifsnd_dispatch(&w, NULL, 100));
    assert(w.phase == WC_OFF && !w.child && w.inspection.stopping);
    assert(w.wake == 2100 && w.inspection.deadline == 10100 && !forks);

    FD_ZERO(&reads);
    wcifsnd_prepare(&w, &reads, &maxfd, &deadline);
    assert(deadline == 10100 && deadline > w.wake);
    assert(!wcifsnd_dispatch(&w, NULL, 3100) && !forks);
    deadline = -1;
    wcifsnd_prepare(&w, &reads, &maxfd, &deadline);
    assert(deadline == 10100); /* No expired retry deadline or busy select. */

    inspection_done = 1;
    assert(!wcifsnd_dispatch(&w, NULL, 5100));
    assert(!w.inspection.group && forks == 1 && w.child == 42);
}

/* A starting child is ready once fstat shows it owns its ports. Discovery
 * never binds the control port to test it: a child binding at that moment
 * would fail. Until the start deadline it inspects again after a wait that
 * starts at 200 ms and doubles. */
static void starting_child_is_inspected_until_it_owns_its_ports(void) {
    struct wcifsnd w;
    init(&w);
    assert(!wcifsnd_dispatch(&w, NULL, 1000) && forks == 1);
    assert(w.phase == WC_STARTING && w.deadline == 6000 && w.wake == 1100);
    assert(!wcifsnd_dispatch(&w, NULL, 1099) && !inspections);
    assert(!wcifsnd_dispatch(&w, NULL, 1100) && inspections == 1 && w.phase == WC_INSPECTING);
    assert(!wcifsnd_dispatch(&w, NULL, 1200) && inspections == 1); /* one at a time */

    owned = 0; inspection_done = 1;            /* not bound yet */
    assert(!wcifsnd_dispatch(&w, NULL, 1300));
    assert(w.phase == WC_STARTING && w.wake == 1500 && !w.failed && !w.inspection.group);
    inspection_done = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 1499) && inspections == 1);
    assert(!wcifsnd_dispatch(&w, NULL, 1500) && inspections == 2);
    inspection_done = 1;                       /* still not bound: twice the wait */
    assert(!wcifsnd_dispatch(&w, NULL, 1600) && w.phase == WC_STARTING && w.wake == 2000);
    inspection_done = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 2000) && inspections == 3);

    owned = 1; inspection_done = 1;            /* bound: register */
    assert(!sockets);
    assert(!wcifsnd_dispatch(&w, NULL, 2100));
    assert(w.phase == WC_REGISTERING && w.fd >= 0 && sockets == 1 && !w.failed);
    assert(w.deadline == 2100 + reply_ms(&w) && forks == 1);
    close(w.fd); w.fd = -1;

    w.child = 0; w.phase = WC_OFF; w.wake = 0; /* the next child starts at 100 ms again */
    assert(!wcifsnd_dispatch(&w, NULL, 3000) && forks == 2 && w.inspect_ms == 100 && w.wake == 3100);

    init(&w);                                  /* never owned by the deadline */
    assert(!wcifsnd_dispatch(&w, NULL, 1000) && forks == 1);
    owned = 0;
    long long at = 1100, wait = 100;
    while (1) {                                /* 1100, 1300, 1700, 2500, 4100, 6000 */
        inspection_done = 0;
        assert(!wcifsnd_dispatch(&w, NULL, at) && w.phase == WC_INSPECTING);
        inspection_done = 1;
        assert(!wcifsnd_dispatch(&w, NULL, at));
        if (at == 6000) break;
        wait *= 2;
        assert(w.phase == WC_STARTING && !w.failed && w.wake == (at + wait < 6000 ? at + wait : 6000));
        at = w.wake;
    }
    assert(w.failed && w.phase == WC_STOPPING); /* on the deadline, not after it */
    assert(last_signal == SIGTERM && !sockets && inspections == 6);

    init(&w); exec_error = 1;                  /* fstat cannot start */
    assert(!wcifsnd_dispatch(&w, NULL, 1000) && forks == 1);
    assert(!wcifsnd_dispatch(&w, NULL, 1100) && w.failed && w.phase == WC_STOPPING);
    assert(inspections == 1 && !sockets);
}

static void errors_and_stale_replies(void) {
    struct wcifsnd w;
    init(&w); fork_error = EAGAIN;
    /* No child to reap: the retry time is set at once, with no extra pass. */
    assert(!wcifsnd_dispatch(&w, NULL, 100) && !w.failed && !w.child && w.wake == 2100);
    {
        long long deadline = -1;
        int maxfd = -1;
        fd_set none;
        FD_ZERO(&none); wcifsnd_prepare(&w, &none, &maxfd, &deadline);
        assert(deadline == 2100);
    }
    assert(!wcifsnd_dispatch(&w, NULL, 100) && w.wake == 2100 && forks == 1);
    fork_error = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 2100));
    wait_error = EINTR;
    assert(!wcifsnd_dispatch(&w, NULL, 2101));
    wait_error = EINVAL;
    assert(wcifsnd_dispatch(&w, NULL, 2101) == -1 && forks == 2);
    wait_error = ECHILD;
    assert(!wcifsnd_dispatch(&w, NULL, 2102) && !w.child && w.wake == 6102);

    init(&w); w.phase = WC_INSPECTING; w.child = 42; w.inspection.group = 77; w.inspection.nested = 1;
    w.inspection.lifetime = w.inspection.output = -1; w.inspection_limit = 20000;
    inspection_done = 1; socket_error = EMFILE;
    assert(!wcifsnd_dispatch(&w, NULL, 100) && w.phase == WC_STOPPING && w.failed);
    assert(last_signal == SIGTERM && !forks && sockets == 1);

    init(&w); w.phase = WC_REGISTERING; w.child = 42; w.deadline = 10000;
    assert(!wcifsnd_dispatch(&w, NULL, 100)); /* send(-1) fails. */
    assert(w.phase == WC_STOPPING && w.failed && !forks);
    int pipefd[2];
    assert(!pipe(pipefd));
    init(&w); w.phase = WC_REGISTERING; w.child = 42; w.deadline = 10000;
    w.fd = pipefd[0]; w.sent = 1;
    fd_set reads; FD_ZERO(&reads); FD_SET(w.fd, &reads);
    assert(!wcifsnd_dispatch(&w, &reads, 100)); /* recv(pipe) fails. */
    assert(w.phase == WC_STOPPING && w.failed && w.fd == -1 && !forks);
    close(pipefd[1]);

    init(&w); request_name(&w);
    uint16_t old = w.transaction;
    fail(&w, "lost reply", 100);
    assert(!wcifsnd_dispatch(&w, NULL, 100));
    assert(!wcifsnd_dispatch(&w, NULL, 2100));
    request_name(&w);
    assert(w.transaction == old + 1); /* Do not reinitialize the controller. */
    unsigned char stale[2]; put16(stale, old);
    assert(response(&w, stale, sizeof(stale)) == 0);
}

static void eligibility_and_shutdown(void) {
    struct wcifsnd w;
    struct device_plan p = {0};
    p.status.validated = 1; p.link_count = 1;
    p.links[0].mask = SVC_SMB; p.links[0].addr_count = 1;
    p.links[0].link.flags = TC_IFF_UP | TC_IFF_BROADCAST;
    p.links[0].addrs[0].family = AF_INET;
    assert(inet_pton(AF_INET, "192.0.2.1", &p.links[0].addrs[0].v4) == 1);
    init(&w);
    wcifsnd_apply_plan(&w, &p);
    assert(w.desired && w.validated);
    fail(&w, "injected failure", 100);
    assert(!wcifsnd_dispatch(&w, NULL, 100));
    wcifsnd_apply_plan(&w, &p);
    assert(w.wake == 2100 && w.failures == 1);
    p.status.validated = 0;
    wcifsnd_apply_plan(&w, &p);
    assert(w.desired && !w.validated);
    assert(!wcifsnd_dispatch(&w, NULL, 3000) && !forks);
    long long deadline = -1;
    int maxfd = -1;
    fd_set reads;
    FD_ZERO(&reads); wcifsnd_prepare(&w, &reads, &maxfd, &deadline);
    assert(deadline == -1); /* An expired retry must not spin on invalid facts. */
    p.status.validated = 1;
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 3100) && forks == 1);
    w.phase = WC_ACTIVE;
    p.status.validated = 0;
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 3200));
    assert(w.phase == WC_ACTIVE && !signals); /* Retain an existing child. */
    p.links[0].addr_count = 0; /* Losing IPv4 cancels recovery. */
    wcifsnd_apply_plan(&w, &p);
    assert(!w.desired && w.failures == 1 && w.phase == WC_ACTIVE && !signals); /* only recorded */
    assert(!wcifsnd_dispatch(&w, NULL, 3300));
    assert(!w.failures && w.phase == WC_STOPPING && last_signal == SIGTERM);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 3400) && !w.child && forks == 1);
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && forks == 1);

    init(&w);
    fail(&w, "injected failure", 100);
    assert(!wcifsnd_dispatch(&w, NULL, 100));
    wcifsnd_shutdown(&w);
    assert(!w.desired && !w.failed);
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && !forks);

    init(&w); w.child = 42; w.phase = WC_REGISTERING;
    fail(&w, "failure during registration", 100);
    wcifsnd_apply_plan(&w, &p); /* Disabled while failed child is stopping. */
    waited = 42;                /* no backoff once reaped */
    assert(!wcifsnd_dispatch(&w, NULL, 102) && !w.child && !w.failed && !w.failures && !w.wake);
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && !forks);

    init(&w); w.child = 42; w.phase = WC_REGISTERING;
    fail(&w, "failure during registration", 100);
    waited = 42;
    wcifsnd_shutdown(&w);
    assert(!w.child && !w.desired && !w.failed && !forks);
}

/* An add waits WCIFSND_FIRST_REPLY_MS until a reply wait times out, then
 * WCIFSND_REPLY_MS until a child registers with no slow reply or native NBNS
 * is no longer wanted. */
static void reply_wait_lengthens_after_a_timeout(void) {
    struct wcifsnd w;
    struct device_plan p = {0};
    init(&w);
    assert(!w.patient && reply_ms(&w) == 30000);

    w.phase = WC_REGISTERING; w.child = 42; w.deadline = 30100; w.sent = 1;
    assert(!wcifsnd_dispatch(&w, NULL, 30099) && !w.failed);
    assert(!wcifsnd_dispatch(&w, NULL, 30100));
    assert(w.failed && w.phase == WC_STOPPING && w.patient && reply_ms(&w) == 100000);

    /* Any other failure keeps the long wait. */
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 30200) && !w.child);
    w.child = 42; w.phase = WC_INSPECTING; w.inspection.group = 77; w.inspection.nested = 1;
    w.inspection.lifetime = w.inspection.output = -1; w.inspection_limit = 60000;
    inspection_done = 1; socket_error = EMFILE; waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 40000) && w.failed && w.patient);
    socket_error = 0; inspection_done = 0;

    /* A minute registered resets the backoff, not the reply wait: how long a
     * child lived says nothing about how fast replies come. */
    init(&w); w.patient = 1; w.failures = 3; w.child = 42; w.phase = WC_ACTIVE; w.active_since = 100;
    fail(&w, "healthy interval", 60100);
    assert(!w.failures && w.patient && reply_ms(&w) == 100000);

    /* Losing eligibility resets it: a later start is a new boot of native NBNS. */
    init(&w); w.patient = 1;
    wcifsnd_apply_plan(&w, &p);
    assert(!w.desired && w.patient);
    assert(!wcifsnd_dispatch(&w, NULL, 100) && !w.patient);
}

static void set4(struct if_addr *a, const char *text) {
    memset(a, 0, sizeof(*a));
    a->family = AF_INET;
    assert(inet_pton(AF_INET, text, &a->v4) == 1);
}

/* Bit i is set when Apple's wcifsnd answers NBNS on a[i]. */
static unsigned nbns_bits(unsigned flags, const struct if_addr *a, size_t count) {
    unsigned bits = 0;
    size_t i;
    for (i = 0; i < count; i++)
        if (addr_is_nbns_address(flags, a, count, i)) bits |= 1u << i;
    return bits;
}

/* Apple's wcifsnd enumeration: which addresses it answers NBNS on. */
static void apple_nbns_address_rule(void) {
    const unsigned lan = TC_IFF_UP | TC_IFF_BROADCAST;
    struct if_addr a[3];
    set4(&a[0], "169.254.155.207");
    assert(nbns_bits(lan, a, 1) == 1);                  /* 169.254 alone */
    set4(&a[1], "0.0.0.0");
    assert(nbns_bits(lan, a, 2) == 0);                  /* beside dhclient's 0.0.0.0 */
    assert(nbns_bits(lan, a + 1, 1) == 0);              /* 0.0.0.0 alone */
    set4(&a[2], "10.0.1.1");
    assert(nbns_bits(lan, a, 3) == 4);                  /* only the lease beside them */
    set4(&a[1], "192.168.1.218");
    assert(nbns_bits(lan, a, 2) == 2);                  /* routable beside 169.254 */
    set4(&a[2], "10.0.1.1");
    assert(nbns_bits(lan, a, 3) == 6);                  /* two leases */
    set4(&a[1], "169.254.1.2");
    assert(nbns_bits(lan, a, 2) == 3);                  /* two 169.254 aliases */
    memset(&a[1], 0, sizeof(a[1]));
    a[1].family = AF_INET6;
    assert(inet_pton(AF_INET6, "fe80::1", &a[1].v6) == 1);
    assert(nbns_bits(lan, a, 2) == 1);                  /* IPv6 is not another address */
    set4(&a[1], "192.168.1.218");
    assert(nbns_bits(0xffffe043u, a, 2) == 2);          /* NetBSD 6's sign-extended flags */
    assert(nbns_bits(TC_IFF_UP, a, 2) == 0);            /* not BROADCAST */
    assert(nbns_bits(TC_IFF_BROADCAST, a, 2) == 0);     /* down */
    assert(nbns_bits(lan | TC_IFF_LOOPBACK, a, 2) == 0);
    assert(nbns_bits(0, a, 2) == 0);                    /* synthetic link: no RTM_IFINFO */
}

/* A device with no DHCP server holds only 169.254 beside 0.0.0.0 on its LAN:
 * no child, no retries, and nbns=none until a lease arrives. */
static void no_eligible_address_starts_nothing_until_a_lease(void) {
    struct wcifsnd w;
    struct device_plan p = {0};
    init(&w);                                                     /* resets the fakes */
    wcifsnd_init(&w, "machine");                                  /* and starts with no plan */
    assert(!strcmp(wcifsnd_readiness(&w, 0), "waiting"));       /* no plan yet */
    assert(!strcmp(wcifsnd_readiness(&w, 1), "disabled"));
    p.status.validated = 1; p.link_count = 1;
    p.links[0].mask = SVC_SMB; p.links[0].link.flags = TC_IFF_UP | TC_IFF_BROADCAST;
    p.links[0].addr_count = 2;
    set4(&p.links[0].addrs[0], "0.0.0.0");
    set4(&p.links[0].addrs[1], "169.254.155.207");
    wcifsnd_apply_plan(&w, &p);
    assert(!w.eligible && !w.plan_addrs.count && !w.desired && !strcmp(wcifsnd_readiness(&w, 0), "none"));
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && !forks);
    p.status.validated = 0;                                       /* incomplete facts are not "none" */
    wcifsnd_apply_plan(&w, &p);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "waiting"));
    p.status.validated = 1;
    set4(&p.links[0].addrs[0], "192.168.1.218");                  /* BOUND replaces 0.0.0.0 */
    wcifsnd_apply_plan(&w, &p);
    assert(w.eligible && w.plan_addrs.count == 1 && w.desired && !strcmp(wcifsnd_readiness(&w, 0), "waiting"));
    assert(!wcifsnd_dispatch(&w, NULL, 100200) && forks == 1);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "starting"));
    w.phase = WC_ACTIVE;
    assert(!strcmp(wcifsnd_readiness(&w, 0), "ready"));
    set4(&p.links[0].addrs[0], "0.0.0.0");                        /* the lease is gone again */
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 100300));
    assert(!w.desired && w.phase == WC_STOPPING);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 100400) && !w.child);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "none"));
    assert(!wcifsnd_dispatch(&w, NULL, 200000) && forks == 1);
}

/* p: one SMB link, UP and BROADCAST, holding the IPv4 "address/prefix"
 * strings of a NULL-terminated list. */
static void lan_plan(struct device_plan *p, int validated, const char *const addrs[]) {
    size_t i;
    memset(p, 0, sizeof(*p));
    p->status.validated = validated; p->link_count = 1;
    p->links[0].mask = SVC_SMB; p->links[0].link.flags = TC_IFF_UP | TC_IFF_BROADCAST;
    for (i = 0; addrs[i]; i++) {
        char text[32], *slash;
        snprintf(text, sizeof(text), "%s", addrs[i]);
        slash = strchr(text, '/');
        assert(slash);
        *slash = 0;
        set4(&p->links[0].addrs[i], text);
        p->links[0].addrs[i].prefix = (unsigned)atoi(slash + 1);
    }
    p->links[0].addr_count = i;
}
#define ADDRS(...) ((const char *const[]){__VA_ARGS__, NULL})

static struct nbns_addrs addrs_of(const struct device_plan *p) {
    struct nbns_addrs s;
    plan_nbns_addrs(&s, p);
    return s;
}

/* The set compares what Apple's child would answer on, whatever the order. */
static void nbns_address_sets(void) {
    static struct device_plan p, q;
    struct nbns_addrs a, b;
    char text[128];

    lan_plan(&p, 1, ADDRS("192.168.1.239/24", "10.0.1.1/8", "192.168.1.10/24"));
    lan_plan(&q, 1, ADDRS("192.168.1.10/24", "192.168.1.239/24", "10.0.1.1/8"));
    a = addrs_of(&p); b = addrs_of(&q);
    assert(a.count == 3 && same_addrs(&a, &b));                     /* another order */
    assert(!strcmp(addrs_text(&a, text, sizeof(text)), "10.0.1.1/8, 192.168.1.10/24, 192.168.1.239/24"));

    lan_plan(&q, 1, ADDRS("192.168.1.10/24", "192.168.1.239/16", "10.0.1.1/8"));
    b = addrs_of(&q);
    assert(!same_addrs(&a, &b));                                    /* a netmask alone */
    lan_plan(&q, 1, ADDRS("192.168.1.10/24", "10.0.1.1/8"));
    b = addrs_of(&q);
    assert(!same_addrs(&a, &b));                                    /* an alias gone */
    lan_plan(&q, 1, ADDRS("192.168.1.10/24", "192.168.1.10/24", "10.0.1.1/8"));
    b = addrs_of(&q);
    assert(b.count == 3 && !same_addrs(&a, &b));                    /* a duplicate is not the alias */

    /* What Apple's child does not answer on changes nothing: 169.254 or
     * 0.0.0.0 beside a lease, and IPv6. */
    lan_plan(&p, 1, ADDRS("192.168.1.10/24"));
    lan_plan(&q, 1, ADDRS("169.254.140.130/16", "192.168.1.10/24", "0.0.0.0/0"));
    q.links[0].addrs[3].family = AF_INET6; q.links[0].addr_count = 4;
    assert(inet_pton(AF_INET6, "2001:db8::10", &q.links[0].addrs[3].v6) == 1);
    a = addrs_of(&p); b = addrs_of(&q);
    assert(a.count == 1 && same_addrs(&a, &b));

    /* Apple's child reads every interface, so a link without SMB (a NAT
     * WAN without disk sharing) is in the set; only SMB links count toward
     * wanting a child. A loopback link is not. */
    q.link_count = 3;
    q.links[1] = q.links[0];
    q.links[1].mask = 0; q.links[1].link.index = 2; q.links[1].addr_count = 1;
    set4(&q.links[1].addrs[0], "10.0.2.1");
    q.links[2] = q.links[1];
    q.links[2].link.index = 5; q.links[2].link.flags = TC_IFF_UP | TC_IFF_LOOPBACK;
    set4(&q.links[2].addrs[0], "127.0.0.1");
    assert(plan_nbns_addrs(&b, &q) == 1 && b.count == 2 && !same_addrs(&a, &b));
    q.links[1].mask = SVC_SMB;                                      /* a second SMB link */
    assert(plan_nbns_addrs(&b, &q) == 2 && b.count == 2);
    q.links[0].mask = q.links[1].mask = SVC_AFP;                    /* no SMB link left */
    assert(plan_nbns_addrs(&b, &q) == 0 && b.count == 2);

    lan_plan(&p, 1, ADDRS("0.0.0.0/0"));
    a = addrs_of(&p);
    assert(!a.count && !strcmp(addrs_text(&a, text, sizeof(text)), "none"));
    lan_plan(&p, 1, ADDRS("10.0.0.1/8", "10.0.0.2/8", "10.0.0.3/8", "10.0.0.4/8", "10.0.0.5/8"));
    a = addrs_of(&p);
    assert(!strcmp(addrs_text(&a, text, sizeof(text)), "10.0.0.1/8, 10.0.0.2/8, 10.0.0.3/8 and 2 more"));
    addrs_text(&a, text, 12);                                       /* a short buffer still ends */
    assert(strlen(text) == 11);

    /* A public address (a NAT WAN lease) is not printed, but still compared. */
    lan_plan(&p, 1, ADDRS("203.0.113.7/24", "192.168.1.10/24", "172.16.0.2/12"));
    lan_plan(&q, 1, ADDRS("203.0.113.8/24", "192.168.1.10/24", "172.16.0.2/12"));
    a = addrs_of(&p); b = addrs_of(&q);
    assert(!strcmp(addrs_text(&a, text, sizeof(text)), "172.16.0.2/12, 192.168.1.10/24, public/24"));
    assert(!strcmp(addrs_text(&b, text, sizeof(text)), "172.16.0.2/12, 192.168.1.10/24, public/24"));
    assert(!same_addrs(&a, &b));
}

/* Starts a child from lease (validated); returns at its first inspection. */
static void start_on(struct wcifsnd *w, struct device_plan *p, const char *lease, long long now) {
    init(w);
    lan_plan(p, 1, ADDRS(lease));
    wcifsnd_apply_plan(w, p);
    assert(!wcifsnd_dispatch(w, NULL, now) && forks == 1 && w->phase == WC_STARTING);
    assert(same_addrs(&w->child_addrs, &w->plan_addrs));
}

/* Apple's child keeps answering from the addresses it started with, so a
 * validated plan with others restarts it in every live phase, and nothing
 * more is sent to it. A restart is not a failure: no backoff. */
static void address_change_restarts_each_live_phase(void) {
    static struct device_plan p;
    enum wcifsnd_phase phases[] = {WC_STARTING, WC_INSPECTING, WC_REGISTERING, WC_ACTIVE};
    size_t i;
    for (i = 0; i < sizeof(phases) / sizeof(phases[0]); i++) {
        struct wcifsnd w;
        start_on(&w, &p, "192.168.1.30/24", 1000);
        w.phase = phases[i]; w.failures = 2;
        if (phases[i] == WC_INSPECTING) {
            w.inspection.group = 77; w.inspection.nested = 1;
            w.inspection.lifetime = w.inspection.output = -1; w.inspection_limit = 60000;
        }
        if (phases[i] == WC_REGISTERING) { w.record = 1; w.sent = 1; }
        lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
        wcifsnd_apply_plan(&w, &p);
        assert(w.phase == phases[i] && !signals);                   /* the plan only records */
        assert(!wcifsnd_dispatch(&w, NULL, 2000));
        assert(w.phase == WC_STOPPING && last_signal == SIGTERM && signals == 1 && !w.failed);
        assert(w.fd == -1 && !sockets);                             /* never another add to it */
        assert(!wcifsnd_dispatch(&w, NULL, 2100) && forks == 1);    /* not before it is reaped */
        waited = 42;
        assert(!wcifsnd_dispatch(&w, NULL, 2200));
        waited = 0;
        if (phases[i] == WC_INSPECTING) {                           /* its inspection goes first */
            assert(w.phase == WC_OFF && w.inspection.stopping && forks == 1);
            inspection_done = 1;
            assert(!wcifsnd_dispatch(&w, NULL, 2300));
            inspection_done = 0;
        }
        assert(forks == 2 && w.phase == WC_STARTING && w.failures == 2);
        assert(w.record == 0 && !w.sent);
        assert(same_addrs(&w.child_addrs, &w.plan_addrs) && w.child_addrs.count == 1);
        assert(!wcifsnd_dispatch(&w, NULL, 2400) && signals == 1);  /* now current */
    }
}

/* A change while the child is already going, or between children, needs no
 * restart: the next child takes the latest addresses. */
static void address_change_while_stopping_or_off(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE;
    fail(&w, "injected failure", 2000);
    assert(w.phase == WC_STOPPING && signals == 1);
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && signals == 1 && w.failed);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 2200) && w.phase == WC_OFF && w.wake == 4200);
    waited = 0;
    lan_plan(&p, 1, ADDRS("192.168.1.136/24"));                     /* again, during the backoff */
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 4199) && forks == 1);
    assert(!wcifsnd_dispatch(&w, NULL, 4200) && forks == 2);
    assert(same_addrs(&w.child_addrs, &w.plan_addrs));
    assert(w.child_addrs.at[0].addr.s_addr == htonl(0xc0a80188));    /* 192.168.1.136 */
}

/* Incomplete facts never restart a child, as they never start one. */
static void incomplete_plan_keeps_the_child_until_validated(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE;
    lan_plan(&p, 0, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2000) && w.phase == WC_ACTIVE && !signals);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "ready"));
    p.status.validated = 1;
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && w.phase == WC_STOPPING && signals == 1);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "starting"));
}

/* A child that stayed registered for a minute resets the backoff however it
 * goes; a restart before that keeps it. Neither changes the reply wait. */
static void restart_keeps_or_resets_the_retry_policy(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE; w.active_since = 2000; w.failures = 3; w.patient = 1;
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 61999) && w.phase == WC_STOPPING);
    assert(w.failures == 3 && w.patient && w.active_since == -1);

    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE; w.active_since = 2000; w.failures = 3; w.patient = 1;
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 62000) && w.phase == WC_STOPPING);
    assert(!w.failures && w.patient && reply_ms(&w) == 100000);
}

/* Registers the child: the reply to each of its three adds comes after[i] ms
 * after that add was made (at least 100 ms, after the send). Returns when
 * the last reply was read. */
static long long registered_after(struct wcifsnd *w, const long long after[3], long long now) {
    int sv[2], i;
    assert(!socketpair(AF_UNIX, SOCK_DGRAM, 0, sv));
    w->phase = WC_REGISTERING; w->child = 42; w->fd = sv[0]; w->sent = 0; w->wake = now;
    request_name(w); w->deadline = now + reply_ms(w);
    for (i = 0; i < 3; i++) {
        unsigned char r[62] = {0};
        fd_set reads;
        assert(!wcifsnd_dispatch(w, NULL, now + (i ? 100 : 0)) && w->sent);
        put16(r, w->transaction); put16(r + 2, 0xa800); put16(r + 6, 1);
        memcpy(r + 12, w->request + 12, 34);
        put16(r + 46, 32); put16(r + 48, 1); put16(r + 54, 6);
        assert(send(sv[1], r, sizeof(r), 0) == (ssize_t)sizeof(r));
        now += after[i];
        FD_ZERO(&reads); FD_SET(w->fd, &reads);
        assert(!wcifsnd_dispatch(w, &reads, now));
        assert(w->record == i + 1);
    }
    close(sv[1]);
    return now;
}

/* A child whose every reply comes inside WCIFSND_FIRST_REPLY_MS ends the long
 * wait: after a reply lost at boot, the child an address change starts soon
 * after waits the short time again. One slower reply keeps the long wait,
 * however long that child lives, and the next child starts with no slow
 * reply of its own. */
static void a_quick_registration_ends_the_long_reply_wait(void) {
    static const long long quick[3] = {1000, 29999, 1000}, slow[3] = {1000, 30000, 1000};
    struct wcifsnd w;
    long long now;

    init(&w);
    registered_after(&w, quick, 1000);
    assert(w.phase == WC_ACTIVE && !w.patient && !w.slow);

    init(&w); w.patient = 1; w.failures = 2;
    registered_after(&w, quick, 1000);
    assert(w.phase == WC_ACTIVE && !w.patient && reply_ms(&w) == 30000);
    assert(w.failures == 2);                    /* the backoff waits for a minute */

    init(&w); w.patient = 1; w.failures = 2;
    now = registered_after(&w, slow, 1000);
    assert(w.phase == WC_ACTIVE && w.patient && w.slow);
    fail(&w, "healthy interval", now + 60000);
    assert(!w.failures && w.patient && reply_ms(&w) == 100000);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, now + 60100) && w.phase == WC_OFF);
    waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, w.wake) && forks == 1 && w.phase == WC_STARTING);
    assert(!w.slow && w.patient);
}

/* Addresses that flap A -> B -> A: one child at a time, and the one that
 * starts takes the latest set. */
static void flapping_addresses_run_one_child_at_a_time(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE;
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2000) && w.phase == WC_STOPPING && signals == 1);
    lan_plan(&p, 1, ADDRS("192.168.1.30/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && signals == 1 && forks == 1);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 2200) && forks == 2);
    waited = 0;
    assert(w.child_addrs.at[0].addr.s_addr == htonl(0xc0a8011e));    /* 192.168.1.30 */
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2300) && w.phase == WC_STOPPING && signals == 2);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 2400) && forks == 3 && w.phase == WC_STARTING);
    waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 2450) && signals == 2 && forks == 3);
}

/* Appends a NAT WAN without disk sharing: UP and BROADCAST, no SMB. */
static void add_wan(struct device_plan *p, const char *lease) {
    struct link_plan *wan = &p->links[p->link_count++];
    memset(wan, 0, sizeof(*wan));
    wan->link.index = 2; wan->link.flags = TC_IFF_UP | TC_IFF_BROADCAST;
    set4(&wan->addrs[0], lease); wan->addrs[0].prefix = 24; wan->addr_count = 1;
}

/* Apple's child reads the WAN too, so a WAN address it started with goes
 * stale like a LAN one, and discovery restarts it. The WAN's address alone
 * wants no child. */
static void a_link_without_smb_restarts_the_child_but_wants_none(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "10.0.1.1/24", 1000);
    w.phase = WC_ACTIVE;
    lan_plan(&p, 1, ADDRS("10.0.1.1/24")); add_wan(&p, "192.168.1.30");      /* the WAN gets a lease */
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2000) && w.phase == WC_STOPPING && signals == 1);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && forks == 2 && w.child_addrs.count == 2);
    waited = 0;
    w.phase = WC_ACTIVE;
    lan_plan(&p, 1, ADDRS("10.0.1.1/24")); add_wan(&p, "192.168.1.135");     /* and another */
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 3000) && w.phase == WC_STOPPING && signals == 2 && !w.failed);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 3100) && forks == 3);
    waited = 0;
    w.phase = WC_ACTIVE;
    lan_plan(&p, 1, ADDRS("0.0.0.0/0")); add_wan(&p, "192.168.1.135");       /* only the WAN left */
    wcifsnd_apply_plan(&w, &p);
    assert(w.plan_addrs.count == 1 && !w.eligible && !w.desired);
    assert(!wcifsnd_dispatch(&w, NULL, 4000) && w.phase == WC_STOPPING && signals == 3);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 4100) && w.phase == WC_OFF);
    waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && forks == 3);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "none"));
}

/* A child that exits in the wakeup its addresses change is restarted, not
 * failed: the change is seen before the exit, and the next child starts in
 * the same pass. The same exit with the addresses unchanged is a failure. */
static void an_exit_with_an_address_change_is_a_restart(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE; w.failures = 2;
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    waited = 42;                                                    /* it has just exited */
    assert(!wcifsnd_dispatch(&w, NULL, 2000));
    waited = 0;
    assert(signals == 1 && !w.failed && w.failures == 2);
    assert(forks == 2 && w.phase == WC_STARTING && same_addrs(&w.child_addrs, &w.plan_addrs));

    w.phase = WC_ACTIVE;
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 3000));
    waited = 0;
    assert(signals == 1 && w.failures == 3 && w.phase == WC_OFF && w.wake == 3000 + (1000LL << 3) && forks == 2);
}

/* Native NBNS stops being wanted while a restart's child is going: once it
 * is reaped nothing starts, and the retry policy starts over. */
static void unwanted_during_a_restart_starts_nothing(void) {
    static struct device_plan p;
    struct wcifsnd w;
    start_on(&w, &p, "192.168.1.30/24", 1000);
    w.phase = WC_ACTIVE; w.failures = 2;
    lan_plan(&p, 1, ADDRS("192.168.1.135/24"));
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2000) && w.phase == WC_STOPPING && signals == 1);
    lan_plan(&p, 1, ADDRS("0.0.0.0/0"));                            /* the lease is gone */
    wcifsnd_apply_plan(&w, &p);
    assert(!wcifsnd_dispatch(&w, NULL, 2100) && w.phase == WC_STOPPING && signals == 1 && !w.failures);
    waited = 42;
    assert(!wcifsnd_dispatch(&w, NULL, 2200) && w.phase == WC_OFF && !w.wake && !w.failed);
    waited = 0;
    assert(!wcifsnd_dispatch(&w, NULL, 100000) && forks == 1);
    assert(!strcmp(wcifsnd_readiness(&w, 0), "none"));
}

int main(void) {
    retry_deadlines(); cleanup_before_retry(); stopped_inspection_defers_retry();
    starting_child_is_inspected_until_it_owns_its_ports();
    errors_and_stale_replies(); eligibility_and_shutdown(); reply_wait_lengthens_after_a_timeout();
    apple_nbns_address_rule(); no_eligible_address_starts_nothing_until_a_lease();
    nbns_address_sets(); address_change_restarts_each_live_phase(); address_change_while_stopping_or_off();
    incomplete_plan_keeps_the_child_until_validated(); restart_keeps_or_resets_the_retry_policy();
    flapping_addresses_run_one_child_at_a_time();
    a_link_without_smb_restarts_the_child_but_wants_none(); an_exit_with_an_address_change_is_a_restart();
    unwanted_during_a_restart_starts_nothing(); a_quick_registration_ends_the_long_reply_wait();
    return 0;
}
