#include "telemetry.h"
#include "../common/acp.h"
#include "../common/linechan.h"
#include "../common/parent.h"
#include "heartbeat_facts.h"
#include "planner.h"
#include "health.h"
#include "../common/testhook.h"
volatile sig_atomic_t telemetry_stop = 0;
static int parent_fd = -1;
/* A report the manager handed over (linechan.h), held until it is
 * delivered. Empty token: none. The manager hands one at a time:
 *
 *   empty  + `report T R`      -> held T, R
 *   held   + `report ...`      -> held (the line is logged once and ignored:
 *                                 only a manager bug sends a second)
 *   any    + a malformed line  -> unchanged (logged once, ignored)
 *   held   + REPORT delivered  -> empty, after `delivered T` is written
 *   held   + REPORT failed     -> held; the planner backs off
 *   any    + EOF, TERM, opt-out -> the process exits. The manager hands an
 *                                 unanswered report to the next daemon after
 *                                 a crash; telemetry turned off drops it, and
 *                                 a manager that stops keeps nothing. */
struct tc_report_slot {
    char token[TC_REPORT_TOKEN_LEN + 1];
    char reason[TC_REPORT_REASON_MAX + 1];
};
/* Every decision this process keeps state for, in one place: one-shot
 * modes start from a cleared one. Static, not on the stack: the facts hold
 * two network plans. */
struct telemetry_daemon {
    struct tc_planner planner;
    struct tc_heartbeat_facts facts;
    struct tc_health health;
    struct tc_heartbeat_ident ident; /* the pending heartbeat's id (telemetry.h) */
    time_t next_sample, next_probe;
    struct tc_report_slot report;
    struct tc_linebuf parent;      /* the manager's lines not yet acted on */
    int parent_gone, line_logged;
};

/* One probe round, unless the table is too full for the probe's child. */
static void probe_round(struct telemetry_daemon *d, time_t now) {
    struct tc_probe_round round;
    if (tc_health_probe_allowed(&d->health)) {
        tc_health_read_probes(&round);
        tc_health_probes(&d->health, &round, (long)now);
    } else {
        tc_health_probes_skipped(&d->health, (long)now);
    }
}

/* One sample and one probe round, for a one-shot heartbeat (not armed:
 * nothing it sees is a crossing). */
static void sample_once(struct telemetry_daemon *d, time_t now) {
    struct tc_reading reading;
    tc_health_read_sample(&reading, (long)now);
    tc_health_sample(&d->health, &reading, (long)now, 0);
    probe_round(d, now);
}
static struct telemetry_daemon daemon_state;

/* Reads what the manager sent into the daemon's line buffer: 0 once it is
 * gone. Lines wait there for the next pass, so a read during an acp
 * collection (collect_cancelled) loses none. */
static int parent_read(struct telemetry_daemon *d) {
    if (parent_fd < 0) return 1;
    if (!d->parent_gone && tc_linebuf_read(&d->parent, parent_fd) <= 0) d->parent_gone = 1;
    return !d->parent_gone;
}

/* Acts on the manager's complete lines (the slot table above d->report). */
static void parent_lines(struct telemetry_daemon *d) {
    char line[TC_LINE_MAX], token[TC_REPORT_TOKEN_LEN + 1], reason[TC_REPORT_REASON_MAX + 1];
    int got;
    while ((got = tc_linebuf_line(&d->parent, line, sizeof(line))) != 0) {
        if (got > 0 && !d->report.token[0] && tc_report_line(line, token, reason)) {
            memcpy(d->report.token, token, sizeof(token));
            memcpy(d->report.reason, reason, sizeof(reason));
        } else if (!d->line_logged) {
            fputs("telemetry: ignoring a line from the manager that hands no report\n", stderr);
            d->line_logged = 1;
        }
    }
}

/* An acp collection's cancel check: TERM, or the manager gone, which stops
 * the daemon as TERM does: the attempt the collection serves is cut short
 * and not sent (its acp keys would read as an ACP that fails), and nothing
 * is left to answer. What it reads waits in the line buffer for the next
 * pass. */
static int collect_cancelled(void) {
    size_t before = daemon_state.parent.used;
    if (!telemetry_stop && !parent_read(&daemon_state)) telemetry_stop = 1;
    if (telemetry_stop) return 1;
    if (daemon_state.parent.used != before) tc_test_trace("read the manager's lines during a collection");
    return 0;
}
static void stop(int sig) { (void)sig; telemetry_stop = 1; acp_stop_requested = 1; }
/* Scheduling runs on the monotonic clock. NTP steps the wall clock after
 * boot; a backward step would otherwise postpone heartbeats by its size. */
static time_t monotonic_seconds(void) {
    long long ms = acp_monotonic_ms();
    return ms < 0 ? -1 : (time_t)(ms / 1000);
}

/* --once: one heartbeat with its own reason, read afresh, after one sample
 * and probe round. It touches nothing a running daemon uses, so it can run
 * beside one. */
static int run_once(struct telemetry_daemon *d, struct tc_payload_context *ctx, const char *reason) {
    enum tc_outcome done;
    if (!telemetry_enabled()) return 0;
    sample_once(d, monotonic_seconds());
    memset(&ctx->reuse, 0, sizeof(ctx->reuse));
    if (telemetry_stop) return 0;
    return telemetry_cycle(reason, ctx, &done);
}

/* A planned heartbeat attempt, from planner_next to here:
 *   planned   daemon_pass clears the attempt record (ctx->sent) and sets
 *             the facts it may keep (ctx->reuse);
 *   built     telemetry_payload fills the record in; an attempt cancelled
 *             before it builds a payload never gets here and its record
 *             stays empty;
 *   finished  here, once, whatever ended it.
 * Finishing is the only transition out: a delivered heartbeat's health
 * events are marked reported (only those its payload carried; events
 * noted since stay pending) and the daemon's pending id is done, so the
 * next heartbeat takes a new one (a delivered report restarts the schedule
 * too, so the heartbeat that id belonged to is not retried); a delivered
 * report is answered and leaves the slot; then the planner learns the
 * outcome (planner.h), which also keeps the delivery record the next
 * payload sends. Any other outcome leaves the events, the id and the
 * report for the retry. The answer goes in one write; one that does not
 * stops the daemon, and the manager hands the report to the next one,
 * which sends it under the same id. */
static void heartbeat_finished(struct telemetry_daemon *d, const struct tc_payload_context *ctx,
                               const struct tc_attempt *attempt, enum tc_outcome outcome) {
    if (outcome == TC_OUTCOME_DELIVERED) {
        if (ctx->sent.health) tc_health_delivered(&d->health, ctx->sent.health_token);
        tc_heartbeat_ident_clear(&d->ident);
        if (attempt->kind == TC_ATTEMPT_REPORT) {
            char line[TC_LINE_MAX];
            /* A manager gone during the attempt needs no answer. The read
             * sees one that died while the POST ran, which would otherwise
             * read here as a channel that cannot be written (one seen by
             * the collection's cancel check stopped the attempt). */
            if (parent_fd >= 0 && parent_read(d) &&
                (!tc_delivered_format(line, sizeof(line), d->report.token) || tc_line_send(parent_fd, line) != 1)) {
                fputs("telemetry: cannot answer the manager; stopping\n", stderr);
                telemetry_stop = 1;
            }
            memset(&d->report, 0, sizeof(d->report));
        }
    }
    planner_finished(&d->planner, (long)monotonic_seconds(), attempt, outcome);
}

/* One pass of the daemon at now, each step only when it is due: a sample
 * (a few sysctls, no fork), a probe round (at most
 * TC_HEALTH_PROBE_ROUND_MAX_MS), then the heartbeat the planner allows.
 * Sampling pauses while a heartbeat runs. The first sample comes before any
 * heartbeat and touches the static buffers, so later reads need no new
 * pages. Returns the exit status of the last heartbeat: 0 delivered, 1
 * not (rc when this pass took none).
 *
 *   pass     sample (due) -> probe round (due) -> planner_next
 *   none     -> return
 *   attempt  -> clear ctx->sent, set ctx->reuse
 *            -> telemetry_stop ? CANCELLED : telemetry_cycle -> outcome
 *            -> heartbeat_finished(outcome), exactly once per attempt
 *
 * A manager report is sent under its own token's id (ident NULL), so the
 * daemon's pending id stays for its own heartbeat. */
static int daemon_pass(struct telemetry_daemon *d, struct tc_payload_context *ctx, time_t now, int rc) {
    struct tc_attempt attempt;
    enum tc_outcome done = TC_OUTCOME_CANCELLED;
    int report;
    if (now >= d->next_sample) {
        struct tc_reading reading;
        tc_health_read_sample(&reading, (long)now);
        tc_health_sample(&d->health, &reading, (long)now, planner_armed(&d->planner, (long)now));
        d->next_sample = now + TC_HEALTH_SAMPLE_SECONDS;
    }
    if (now >= d->next_probe) {
        probe_round(d, now);
        d->next_probe = monotonic_seconds() + tc_health_next_probe_delay(&d->health);
    }
    attempt = planner_next(&d->planner, (long)now, tc_health_requests(&d->health), d->report.token[0] != '\0');
    if (attempt.kind == TC_ATTEMPT_NONE) return rc;
    report = attempt.kind == TC_ATTEMPT_REPORT;
    memset(&ctx->sent, 0, sizeof(ctx->sent));
    ctx->reuse = attempt.facts;
    ctx->ident = report ? NULL : &d->ident;
    ctx->report_token = report ? d->report.token : NULL;
    if (!telemetry_stop) (void)telemetry_cycle(report ? d->report.reason : attempt.reason, ctx, &done);
    ctx->ident = &d->ident;
    ctx->report_token = NULL;
    heartbeat_finished(d, ctx, &attempt, done);
    return done == TC_OUTCOME_DELIVERED ? 0 : 1;
}

/* --daemon: a pass every second until TERM, opt-out or the parent's exit.
 * The boot heartbeat and the first probe round wait out the same hold
 * (planner.h): at daemon start smbd is often not listening yet, and a pass
 * probes before it plans, so the boot heartbeat carries that round. Each
 * pass first acts on what the manager sent; the 1 s sleep is the most a
 * handed report waits to be seen (no select on stdin: its EOF would stay
 * readable). */
static int run_daemon(struct telemetry_daemon *d, struct tc_payload_context *ctx) {
    long hold_until = (long)monotonic_seconds() + TC_BOOT_HOLD_SECONDS;
    int rc = 0;
    ctx->ident = &d->ident;
    ctx->delivery = &d->planner.delivery;
    planner_init(&d->planner, TC_ARM_AFTER_SECONDS, hold_until);
    d->next_probe = (time_t)hold_until;
    while (!telemetry_stop) {
        time_t now = monotonic_seconds();
        if (now < 0) {
            fputs("telemetry: cannot read monotonic clock\n", stderr);
            return 1;
        }
        /* Recheck while idle so a running daemon observes a manual opt-out.
         * An active cycle still finishes and reaps its acp children. */
        parent_read(d);
        parent_lines(d);
        if (!telemetry_enabled() || d->parent_gone) return 0;
        rc = daemon_pass(d, ctx, now, rc);
        tc_test_trace("pass");
        /* An unreapable ACP child stops the shared reader; do not keep
         * scheduling collections a kernel cannot finish. */
        if (acp_stop_requested) telemetry_stop = 1;
        if (!telemetry_stop) sleep(1);
    }
    return rc;
}

int tc_telemetry_main(int argc, char **argv) {
    int daemon = 0;
    const char *reason = "manual";
    struct telemetry_daemon *d = &daemon_state;
    struct tc_payload_context ctx;
    memset(d, 0, sizeof(*d));
    memset(&ctx, 0, sizeof(ctx));
    /* One-shot modes: reuse zeroed reads afresh, and no delivery record or
     * pending id (run_daemon sets both). */
    ctx.facts = &d->facts;
    ctx.health = &d->health;
    signal(SIGTERM, stop); signal(SIGINT, stop); signal(SIGPIPE, SIG_IGN);
    if (argc == 2 && !strcmp(argv[1], "--version")) { puts(HEARTBEAT_AGENT_VERSION); return 0; }
    /* Uninstall in v3.9.0 and older apps runs this and stops on any status
     * but 0 or 75. There is nothing left to clean. */
    if (argc == 2 && !strcmp(argv[1], "--cleanup")) return 0;
    if ((argc == 2 || argc == 3) && !strcmp(argv[1], "--print-payload")) {
        char json[HEARTBEAT_MAX_JSON];
        struct tc_payload_result built;
        sample_once(d, monotonic_seconds());
        if (telemetry_payload(json, sizeof(json), argc == 3 ? argv[2] : reason, &ctx, &built)) return 1;
        fputs(json, stdout); return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "--daemon")) daemon = 1;
    else if ((argc == 2 || argc == 3) && !strcmp(argv[1], "--once")) reason = argc == 3 ? argv[2] : reason;
    else {
        fputs("Usage: telemetry --daemon | --once [reason] | --print-payload [reason] | --version\n", stderr);
        return 2;
    }
    if (daemon) {
        parent_fd = tc_parent_pipe();
        if (parent_fd >= 0 && getpgrp() == getpid())
            acp_set_scope(1, collect_cancelled);
#if defined(__NetBSD__)
        setproctitle("role=telemetry --daemon");
#endif
    }
    return daemon ? run_daemon(d, &ctx) : run_once(d, &ctx, reason);
}
