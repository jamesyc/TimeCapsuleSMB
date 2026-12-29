/* The foreign-process stopper (service/stopper.c), on a simulated clock. */
#include "service/stopper.h"
#include <assert.h>
#include <signal.h>
#include <string.h>

static const struct tc_stop_ours OURS = {.smb_group = 500, .rsync_group = 600, .discovery = 700, .telemetry = 800};
static struct tc_process_table table;
static struct tc_stop_signal out[TC_PROCESS_MAX];
static unsigned blocked;

static void rows(const struct tc_process_info *p, size_t n) {
    table.count = n;
    memcpy(table.processes, p, n * sizeof(p[0]));
}
static struct tc_process_info proc(pid_t pid, pid_t parent, pid_t group, enum tc_process_role role) {
    return (struct tc_process_info){pid, parent, group, (unsigned long long)pid * 10, role};
}

static void ours_are_never_targets(void) {
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {
        proc(501, 1, 500, TC_PROC_SMBD),      proc(502, 501, 500, TC_PROC_SMBD), /* a worker */
        proc(601, 1, 600, TC_PROC_RSYNC),     proc(700, 1, 700, TC_PROC_DISCOVERY),
        proc(701, 700, 700, TC_PROC_WCIFSND), proc(800, 1, 800, TC_PROC_TELEMETRY),
        proc(229, 190, 15, TC_PROC_DISKD),    proc(286, 1, 286, TC_PROC_DISKD_LOOPBACK),
    };
    rows(p, sizeof(p) / sizeof(p[0]));
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 0 && blocked == 0 && s.count == 0);
}
static void each_role_blocks_its_own(void) {
    const struct {
        struct tc_process_info p;
        unsigned block;
    } cases[] = {
        {{901, 190, 15, 9010, TC_PROC_WCIFSFS}, BLOCK_SMB | BLOCK_DISCOVERY},
        {{902, 190, 15, 9020, TC_PROC_WCIFSND}, BLOCK_DISCOVERY},
        {{903, 1, 903, 9030, TC_PROC_SMBD}, BLOCK_SMB},
        {{904, 1, 904, 9040, TC_PROC_RSYNC}, BLOCK_RSYNC},
        {{905, 1, 905, 9050, TC_PROC_DISCOVERY}, BLOCK_DISCOVERY},
        {{906, 1, 906, 9060, TC_PROC_TELEMETRY}, BLOCK_TELEMETRY},
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        struct tc_stopper s = {0};
        rows(&cases[i].p, 1);
        assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 1);
        assert(blocked == cases[i].block && out[0].pid == cases[i].p.pid && out[0].sig == SIGTERM);
        assert(out[0].role == cases[i].p.role && out[0].group == cases[i].p.group && !out[0].first_kill);
    }
    /* With none of ours running, every copy is foreign. */
    struct tc_stopper s = {0};
    const struct tc_stop_ours none = {0, 0, 0, 0};
    const struct tc_process_info p[] = {proc(701, 700, 700, TC_PROC_WCIFSND), proc(501, 1, 500, TC_PROC_SMBD)};
    rows(p, 2);
    assert(tc_stopper_step(&s, &table, &none, 0, out, &blocked) == 2 && blocked == (BLOCK_DISCOVERY | BLOCK_SMB));
}
static void term_then_kill_logged_once(void) {
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {proc(904, 1, 904, TC_PROC_RSYNC)};
    rows(p, 1);
    /* TERM at every audit until TC_STALE_KILL_MS after first seen. */
    assert(tc_stopper_step(&s, &table, &OURS, 1000, out, &blocked) == 1 && out[0].sig == SIGTERM);
    assert(tc_stopper_step(&s, &table, &OURS, 1000 + TC_STALE_KILL_MS - 1, out, &blocked) == 1);
    assert(out[0].sig == SIGTERM && out[0].waited_ms == TC_STALE_KILL_MS - 1);
    /* Then SIGKILL, logged the first time only. */
    assert(tc_stopper_step(&s, &table, &OURS, 1000 + TC_STALE_KILL_MS, out, &blocked) == 1);
    assert(out[0].sig == SIGKILL && out[0].first_kill && out[0].waited_ms == TC_STALE_KILL_MS);
    tc_stopper_sent(&s, &out[0]);
    assert(tc_stopper_step(&s, &table, &OURS, 2000 + TC_STALE_KILL_MS, out, &blocked) == 1);
    assert(out[0].sig == SIGKILL && !out[0].first_kill && blocked == BLOCK_RSYNC);
    /* Gone from the table: forgotten, and nothing blocks. */
    rows(p, 0);
    assert(tc_stopper_step(&s, &table, &OURS, 3000 + TC_STALE_KILL_MS, out, &blocked) == 0 && !blocked && !s.count);
}
static void a_kill_not_sent_is_logged_when_it_is(void) {
    /* The manager skips a signal whose PID changed hands, or that it could
     * not check: the next SIGKILL to the target is still its first. */
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {proc(904, 1, 904, TC_PROC_RSYNC), proc(903, 1, 903, TC_PROC_SMBD)};
    rows(p, 2);
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 2);
    /* A TERM sent does not count as the SIGKILL. */
    tc_stopper_sent(&s, &out[0]);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS, out, &blocked) == 2);
    assert(out[0].sig == SIGKILL && out[0].first_kill && out[1].sig == SIGKILL && out[1].first_kill);
    /* Only 903's went. */
    tc_stopper_sent(&s, &out[1]);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS + 1000, out, &blocked) == 2);
    assert(out[0].pid == 904 && out[0].first_kill && out[1].pid == 903 && !out[1].first_kill);
    /* A target already gone from the table is ignored. */
    const struct tc_stop_signal gone = {.pid = 999, .group = 999, .role = TC_PROC_RSYNC, .sig = SIGKILL};
    tc_stopper_sent(&s, &gone);
    assert(s.count == 2 && s.entries[0].sent == SIGTERM && s.entries[1].sent == SIGKILL);
}
static void the_first_signal_is_the_first_one_sent(void) {
    /* The manager counts a stuck release at its first signal. Two audits can
     * fall in one millisecond, and one can skip the signal it was given. */
    struct tc_stopper s = {0};
    struct tc_process_info p = proc(277, 181, 16, TC_PROC_STUCK_RELEASE);
    rows(&p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, 5, out, &blocked) == 1 && out[0].first);
    /* Skipped: whenever the next one goes, it is the first. */
    assert(tc_stopper_step(&s, &table, &OURS, 1000, out, &blocked) == 1 && out[0].first);
    tc_stopper_sent(&s, &out[0]);
    assert(tc_stopper_step(&s, &table, &OURS, 1000, out, &blocked) == 1 && out[0].sig == SIGTERM && !out[0].first);
    assert(tc_stopper_step(&s, &table, &OURS, 5 + TC_STALE_KILL_MS, out, &blocked) == 1);
    assert(out[0].sig == SIGKILL && !out[0].first && out[0].first_kill);
    /* Another process with its PID is counted on its own. */
    p.born += 1;
    rows(&p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, 5 + TC_STALE_KILL_MS, out, &blocked) == 1 && out[0].first);
}
static void foreign_telemetry_is_killed_after_its_grace(void) {
    /* Another generation's telemetry daemon holds nothing worth draining:
     * TERM, then SIGKILL at TC_STALE_KILL_MS, blocking ours until it is
     * gone. */
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {proc(906, 1, 906, TC_PROC_TELEMETRY)};
    rows(p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 1);
    assert(out[0].sig == SIGTERM && blocked == BLOCK_TELEMETRY);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS - 1, out, &blocked) == 1 && out[0].sig == SIGTERM);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS, out, &blocked) == 1);
    assert(out[0].sig == SIGKILL && out[0].first_kill && blocked == BLOCK_TELEMETRY);
    rows(p, 0);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS + 1000, out, &blocked) == 0 && !blocked);
}
static void a_stuck_release_is_stopped_and_blocks_nothing(void) {
    /* Apple's, under its ACPd and in ACPd's group. */
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {proc(277, 181, 16, TC_PROC_STUCK_RELEASE)};
    rows(p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 1 && blocked == 0);
    assert(out[0].pid == 277 && out[0].sig == SIGTERM && out[0].waited_ms == 0);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS, out, &blocked) == 1 && blocked == 0);
    assert(out[0].sig == SIGKILL && out[0].first_kill);
}
static void reused_pid_is_a_new_target(void) {
    struct tc_stopper s = {0};
    struct tc_process_info p = proc(904, 1, 904, TC_PROC_RSYNC);
    rows(&p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 1);
    /* The first exits; another process gets its PID before the next audit. */
    p.born += 1;
    rows(&p, 1);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS, out, &blocked) == 1);
    assert(out[0].sig == SIGTERM && out[0].waited_ms == 0);
}
static void several_at_once(void) {
    struct tc_stopper s = {0};
    const struct tc_process_info p[] = {proc(901, 190, 15, TC_PROC_WCIFSFS), proc(904, 1, 904, TC_PROC_RSYNC),
                                        proc(501, 1, 500, TC_PROC_SMBD)};
    rows(p, 3);
    assert(tc_stopper_step(&s, &table, &OURS, 0, out, &blocked) == 2 && s.count == 2);
    assert(blocked == (BLOCK_SMB | BLOCK_DISCOVERY | BLOCK_RSYNC));
    /* One goes; the other keeps its first sighting. */
    rows(&p[1], 1);
    assert(tc_stopper_step(&s, &table, &OURS, TC_STALE_KILL_MS, out, &blocked) == 1 && out[0].sig == SIGKILL);
}

int main(void) {
    ours_are_never_targets();
    each_role_blocks_its_own();
    term_then_kill_logged_once();
    a_kill_not_sent_is_logged_when_it_is();
    the_first_signal_is_the_first_one_sent();
    foreign_telemetry_is_killed_after_its_grace();
    a_stuck_release_is_stopped_and_blocks_nothing();
    reused_pid_is_a_new_target();
    several_at_once();
    return 0;
}
