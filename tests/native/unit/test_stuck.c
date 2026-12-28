/* Stuck-process decisions (service/stuck.c), read from the manager's process
 * table and the proctable host fixture for threads. */
#include "service/stuck.h"
#include <assert.h>
#include <sys/stat.h>

#define SLEEP 3      /* LSSLEEP */
#define RUN 7        /* LSONPROC */
#define SINTR 0x80   /* L_SINTR */
#define SYSTEM 0x200 /* P_SYSTEM */
#define MS TC_STUCK_MS
#define REPORT TC_STUCK_REPORT_MS

static struct tc_stuck_event events[64];
static size_t recorded;
static void record(const struct tc_stuck_event *e, void *context) {
    assert(context == &recorded);
    assert(recorded < sizeof(events) / sizeof(events[0]));
    events[recorded++] = *e;
}
static size_t step(struct tc_stuck *s, const struct tc_stuck_sample *in, long long now) {
    size_t count;
    recorded = 0;
    count = tc_stuck_step(s, in, now, record, &recorded);
    assert(count == recorded);
    return count;
}
#define SLEPT(ms) ((unsigned)((ms) / 1000))

static struct tc_stuck_thread thread(pid_t pid, int lid, unsigned slept, unsigned long long cpu_us, const char *wmesg) {
    struct tc_stuck_thread t;
    memset(&t, 0, sizeof(t));
    t.pid = pid;
    t.group = pid;
    t.lid = lid;
    t.slept = slept;
    t.cpu_us = cpu_us;
    snprintf(t.wmesg, sizeof(t.wmesg), "%s", wmesg);
    snprintf(t.comm, sizeof(t.comm), "smbd");
    return t;
}
static struct tc_stuck_sample sample(size_t count, const struct tc_stuck_thread *threads) {
    struct tc_stuck_sample out;
    memset(&out, 0, sizeof(out));
    out.count = count;
    if (count) /* glibc declares memcpy's source nonnull even for zero bytes */
        memcpy(out.threads, threads, count * sizeof(threads[0]));
    return out;
}
static size_t step1(struct tc_stuck *s, struct tc_stuck_thread t, long long now) {
    struct tc_stuck_sample in = sample(1, &t);
    return step(s, &in, now);
}
static size_t step0(struct tc_stuck *s, long long now) {
    struct tc_stuck_sample in = sample(0, NULL);
    return step(s, &in, now);
}
static void fresh(struct tc_stuck *s) { memset(s, 0, sizeof(*s)); }

static void uninterruptible(void) {
    assert(tc_stuck_uninterruptible(SLEEP, 0, "biowait", 7));
    assert(tc_stuck_uninterruptible(SLEEP, 0x4, "tstile", 6)); /* L_INMEM and other flags */
    assert(!tc_stuck_uninterruptible(SLEEP, SINTR, "select", 6));
    /* Kernel threads sleep this way all the time. */
    assert(!tc_stuck_uninterruptible(SLEEP, SYSTEM, "syncer", 6));
    assert(!tc_stuck_uninterruptible(RUN, 0, "", 0));
    assert(!tc_stuck_uninterruptible(5, 0, "", 0)); /* LSZOMB */
}

static void single_sleep_crosses_the_threshold_once(void) {
    struct tc_stuck s;
    long long t;
    fresh(&s);
    for (t = 0; t < MS; t += 1000)
        assert(step1(&s, thread(40, 0, (unsigned)(t / 1000), 500, "biowait"), 1000000 + t) == 0);
    assert(step1(&s, thread(40, 0, MS / 1000, 500, "biowait"), 1000000 + MS) == 1);
    assert(events[0].change == TC_STUCK_STARTED && events[0].entry.thread.pid == 40);
    assert(events[0].duration_ms == MS);
    assert(!strcmp(events[0].entry.thread.wmesg, "biowait"));
    /* Not logged again while it lasts. */
    assert(step1(&s, thread(40, 0, MS / 1000 + 1, 500, "biowait"), 1000000 + MS + 1000) == 0);
}

static void kernel_sleep_time_counts_before_the_first_sample(void) {
    struct tc_stuck s;
    fresh(&s);
    /* A manager started after the process went to sleep. */
    assert(step1(&s, thread(41, 0, SLEPT(MS) + 30, 0, "vnlock"), 5000000) == 1);
    assert(events[0].change == TC_STUCK_STARTED && events[0].duration_ms == MS + 30000);
}

static void wait_that_keeps_waking_counts_from_first_sighting(void) {
    struct tc_stuck s;
    long long t;
    fresh(&s);
    /* NetBSD 6 needbuf: wakes every 250 ms to retry, so the kernel's sleep
     * time is always 0, and it uses almost no CPU (here 0.01%). */
    for (t = 0; t < MS; t += 1000)
        assert(step1(&s, thread(42, 0, 0, 1000 + (unsigned long long)t / 10, "needbuf"), t) == 0);
    assert(step1(&s, thread(42, 0, 0, 1000 + MS / 10, "needbuf"), MS) == 1);
    assert(events[0].change == TC_STUCK_STARTED && events[0].duration_ms == MS);
}

static void changing_wait_channel_is_one_episode(void) {
    struct tc_stuck s;
    long long t;
    fresh(&s);
    for (t = 0; t < MS; t += 1000)
        assert(step1(&s, thread(43, 0, 0, 0, (t / 1000) % 2 ? "getnewbu" : "biowait"), t) == 0);
    assert(step1(&s, thread(43, 0, 0, 0, "biowait"), MS) == 1);
    assert(events[0].change == TC_STUCK_STARTED);
}

static void cpu_progress_is_not_stuck(void) {
    struct tc_stuck s;
    const long long times[] = {0, 1000, MS + 2000, 4 * MS, 9 * MS};
    size_t i;
    fresh(&s);
    /* CPU and observation time advance together, even across scheduler gaps. */
    for (i = 0; i < sizeof(times) / sizeof(times[0]); i++)
        assert(step1(&s, thread(44, 0, 0, (unsigned long long)times[i] * 50, "biowait"), times[i]) == 0);
    /* The same sampled waiter without CPU progress really is stuck. */
    fresh(&s);
    assert(step1(&s, thread(44, 0, 0, 0, "biowait"), 0) == 0);
    assert(step1(&s, thread(44, 0, 0, 0, "biowait"), MS + 2000) == 1);
    assert(events[0].change == TC_STUCK_STARTED);
}

static void short_episode_is_not_reported(void) {
    struct tc_stuck s;
    fresh(&s);
    assert(step1(&s, thread(46, 0, 0, 0, "biowait"), 0) == 0);
    assert(step1(&s, thread(46, 0, 0, 0, "biowait"), MS) == 1);
    assert(events[0].change == TC_STUCK_STARTED);
    assert(step0(&s, REPORT - 1) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && !events[0].entry.reported);
    assert(step0(&s, REPORT + 1) == 0);
}

static void long_retrying_wait_stays_one_episode(void) {
    struct tc_stuck s;
    long long t;
    size_t started = 0, reports = 0, cleared = 0;
    fresh(&s);
    /* A wait that wakes to retry, using 50 us of CPU a second: 180 ms an
     * hour, past the budget over the whole episode but never in one window. */
    for (t = 0; t <= 3600000; t += 1000) {
        size_t i, n = step1(&s, thread(51, 0, 0, (unsigned long long)t / 20, "needbuf"), t);
        for (i = 0; i < n; i++) {
            started += events[i].change == TC_STUCK_STARTED;
            reports += events[i].change == TC_STUCK_REPORT;
            cleared += events[i].change == TC_STUCK_CLEARED;
        }
    }
    assert(started == 1 && reports == 1 && cleared == 0);
    /* Running past the budget within one window still ends it. */
    assert(step1(&s, thread(51, 0, 0, 3600000 / 20 + TC_STUCK_CPU_US + 1, "needbuf"), 3601000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && events[0].duration_ms == 3601000);
}

static void cpu_progress_clears_a_stuck_episode(void) {
    struct tc_stuck s;
    fresh(&s);
    assert(step1(&s, thread(45, 0, SLEPT(MS) + 10, 1000, "biowait"), 1000000) == 1);
    assert(events[0].change == TC_STUCK_STARTED);
    assert(step1(&s, thread(45, 0, 0, 1000 + TC_STUCK_CPU_US + 1, "biowait"), 1001000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && events[0].duration_ms == MS + 11000);
    /* A new episode starts from that sighting. */
    assert(step1(&s, thread(45, 0, 0, 1000 + TC_STUCK_CPU_US + 1, "biowait"), 1002000) == 0);
}

static void waking_up_clears_and_short_sleeps_are_silent(void) {
    struct tc_stuck s;
    fresh(&s);
    assert(step1(&s, thread(46, 0, SLEPT(MS) / 2, 0, "biowait"), 1000000) == 0);
    assert(step0(&s, 1001000) == 0);
    assert(s.count == 0);
    assert(step1(&s, thread(46, 0, SLEPT(MS) + 1, 0, "biowait"), 2000000) == 1);
    assert(step0(&s, 2005000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && events[0].duration_ms == MS + 6000);
    assert(events[0].entry.thread.pid == 46 && !events[0].entry.reported);
}

static void long_episode_reports_once_and_its_clear_says_so(void) {
    struct tc_stuck s;
    fresh(&s);
    assert(step1(&s, thread(47, 0, SLEPT(MS), 0, "biowait"), 1000000) == 1);
    assert(events[0].change == TC_STUCK_STARTED);
    assert(step1(&s, thread(47, 0, SLEPT(MS), 0, "biowait"), 1000000 + REPORT - MS - 1) == 0);
    assert(step1(&s, thread(47, 0, SLEPT(MS), 0, "biowait"), 1000000 + REPORT - MS) == 1);
    assert(events[0].change == TC_STUCK_REPORT && events[0].duration_ms == REPORT);
    assert(step1(&s, thread(47, 0, 100, 0, "biowait"), 1000000 + 2 * REPORT) == 0);
    assert(step0(&s, 1000000 + 2 * REPORT + 1000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && events[0].entry.reported);
}

static void first_sighting_past_report_time_starts_and_reports(void) {
    struct tc_stuck s;
    fresh(&s);
    /* ps-visible sleep time is capped at 127 s; the kernel's is not. */
    assert(step1(&s, thread(48, 0, REPORT / 1000 + 5, 0, "tstile"), 9000000) == 2);
    assert(events[0].change == TC_STUCK_STARTED && events[1].change == TC_STUCK_REPORT);
}

static void reused_pid_is_a_new_episode(void) {
    struct tc_stuck s;
    fresh(&s);
    assert(step1(&s, thread(49, 0, SLEPT(MS) + 10, 5000000, "biowait"), 1000000) == 1);
    /* Less CPU time than before: another process got the PID. */
    assert(step1(&s, thread(49, 0, 0, 10, "biowait"), 1001000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED);
    assert(s.count == 1 && !s.entries[0].stuck && s.entries[0].since == 1001000);
}

static void threads_are_followed_separately(void) {
    struct tc_stuck s;
    struct tc_stuck_thread both[2];
    struct tc_stuck_sample in;
    fresh(&s);
    both[0] = thread(50, 3, SLEPT(MS) + 10, 0, "biowait");
    both[1] = thread(50, 7, 5, 0, "tstile");
    in = sample(2, both);
    assert(step(&s, &in, 1000000) == 1);
    assert(events[0].entry.thread.lid == 3);
    in = sample(1, &both[1]);
    in.threads[0].slept = 6;
    assert(step(&s, &in, 1001000) == 1);
    assert(events[0].change == TC_STUCK_CLEARED && events[0].entry.thread.lid == 3);
    assert(s.count == 1 && s.entries[0].thread.lid == 7);
}

static void every_change_reaches_the_callback(void) {
    struct tc_stuck s;
    struct tc_stuck_thread many[40];
    struct tc_stuck_sample in;
    size_t i;
    fresh(&s);
    for (i = 0; i < 40; i++)
        many[i] = thread((pid_t)(60 + i), 0, SLEPT(MS) + 10, 0, "biowait");
    in = sample(40, many);
    assert(step(&s, &in, 1000000) == 40);
    assert(s.count == 40);
    for (i = 0; i < 40; i++)
        assert(s.entries[i].stuck && events[i].entry.thread.pid == (pid_t)(60 + i));
}

static void words(void) {
    char out[17];
    tc_stuck_word(out, sizeof(out), "smbd");
    assert(!strcmp(out, "smbd"));
    tc_stuck_word(out, sizeof(out), "a b:c,d/e");
    assert(!strcmp(out, "a_b_c_d_e"));
    tc_stuck_word(out, 5, "mDNSResponder");
    assert(!strcmp(out, "mDNS"));
}

/* A stuck entry as tc_stuck_step leaves it: asleep since `since`. */
static struct tc_stuck_entry stuck_entry(pid_t pid, const char *comm, const char *wmesg, long long since) {
    struct tc_stuck_entry e;
    memset(&e, 0, sizeof(e));
    e.thread = thread(pid, 0, 0, 0, wmesg);
    snprintf(e.thread.comm, sizeof(e.thread.comm), "%s", comm);
    e.since = since;
    e.stuck = 1;
    return e;
}

static void manager_titles(void) {
    struct tc_stuck s;
    char out[256], small[40];
    size_t i;
    fresh(&s);
    /* The start is whole seconds on the monotonic clock. */
    tc_manager_title(out, sizeof(out), 5000, 0, NULL, NULL, NULL, -1, &s, 4, 6000, "stopping:5:none");
    assert(!strcmp(out, "role=manager started=5 diskd=stopping:5:none"));
    tc_manager_title(small, sizeof(small), 5000, 0, NULL, NULL, NULL, -1, &s, 4, 6000, "starting:123:observation");
    assert(!strncmp(small, "role=manager started=5 diskd=", 28));
    assert(small[sizeof(small) - 1] == 0);
    tc_manager_title(out, sizeof(out), 5999, 0, NULL, NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5"));
    tc_manager_title(out, sizeof(out), 0, 0, NULL, NULL, NULL, -1, &s, 4, 0, NULL);
    assert(!strcmp(out, "role=manager started=0"));
    /* A failed clock read leaves the start out instead of inventing one. */
    tc_manager_title(out, sizeof(out), -1, 1, NULL, NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager waiting=hostname"));
    tc_manager_title(out, sizeof(out), 5000, 1, NULL, NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 waiting=hostname"));
    /* A payload missing from every disk follows the hostname wait and comes
     * before stuck entries; it never displaces started=. */
    tc_manager_title(out, sizeof(out), 5000, 0, "missing", NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 payload=missing"));
    tc_manager_title(out, sizeof(out), 5000, 1, "missing", NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 waiting=hostname payload=missing"));
    /* A payload that fails its deployed checksum takes the same place. */
    tc_manager_title(out, sizeof(out), 5000, 0, "damaged", NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 payload=damaged"));
    /* A damaged rsync follows it; Samba serves without rsync meanwhile. */
    tc_manager_title(out, sizeof(out), 5000, 0, NULL, "damaged", NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 rsync=damaged"));
    tc_manager_title(out, sizeof(out), 5000, 0, NULL, "missing", NULL, -1, &s, 4, 6000, NULL);
    assert(!strcmp(out, "role=manager started=5 rsync=missing"));
    /* A program answering on one family follows, before unmounted=. */
    tc_manager_title(out, sizeof(out), 5000, 0, NULL, "damaged", "smbd:IPv6:clients,rsync:IPv4:deadline", 7999, &s, 4,
                     9000, NULL);
    assert(!strcmp(out, "role=manager started=5 rsync=damaged wait=smbd:IPv6:clients,rsync:IPv4:deadline unmounted=7"));
    tc_manager_title(out, sizeof(out), 5000, 0, "damaged", "damaged", NULL, 7999, &s, 4, 9000, NULL);
    assert(!strcmp(out, "role=manager started=5 payload=damaged rsync=damaged unmounted=7"));
    /* A disk failing to mount carries when it stopped, in whole seconds on
     * the same clock, after payload=missing and before stuck entries. */
    tc_manager_title(out, sizeof(out), 5000, 0, NULL, NULL, NULL, 7999, &s, 4, 9000, NULL);
    assert(!strcmp(out, "role=manager started=5 unmounted=7"));
    tc_manager_title(out, sizeof(out), 5000, 1, "missing", NULL, NULL, 0, &s, 4, 9000, NULL);
    assert(!strcmp(out, "role=manager started=5 waiting=hostname payload=missing unmounted=0"));
    /* Only stuck entries, longest first, seconds as now - since, words made
     * title-safe. A sleeper not yet stuck is not named. */
    s.entries[s.count++] = stuck_entry(30, "smbd", "biowait", 400000);
    s.entries[s.count++] = stuck_entry(20, "rsync", "tstile", 100000);
    s.entries[s.count] = stuck_entry(40, "sh", "pipe_rd", 0);
    s.entries[s.count++].stuck = 0;
    tc_manager_title(out, sizeof(out), 2000, 0, NULL, NULL, NULL, -1, &s, 4, 700000, NULL);
    assert(!strcmp(out, "role=manager started=2 stuck=20:rsync:tstile:600,30:smbd:biowait:300"));
    tc_manager_title(out, sizeof(out), 2000, 0, NULL, NULL, NULL, 50000, &s, 4, 700000, NULL);
    assert(!strcmp(out, "role=manager started=2 unmounted=50 stuck=20:rsync:tstile:600,30:smbd:biowait:300"));
    s.entries[0] = stuck_entry(30, "a b", "x/y", 400000);
    tc_manager_title(out, sizeof(out), 2000, 0, NULL, NULL, NULL, -1, &s, 4, 700000, NULL);
    assert(!strcmp(out, "role=manager started=2 stuck=20:rsync:tstile:600,30:a_b:x_y:300"));
    /* Past the limit the rest is counted, not named. */
    fresh(&s);
    for (i = 0; i < 6; i++)
        s.entries[s.count++] = stuck_entry((pid_t)(100 + i), "smbd", "biowait", (long long)i * 1000);
    tc_manager_title(out, sizeof(out), 1000, 0, NULL, NULL, NULL, -1, &s, 4, 10000, NULL);
    assert(!strcmp(out, "role=manager started=1 stuck=100:smbd:biowait:10,101:smbd:biowait:9,"
                        "102:smbd:biowait:8,103:smbd:biowait:7,+2"));
    /* With no room to name any, the count still reads as a stuck= word. */
    tc_manager_title(out, sizeof(out), 1000, 0, NULL, NULL, NULL, -1, &s, 0, 10000, NULL);
    assert(!strcmp(out, "role=manager started=1 stuck=+6"));
    /* A full title loses stuck entries, never started=, and stays terminated. */
    tc_manager_title(small, sizeof(small), 123456000, 1, NULL, NULL, NULL, -1, &s, 4, 200000000, NULL);
    assert(strlen(small) == sizeof(small) - 1);
    assert(!strncmp(small, "role=manager started=123456 waiting=hos", sizeof(small) - 1));
    tc_manager_title(small, sizeof(small), 123456000, 0, NULL, NULL, NULL, -1, &s, 4, 200000000, NULL);
    assert(!strncmp(small, "role=manager started=123456 stuck=100:", strlen("role=manager started=123456 stuck=100:")));
    /* The largest start still fits a full-size title. */
    tc_manager_title(out, sizeof(out), 9223372036854775807LL, 1, NULL, NULL, NULL, -1, &s, 4, 200000000, NULL);
    assert(!strncmp(out, "role=manager started=9223372036854775 waiting=hostname stuck=",
                    strlen("role=manager started=9223372036854775 waiting=hostname stuck=")));
    tc_manager_title(small, 1, 5000, 1, NULL, NULL, NULL, -1, &s, 4, 6000, NULL);
    assert(small[0] == 0);
}

static void proc(struct tc_proctable *t, pid_t pid, int stat, int flag, int threads, unsigned slept, const char *wmesg,
                 const char *comm) {
    struct tc_proc *p = &t->procs[t->count++];
    memset(p, 0, sizeof(*p));
    p->pid = pid;
    p->group = pid;
    p->stat = stat;
    p->flag = flag;
    p->threads = threads;
    p->slept = slept;
    p->cpu_us = 1200;
    snprintf(p->wmesg, sizeof(p->wmesg), "%s", wmesg);
    snprintf(p->comm, sizeof(p->comm), "%s", comm);
}

static void read_from_table(const char *dir) {
    static struct tc_proctable t;
    struct tc_stuck_sample out;
    char path[512];
    FILE *f;
    memset(&t, 0, sizeof(t));
    proc(&t, 4242, SLEEP, 0x4, 1, 75, "biowait", "smbd");
    proc(&t, 4243, SLEEP, 0x84, 1, 75, "select", "smbd");  /* interruptible */
    proc(&t, 0, SLEEP, 0x204, 1, 127, "syncer", "system");  /* kernel thread */
    proc(&t, 4244, RUN, 0, 1, 0, "", "dd");
    proc(&t, 119, SLEEP, 0x80, 3, 0, "kqueue", "ACPd");     /* threads below */
    proc(&t, 120, SLEEP, 0x80, 2, 0, "kqueue", "gone");     /* exited: no threads */
    /* Thread state comes from KERN_LWP, here the proctable fixture. */
    snprintf(path, sizeof(path), "%s/procs", dir);
    mkdir(path, 0700);
    setenv("TC_TEST_PROCS", path, 1);
    snprintf(path, sizeof(path), "%s/procs/acpd", dir);
    f = fopen(path, "w");
    assert(f);
    fprintf(f, "119 1 2 3 0x80 0 900 kqueue ACPd /sbin/ACPd\n");
    fprintf(f, "lwp 119 1 3 0x80 0 kqueue\n");
    fprintf(f, "lwp 119 5 3 0x0 40 tstile\n");
    fprintf(f, "lwp 119 6 3 0x0 2 biowait\n");
    fclose(f);
    assert(tc_stuck_read(&out, &t) == 0 && !out.truncated);
    assert(out.count == 3);
    assert(out.threads[0].pid == 4242 && out.threads[0].lid == 0 && out.threads[0].slept == 75);
    assert(out.threads[0].cpu_us == 1200 && !strcmp(out.threads[0].wmesg, "biowait") &&
           !strcmp(out.threads[0].comm, "smbd"));
    assert(out.threads[1].pid == 119 && out.threads[1].lid == 5 && out.threads[1].slept == 40);
    assert(!strcmp(out.threads[1].wmesg, "tstile") && !strcmp(out.threads[1].comm, "ACPd"));
    assert(out.threads[2].pid == 119 && out.threads[2].lid == 6);
    unlink(path);
}

static void stall_steps(void) {
    static struct tc_stuck stuck;
    struct tc_stall s;
    long long t = 1000000, next;
    int i;
    memset(&s, 0, sizeof(s));
    memset(&stuck, 0, sizeof(stuck));
    assert(tc_stall_step(&s, &stuck, t) == TC_STALL_NONE);
    stuck.count = 2;
    stuck.entries[0].since = t;
    stuck.entries[1].since = t - 1000;
    assert(tc_stall_step(&s, &stuck, t + TC_STALL_MS - 1001) == TC_STALL_NONE);
    t += TC_STALL_MS - 1000;
    assert(tc_stall_step(&s, &stuck, t) == TC_STALL_SNAPSHOT && t - s.since == TC_STALL_MS);
    /* A stall that goes on: after 5, 10, 20, 40, then every 60 minutes. */
    for (i = 0; i < 6; i++) {
        static const int minutes[] = {5, 10, 20, 40, 60, 60};
        next = t + minutes[i] * 60000LL;
        assert(tc_stall_step(&s, &stuck, next - 1) == TC_STALL_NONE);
        assert(tc_stall_step(&s, &stuck, next) == TC_STALL_SNAPSHOT);
        t = next;
    }
    stuck.count = 0;
    assert(tc_stall_step(&s, &stuck, t + 1000) == TC_STALL_OVER);
    assert(tc_stall_step(&s, &stuck, t + 2000) == TC_STALL_NONE);
    /* Another stall soon after waits for the gap; one it never logged ends
     * without a word; hours later the first is logged at once again. */
    stuck.count = 1;
    stuck.entries[0].since = t;
    assert(tc_stall_step(&s, &stuck, t + 60000) == TC_STALL_NONE);
    stuck.count = 0;
    assert(tc_stall_step(&s, &stuck, t + 61000) == TC_STALL_NONE);
    t += 2LL * TC_STALL_GAP_MAX_MS;
    stuck.count = 1;
    stuck.entries[0].since = t - TC_STALL_MS;
    assert(tc_stall_step(&s, &stuck, t) == TC_STALL_SNAPSHOT && s.gap == TC_STALL_GAP_MS);
}

static void stall_lines(const char *dir) {
    static struct tc_proctable t;
    char path[512], line[1024], small[24];
    FILE *f;
    memset(&t, 0, sizeof(t));
    proc(&t, 0, SLEEP, 0x204, 3, 127, "syncer", "system");
    proc(&t, 9, SLEEP, 0x204, 1, 7, "pgdaemon", "pagedaemon"); /* NetBSD 4 */
    proc(&t, 4242, SLEEP, 0x4, 1, 75, "biowait", "smbd");
    proc(&t, 4243, SLEEP, 0x84, 1, 75, "select", "smbd");
    proc(&t, 4244, RUN, 0, 1, 0, "", "dd");
    proc(&t, 4245, TC_LSZOMB, 0, 1, 0, "", "sh");
    proc(&t, 119, SLEEP, 0x80, 2, 0, "kqueue", "ACPd");
    snprintf(path, sizeof(path), "%s/procs/stall", dir);
    f = fopen(path, "w");
    assert(f);
    fprintf(f, "0 0 0 3 0x204 127 0 syncer system\n119 1 119 3 0x80 0 900 kqueue ACPd /sbin/ACPd\n");
    fprintf(f, "lwp 0 2 3 0x0 4 biowait\nlwp 0 7 3 0x0 90 needbuf\n");
    fprintf(f, "lwp 119 1 3 0x80 0 kqueue\nlwp 119 5 3 0x0 40 tstile\n");
    fclose(f);
    tc_stall_line(line, sizeof(line), &t, TC_STALL_BLOCKED);
    assert(!strcmp(line, "4242 smbd biowait 75, 4244 dd running 0, 119.5 ACPd tstile 40"));
    tc_stall_line(line, sizeof(line), &t, TC_STALL_KERNEL);
    assert(!strcmp(line, "0.2 biowait 4, 0.7 needbuf 90, 9 pagedaemon pgdaemon 7"));
    tc_stall_line(line, sizeof(line), &t, TC_STALL_WAITING);
    assert(!strcmp(line, "4243 smbd select"));
    tc_stall_line(small, sizeof(small), &t, TC_STALL_KERNEL);
    assert(strlen(small) == sizeof(small) - 1 && !strncmp(small, "0.2 biowait 4, ", 15));
    unlink(path);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    stall_steps();
    short_episode_is_not_reported();
    uninterruptible();
    single_sleep_crosses_the_threshold_once();
    kernel_sleep_time_counts_before_the_first_sample();
    wait_that_keeps_waking_counts_from_first_sighting();
    changing_wait_channel_is_one_episode();
    cpu_progress_is_not_stuck();
    long_retrying_wait_stays_one_episode();
    cpu_progress_clears_a_stuck_episode();
    waking_up_clears_and_short_sleeps_are_silent();
    long_episode_reports_once_and_its_clear_says_so();
    first_sighting_past_report_time_starts_and_reports();
    reused_pid_is_a_new_episode();
    threads_are_followed_separately();
    every_change_reaches_the_callback();
    words();
    manager_titles();
    read_from_table(argv[1]);
    stall_lines(argv[1]);
    return 0;
}
