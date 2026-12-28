#include "../common/acp.h"
#include "../common/events.h"
#include "../common/linechan.h"
#include "../common/log.h"
#include "../common/process.h"
#include "../common/testhook.h"
#include "../common/worker.h"
#include "../samba/image.h"
#include "../samba/staging.h"
#include "../storage/settle.h"
#include "acpd_reads.h"
#include "bufstall.h"
#include "diskd.h"
#include "procfacts.h"
#include "stopper.h"
#include "inspect.h"
#include "proctable.h"
#include "audit_schedule.h"
#include "storage_schedule.h"
#include "mast_schedule.h"
#include "delivery.h"
#include "lifecycle.h"
#include "stuck.h"
#include "service.h"
#include "../telemetry/entropy.h"
#include <sys/file.h>
#include <sys/stat.h>

#define MANAGER_LOG TC_RAM_ROOT "/var/runtime.log"
#define SETTINGS_MS 30000
#define INVENTORY_MS 10000
#define AUDIT_MS 30000
/* Staging copies smbd from the disk, and reads can be slow for the first
 * minutes after boot while the disk spins up and settles. */
#define STAGE_JOB_MS 240000
/* A staging run reads its binary at most twice (worker.h): both reads, at
 * their budget, and the run's other steps fit before it is stopped. */
typedef char stage_job_fits_two_payload_reads[2 * TC_PAYLOAD_READ_BUDGET_MS + 30000 <= STAGE_JOB_MS ? 1 : -1];
/* Host tests shorten these two; the device uses the defaults. */
#ifndef JOB_RETRY_MS
#define JOB_RETRY_MS 5000
#endif
/* A disk that appears after boot settles (a slow USB spin-up) can leave one
 * storage pass with no payload anywhere. payload=missing waits for a second
 * pass this long after the first to agree: longer than a MaSt poll
 * (INVENTORY_MS) plus TC_STORAGE_SETTLE_MS, so a late disk is in it. */
#ifndef TC_PAYLOAD_RECHECK_MS
#define TC_PAYLOAD_RECHECK_MS 30000
#endif
/* How often a running smbd's lock directory is measured (check_locks). The
 * reset limit leaves room for a few tdb steps; filling it takes far longer. */
#ifndef TC_LOCKS_CHECK_MS
#define TC_LOCKS_CHECK_MS 5000
#endif
/* After a reset, a refill restarts smbd again this soon only past
 * TC_LOCKS_FULL_BYTES, so it cannot keep restarting smbd. */
#ifndef TC_LOCKS_RESET_GAP_MS
#define TC_LOCKS_RESET_GAP_MS 600000
#endif
/* A disk not mounting this long, with no other holding the Samba files, goes
 * in the title and a heartbeat (sample_unmounted). A claim cycle takes about
 * a minute (two attempts of DISKD_USE_VOLUME_MOUNT_TIMEOUT_SECONDS); a
 * spun-down disk mounts in the first. */
#ifndef TC_UNMOUNTED_MS
#define TC_UNMOUNTED_MS 600000
#endif
/* launch_role's exit status when the RAM image does not match its deployed
 * checksum or is gone: neither rsync (errcode.h: 0-35, 124-127) nor smbd
 * exits with it. */
#define LAUNCH_EXIT_DAMAGED 120
/* The loop wakes at least this often without an event; buffer-stall sampling
 * (bufstall.h) runs on these passes. Host tests shorten it with the stall
 * timings. */
#ifndef TC_MANAGER_PASS_MS
#define TC_MANAGER_PASS_MS 1000
#endif
/* boot.sh's hard link to Apple's multi-call ACPd, and Apple's own path. */
#ifndef TC_DISKD_PATH
#define TC_DISKD_PATH "/usr/libexec/diskd"
#endif
#ifndef TC_DISKD_STOCK
#define TC_DISKD_STOCK "/sbin/diskd"
#endif
/* A buffer-stall report's cool-down after delivery. */
#ifndef TC_BUFSTALL_REPORT_MS
#define TC_BUFSTALL_REPORT_MS 3600000
#endif
/* Heartbeats waiting to go to telemetry: stuck processes (each episode sends
 * at most two), lock-directory resets, and the reports sent once per manager
 * (once_prefixes), so a few cover several at once. A once-report that a full
 * queue drops is queued again later (report_once). */
#define REPORT_QUEUE 4
/* Room for the once-reports a manager delivers: today unmounted:internal|usb,
 * payload: and rsync:, each missing|damaged|unreadable, for each program a
 * slow_copy: and a listener: for each thing it lacked (IPv4|IPv6|all|unread),
 * and a diskd:PHASE:REASON or two (tc_diskd_watch), with room to spare. A
 * full list sends no new one rather than one again and again. */
#ifndef ONCE_REPORTS
#define ONCE_REPORTS 24
#endif
/* A copy of a binary this slow is reported once per manager and program
 * (slow_copy:NAME:SECONDS, a once-report): how close healthy disks come to
 * the read budget (worker.h TC_PAYLOAD_READ_BUDGET_MS). */
#ifndef TC_SLOW_COPY_MS
#define TC_SLOW_COPY_MS 30000
#endif
/* Stuck processes named in the manager's process title, longest first. */
#define STUCK_TITLE_MAX 4

struct unit;
struct managed {
    struct tc_child child;
    /* When it may start and what it answers (lifecycle.h). */
    struct tc_lifecycle life;
    /* Its stdin answers (telemetry's: the report channel, linechan.h). */
    int duplex;
    /* The unit whose RAM image this role runs (smbd, rsync), else NULL. */
    struct unit *unit;
};
/* What a unit's title token says (stuck.h): a file it needs is missing from
 * the payload, or its disk copy is damaged (other bytes than deploy wrote),
 * which a reinstall fixes; or the disk could not read it, or only too slowly
 * (worker.h tc_read_damage), which a reinstall does not: the disk is failing. */
enum verdict { VERDICT_NONE, VERDICT_MISSING, VERDICT_DAMAGED, VERDICT_UNREADABLE };
static const char *const verdict_names[] = {NULL, "missing", "damaged", "unreadable"};
/* A program staged from the payload into RAM and run from there: smbd for
 * Samba, and rsync. Each has its own image (image.h), staging job and
 * publish, so neither waits on, stops or copies the other. */
struct manager;
/* What differs between the units; everything else is one pump (pump_unit). */
struct unit_kind {
    const char *name;
    unsigned block;
    /* rsync: nothing needs it back quickly, so each failed run waits longer
     * than the last (1x, 3x, then 12x TC_STORAGE_RETRY_MS); Samba retries
     * after JOB_RETRY_MS. */
    int backs_off;
    /* Samba: its files are what makes a payload (storage/runtime.c), so one
     * missing is for storage to report (payload=missing); rsync's missing
     * files are its own verdict. */
    int defines_payload;
    int (*job)(void *);
    int (*publish)(void);
    void (*discard)(void);
    /* Whether the unit runs at all (rsync can be disabled), and whether it
     * may stage now (Samba maps the hostname, so it waits for one). */
    int (*wanted)(const struct manager *);
    int (*may_stage)(const struct manager *);
    /* Before a run; 0 to wait (Samba's copy needs the old smbd gone first). */
    int (*prepare)(struct manager *, long long now);
    /* After a publish, if set: what the manager now serves from. */
    void (*applied)(struct manager *);
    /* How its running program takes new files (delivery.h). */
    enum tc_delivery_way way;
    /* The TCP port its program listens on, for IPv4 and IPv6 (the audit):
     * its connections there are its clients. */
    unsigned port;
};
struct unit {
    const struct unit_kind *kind;
    struct managed *role;
    struct tc_image image;
    struct tc_child job;
    /* What the run in flight does with the binary, and what it reported. */
    struct tc_stage_copy how;
    struct tc_stage_result result;
    /* revision counts changes to what the unit stages, stage_revision is the
     * run in flight's; dirty: its published files are not the current ones;
     * retry: when a run may start again after one failed (the kind's
     * policy), apart from the image's wait, which paces copies only. */
    unsigned revision, stage_revision;
    int dirty;
    struct tc_storage_retry retry;
    /* The CRC-32 the verified RAM copy was checked against (-1 for none),
     * which each launch checks; what the last damage read; and the wait the
     * last failure logged, so a retry that changes nothing logs nothing. */
    long long crc32, seen, logged_wait;
    /* The first slow copy's report (TC_SLOW_COPY_MS), sent once per manager
     * (report_once); empty for none. */
    char slow_copy[64];
    /* The files the last run that got that far found missing from the
     * payload (tc_stage_result.missing): the title's verdict, until a run
     * finds them or the payload changes. */
    int missing;
    /* Its verdict as update_payload_title last derived it (the title's
     * payload= for Samba, rsync= for rsync). */
    enum verdict shown;
    /* The published files its program has (delivery.h). */
    struct tc_delivery delivery;
    /* Its program's listener families as the last audit read them. */
    unsigned families;
};
/* smbd and rsync: m->units[], in that order. */
#define UNITS 2
static enum verdict unit_verdict(const struct unit *u) {
    if (u->image.state == TC_IMAGE_DISK_DAMAGED)
        return tc_stage_disk_unreadable(u->seen) ? VERDICT_UNREADABLE : VERDICT_DAMAGED;
    /* Files that make the payload missing are storage's to report. */
    return u->missing && !u->kind->defines_payload ? VERDICT_MISSING : VERDICT_NONE;
}
struct role_launch {
    char *const *argv;
    const char *log;
    const struct tc_volume *volume;
    int unbounded;
    /* The CRC-32 argv[0] must have, or -1 for no check. */
    long long crc32;
};
struct audit_result {
    struct tc_process_table table;
    /* Each unit's program as the audit found it (m->units[] order): its
     * pid, whether fstat read its sockets, its listener families, and its
     * clients (tc_tcp_clients; -1 when not read: unreadable, or not needed). */
    struct unit_probe {
        pid_t pid;
        int probed, clients;
        unsigned families;
    } probes[UNITS];
};
struct mast_result {
    int status;
    size_t length;
    char text[TC_MAST_MAX + 1];
};
struct manager {
    struct tc_events events;
    struct tc_storage_settle topology;
    /* When the next storage pass is due, and the payload verdict
     * (storage_schedule.h). */
    struct tc_storage_schedule storage_schedule;
    uint32_t storage_request;
    struct tc_storage_snapshot storage, applied_storage, storage_result;
    struct tc_samba_settings settings, applied_settings, settings_result;
    struct managed smb, discovery, telemetry, rsync, diskd;
    struct tc_child storage_job, settings_job, audit_job;
    struct unit samba_unit, rsync_unit;
    /* Both, for everything done to each alike. */
    struct unit *units[UNITS];
    struct audit_result audit_result;
    struct tc_child mast_job;
    struct mast_result mast_result;
    /* Disk owner handoff (diskd.h): the machine and its readiness probe; the
     * last completed audit's table, which says whether a single owner is
     * stock or loopback; a signature of the owner set, whose change asks for
     * an audit. Process-local. */
    struct tc_diskd handoff;
    struct tc_child diskd_probe;
    unsigned probe_token;
    /* Our launched diskd once it has exec'd: its identity, so its reaped exit
     * retires it at once (tc_diskd_owner_exited). */
    struct tc_proc_identity diskd_child_identity;
    /* The handoff generation the storage job started under, and the one the
     * accepted storage snapshot belongs to: a new owner's first pass starts
     * from no previous snapshot, so every volume is claimed again. */
    unsigned storage_job_generation, storage_owner_generation;
    /* The diskd owner the MaSt read in flight reads for (handoff.generation). */
    unsigned mast_job_generation;
    struct tc_process_table audited;
    unsigned long long owners_signature;
    int diskd_child_execd;
    /* What the TERM and watch lines add to the table's rows
     * (log_handoff_facts): the last sample that showed disk work, and the
     * last that showed a foreign wcifsfs or wcifsnd (-1: none yet).
     * acpd_reads times ACPd's listener after the TERM. Process-local. */
    long long disk_work_at, netbios_at;
    struct tc_acpd_quiet acpd_quiet; /* describes procs, updated with it */
    struct tc_child acpd_reads;
    enum tc_diskd_phase logged_phase;
    enum tc_diskd_reason logged_reason;
    struct tc_share_set discovery_shares;
    char discovery_name[16];
    int discovery_diskless, discovery_afp, discovery_debug;
    int have_settings, have_applied, stopping, tune_ata;
    int ownership_ready;
    unsigned blocked;
    struct tc_stopper stopper;
    long long settings_at;
    struct tc_mast_schedule mast;
    struct tc_audit_schedule audits;
    /* The title's wait= word as last shown. */
    char wait_shown[64];
    /* The lock directory passed TC_LOCKS_RESET_BYTES: smbd is stopping, and
     * the directory is emptied before it starts again. */
    int locks_reset;
    long long locks_check_at, locks_reset_at;
    /* The device hostname staging last mapped: empty until first found.
     * Staging, and so Samba, waits while the kernel hostname is unset. */
    char hostname[256];
    int hostname_waiting;
    /* Since when a disk MaSt lists has not mounted while no other holds the
     * Samba files, on the manager's clock, -1 while that is not so (the
     * title's unmounted=). unmounted_paused is how much of that diskd spent
     * checking or formatting a disk, which does not count towards
     * TC_UNMOUNTED_MS; unmounted_sampled is the previous sample and
     * unmounted_maintenance whether it saw that. Process-local. */
    long long unmounted_since, unmounted_paused, unmounted_sampled;
    int unmounted_shown, unmounted_maintenance;
    long long hostname_wait_since;
    /* When this manager started, on the monotonic clock (-1 if unreadable):
     * the title's started=, from which doctor measures the startup age. */
    long long started_ms;
    /* The process table, read once per pass (proctable.h) for buffer-stall
     * recovery, stuck-process detection, leftover DHCPv6 clients and the next
     * audit. */
    struct tc_proctable procs;
    long long sample_at;
    int procs_valid, procs_unreadable;
    /* Passes that stopped leftover DHCPv6 clients, counted for the log. */
    unsigned dhcp6_cleanups;
    /* Stuck DHCPv6 releases stopped (README F25), counted for the log. */
    unsigned releases_stopped;
    /* Buffer-cache stall recovery (bufstall.h); process-local by design. */
    struct tc_bufstall bufstall;
    long long report_at;
    int bufstall_unreadable, bufstall_write_failed, bufstall_wake_failed;
    /* Ended episodes not yet reported, merged: worst outcome, longest wait. */
    enum tc_bufstall_outcome report_outcome;
    long long report_longest;
    /* The in-flight snapshot is separate from episodes ending during it. */
    enum tc_bufstall_outcome report_inflight_outcome;
    long long report_inflight_longest;
    /* The pending buffer-stall report's token (pump_reports). */
    char bufstall_token[17];
    /* Processes stuck in the kernel (stuck.h); process-local by design. */
    struct tc_stuck stuck;
    struct tc_stall stall;
    int stuck_truncated_logged;
    /* Heartbeat reasons not yet sent, oldest first, and the one handed to
     * telemetry (empty when the handed report, if any, is a buffer-stall
     * one). once_delivered: the once-reports this manager delivered.
     * Process-local. */
    char queue[REPORT_QUEUE][64];
    size_t queue_count;
    char queue_inflight[64];
    int queue_dropped;
    char once_delivered[ONCE_REPORTS][64];
    size_t once_count;
    int once_full_logged;
    /* The token of the queue's front report, handed or waiting
     * (pump_reports). */
    char queue_token[17];
    /* The report handed to the telemetry daemon (pump_reports), the daemon
     * it went to (its start time: a later daemon can reuse the descriptor,
     * never the time), and the lines that daemon sent (pump_channel). */
    enum { HANDED_NONE, HANDED_QUEUE, HANDED_BUFSTALL } handed;
    long long handed_started, channel_started;
    struct tc_linebuf channel;
    int channel_logged;
};

static void report_once(struct manager *m, const char *reason);
static void lower(long long *deadline, long long value) {
    if (value >= 0 && (*deadline < 0 || value < *deadline))
        *deadline = value;
}
/* A test trace with the manager's clock (testhook.h), so a test reads when
 * from the product, not from its own thread; nothing on a device. */
static void trace_at(const char *what, long long now) {
#ifdef TC_NATIVE_TEST
    char line[64];
    snprintf(line, sizeof(line), "%s at %lld", what, now);
    tc_test_trace(line);
#else
    (void)what;
    (void)now;
#endif
}
/* The title's payload= word: Samba's files missing from every disk, else
 * Samba's own verdict; NULL for none. */
static const char *payload_word(const struct manager *m) {
    return m->storage_schedule.missing ? "missing" : verdict_names[m->samba_unit.shown];
}
/* Doctor reads started=, payload=missing|damaged|unreadable, rsync=missing|damaged|unreadable, wait=, unmounted=
 * and stuck=PID:COMM:WAIT:SECONDS[,...] from the title (stuck.h tc_manager_title; ps shows a sleep time of at most
 * 127 s, and none for a wait that keeps waking). */
static void set_manager_title(const struct manager *m) {
    char title[320], handoff[96]; /* the word's longest form is 70 */
    tc_diskd_word(&m->handoff, handoff, sizeof(handoff));
    tc_manager_title(title, sizeof(title), m->started_ms, m->hostname_waiting, payload_word(m),
                     verdict_names[m->rsync_unit.shown], m->wait_shown[0] ? m->wait_shown : NULL,
                     m->unmounted_shown ? m->unmounted_since : -1, &m->stuck,
                     STUCK_TITLE_MAX, acp_monotonic_ms(), handoff);
#if defined(__NetBSD__)
    setproctitle("%s", title);
#elif defined(TC_NATIVE_TEST)
    {
        /* Host tests read each title ps would show on a device. */
        const char *root = getenv("TC_TEST_ROOT");
        char path[1024];
        FILE *titles;
        if (root && snprintf(path, sizeof(path), "%s/titles", root) < (int)sizeof(path) && (titles = fopen(path, "a"))) {
            fprintf(titles, "%s\n", title);
            fclose(titles);
        }
    }
#else
    (void)title;
#endif
}
static void changed(struct manager *m, long long now);
/* Each unit's verdict, the same way for both: its program stays off until a
 * reinstall or, for an unreadable disk copy, a new disk, so doctor and
 * deploy report it instead of waiting. Samba's keeps file sharing off;
 * rsync's, while rsync is enabled, only rsync, and doctor's rsync check
 * reports it. */
static enum verdict shown_verdict(const struct manager *m, const struct unit *u) {
    return m->have_settings && u->kind->wanted(m) ? unit_verdict(u) : VERDICT_NONE;
}
/* IPv4 and IPv6 wildcard listeners (inspect.h): smbd and rsync serve both. */
#define DUAL_STACK 3u
/* The family a partial program lacks: it has exactly one of the two. */
static const char *missing_family(unsigned families) {
    return (families & DUAL_STACK) == 1u ? "IPv6" : "IPv4";
}
/* The title's wait= word: each unit that answers on one family only, the
 * family it lacks, and what its restart waits for, its deadline or its
 * clients (smbd:IPv6:clients). Doctor says why the listener is missing. */
static void wait_word(const struct manager *m, char *out, size_t size) {
    size_t used = 0, i;
    out[0] = 0;
    for (i = 0; i < UNITS; i++) {
        const struct unit *u = m->units[i];
        int deferred = u->role->life.state == TC_LIFE_DEFERRED;
        int wrote;
        if (u->role->life.state != TC_LIFE_PARTIAL && !deferred)
            continue;
        wrote = snprintf(out + used, size - used, "%s%s:%s:%s", used ? "," : "", u->kind->name,
                         missing_family(u->families), deferred ? "clients" : "deadline");
        if (wrote < 0 || (size_t)wrote >= size - used) {
            out[used] = 0;
            return;
        }
        used += (size_t)wrote;
    }
}
static void update_payload_title(struct manager *m) {
    char wait[sizeof(m->wait_shown)];
    int changed = 0;
    size_t i;
    for (i = 0; i < UNITS; i++) {
        enum verdict verdict = shown_verdict(m, m->units[i]);
        changed |= verdict != m->units[i]->shown;
        m->units[i]->shown = verdict;
    }
    wait_word(m, wait, sizeof(wait));
    if (strcmp(wait, m->wait_shown)) {
        strcpy(m->wait_shown, wait);
        changed = 1;
    }
    if (changed)
        set_manager_title(m);
}
/* ACPd sets the hostname a few seconds after the manager starts and gives no
 * notice (sethostname() only); the loop wakes at least once a second, so each
 * pass checks it. smbd resolves this name at every login (issue #54), so
 * staging, and with it Samba, waits for it indefinitely. */
static void observe_hostname(struct manager *m, long long now) {
    char name[256];
    tc_hostname_read(name, sizeof(name));
    if (!name[0]) {
        if (!m->hostname_waiting) {
            if (m->hostname[0])
                timestamped_fprintf(stderr, "manager: hostname is no longer set; Samba keeps running, new staging waits\n");
            else
                timestamped_fprintf(stderr, "manager: waiting for the device hostname before starting Samba\n");
            m->hostname_waiting = 1;
            m->hostname_wait_since = now;
            set_manager_title(m);
        }
        return;
    }
    if (!m->hostname[0]) {
        timestamped_fprintf(stderr, "manager: hostname found: %s after %lld ms\n", name, now - m->hostname_wait_since);
    } else if (strcmp(name, m->hostname)) {
        timestamped_fprintf(stderr, "manager: hostname changed from %s to %s\n", m->hostname, name);
        changed(m, now); /* Restage: map the new name and reload Samba. */
    } else if (m->hostname_waiting) {
        timestamped_fprintf(stderr, "manager: hostname found again: %s after %lld ms\n", name, now - m->hostname_wait_since);
    }
    if (strcmp(name, m->hostname))
        strcpy(m->hostname, name);
    if (m->hostname_waiting) {
        m->hostname_waiting = 0;
        set_manager_title(m);
    }
}
/* A run in flight read what is about to change: it is superseded. */
static void unit_superseded(struct unit *u, long long now) {
    u->revision++;
    if (u->job.group)
        tc_child_stop(&u->job, now, 1);
}
/* What the unit stages changed: its files are published again. Another
 * episode: its retries start over, and its first failure is logged whatever
 * the last one waited. */
static void unit_changed(struct unit *u, long long now) {
    unit_superseded(u, now);
    u->dirty = 1;
    tc_storage_retry_finish(&u->retry, now, 0);
    u->logged_wait = -1;
}
static void changed(struct manager *m, long long now) {
    unit_changed(&m->samba_unit, now);
}
static void stop_role(struct managed *role, long long now, int allow_kill) {
    tc_lifecycle_stop(&role->life);
    tc_child_stop(&role->child, now, allow_kill);
}
/* The launch found the RAM copy damaged or gone, which relaunching never
 * fixes, and it is no exit of the program's own. Only a unit's role checks
 * an image. */
static int launch_refused(const struct managed *role) {
    return role->unit && !role->child.overflow && WIFEXITED(role->child.status) &&
           WEXITSTATUS(role->child.status) == LAUNCH_EXIT_DAMAGED;
}
/* A role's child from start to reap (process.c), allow_kill set as diskd's
 * is not:
 *   running  -> leader exits, group alive -> TERM to the group
 *            -> TC_CHILD_GRACE_MS -> SIGKILL to the group -> reaped
 *   stopping -> TERM to the leader -> TC_CHILD_GRACE_MS -> SIGKILL to the
 *               group -> reaped
 * Reaped, a role that was not asked to stop is started again after its
 * lifecycle's backoff (lifecycle.h). */
static void poll_role(struct managed *role, const char *name, long long now, int allow_kill) {
    int reaped;
    if (!role->child.group)
        return;
    reaped = tc_child_poll(&role->child, now);
    /* Its leader is gone, though its group may drain a while yet: it answers
     * nothing now, so it is not advertised while it drains. */
    if (role->child.exited && role->life.running)
        tc_lifecycle_leader_exited(&role->life);
    if (!reaped)
        return;
    switch (tc_lifecycle_reaped(&role->life, launch_refused(role) ? TC_LIFE_REFUSED : TC_LIFE_EXITED, now)) {
    case TC_LIFE_REFUSED:
        /* Staging copies it again when the image allows, and the program
         * starts as soon as that copy is verified. */
        tc_image_refused(&role->unit->image, now);
        timestamped_fprintf(stderr, "manager: %s in RAM is damaged; copying it again from the disk in %lld ms\n",
                            name, role->unit->image.wait.at - now);
        break;
    case TC_LIFE_EXITED:
        timestamped_fprintf(stderr, "manager: %s exited; retry in %lld ms\n", name, role->life.retry_at - now);
        break;
    case TC_LIFE_STOPPED_AS_ASKED:
        break;
    }
    tc_child_close(&role->child);
    role->child.allow_kill = allow_kill;
}
static int launch_role(void *opaque) {
    const struct role_launch *launch = opaque;
    struct stat st;
    int guard = -1, fd;
    /* Only a launch touches payload logs; healthy audits remain RAM-only.
     * The child does slow filesystem work so the manager stays responsive. */
    if (launch->volume) {
        guard = tc_storage_guard(launch->volume);
        if (guard < 0) {
            fprintf(stderr, "launch: log volume unavailable: %s\n", launch->log);
            return 1;
        }
    }
    if (!launch->unbounded && tc_log_trim(launch->log))
        fprintf(stderr, "launch: unable to trim %s: %s\n", launch->log, strerror(errno));
    fd = open(launch->log, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, 0600);
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        (guard >= 0 && !tc_storage_guard_valid(launch->volume, guard))) {
        fprintf(stderr, "launch: log destination unavailable: %s\n", launch->log);
        if (fd >= 0) close(fd);
        if (guard >= 0) close(guard);
        return 1;
    }
    if (guard >= 0) close(guard);
    if (dup2(fd, STDOUT_FILENO) < 0 || dup2(fd, STDERR_FILENO) < 0) { close(fd); return 1; }
    if (fd > STDERR_FILENO) close(fd);
    /* Staging checked the bytes it read from the disk; this checks what
     * exec reads, the RAM copy, which can differ or change after staging,
     * and a damaged image may run and crash rather than fail to exec. A
     * symlink is a test build linked in by hand (tests.samba.swap_smbd): it
     * must be readable but need not match, so it is not read through. A
     * regular file, the only kind staging writes, must match. Either way a
     * fresh copy replaces one that fails. */
    if (launch->crc32 >= 0) {
        uint32_t crc;
        int linked = !lstat(launch->argv[0], &st) && S_ISLNK(st.st_mode), fd = -1;
        if (linked ? (fd = open(launch->argv[0], O_RDONLY)) < 0 : tc_file_crc32(launch->argv[0], &crc) != 0) {
            fprintf(stderr, "launch: %s unreadable: %s\n", launch->argv[0], strerror(errno));
            return LAUNCH_EXIT_DAMAGED;
        }
        if (fd >= 0)
            close(fd);
        if (!linked && crc != (uint32_t)launch->crc32) {
            fprintf(stderr, "launch: %s has CRC-32 %08x, deployed %08x; not starting it\n", launch->argv[0],
                    (unsigned)crc, (unsigned)launch->crc32);
            return LAUNCH_EXIT_DAMAGED;
        }
    }
    execv(launch->argv[0], launch->argv);
    fprintf(stderr, "exec %s: %s\n", launch->argv[0], strerror(errno));
    return 127;
}
static int start_role(struct managed *role, char *const argv[], const char *log, long long now,
                      int allow_kill, const struct tc_volume *volume, int unbounded) {
    struct role_launch launch = {argv, log, volume, unbounded, role->unit ? role->unit->crc32 : -1};
    if (role->child.group || !tc_lifecycle_may_start(&role->life, now))
        return -1;
    if (role->duplex ? tc_child_fork_duplex(&role->child, launch_role, &launch, MANAGER_LOG)
                     : tc_child_fork(&role->child, launch_role, &launch, MANAGER_LOG, NULL, 0, 0)) {
        tc_lifecycle_launch_failed(&role->life, now);
        return -1;
    }
    role->child.allow_kill = allow_kill;
    tc_lifecycle_started(&role->life, now);
    if (role->unit) {
        /* It reads the published files as it starts. */
        tc_delivery_started(&role->unit->delivery);
        role->unit->families = 0;
    }
    return 0;
}
static int settings_job(void *opaque) {
    struct manager *m = opaque;
    struct tc_samba_settings result;
    tc_worker_begin("settings");
    /* The hostname staging maps, so a read after it is set derives the same
     * NetBIOS name staging gave Samba (see samba_prepare) and changes nothing. */
    if (tc_samba_settings_read(&result, m->hostname))
        return tc_worker_finish(1);
    /* Hostname/model fallbacks are useful at cold boot. A later ACP failure
     * must not rename a working server or replace its known hardware model. */
    if (m->have_settings) {
        if (!result.identity.name_observed)
            result.identity = m->settings.identity;
        else if (!strcmp(result.identity.model, "MacSamba"))
            strcpy(result.identity.model, m->settings.identity.model);
    }
    return tc_worker_finish(tc_worker_result(&result, sizeof(result)) ? 1 : 0);
}
static int storage_job(void *opaque) {
    struct manager *m = opaque;
    struct tc_storage_snapshot result;
    tc_worker_begin("storage");
    const struct tc_storage_snapshot *previous =
        m->storage_owner_generation == m->storage_job_generation ? &m->storage : NULL;
    if (tc_storage_prepare(&result, &m->topology.stable, previous, &m->settings.config, m->tune_ata, m->storage_request))
        return tc_worker_finish(1);
    return tc_worker_finish(tc_worker_result(&result, sizeof(result)) ? 1 : 0);
}
static int samba_job(void *opaque) {
    struct manager *m = opaque;
    struct tc_stage_result result = TC_STAGE_RESULT_NONE;
    int failed = 1;
    tc_worker_begin("stage");
    /* Samba logins stall without this mapping, so a failed write fails
     * staging, which retries. */
    if (tc_hosts_update(TC_HOSTS_PATH, m->hostname) < 0)
        fprintf(stderr, "stage: could not update %s for %s: %s\n", TC_HOSTS_PATH, m->hostname, strerror(errno));
    else if (!m->samba_unit.how.copy || !tc_samba_clear_locks())
        failed = tc_samba_stage(&m->storage, &m->settings, &m->samba_unit.how, &result) != 0;
    /* The image's outcome goes back even when the run failed. */
    if (tc_worker_result(&result, sizeof(result)))
        failed = 1;
    return tc_worker_finish(failed);
}
static int rsync_job(void *opaque) {
    struct manager *m = opaque;
    struct tc_stage_result result = TC_STAGE_RESULT_NONE;
    int failed;
    tc_worker_begin("stage rsync");
    failed = tc_rsync_stage(&m->storage, &m->rsync_unit.how, &result) != 0;
    if (tc_worker_result(&result, sizeof(result)))
        failed = 1;
    return tc_worker_finish(failed);
}
static int audit_job(void *opaque) {
    struct manager *m = opaque;
    struct audit_result result;
    unsigned ports[UNITS] = {0};
    int counts[UNITS], count = 0;
    size_t i;
    tc_worker_begin("audit");
    memset(&result, 0, sizeof(result));
    (void)tc_log_trim(MANAGER_LOG);
    (void)tc_log_trim(TC_RAM_ROOT "/var/discovery.log");
    (void)tc_log_trim(TC_RAM_ROOT "/var/telemetry.log");
    (void)tc_log_trim(TC_RAM_ROOT "/var/rsync.log");
#ifdef TC_NATIVE_TEST
    {
        /* Host tests count audits, and fail them (audit-fail). */
        const char *root = getenv("TC_TEST_ROOT");
        char path[1024];
        FILE *events;
        if (root && snprintf(path, sizeof(path), "%s/audit-fail", root) < (int)sizeof(path) && !access(path, F_OK))
            return tc_worker_finish(1);
        if (root && snprintf(path, sizeof(path), "%s/record-audit", root) < (int)sizeof(path) && !access(path, F_OK) &&
            snprintf(path, sizeof(path), "%s/events", root) < (int)sizeof(path) && (events = fopen(path, "a"))) {
            struct timespec at;
            clock_gettime(CLOCK_MONOTONIC, &at);
            fprintf(events, "{\"kind\": \"command\", \"role\": \"audit\", \"at\": %lld.%09ld}\n",
                    (long long)at.tv_sec, (long)at.tv_nsec);
            fclose(events);
        }
    }
#endif
    /* The manager's table for this pass, inherited by fork. Reading command
     * lines can block on a process stuck on the disk, so only this job does. */
    if (tc_process_table_build(&result.table, &m->procs, tc_proctable_argv))
        return tc_worker_finish(1);
#ifdef TC_NATIVE_TEST
    /* Host tests hold the audit after it read its table (audit-hold), as a
     * slow one would be held, while the processes it lists change. */
    while (tc_test_file("TC_TEST_AUDIT_HOLD"))
        usleep(50000);
#endif
    for (i = 0; i < UNITS; i++) {
        const struct managed *role = m->units[i]->role;
        struct unit_probe *probe = &result.probes[i];
        probe->pid = role->child.pid;
        probe->clients = -1;
        if (role->child.pid && !role->child.stopping) {
            probe->probed =
                tc_process_wildcard_listeners(role->child.pid, m->units[i]->kind->port, &probe->families) == 0;
            if (tc_lifecycle_needs_clients(&role->life)) {
                ports[i] = m->units[i]->kind->port;
                count = 1;
            }
        }
    }
    if (count && !tc_tcp_clients(ports, counts, UNITS))
        for (i = 0; i < UNITS; i++)
            if (ports[i])
                result.probes[i].clients = counts[i];
    return tc_worker_finish(tc_worker_result(&result, sizeof(result)) ? 1 : 0);
}
static int payload_same(const struct tc_storage_snapshot *a, const struct tc_storage_snapshot *b) {
    return a->payload_index >= 0 && b->payload_index >= 0 && !strcmp(a->payload, b->payload) && !strcmp(a->smbd_source, b->smbd_source) &&
           !strcmp(a->inventory.volumes[a->payload_index].uuid, b->inventory.volumes[b->payload_index].uuid);
}
static uint32_t storage_pending(const struct manager *m) {
    return m->storage.retry_prepare | m->storage.retry_payload;
}
static int storage_projection_same(const struct tc_storage_snapshot *a, const struct tc_storage_snapshot *b) {
    return tc_shares_equal(&a->shares, &b->shares) &&
           ((a->payload_index < 0 && b->payload_index < 0) || payload_same(a, b));
}
static void invalidate_storage(struct manager *m, long long now) {
    changed(m, now);
    /* rsync's run in flight read a payload about to be inspected again; its
     * files stay published unless the payload or the shares turn out to have
     * changed. */
    unit_superseded(&m->rsync_unit, now);
    tc_storage_invalidate(&m->storage_schedule, now);
    if (m->storage_job.group)
        tc_child_stop(&m->storage_job, now, 1);
}
static int samba_settings_equal(const struct tc_samba_settings *a, const struct tc_samba_settings *b) {
    struct tc_samba_settings first = *a, second = *b;
    struct tc_runtime_config *configs[] = {&first.config, &second.config};
    size_t i;
    for (i = 0; i < 2; i++) {
        struct tc_runtime_config *c = configs[i];
        /* smb.conf does not depend on these. */
        c->telemetry = c->discovery_debug = c->rsync = 0;
        c->mount_attempts = c->mount_timeout = c->mount_poll = c->ata_idle = 0;
    }
    return !memcmp(&first, &second, sizeof(first));
}
static void physical_event(struct manager *m, long long now) {
    invalidate_storage(m, now);
    tc_mast_request(&m->mast, now);
    tc_storage_hold(&m->storage_schedule, now + TC_STORAGE_SETTLE_MS);
}
static int mast_job(void *unused) {
    struct mast_result result = {0};
    struct acp_request request = {0};
    (void)unused;
    tc_worker_begin("inventory");
    request.key = "MaSt";
    request.form = ACP_ARRAY;
    request.multiline = 1;
    request.output = result.text;
    request.capacity = sizeof(result.text);
    (void)acp_collect_run(&request, 1, 20000, 20000, 0);
    result.status = request.status;
    result.length = request.length;
    return tc_worker_finish(tc_worker_result(&result, sizeof(result)) ? 1 : 0);
}
static void pump_inventory(struct manager *m, long long now) {
    long long due;
    if (m->mast_job.group && tc_child_poll(&m->mast_job, now)) {
        struct tc_inventory inventory;
        if (tc_child_ok(&m->mast_job) && !m->mast_job.stopping &&
            m->mast_job.used == sizeof(m->mast_result) && m->mast_result.status == ACP_OK &&
            !tc_mast_parse(&inventory, m->mast_result.text, m->mast_result.length)) {
            tc_mast_finished(&m->mast, now, TC_MAST_READ, INVENTORY_MS, JOB_RETRY_MS);
            if (tc_storage_observe(&m->topology, &inventory, now))
                invalidate_storage(m, now);
            else if (!m->topology.pending && !m->storage_schedule.dirty && !m->storage_job.group &&
                     tc_storage_refresh_needed(&m->storage, &m->topology.stable))
                invalidate_storage(m, now);
            if (m->topology.pending)
                tc_mast_soon(&m->mast, m->topology.confirm_at > now ? m->topology.confirm_at : now + 1000);
        } else if (m->mast_job_generation != m->handoff.generation) {
            /* Stopped by a diskd owner change, which cleared the inventory:
             * the new owner's read starts once it is ready, not a retry later. */
            timestamped_fprintf(stderr, "manager: MaSt read stopped by a diskd owner change\n");
            tc_mast_finished(&m->mast, now, TC_MAST_OWNER_CHANGED, INVENTORY_MS, JOB_RETRY_MS);
        } else {
            timestamped_fprintf(stderr, "manager: MaSt read failed or timed out; retaining the last valid inventory\n");
            tc_mast_finished(&m->mast, now, TC_MAST_FAILED, INVENTORY_MS, JOB_RETRY_MS);
        }
        tc_child_close(&m->mast_job);
    }
    /* MaSt comes from diskd through ACPd: it is read for the current owner only. */
    due = tc_mast_due(&m->mast);
    if (!m->mast_job.group && due >= 0 && now >= due && tc_diskd_ready(&m->handoff)) {
        tc_mast_started(&m->mast, now);
        m->mast_job_generation = m->handoff.generation;
        if (tc_child_fork(&m->mast_job, mast_job, NULL, MANAGER_LOG, &m->mast_result,
                          sizeof(m->mast_result), now + 25000))
            tc_mast_start_failed(&m->mast, now, JOB_RETRY_MS);
    }
}
static void pump_settings(struct manager *m, long long now) {
    if (m->settings_job.group && tc_child_poll(&m->settings_job, now)) {
        if (tc_child_ok(&m->settings_job) && m->settings_job.used == sizeof(m->settings_result)) {
            if (!m->have_settings || memcmp(&m->settings, &m->settings_result, sizeof(m->settings))) {
                int storage_changed =
                    !m->have_settings ||
                    m->settings.config.internal_root != m->settings_result.config.internal_root ||
                    m->settings.config.advertise_afp != m->settings_result.config.advertise_afp;
                if (!m->have_settings || m->settings.config.ata_idle != m->settings_result.config.ata_idle) {
                    m->tune_ata = 1;
                    storage_changed = 1;
                }
                if (!m->have_settings || !samba_settings_equal(&m->settings, &m->settings_result))
                    changed(m, now);
                /* rsync enabled again stages its configuration again; its
                 * files went when it was disabled (reconcile_roles). */
                if (m->have_settings && !m->settings.config.rsync && m->settings_result.config.rsync)
                    unit_changed(&m->rsync_unit, now);
                m->settings = m->settings_result;
                m->have_settings = 1;
                if (storage_changed)
                    invalidate_storage(m, now);
            }
        } else
            m->settings_at = now + JOB_RETRY_MS;
        tc_child_close(&m->settings_job);
    }
    if (!m->settings_job.group && now >= m->settings_at) {
        m->settings_at = now + SETTINGS_MS;
        if (tc_child_fork(&m->settings_job, settings_job, m, MANAGER_LOG, &m->settings_result,
                          sizeof(m->settings_result), now + 65000))
            m->settings_at = now + JOB_RETRY_MS;
    }
}
/* Whether either unit's run is in flight: storage waits for both. */
static int units_staging(const struct manager *m) {
    size_t i;
    for (i = 0; i < UNITS; i++)
        if (m->units[i]->job.group)
            return 1;
    return 0;
}
/* Whether either unit's program still has a process group. */
static int units_running(const struct manager *m) {
    size_t i;
    for (i = 0; i < UNITS; i++)
        if (m->units[i]->role->child.group)
            return 1;
    return 0;
}
static void pump_storage(struct manager *m, long long now) {
    struct tc_storage_schedule *schedule = &m->storage_schedule;
    long long due;
    if (m->storage_job.group && tc_child_poll(&m->storage_job, now)) {
        if (tc_child_ok(&m->storage_job) && !m->storage_job.stopping &&
            m->storage_job.used == sizeof(m->storage_result) && tc_storage_current(schedule)) {
            int projected_change = !storage_projection_same(&m->storage, &m->storage_result);
            /* Another payload, or none, is another file to copy and check,
             * for each unit. */
            if (!payload_same(&m->storage, &m->storage_result)) {
                size_t i;
                for (i = 0; i < UNITS; i++) {
                    tc_image_reset(&m->units[i]->image);
                    m->units[i]->missing = 0;
                }
                unit_changed(&m->rsync_unit, now);
            } else if (!tc_shares_equal(&m->storage.shares, &m->storage_result.shares))
                /* rsync's modules are the shares (tc_rsync_stage). */
                unit_changed(&m->rsync_unit, now);
            m->storage = m->storage_result;
            m->storage_owner_generation = m->storage_job_generation;
            m->tune_ata = 0;
            if (projected_change) changed(m, now);
            if (m->storage.payload_index < 0) {
                /* Explicit product policy: a missing payload stops Samba,
                 * even though its executable still exists on the RAM disk. */
                stop_role(&m->smb, now, 1);
                stop_role(&m->rsync, now, 1);
                m->have_applied = 0;
            }
            {
                /* Only a definite absence: a failed inspection or a disk still
                 * being prepared retries, and a read-only disk is never
                 * inspected; any of them may yet hold the payload. */
                int absent = m->storage.payload_index < 0 && m->storage.available && !m->storage.readonly &&
                             !storage_pending(m);
                int missing = schedule->missing;
                tc_storage_finished(schedule, now, 1, storage_pending(m) != 0, absent, TC_PAYLOAD_RECHECK_MS);
                trace_at(absent ? "storage pass: no payload" : "storage pass", now);
                if (schedule->missing != missing) {
                    trace_at(schedule->missing ? "payload missing" : "payload found", now);
                    set_manager_title(m);
                }
            }
        } else
            /* Failed, or superseded by a newer request (invalidate_storage),
             * which scheduled the next pass: the schedule tells them apart. */
            tc_storage_finished(schedule, now, 0, 0, 0, TC_PAYLOAD_RECHECK_MS);
        tc_child_close(&m->storage_job);
    }
    tc_storage_tick(schedule, now, m->storage_job.group != 0);
    due = tc_storage_due(schedule, storage_pending(m) != 0);
    if (due >= 0 && now >= due && m->have_settings && m->topology.initialized && !m->topology.pending &&
        !m->storage_job.group && !units_staging(m) && tc_diskd_ready(&m->handoff)) {
        m->storage_job_generation = m->handoff.generation;
        m->storage_request = tc_storage_started(schedule) ? UINT32_MAX : storage_pending(m);
        /* At most 16 disks, each with a bounded native activation. Child
         * death and TERM remain responsive throughout this setup job. */
        long long budget = 10000 + (long long)m->topology.stable.count *
                                       (m->settings.config.mount_attempts *
                                            (30000LL + m->settings.config.mount_timeout * 1000LL) +
                                        45000);
        if (tc_child_fork(&m->storage_job, storage_job, m, MANAGER_LOG, &m->storage_result,
                          sizeof(m->storage_result), now + budget))
            tc_storage_hold(schedule, now + JOB_RETRY_MS);
    }
}
static const char *role_name(enum tc_process_role role) {
    static const char *const names[] = {"process", "smbd", "discovery", "telemetry", "rsync",
                                        "wcifsfs", "wcifsnd", "diskd", "diskd", "dhclient -6 -r"};
    return (size_t)role < sizeof(names) / sizeof(names[0]) ? names[role] : "process";
}
/* The listeners families lacks, for the log. */
static const char *missing_listeners(unsigned families) {
    switch (DUAL_STACK & ~families) {
    case 1u:
        return "IPv4 listener";
    case 2u:
        return "IPv6 listener";
    default:
        return "IPv4 and IPv6 listeners";
    }
}
static enum tc_life_clients clients_of(int count) {
    return count < 0 ? TC_LIFE_CLIENTS_UNKNOWN : count ? TC_LIFE_CLIENTS_SOME : TC_LIFE_CLIENTS_NONE;
}
/* A test trace naming the unit (testhook.h); nothing on a device. */
static void trace_unit(const char *what, const char *name) {
#ifdef TC_NATIVE_TEST
    char line[64];
    snprintf(line, sizeof(line), "%s %s", what, name);
    tc_test_trace(line);
#else
    (void)what;
    (void)name;
#endif
}
/* A restart or a wait for missing listeners, sent once per manager and
 * program: listener:smbd:IPv6 (the family it lacked), listener:smbd:all, or
 * listener:smbd:unread when its listeners could not be read. */
static void report_listener(struct manager *m, const struct unit *u, int unread) {
    char reason[48];
    unsigned missing = DUAL_STACK & ~u->families;
    snprintf(reason, sizeof(reason), "listener:%s:%s", u->kind->name,
             unread                  ? "unread"
             : missing == DUAL_STACK ? "all"
                                     : missing_family(u->families));
    report_once(m, reason);
}
static void log_restart(const struct unit *u, enum tc_life_restart why) {
    const char *name = u->kind->name, *listeners = missing_listeners(u->families);
    long long next = tc_lifecycle_window(u->role->life.misses) / 1000;
    switch (why) {
    case TC_LIFE_RESTART_MISSING:
        timestamped_fprintf(stderr, "manager: %s is missing its %s; restarting, next wait %lld s\n", name, listeners,
                            next);
        break;
    case TC_LIFE_RESTART_UNREAD:
        timestamped_fprintf(stderr, "manager: %s listeners could not be read by its deadline; restarting, next wait %lld s\n",
                            name, next);
        break;
    case TC_LIFE_RESTART_IDLE:
        timestamped_fprintf(stderr, "manager: %s has no clients left; restarting for its %s, next wait %lld s\n", name,
                            listeners, next);
        break;
    case TC_LIFE_RESTART_CEILING:
        timestamped_fprintf(stderr, "manager: %s waited %lld s for its clients; restarting for its %s, next wait %lld s\n",
                            name, (long long)(TC_ROLE_DEFER_MAX_MS / 1000), listeners, next);
        break;
    case TC_LIFE_RESTART_SILENT:
        timestamped_fprintf(stderr, "manager: %s lost every listener while waiting for its clients; restarting, next wait %lld s\n",
                            name, next);
        break;
    case TC_LIFE_KEEP:
        break;
    }
}
static void log_transition(const struct unit *u, enum tc_life_state before, enum tc_life_clients clients) {
    const struct tc_lifecycle *life = &u->role->life;
    const char *name = u->kind->name;
    switch (life->state) {
    case TC_LIFE_SERVING:
        /* After a loss or a wait for clients the log named; not a start. */
        if (before != TC_LIFE_SERVING && (before == TC_LIFE_DEFERRED || life->cause == TC_LIFE_BY_LOSS))
            timestamped_fprintf(stderr, "manager: %s has its required listeners\n", name);
        break;
    case TC_LIFE_PARTIAL:
    case TC_LIFE_SILENT:
        /* The grace, from when the audit saw the loss: what is left of it
         * when this line is written depends on how long the audit took. */
        if (before == TC_LIFE_SERVING)
            timestamped_fprintf(stderr, "manager: %s lost its %s; restarting in %lld s unless it returns\n", name,
                                missing_listeners(u->families), (life->deadline - life->waiting_since) / 1000);
        break;
    case TC_LIFE_DEFERRED:
        if (before != TC_LIFE_DEFERRED)
            timestamped_fprintf(stderr, "manager: %s is missing its %s; restarting once its clients are gone%s\n",
                                name, missing_listeners(u->families),
                                clients == TC_LIFE_CLIENTS_UNKNOWN ? " (they could not be counted)" : "");
        break;
    default:
        break;
    }
}
/* A delivery's action on the running program. */
static void act_on_delivery(struct unit *u, enum tc_delivery_action action, long long now) {
    if (action == TC_DELIVERY_RELOAD)
        kill(u->role->child.pid, SIGHUP);
    else if (action == TC_DELIVERY_RESTART)
        stop_role(u->role, now, 1);
}
/* What an audit found of a unit's program, the same for both, through its
 * lifecycle (lifecycle.h). A probe of another pid is of a program since
 * stopped. Once clients can reach it (any listener) its copy's wait starts
 * over and it takes any files held for it. One missing a listener at its
 * deadline is restarted, or, while it has clients, once they are gone or
 * after TC_ROLE_DEFER_MAX_MS; the next start then waits longer. seen is
 * when the audit started, before it read anything: the lifecycle judges what
 * the program had then, not when the result came (the job takes up to
 * 20 s), so a listener bound in between never meets a deadline already
 * passed. */
static void audit_unit(struct manager *m, struct unit *u, const struct unit_probe *probe, long long seen,
                       long long now) {
    struct managed *role = u->role;
    struct tc_lifecycle *life = &role->life;
    const char *name = u->kind->name;
    enum tc_life_state before = life->state;
    enum tc_life_clients clients = clients_of(probe->clients);
    enum tc_life_restart restart;
    int answered = tc_lifecycle_answers(life);
    unsigned misses = life->misses;
    if (!role->child.pid || role->child.stopping || probe->pid != role->child.pid)
        return;
    if (probe->probed)
        u->families = probe->families;
    restart = probe->probed ? tc_lifecycle_observe(life, probe->families, DUAL_STACK, clients, seen)
                            : tc_lifecycle_unobserved(life, clients, seen);
    if (misses && !life->misses)
        trace_unit("steady", name);
    if (restart != TC_LIFE_KEEP) {
        log_restart(u, restart);
        report_listener(m, u, restart == TC_LIFE_RESTART_UNREAD);
        stop_role(role, now, 1);
        return;
    }
    log_transition(u, before, clients);
    if (life->state == TC_LIFE_DEFERRED && before != TC_LIFE_DEFERRED)
        report_listener(m, u, 0);
    if (!answered && tc_lifecycle_answers(life)) {
        tc_image_serving(&u->image);
        trace_unit("answering", name);
    }
    if (before != TC_LIFE_SERVING && life->state == TC_LIFE_SERVING)
        trace_unit("complete", name);
    if (tc_lifecycle_answers(life))
        act_on_delivery(u, tc_delivery_answering(&u->delivery, u->kind->way), now);
}
/* The audits the current state wants, worked out live (audit_schedule.h):
 * each unit's program just after a start or a loss, at its deadline and at
 * its wait's ceiling; and, while the disk owner handoff is not ready, every
 * 10 s, so an owner the last audit missed is classified (an owner change
 * asks for one at once: observe_diskd). */
static long long standing_audit(const struct manager *m, long long now) {
    long long at = -1;
    size_t i;
    for (i = 0; i < UNITS; i++)
        lower(&at, tc_lifecycle_poll_at(&m->units[i]->role->life, m->audits.last_start));
    if (!tc_diskd_ready(&m->handoff))
        lower(&at, m->audits.last_start < 0 ? now : m->audits.last_start + 10000);
    return at;
}
static long long audit_due(const struct manager *m, long long now) {
    return tc_audit_due(&m->audits, AUDIT_MS, standing_audit(m, now));
}
/* The process the audit's table listed under `pid` is the one this pass's
 * table lists: the same start time. The audit read its table when it started,
 * up to its budget earlier, and the PID may since name another process. This
 * pass's table is itself up to TC_BUFSTALL_SAMPLE_MS old; NetBSD hands out
 * PIDs in turn, so one reused within that is not worth another read. */
static int still_the_audited_process(const struct manager *m, const struct tc_process_table *table, pid_t pid) {
    const struct tc_proc *live = tc_proctable_live(&m->procs, pid);
    size_t i;
    for (i = 0; i < table->count; i++)
        if (table->processes[i].pid == pid)
            return live && live->born == table->processes[i].born;
    return 0;
}
static void apply_audit(struct manager *m, long long now) {
    static struct tc_stop_signal signals[TC_PROCESS_MAX];
    const struct tc_stop_ours ours = {m->smb.child.group, m->rsync.child.group, m->discovery.child.pid,
                                      m->telemetry.child.pid};
    const struct tc_process_table *table = &m->audit_result.table;
    size_t i, count;
    unsigned blocked;
#ifdef TC_AUDIT_TEST_LOG
    /* Device validation builds only: the classified table, to compare with ps. */
    for (i = 0; i < table->count; i++)
        timestamped_fprintf(stderr, "audit: pid %ld parent %ld group %ld role %s\n", (long)table->processes[i].pid,
                            (long)table->processes[i].parent, (long)table->processes[i].group,
                            role_name(table->processes[i].role));
#endif
    /* Discovery verifies its own child's sockets before registering names, so
     * only a foreign wcifsnd is a target; discovery keeps Bonjour alive and
     * retries native NBNS locally without surrendering a working socket. */
    count = tc_stopper_step(&m->stopper, table, &ours, now, signals, &blocked);
    for (i = 0; i < count; i++) {
        if (!still_the_audited_process(m, table, signals[i].pid))
            continue;
        /* SIGTERM is routine cleanup. A process that outlives it is rare and
         * worth one line; later audits resend SIGKILL quietly. */
        if (signals[i].first_kill)
            timestamped_fprintf(stderr, "manager: %s%s pid %d (group %d) ignored SIGTERM for %lld ms; sending SIGKILL\n",
                                signals[i].role == TC_PROC_STUCK_RELEASE ? "" : "foreign ", role_name(signals[i].role),
                                (int)signals[i].pid, (int)signals[i].group, signals[i].waited_ms);
        /* This TERM is worth a line: an ACPd that waited for the release did
         * not answer its network port. Only as the count doubles, like the
         * leftover clients' line (stop_leftover_dhcp6): each link-up can bring
         * another. */
        if (signals[i].role == TC_PROC_STUCK_RELEASE && !signals[i].waited_ms) {
            m->releases_stopped++;
            if (!(m->releases_stopped & (m->releases_stopped - 1)))
                timestamped_fprintf(stderr, "manager: stopping Apple's dhclient -6 -r pid %d, which would never exit "
                                            "(count %u, next logged at %u)\n", (int)signals[i].pid,
                                    m->releases_stopped, 2 * m->releases_stopped);
        }
        kill(signals[i].pid, signals[i].sig);
        tc_stopper_sent(&m->stopper, &signals[i]);
    }
    m->blocked = blocked;
    /* A second later: whether the signalled processes went. */
    if (count)
        tc_audit_request(&m->audits, now + 1000);
    m->ownership_ready = 1;
    m->audited = *table;
    /* No audit starts while one runs, so the last start is this one's. */
    for (i = 0; i < UNITS; i++)
        audit_unit(m, m->units[i], &m->audit_result.probes[i], m->audits.last_start, now);
}
/* An audit that could not run or lost its result tells nothing about the
 * programs: it changes no lifecycle, and the schedule retries it after
 * JOB_RETRY_MS. */
static void audit_missed(struct manager *m, long long now) {
    tc_audit_failed(&m->audits, now, JOB_RETRY_MS);
    trace_unit("audit", "missed");
}
static void pump_audit(struct manager *m, long long now) {
    if (m->audit_job.group && tc_child_poll(&m->audit_job, now)) {
        if (tc_child_ok(&m->audit_job) && m->audit_job.used == sizeof(m->audit_result)) {
            tc_audit_succeeded(&m->audits);
            apply_audit(m, now);
        } else
            audit_missed(m, now);
        tc_child_close(&m->audit_job);
    }
    if (!m->audit_job.group && now >= audit_due(m, now)) {
        /* The audit classifies a process table read in this pass, as ps ran
         * at its start before: an audit asked for by an event must see what
         * changed. An older table asks the next pass for a fresh read; an
         * unreadable one waits rather than spinning on a past deadline. */
        if (!m->procs_valid) {
            audit_missed(m, now);
            return;
        }
        if (m->sample_at != now) {
            m->sample_at = 0;
            return;
        }
        if (tc_child_fork(&m->audit_job, audit_job, m, MANAGER_LOG, &m->audit_result, sizeof(m->audit_result),
                          now + 20000))
            audit_missed(m, now);
        else
            tc_audit_started(&m->audits, now);
    }
}
/* Disk owner handoff: the adapter between the process table and diskd.c.
 * README "Disk owner handoff" has the phases and what each observation means. */
/* The readiness probe, read-only. acp exits 0 once diskd's event loop has
 * dispatched the call, which it does only after its initial disk scan
 * (README F18): that exit is the answer, and a handler error inside the
 * reply still proves the dispatch. Any other end is no answer; the line
 * below says which (acp's own message, -6727 for names not registered),
 * after the worker's "failed or timed out" line. */
static int diskd_probe_job(void *unused) {
    char reply[4096], *end;
    char *argv[] = {"/bin/sh", "-c", "exec \"$0\" rpc diskd.getVolumeCounts 2>&1", TC_ACP_PATH, NULL};
    (void)unused;
    tc_worker_begin("diskd readiness");
    if (!tc_command_capture(argv, reply, sizeof(reply), 20))
        return tc_worker_finish(0);
    if ((end = strchr(reply, '\n')))
        *end = 0;
    fprintf(stderr, "diskd readiness: no answer: %s\n", reply[0] ? reply : "no output");
    return tc_worker_finish(1);
}
/* Times ACPd's listener right after the TERM (acpd_reads.h) and logs one
 * line. Only measured: the handoff never waits on it. */
static int acpd_reads_job(void *unused) {
    char password[NT_HASH_MAX_PASSWORD_BYTES + 2], result[160];
    volatile char *wipe = password;
    size_t length, i;
    int rc;
    (void)unused;
    tc_worker_begin("acpd reads");
    rc = device_password(password, sizeof(password), &length);
    if (rc)
        timestamped_fprintf(stderr, "manager: diskd: acpd reads not run: no password (status %d)\n", rc);
    else
        tc_acpd_reads(password, length, result, sizeof(result));
    for (i = 0; i < sizeof(password); i++)
        wipe[i] = 0;
    if (!rc)
        timestamped_fprintf(stderr, "manager: diskd: acpd reads %s\n", result);
    return tc_worker_finish(rc != 0);
}
static long long ago(long long at, long long now) {
    return at < 0 ? -1 : now - at;
}
/* The TERM and watch lines: the stock owner's and ACPd's rows from this
 * pass's table (procfacts.h tc_proc_handoff_line), and the manager's own
 * clocks. */
static void log_handoff_facts(const struct manager *m, const char *what, long long now) {
    char rows[320];
    tc_proc_handoff_line(&m->procs, m->handoff.owner, m->acpd_reads.group, rows, sizeof(rows));
    timestamped_fprintf(stderr,
                        "manager: diskd: %s %s acpd_quiet=%lld disk_work_ago=%lld netbios_ago=%lld uptime=%lld\n",
                        what, rows, tc_acpd_quiet_ms(&m->acpd_quiet, now), ago(m->disk_work_at, now),
                        ago(m->netbios_at, now), now / 1000);
}
/* What the facts depend on, as the manager's state is now. */
static struct tc_proc_context proc_context(const struct manager *m) {
    struct tc_proc_context c = {m->discovery.child.pid, m->diskd.child.group ? m->diskd.child.pid : 0, m->handoff.owner};
    return c;
}
/* The observation diskd.c needs: what this pass's kernel table says
 * (tc_proc_facts), the last completed audit and the manager's own state. The
 * audit only says whether a single owner is stock or loopback. Its row
 * counts only when it has the owner's PID and kernel start time: that is the
 * same process, exec keeps the start time, and diskd never execs again, so a
 * row read before the exec (another role) never classifies it and a row read
 * since keeps the role for the process's life, also across failed audits. */
static void observe_diskd(struct manager *m, struct tc_diskd_observation *o, long long now) {
    const struct tc_proctable *t = &m->procs;
    const struct tc_proc_context context = proc_context(m);
    struct tc_proc_facts facts;
    int classified = 0;
    size_t i;
    memset(o, 0, sizeof(*o));
    o->kernel_valid = m->procs_valid;
    if (!o->kernel_valid)
        return;
    tc_proc_facts(t, &context, &facts);
    o->owners = facts.owners;
    o->owner = facts.owner;
    o->current_present = facts.current_present;
    o->disk_work = facts.disk_work;
    o->acp_clients = facts.acp_clients;
    o->acpd_quiet = tc_acpd_quiet_ms(&m->acpd_quiet, now) >= TC_ACPD_QUIET_MS;
    if (facts.disk_work)
        m->disk_work_at = now;
    if (facts.foreign_netbios)
        m->netbios_at = now;
    /* Our launch child has exec'd once its row shows diskd: it is an owner
     * from then on, and its exit is reported by PID and start time. */
    if (facts.launch_execd.pid) {
        m->diskd_child_execd = 1;
        m->diskd_child_identity = facts.launch_execd;
    }
    /* A new owner needs an audit read after it appeared: ask for one now
     * rather than at the next scheduled audit. */
    if (facts.signature != m->owners_signature) {
        m->owners_signature = facts.signature;
        tc_audit_request(&m->audits, now);
    }
    o->launch = m->diskd.child.group && !m->diskd_child_execd;
    for (i = 0; i < m->audited.count && o->owners == 1; i++) {
        const struct tc_process_info *a = &m->audited.processes[i];
        if (a->pid == o->owner.pid && a->born == o->owner.born &&
            (a->role == TC_PROC_DISKD || a->role == TC_PROC_DISKD_LOOPBACK)) {
            o->loopback = a->role == TC_PROC_DISKD_LOOPBACK;
            classified = 1;
        }
    }
    o->valid = o->owners != 1 || classified;
    o->mounts = o->owners ? 0 : tc_storage_data_mounted();
    /* Only a stock owner is ever TERMed, and only from a table this pass
     * read (pump_sample). An idle one in an older table asks the next pass
     * for a fresh read, as pump_audit does. */
    o->fresh = m->sample_at == now;
    o->owner_idle = o->owners == 1 && classified && !o->loopback && facts.owner_idle;
    if (o->owner_idle && !o->fresh)
        m->sample_at = 0;
    /* Nothing may still hold a file on the volumes. Our discovery logs to the
     * payload disk while smbd serves; quiesce stops smbd, so discovery
     * restarts with its log in RAM, and the old one must have exited. A
     * foreign smbd, rsync daemon, discovery or wcifsfs: the last audit sent
     * it TERM (KILL after TC_STALE_KILL_MS) and set its block bit, which
     * clears at the audit after it exits (BLOCK_DISCOVERY also covers a
     * foreign wcifsnd, which the audit stops the same way). The owner's role
     * comes from an audit too, so these bits are never older than that. Only
     * Apple's wcifsfs and wcifsnd can appear after that audit (ACPd starts
     * them; any other would need a second manager): the audit they trigger
     * runs in the background, so this pass's table is checked for them too.
     * A stock diskd TERMed meanwhile would unmount under them, or leave busy
     * volumes mounted with no diskd (`residual_mounts`). */
    o->drained = !units_running(m) && !m->storage_job.group && !units_staging(m) &&
                 !(m->discovery.child.group && !m->discovery_diskless) &&
                 !(m->blocked & (BLOCK_SMB | BLOCK_RSYNC | BLOCK_DISCOVERY)) && !facts.foreign_netbios;
}
static void report_handoff(struct manager *m) {
    const struct tc_diskd *s = &m->handoff;
    if (m->logged_phase == s->phase && m->logged_reason == s->reason)
        return;
    m->logged_phase = s->phase;
    m->logged_reason = s->reason;
    timestamped_fprintf(stderr, "manager: diskd: %s reason=%s owner=%ld generation=%u\n", tc_diskd_phase_name(s->phase),
                        tc_diskd_reason_name(s->reason), (long)s->owner.pid, s->generation);
    set_manager_title(m);
}
static void pump_diskd(struct manager *m, long long now) {
    struct tc_diskd_observation o;
    enum tc_diskd_phase before = m->handoff.phase;
    unsigned actions = 0, watch;
    char what[64];
    if (m->diskd.child.group && tc_child_poll(&m->diskd.child, now)) {
        if (!m->diskd_child_execd) {
            tc_diskd_launch_exited(&m->handoff, now);
            timestamped_fprintf(stderr, "manager: diskd: launch failed; retry in %lld ms\n", m->handoff.retry_at - now);
        } else
            /* The process table may not show the exit until the next sample;
             * the owner's claims went with it now. */
            actions |= tc_diskd_owner_exited(&m->handoff, m->diskd_child_identity, now);
        tc_child_close(&m->diskd.child);
        m->diskd_child_execd = 0;
        m->diskd_child_identity = (struct tc_proc_identity){0};
    }
    if (m->acpd_reads.group && tc_child_poll(&m->acpd_reads, now))
        tc_child_close(&m->acpd_reads);
    if (m->diskd_probe.group && tc_child_poll(&m->diskd_probe, now)) {
        tc_diskd_probed(&m->handoff, m->probe_token, tc_child_ok(&m->diskd_probe) && !m->diskd_probe.stopping, now);
        tc_child_close(&m->diskd_probe);
    }
    observe_diskd(m, &o, now);
    actions |= tc_diskd_step(&m->handoff, &o, now);
    if (actions & TC_DISKD_RETIRE) {
        /* Apple keeps claims inside the diskd process: the next owner gets a
         * full storage pass on a fresh inventory, so an inventory read under
         * the old owner goes too. Serving programs carry on. */
        invalidate_storage(m, now);
        memset(&m->topology, 0, sizeof(m->topology));
        tc_child_stop(&m->mast_job, now, 1);
        tc_child_stop(&m->diskd_probe, now, 1);
    } else if (before == TC_DISKD_READY && !tc_diskd_ready(&m->handoff) && m->storage_job.group)
        /* A conflict moved ready back to starting: claims wait for the next answer. */
        invalidate_storage(m, now);
    if (actions & TC_DISKD_ENTER_QUIESCE) {
        /* The stock owner unmounts on TERM: nothing of ours may hold a volume.
         * Once is enough: smbd, rsync, staging and storage passes start only
         * in `ready`, and stopping a child runs to its end on its own. */
        size_t i;
        for (i = 0; i < UNITS; i++) {
            stop_role(m->units[i]->role, now, 1);
            unit_superseded(m->units[i], now);
        }
        if (m->storage_job.group)
            invalidate_storage(m, now);
        m->have_applied = 0;
    }
    if (actions & TC_DISKD_TERM) {
        const struct tc_proc *p = tc_proctable_live(&m->procs, m->handoff.owner.pid);
        int sent = p && p->born == m->handoff.owner.born && tc_proc_diskd(p) ? kill(p->pid, SIGTERM) : 1;
        if (sent < 0 && errno != ESRCH)
            timestamped_fprintf(stderr, "manager: diskd: cannot stop pid %ld: %s\n", (long)p->pid, strerror(errno));
        if (!sent) {
            log_handoff_facts(m, "TERM", now);
            /* The job's limit outlasts the password read's own budget and
             * every read at its deadline, so a slow read is never cut short. */
            if (m->acpd_reads.group)
                timestamped_fprintf(stderr, "manager: diskd: acpd reads skipped: the last run has not ended\n");
            else if (tc_child_fork(&m->acpd_reads, acpd_reads_job, NULL, MANAGER_LOG, NULL, 0,
                                   now + (TC_ACP_COLLECTION_BUDGET_SECONDS + 15) * 1000LL +
                                       TC_ACPD_READS * (long long)TC_ACPD_READ_MS))
                timestamped_fprintf(stderr, "manager: diskd: acpd reads not started: %s\n", strerror(errno));
        }
    }
    if ((actions & TC_DISKD_LAUNCH) && m->diskd.child.group) {
        tc_diskd_launch_exited(&m->handoff, now); /* the last child is not reaped yet */
    } else if (actions & TC_DISKD_LAUNCH) {
        /* boot.sh links /usr/libexec/diskd to Apple's binary; without the link
         * it left Apple's /sbin/diskd in place instead of its guard.
         * Accepted limitation: the child closes the singleton lock like every
         * child, so a manager that died between this fork and the exec and
         * was replaced in that instant would launch a second diskd
         * (`conflict`). Nothing restarts the manager that fast (deploy
         * reboots; rc.local is run by hand); keeping the lock in the child
         * until exec is the fix if that changes. */
        char *argv[] = {access(TC_DISKD_PATH, X_OK) ? TC_DISKD_STOCK : TC_DISKD_PATH, "-i", "lo0", "-d", "local.",
                        NULL};
        struct role_launch launch = {argv, MANAGER_LOG, NULL, 0, -1};
        m->diskd_child_execd = 0;
        if (tc_child_fork(&m->diskd.child, launch_role, &launch, MANAGER_LOG, NULL, 0, 0)) {
            timestamped_fprintf(stderr, "manager: diskd: cannot launch %s: %s\n", argv[0], strerror(errno));
            tc_diskd_launch_exited(&m->handoff, now);
        } else
            m->diskd.child.allow_kill = 0;
    }
    if (actions & TC_DISKD_PROBE) {
        /* One probe child at a time. A stopped one keeps its own token until
         * it is reaped, so its reply can never count for this one. */
        if (m->diskd_probe.group) {
            timestamped_fprintf(stderr, "manager: diskd: previous readiness probe has not exited; counted as no answer\n");
            tc_diskd_probed(&m->handoff, m->handoff.probe_token, 0, now);
        } else if (tc_child_fork(&m->diskd_probe, diskd_probe_job, NULL, MANAGER_LOG, NULL, 0, now + 25000)) {
            timestamped_fprintf(stderr, "manager: diskd: readiness probe not started (%s); counted as no answer\n",
                                strerror(errno));
            tc_diskd_probed(&m->handoff, m->handoff.probe_token, 0, now);
        } else
            m->probe_token = m->handoff.probe_token;
    }
    if (before != TC_DISKD_READY && tc_diskd_ready(&m->handoff)) {
        invalidate_storage(m, now);
        tc_mast_request(&m->mast, now);
    }
    report_handoff(m);
    watch = tc_diskd_watch(&m->handoff, now, m->procs_valid && m->sample_at == now);
    if (watch & TC_DISKD_WATCH_LINE) {
        snprintf(what, sizeof(what), "%s for %lld s:",
                 m->handoff.phase == TC_DISKD_STOPPING ? "stopping" : "busy",
                 (now - m->handoff.watch_since) / 1000);
        log_handoff_facts(m, what, now);
    }
    if (watch & TC_DISKD_WATCH_REPORT) {
        snprintf(what, sizeof(what), "diskd:%s:%s", tc_diskd_phase_name(m->handoff.phase),
                 tc_diskd_reason_name(m->handoff.watch_reason));
        report_once(m, what);
    }
}
/* Put Apple's low-water mark back when the manager exits. */
static void bufstall_restore(void) {
    struct tc_bufstall_sample sample;
    uint64_t apple;
    memset(&sample, 0, sizeof(sample));
    if (tc_bufstall_read_vm(&sample))
        return;
    apple = tc_bufstall_default_lowater(sample.hiwater);
    if (sample.lowater <= apple)
        return;
    if (tc_bufstall_set_lowater(apple))
        timestamped_fprintf(stderr, "manager: could not restore vm.bufmem_lowater to %llu at stop: %s\n",
                            (unsigned long long)apple, strerror(errno));
    else
        timestamped_fprintf(stderr, "manager: restored vm.bufmem_lowater from %llu to %llu at stop\n",
                            (unsigned long long)sample.lowater, (unsigned long long)apple);
}
static void drop_report(struct manager *m, const char *reason) {
    /* Logged once until a report fits again. */
    if (!m->queue_dropped)
        timestamped_fprintf(stderr, "manager: report queue full; dropping %s\n", reason);
    m->queue_dropped = 1;
}
static void push_report(struct manager *m, const char *reason) {
    if (m->queue_count < REPORT_QUEUE) {
        snprintf(m->queue[m->queue_count++], sizeof(m->queue[0]), "%s", reason);
        m->queue_dropped = 0;
    } else {
        drop_report(m, reason);
    }
}
static void pop_report(struct manager *m) {
    if (!m->queue_count)
        return;
    memmove(m->queue[0], m->queue[1], (m->queue_count - 1) * sizeof(m->queue[0]));
    m->queue_count--;
}
/* Reports each manager sends once each: the state lasts (a disk that will
 * not mount, a verdict the title carries), so one report says it, and the
 * heartbeat carries the uptime. A verdict that changes (damaged, then
 * unreadable) is a new report. A slow copy is reported for the first one. */
static const char *const once_prefixes[] = {"unmounted:", "payload:", "rsync:", "slow_copy:", "diskd:", "listener:"};
static int is_once(const char *reason) {
    size_t i;
    for (i = 0; i < sizeof(once_prefixes) / sizeof(once_prefixes[0]); i++)
        if (!strncmp(reason, once_prefixes[i], strlen(once_prefixes[i])))
            return 1;
    return 0;
}
/* Queues reason, a once-report, unless this manager delivered it or it waits
 * or is in flight. A full queue drops a report, at a push or when a failed
 * one goes back, so it is queued again on the next call until delivered.
 * Once-reports waiting or in flight count towards ONCE_REPORTS, as each
 * takes a place in once_delivered when it is delivered: counting only the
 * delivered ones would send a report that no place is left to record. */
static void report_once(struct manager *m, const char *reason) {
    size_t i, pending = is_once(m->queue_inflight);
    if (!strcmp(m->queue_inflight, reason))
        return;
    for (i = 0; i < m->once_count; i++)
        if (!strcmp(m->once_delivered[i], reason))
            return;
    for (i = 0; i < m->queue_count; i++) {
        if (!strcmp(m->queue[i], reason))
            return;
        pending += is_once(m->queue[i]);
    }
    if (m->once_count + pending >= ONCE_REPORTS) {
        if (!m->once_full_logged)
            timestamped_fprintf(stderr, "manager: once-report list full; not sending %s\n", reason);
        m->once_full_logged = 1;
        return;
    }
    push_report(m, reason);
}
/* The title's verdicts and each program's first slow copy, each reported
 * once (report_once). */
static void report_verdicts(struct manager *m) {
    char reason[64];
    size_t i;
    if (payload_word(m)) {
        snprintf(reason, sizeof(reason), "payload:%s", payload_word(m));
        report_once(m, reason);
    }
    for (i = 0; i < UNITS; i++) {
        const struct unit *u = m->units[i];
        /* A unit whose files make the payload reports under payload: above. */
        if (!u->kind->defines_payload && verdict_names[u->shown]) {
            snprintf(reason, sizeof(reason), "%s:%s", u->kind->name, verdict_names[u->shown]);
            report_once(m, reason);
        }
        if (u->slow_copy[0])
            report_once(m, u->slow_copy);
    }
}
/* A new report's token: 16 hex digits (tc_unique_bytes), so no report of
 * another boot or manager has it (the server would take that one's row for
 * a replay). */
static void new_report_token(char *out) {
    unsigned char bytes[8];
    size_t i;
    tc_unique_bytes(bytes, sizeof(bytes));
    for (i = 0; i < sizeof(bytes); i++) snprintf(out + 2 * i, 3, "%02x", bytes[i]);
}

/* Buffer-stall and queued (stuck-process, once) heartbeats go to the
 * telemetry daemon, one at a time, over its stdin (linechan.h): the manager
 * starts no process for them. The daemon sends each as a heartbeat of its
 * own, retries it with its back-off, and answers once it is delivered.
 *
 * The two sources, the queue's front report and the buffer-stall report
 * (report_outcome, merged from ended episodes), go through the same states.
 * Each has a token, the report's name on the channel and the source of its
 * heartbeat id, so every daemon that sends one report sends one id and the
 * server keeps one row for it (a later try replaces an earlier one):
 *
 *   none     -> pending  queued, or an episode ended; no token yet
 *   pending  -> handed   gate open (below), the whole line written; token
 *                        made if empty; queue: the front moves to
 *                        queue_inflight; bufstall: the episodes move to
 *                        the inflight snapshot
 *   handed   -> none     `delivered TOKEN` from that daemon; token cleared;
 *                        queue: once_delivered; bufstall: the next report no
 *                        sooner than REPORT_MS
 *   handed   -> pending  that daemon's channel is gone (EOF or a read
 *                        error, closed by a stop or the reap, or a daemon
 *                        started since); token kept, so the next daemon
 *                        sends the same id; queue: back at the front (a
 *                        full queue loses its newest); bufstall: merged
 *                        with the episodes that ended meanwhile
 *   any      -> none     telemetry off; tokens cleared
 *
 * The gate: telemetry runs and is not stopping, nothing is handed, no
 * buffer stall is in progress (the daemon would only add work while the
 * buffer cache is stalled), and the manager is not stopping. Episodes that
 * end while a buffer-stall report is handed make the next report, under a
 * new token. Only one report is ever handed, so the daemon holds one and a
 * line always fits its socket: a short write leaves the stream out of step,
 * and the daemon is restarted, which hands the report again. */
static void report_delivered(struct manager *m, long long now) {
    if (m->handed == HANDED_QUEUE) {
        if (is_once(m->queue_inflight) && m->once_count < ONCE_REPORTS)
            memcpy(m->once_delivered[m->once_count++], m->queue_inflight, sizeof(m->queue_inflight));
        m->queue_inflight[0] = 0;
        m->queue_token[0] = 0;
    } else {
        m->report_at = now + TC_BUFSTALL_REPORT_MS;
        m->report_inflight_outcome = TC_BUFSTALL_NO_EPISODE;
        m->report_inflight_longest = 0;
        m->bufstall_token[0] = 0;
    }
    m->handed = HANDED_NONE;
}
static void report_returned(struct manager *m) {
    if (m->handed == HANDED_QUEUE) {
        /* Back to the front: reports go out in order. A queue that filled
         * meanwhile loses its newest. */
        if (m->queue_count == REPORT_QUEUE)
            drop_report(m, m->queue[--m->queue_count]);
        memmove(m->queue[1], m->queue[0], m->queue_count * sizeof(m->queue[0]));
        memcpy(m->queue[0], m->queue_inflight, sizeof(m->queue_inflight));
        m->queue_count++;
        m->queue_inflight[0] = 0;
    } else if (m->handed == HANDED_BUFSTALL) {
        if (m->report_outcome < m->report_inflight_outcome)
            m->report_outcome = m->report_inflight_outcome;
        if (m->report_longest < m->report_inflight_longest)
            m->report_longest = m->report_inflight_longest;
        m->report_inflight_outcome = TC_BUFSTALL_NO_EPISODE;
        m->report_inflight_longest = 0;
    }
    m->handed = HANDED_NONE;
}
/* Reads what the telemetry daemon sent, first in each pass, before the
 * reap: an answer it wrote before it exited is read before poll_role's
 * close discards it. One written between this read and the reap a moment
 * later is lost; the next daemon then sends the report again under the same
 * id, and the server replaces the row (one more POST). At EOF the
 * descriptor is closed here (lifetime -1). EOF means the daemon exited: it
 * never closes its stdin, and every child it starts gets another (acp's
 * /dev/null), so no live daemon is left without a channel. */
static void pump_channel(struct manager *m, long long now) {
    struct tc_child *child = &m->telemetry.child;
    char line[TC_LINE_MAX], token[TC_REPORT_TOKEN_LEN + 1];
    int alive, got;
    if (!child->group || child->lifetime < 0)
        return;
    if (m->channel_started != m->telemetry.life.started) {
        memset(&m->channel, 0, sizeof(m->channel));
        m->channel_started = m->telemetry.life.started;
    }
    alive = tc_linebuf_read(&m->channel, child->lifetime);
    while ((got = tc_linebuf_line(&m->channel, line, sizeof(line))) != 0) {
        const char *handed = m->handed == HANDED_QUEUE ? m->queue_token : m->bufstall_token;
        if (got > 0 && tc_delivered_line(line, token) && m->handed != HANDED_NONE &&
            m->handed_started == m->telemetry.life.started && !strcmp(token, handed)) {
            report_delivered(m, now);
        } else if (!m->channel_logged) {
            timestamped_fprintf(stderr, "manager: telemetry sent a line that answers no handed report\n");
            m->channel_logged = 1;
        }
    }
    if (alive <= 0) {
        close(child->lifetime);
        child->lifetime = -1;
    }
}
/* A test trace naming a process (testhook.h): the daemon that got only part
 * of a report line or the whole, as one killed while it starts writes nothing
 * a test can see, and the leftovers stopped, in order. Nothing on a device. */
#ifdef TC_NATIVE_TEST
static void trace_pid(const char *what, pid_t pid) {
    char line[64];
    snprintf(line, sizeof(line), "%s pid %ld", what, (long)pid);
    tc_test_trace(line);
}
#else
#define trace_pid(what, pid) ((void)0)
#endif
static void pump_reports(struct manager *m, long long now) {
    struct tc_child *child = &m->telemetry.child;
    char reason[64], line[TC_LINE_MAX], *token;
    int bufstall_due, sent;
    if (m->handed != HANDED_NONE &&
        (!child->group || child->lifetime < 0 || m->handed_started != m->telemetry.life.started))
        report_returned(m);
    if (!m->have_settings)
        return;
    if (!m->settings.config.telemetry) {
        m->report_outcome = m->report_inflight_outcome = TC_BUFSTALL_NO_EPISODE;
        m->report_longest = m->report_inflight_longest = 0;
        m->bufstall_token[0] = 0;
        m->queue_count = 0;
        m->queue_inflight[0] = 0;
        m->queue_token[0] = 0;
        m->handed = HANDED_NONE;
        return;
    }
    if (m->stopping || acp_stop_requested || m->handed != HANDED_NONE || !child->group || child->stopping ||
        child->lifetime < 0 || m->bufstall.outcome)
        return;
    bufstall_due = m->report_outcome && now >= m->report_at;
    if (bufstall_due)
        snprintf(reason, sizeof(reason), "bufstall:%s:%lld", tc_bufstall_outcome_name(m->report_outcome),
                 m->report_longest / 1000);
    else if (m->queue_count)
        snprintf(reason, sizeof(reason), "%s", m->queue[0]);
    else
        return;
    token = bufstall_due ? m->bufstall_token : m->queue_token;
    if (!token[0]) new_report_token(token);
#ifdef TC_NATIVE_TEST
    /* Host tests make the reason invalid while this file exists. */
    if (tc_test_file("TC_TEST_REPORT_INVALID") && strlen(reason) + 3 <= sizeof(reason))
        memcpy(reason + strlen(reason), " x", 3);
#endif
    if (!tc_report_format(line, sizeof(line), token, reason)) {
        /* No reason the manager makes is invalid; a bug must not jam the
         * queue behind it. */
        timestamped_fprintf(stderr, "manager: dropping report with an invalid reason: %s\n", reason);
        token[0] = 0;
        if (bufstall_due) {
            m->report_outcome = TC_BUFSTALL_NO_EPISODE;
            m->report_longest = 0;
        } else {
            pop_report(m);
        }
        return;
    }
    sent = tc_line_send(child->lifetime, line);
    if (sent < 0) {
        trace_pid("report short", child->pid);
        timestamped_fprintf(stderr, "manager: telemetry report channel out of step; restarting telemetry\n");
        stop_role(&m->telemetry, now, 1);
        return;
    }
    if (!sent)
        return;
    trace_pid("report handed", child->pid);
    m->handed_started = m->telemetry.life.started;
    if (bufstall_due) {
        m->handed = HANDED_BUFSTALL;
        m->report_inflight_outcome = m->report_outcome;
        m->report_inflight_longest = m->report_longest;
        m->report_outcome = TC_BUFSTALL_NO_EPISODE;
        m->report_longest = 0;
    } else {
        m->handed = HANDED_QUEUE;
        memcpy(m->queue_inflight, reason, sizeof(m->queue_inflight));
        pop_report(m);
    }
}
static const char *group_role(const struct manager *m, pid_t group) {
    const struct {
        const struct tc_child *child;
        const char *role;
    } owners[] = {
        {&m->smb.child, "smbd"},         {&m->discovery.child, "discovery"}, {&m->telemetry.child, "telemetry"},
        {&m->rsync.child, "rsync"},      {&m->diskd.child, "diskd"},         {&m->storage_job, "storage"},
        {&m->settings_job, "settings"},  {&m->samba_unit.job, "stage"},      {&m->rsync_unit.job, "stage"},
        {&m->audit_job, "audit"},        {&m->mast_job, "inventory"},
    };
    size_t i;
    for (i = 0; group > 0 && i < sizeof(owners) / sizeof(owners[0]); i++)
        if (owners[i].child->group == group)
            return owners[i].role;
    return NULL;
}
static void stuck_name(const struct manager *m, const struct tc_stuck_thread *t, char *out, size_t size) {
    const char *role = group_role(m, t->group);
    int n = snprintf(out, size, "pid %ld", (long)t->pid);
    if (n > 0 && (size_t)n < size && t->lid)
        n += snprintf(out + n, size - (size_t)n, " thread %d", t->lid);
    if (n > 0 && (size_t)n < size)
        snprintf(out + n, size - (size_t)n, " (%s%s%s)", t->comm, role ? ", role " : "", role ? role : "");
}
static void stuck_changed(const struct tc_stuck_event *e, void *context) {
    struct manager *m = context;
    char name[96], reason[64], comm[TC_STUCK_COMM], wmesg[TC_STUCK_WMESG];
    long long seconds = e->duration_ms / 1000;
    stuck_name(m, &e->entry.thread, name, sizeof(name));
    tc_stuck_word(comm, sizeof(comm), e->entry.thread.comm);
    tc_stuck_word(wmesg, sizeof(wmesg), e->entry.thread.wmesg);
    if (e->change == TC_STUCK_STARTED) {
        timestamped_fprintf(stderr, "manager: stuck: %s asleep uninterruptibly on %s for %lld s without "
                                    "running\n", name, wmesg, seconds);
    } else if (e->change == TC_STUCK_REPORT) {
        snprintf(reason, sizeof(reason), "stuck:%s:%s:%lld", comm, wmesg, seconds);
        push_report(m, reason);
    } else {
        timestamped_fprintf(stderr, "manager: stuck: %s no longer stuck after %lld s\n", name, seconds);
        if (e->entry.reported) {
            snprintf(reason, sizeof(reason), "stuck-cleared:%s:%s:%lld", comm, wmesg, seconds);
            push_report(m, reason);
        }
    }
}
/* Reporting only: nothing in user space can wake or kill these (stuck.h). */
static void sample_stuck(struct manager *m, long long now) {
    static struct tc_stuck_sample sample;
    size_t count, i, stuck = 0;
    tc_stuck_read(&sample, &m->procs);
    if (sample.truncated && !m->stuck_truncated_logged)
        timestamped_fprintf(stderr, "manager: stuck: more than %d uninterruptible sleepers; following the first %d\n",
                            TC_STUCK_MAX, TC_STUCK_MAX);
    m->stuck_truncated_logged = sample.truncated;
    count = tc_stuck_step(&m->stuck, &sample, now, stuck_changed, m);
    for (i = 0; i < m->stuck.count; i++)
        stuck += m->stuck.entries[i].stuck != 0;
    /* While anything is stuck, every sample: the title shows seconds. */
    if (count || stuck)
        set_manager_title(m);
}
/* What everything waits for while something is stalled (stuck.h), to RAM only.
 * Host tests shorten the times with the stuck ones. */
static void sample_stall(struct manager *m, long long now) {
    static const char *const names[] = {"blocked", "kernel", "waiting"};
    static const size_t sizes[] = {1024, 1280, 768};
    static char line[1280];
    size_t i;
    /* NetBSD 4's /mnt/Memory is MFS, whose writes need a buffer themselves:
     * leave a buffer shortage to its own recovery and its own log lines. */
    if (m->have_settings && m->settings.config.netbsd4 && m->bufstall.outcome != TC_BUFSTALL_NO_EPISODE)
        return;
    switch (tc_stall_step(&m->stall, &m->stuck, now)) {
    case TC_STALL_NONE:
        return;
    case TC_STALL_OVER:
        timestamped_fprintf(stderr, "manager: stall: over after %lld s\n", (now - m->stall.since) / 1000);
        return;
    case TC_STALL_SNAPSHOT:
        break;
    }
    timestamped_fprintf(stderr, "manager: stall: a process has waited in the kernel for %lld s; every wait, in "
                                "seconds:\n", (now - m->stall.since) / 1000);
    for (i = 0; i < sizeof(names) / sizeof(names[0]); i++) {
        tc_stall_line(line, sizes[i], &m->procs, (enum tc_stall_part)i);
        timestamped_fprintf(stderr, "manager: stall: %s: %s\n", names[i], *line ? line : "none");
    }
}
/* Detection, the raise, the wake and the restore are system calls in this
 * process: none of them forks, so they work with a full process table. They
 * also run while stopping, when stuck Samba workers would block the drain. */
static void sample_bufstall(struct manager *m, long long now) {
    struct tc_bufstall_sample sample;
    enum tc_bufstall_action action;
    uint64_t lowater;
    long long longest = 0;
    int failed = 0, error = 0;
    size_t i;
    if (tc_bufstall_read(&sample, &m->procs)) {
        if (!m->bufstall_unreadable)
            timestamped_fprintf(stderr, "manager: cannot read buffer-cache state (%s); buffer-stall recovery "
                                        "waits until it can\n", strerror(errno));
        m->bufstall_unreadable = 1;
        return;
    }
    if (m->bufstall_unreadable)
        timestamped_fprintf(stderr, "manager: buffer-cache state readable again\n");
    m->bufstall_unreadable = 0;
    action = tc_bufstall_step(&m->bufstall, &sample, now, &lowater);
    if (action == TC_BUFSTALL_NONE)
        return;
    /* Fix first and log after: NetBSD 4's /mnt/Memory is MFS, whose writes
     * can themselves wait for a buffer. */
    if (action == TC_BUFSTALL_RAISE || action == TC_BUFSTALL_STUCK || action == TC_BUFSTALL_RESOLVED ||
        action == TC_BUFSTALL_RESTORE) {
        failed = tc_bufstall_set_lowater(lowater) != 0;
        error = errno;
    }
    if (action == TC_BUFSTALL_RAISE && failed)
        tc_bufstall_failed(&m->bufstall, now);
    if ((action == TC_BUFSTALL_RAISE && !failed) || action == TC_BUFSTALL_WAKE) {
        if (tc_bufstall_wake()) {
            if (!m->bufstall_wake_failed)
                timestamped_fprintf(stderr, "manager: buffer-stall wake could not read %s: %s\n", TC_BUFWAKE_DIR,
                                    strerror(errno));
            m->bufstall_wake_failed = 1;
        } else {
            m->bufstall_wake_failed = 0;
        }
    }
    for (i = 0; i < m->bufstall.seen_count; i++)
        if (now - m->bufstall.seen[i].since > longest)
            longest = now - m->bufstall.seen[i].since;
    if (failed) {
        /* A refused restore is retried every sample: log the first. */
        if (!m->bufstall_write_failed)
            timestamped_fprintf(stderr, "manager: could not set vm.bufmem_lowater to %llu: %s\n",
                                (unsigned long long)lowater, strerror(error));
        m->bufstall_write_failed = 1;
    } else if (action != TC_BUFSTALL_WAKE && action != TC_BUFSTALL_CAPPED && action != TC_BUFSTALL_ENDED) {
        m->bufstall_write_failed = 0;
    }
    if (action == TC_BUFSTALL_RAISE && !failed)
        timestamped_fprintf(stderr,
                            "manager: buffer stall: %lu processes waiting for buffers, longest %lld ms; raised "
                            "vm.bufmem_lowater from %llu to %llu (bufmem %llu, hiwater %llu)\n",
                            (unsigned long)sample.count, longest, (unsigned long long)sample.lowater,
                            (unsigned long long)lowater, (unsigned long long)sample.bufmem,
                            (unsigned long long)sample.hiwater);
    else if (action == TC_BUFSTALL_CAPPED)
        timestamped_fprintf(stderr,
                            "manager: buffer stall: %lu processes waiting for buffers, longest %lld ms; bufmem %llu "
                            "is at the high-water mark %llu, so raising vm.bufmem_lowater cannot help; checking "
                            "again every %d s\n",
                            (unsigned long)sample.count, longest, (unsigned long long)sample.bufmem,
                            (unsigned long long)sample.hiwater, TC_BUFSTALL_HOLD_MS / 1000);
    else if (action == TC_BUFSTALL_STUCK && !failed)
        timestamped_fprintf(stderr,
                            "manager: buffer stall: %lu processes still waiting %lld ms into the raise; restored "
                            "vm.bufmem_lowater to %llu; raising again in %d s\n",
                            (unsigned long)sample.count, now - m->bufstall.raised_at, (unsigned long long)lowater,
                            TC_BUFSTALL_HOLD_MS / 1000);
    else if (action == TC_BUFSTALL_RESTORE && !failed)
        timestamped_fprintf(stderr, "manager: restored vm.bufmem_lowater from %llu to %llu\n",
                            (unsigned long long)sample.lowater, (unsigned long long)lowater);
    if (action == TC_BUFSTALL_RESOLVED || action == TC_BUFSTALL_ENDED) {
        const char *outcome = tc_bufstall_outcome_name(m->bufstall.ended_outcome);
        long long seconds = m->bufstall.ended_longest / 1000;
        if (action == TC_BUFSTALL_RESOLVED && !failed)
            timestamped_fprintf(stderr, "manager: buffer stall over (%s, longest wait %lld s); restored "
                                        "vm.bufmem_lowater to %llu\n",
                                outcome, seconds, (unsigned long long)lowater);
        else if (action == TC_BUFSTALL_ENDED)
            timestamped_fprintf(stderr, "manager: buffer stall over (%s, longest wait %lld s)\n", outcome, seconds);
        if (m->report_outcome < m->bufstall.ended_outcome)
            m->report_outcome = m->bufstall.ended_outcome;
        if (m->report_longest < m->bufstall.ended_longest)
            m->report_longest = m->bufstall.ended_longest;
    }
}
/* File sharing has no disk: one MaSt lists failed activation (retry_prepare
 * without mounted; a disk that mounted but failed later preparation keeps
 * mounted), and no available disk holds the Samba files, so Samba is off
 * (pump_storage). diskd can hang on a disk that stopped answering and then
 * accepts every useVolume without mounting it, until a restart. A disk that
 * fails while another serves the Samba files is left to the share checks.
 * The time diskd spends in fsck_hfs or newfs_hfs does not count: the quick
 * check after each claim must not restart the clock, and a long repair is
 * not a hang. A sample interval counts as theirs when either end saw them,
 * since they may have run for most of it. The title keeps the episode's start
 * either way. An episode belongs to one diskd in `ready`, the only phase that
 * claims, and to that diskd's own storage results: leaving `ready` (the owner
 * retired, or a conflict) ends it, and a new owner starts one only once its
 * own full storage pass has failed too, never from its predecessor's.
 * Reporting only: the manager never restarts the device. `repair` is
 * tc_proc_facts' disk_repair: Apple's diskd checks a volume with fsck_hfs
 * before mounting it, about a second for the quick check after most claims
 * and up to an hour on 2-3 TB for the repair after an unclean power-off, or
 * formats one with newfs_hfs. Neither is a disk that stopped answering. (An
 * Erase in AirPort Utility also repartitions the disk, which removes its
 * volumes from MaSt.) */
static void sample_unmounted(struct manager *m, long long now, int repair) {
    uint32_t pending = m->storage.retry_prepare & ~m->storage.mounted;
    int failing = tc_diskd_ready(&m->handoff) && m->storage_owner_generation == m->handoff.generation && pending &&
                  m->storage.payload_index < 0,
        internal = 0, maintenance, shown;
    size_t i;
    maintenance = failing && repair;
    if (!failing) {
        m->unmounted_since = -1;
    } else if (m->unmounted_since < 0) {
        m->unmounted_since = now;
        m->unmounted_paused = 0;
        timestamped_fprintf(stderr, "manager: storage: no disk with the Samba files has mounted since %lld\n",
                            now / 1000);
    } else if (maintenance || m->unmounted_maintenance) {
        m->unmounted_paused += now - m->unmounted_sampled;
    }
    m->unmounted_sampled = now;
    m->unmounted_maintenance = maintenance;
    shown = failing && now - m->unmounted_since - m->unmounted_paused >= TC_UNMOUNTED_MS;
    if (shown != m->unmounted_shown) {
        m->unmounted_shown = shown;
        if (shown)
            timestamped_fprintf(stderr, "manager: storage: no disk with the Samba files has mounted for %lld s\n",
                                (now - m->unmounted_since) / 1000);
        else
            timestamped_fprintf(stderr,
                                "manager: storage: a disk with the Samba files is mounted again, none is listed, "
                                "or diskd left ready\n");
        set_manager_title(m);
    }
    if (shown) {
        /* Whether the internal disk is among them is what telemetry cannot
         * tell otherwise. */
        for (i = 0; i < m->storage.inventory.count; i++)
            if ((pending & (1u << i)) && m->storage.inventory.volumes[i].builtin)
                internal = 1;
        report_once(m, internal ? "unmounted:internal" : "unmounted:usb");
    }
}
/* Stops the DHCPv6 clients Apple's rtsol-script has left behind
 * (tc_proc_leftover_dhcp6, README F24), which fill the process table until
 * sshd and smbd cannot fork. Decided from this pass's table alone, so one that
 * outlives its signal is simply listed again. By PID and never by process
 * group: rtsold and all it starts are in ACPd's. SIGKILL, so that the script
 * runs nothing more. No fork, so it works with a full process table. Logged
 * only as the number of cleanups doubles: a link that flaps leaves a hundred a
 * day behind, which would push everything else out of runtime.log. */
static void stop_leftover_dhcp6(struct manager *m) {
    static pid_t pids[TC_PROCESS_MAX];
    size_t i, count = tc_proc_leftover_dhcp6(&m->procs, pids);
    if (!count)
        return;
    for (i = 0; i < count; i++) {
        kill(pids[i], SIGKILL);
        trace_pid("leftover", pids[i]);
    }
    m->dhcp6_cleanups++;
    if (!(m->dhcp6_cleanups & (m->dhcp6_cleanups - 1)))
        timestamped_fprintf(stderr, "manager: stopping DHCPv6 clients that Apple's rtsol-script left behind "
                                    "(processes %lu, cleanup %u, next logged at %u)\n", (unsigned long)count,
                            m->dhcp6_cleanups, 2 * m->dhcp6_cleanups);
}
/* One process-table read per pass (proctable.h), shared by buffer-stall
 * recovery, stuck-process detection, leftover DHCPv6 clients and the next
 * audit. Reading is system calls in this process, no fork, so it works with a
 * full process table; it runs while stopping too, when stuck Samba workers
 * hold up the drain. */
static void pump_sample(struct manager *m, long long now) {
    pump_reports(m, now);
    if (now - m->sample_at < TC_BUFSTALL_SAMPLE_MS && m->sample_at)
        return;
    m->sample_at = now;
    if (tc_proctable_read(&m->procs)) {
        if (!m->procs_unreadable)
            timestamped_fprintf(stderr, "manager: cannot read the process table (%s); buffer-stall recovery, "
                                        "stuck-process detection, stopping leftover DHCPv6 clients and audits wait "
                                        "until it can\n", strerror(errno));
        m->procs_unreadable = 1;
        m->procs_valid = 0;
        return;
    }
    if (m->procs_unreadable)
        timestamped_fprintf(stderr, "manager: process table readable again\n");
    m->procs_unreadable = 0;
    m->procs_valid = 1;
    tc_acpd_quiet_update(&m->acpd_quiet, &m->procs, now);
    {
        const struct tc_proc_context context = proc_context(m);
        struct tc_proc_facts facts;
        tc_proc_facts(&m->procs, &context, &facts);
        sample_bufstall(m, now);
        sample_stuck(m, now);
        sample_stall(m, now);
        sample_unmounted(m, now, facts.disk_repair);
        /* A stopping manager only drains its own, and leaves Apple's alone. */
        if (!m->stopping)
            stop_leftover_dhcp6(m);
        /* ACPd starts Apple's wcifsfs at boot and on address changes, and it
         * can take TCP 445 from Samba. A wcifsnd discovery did not start (an
         * orphan, or ACPd's where boot.sh could not guard /sbin/wcifsnd)
         * takes the NBNS ports from discovery's own. Both are named by the
         * process table alone, which the manager reads every second, so the
         * audit that stops them (apply_audit) starts now rather than up to
         * AUDIT_MS later. diskd needs its command line, which only the audit
         * reads, so it waits for the next audit. */
        if (!m->stopping && facts.foreign_netbios)
            tc_audit_request(&m->audits, now);
    }
}
/* When the unit's next run may start: after its retry, and, when the run
 * copies the binary, after the image's wait (damage, a refused launch). A
 * run that only restages the files never waits for a copy. */
static long long next_run_at(const struct unit *u) {
    long long at = u->retry.at;
    if (tc_image_wanted(&u->image) && u->image.wait.at > at)
        at = u->image.wait.at;
    return at;
}
/* A unit's run ended: what it reported goes to the image, and a current run
 * that succeeded is published. Returns whether it was published. */
static int finish_run(struct unit *u, long long now) {
    const struct unit_kind *k = u->kind;
    int current = u->stage_revision == u->revision;
    int published = tc_child_ok(&u->job) && !u->job.stopping && current && !k->publish();
    struct tc_stage_result r = TC_STAGE_RESULT_NONE;
    if (u->job.used == sizeof(u->result))
        r = u->result;
    /* A superseded run says nothing about the image it was replacing, and
     * only a run that copied it says anything about it at all. */
    if (current) {
        if (u->how.copy)
            tc_image_staged(&u->image, r.copy, tc_stage_disk_unreadable(r.read), published, now);
        /* What damage read, until a copy's bytes match: a run that failed
         * before reading says nothing new, so the next probe stays quiet. */
        if (r.copy == TC_COPY_DISK_DAMAGED)
            u->seen = r.read;
        else if (!r.copy)
            u->seen = -1;
        if (published && u->how.copy)
            u->crc32 = r.crc32;
        if (u->how.copy && !r.copy && r.copy_ms >= TC_SLOW_COPY_MS && !u->slow_copy[0])
            snprintf(u->slow_copy, sizeof(u->slow_copy), "slow_copy:%s:%lld", k->name, r.copy_ms / 1000);
        if (r.missing >= 0)
            u->missing = r.missing;
    }
    if (published) {
        u->dirty = 0;
        u->logged_wait = -1;
        tc_storage_retry_finish(&u->retry, now, 0);
        return 1;
    }
    k->discard();
    /* A superseded run keeps the retry its supersede left (unit_changed
     * starts the episode over): it failed nothing. */
    if (current && k->backs_off)
        tc_storage_retry_finish(&u->retry, now, 1);
    else if (current)
        u->retry.at = now + JOB_RETRY_MS;
    if (!current)
        timestamped_fprintf(stderr, "manager: %s staging superseded; staging again\n", k->name);
    else {
        /* Retries go on, but the same failure with the same wait is logged
         * once: damage can last until a reinstall. */
        long long wait = next_run_at(u) - now;
        if (wait != u->logged_wait)
            timestamped_fprintf(stderr, "manager: %s staging failed; retry in %lld ms\n", k->name, wait);
        u->logged_wait = wait;
    }
    return 0;
}
static void start_run(struct manager *m, struct unit *u, long long now) {
    u->how.probe = u->how.copy && u->image.state == TC_IMAGE_DISK_DAMAGED;
    u->how.seen = u->seen;
    u->how.missing = u->missing;
    u->stage_revision = u->revision;
    if (u->how.copy)
        tc_image_copying(&u->image);
    if (tc_child_fork(&u->job, u->kind->job, m, MANAGER_LOG, &u->result, sizeof(u->result), now + STAGE_JOB_MS))
        u->retry.at = now + JOB_RETRY_MS;
}
/* A publish: the manager's bookkeeping, then the running program takes the
 * new files as its kind does (delivery.h); one not running takes them when
 * it starts. */
static void deliver(struct manager *m, struct unit *u, long long now) {
    static const char *const words[] = {"no restart", "reload", "restart"};
    const struct managed *role = u->role;
    int running = role->child.pid && !role->child.stopping;
    enum tc_delivery_action action;
    char line[64];
    if (u->kind->applied)
        u->kind->applied(m);
    action = tc_delivery_published(&u->delivery, u->kind->way, u->how.copy, running, tc_lifecycle_answers(&role->life));
    act_on_delivery(u, action, now);
    /* held: a running smbd takes it once it answers. */
    snprintf(line, sizeof(line), "%s delivered: %s", u->kind->name,
             running && tc_delivery_pending(&u->delivery) && action == TC_DELIVERY_NONE ? "held" : words[action]);
    tc_test_trace(line);
}
/* The one pump both units go through. */
static void pump_unit(struct manager *m, struct unit *u, long long now) {
    const struct unit_kind *k = u->kind;
    if (u->job.group && tc_child_poll(&u->job, now)) {
        int current = u->stage_revision == u->revision, copied = u->how.copy;
        if (finish_run(u, now))
            deliver(m, u, now);
        else if (current && copied)
            /* The running program is the copy this run was to replace (from
             * another payload, or one damaged): it goes with it rather than
             * go on serving the old disk while the title says it is off. */
            stop_role(u->role, now, 1);
        tc_child_close(&u->job);
        /* A payload without the files that make one is no payload: storage
         * inspects it again, once each time they go missing, and reports it
         * as it would any other. */
        if (current && k->defines_payload && u->missing > 0 && !u->how.missing)
            invalidate_storage(m, now);
    }
    if (!(u->dirty || tc_image_wanted(&u->image)) || !m->have_settings || !k->wanted(m) || !k->may_stage(m) ||
        m->storage.payload_index < 0 || m->storage_schedule.dirty || m->topology.pending || m->storage_job.group ||
        u->job.group || !m->ownership_ready || (m->blocked & k->block) || now < next_run_at(u) ||
        !tc_diskd_ready(&m->handoff))
        return;
    /* A payload change or a failed copy leaves the image wanted. */
    u->how.copy = tc_image_wanted(&u->image);
    if (k->prepare(m, now))
        start_run(m, u, now);
}
/* Whether a unit's program may start: from the copy its unit verified, with
 * the files it published. */
static int unit_may_start(const struct manager *m, const struct unit *u) {
    return m->have_settings && u->kind->wanted(m) && !u->dirty && u->image.state == TC_IMAGE_VERIFIED &&
           !u->role->child.group && !(m->blocked & u->kind->block) && !m->storage_schedule.dirty &&
           m->storage.payload_index >= 0 && m->ownership_ready && tc_diskd_ready(&m->handoff);
}
static int unit_always(const struct manager *m) {
    (void)m;
    return 1;
}
static int samba_may_stage(const struct manager *m) {
    return m->hostname[0] && !m->hostname_waiting;
}
static int samba_prepare(struct manager *m, long long now) {
    /* A 15 MiB RAM disk cannot hold two smbd images: the old one stops first. */
    if (m->samba_unit.how.copy) {
        stop_role(&m->smb, now, 1);
        if (m->smb.child.group)
            return 0;
    }
    /* Samba and discovery take their NetBIOS name from the hostname staged
     * here, not from the settings read: a read before ACPd sets the hostname
     * (the first one at boot) falls back to syNm. Setting it in m->settings
     * keeps the next read, derived from the same hostname, equal to it, and a
     * rename takes its new name in this same restage even while ACP reads
     * fail. Keep the read's name only if the hostname yields none. */
    char netbios[sizeof(m->settings.identity.netbios)];
    if (!normalize_netbios_name(netbios, sizeof(netbios), m->hostname))
        strcpy(m->settings.identity.netbios, netbios);
    return 1;
}
/* Samba's files are published: the manager serves the settings and storage
 * they were staged from. */
static void samba_applied(struct manager *m) {
    m->applied_storage = m->storage;
    m->applied_settings = m->settings;
    m->have_applied = 1;
}
static int rsync_wanted(const struct manager *m) {
    return m->settings.config.rsync;
}
/* A running rsync keeps its old copy while the new one is written. */
static int rsync_prepare(struct manager *m, long long now) {
    (void)m;
    (void)now;
    return 1;
}
static const struct unit_kind samba_kind = {
    .name = "smbd", .block = BLOCK_SMB, .backs_off = 0, .defines_payload = 1, .job = samba_job,
    .publish = tc_samba_publish, .discard = tc_samba_discard, .wanted = unit_always, .may_stage = samba_may_stage,
    .prepare = samba_prepare, .applied = samba_applied, .way = TC_DELIVERY_RELOADS, .port = 445};
static const struct unit_kind rsync_kind = {
    .name = "rsync", .block = BLOCK_RSYNC, .backs_off = 1, .defines_payload = 0, .job = rsync_job,
    .publish = tc_rsync_publish, .discard = tc_rsync_discard, .wanted = rsync_wanted, .may_stage = unit_always,
    .prepare = rsync_prepare, .applied = NULL, .way = TC_DELIVERY_REREADS, .port = 873};
static void reconcile_discovery(struct manager *m, long long now) {
    /* Advertised while clients can reach it, on any family (lifecycle.h). */
    int diskless = !m->have_applied || !tc_lifecycle_answers(&m->smb.life);
    const struct tc_share_set empty = {0};
    const struct tc_share_set *shares = diskless ? &empty : &m->applied_storage.shares;
    const char *name = diskless ? "" : m->applied_settings.identity.netbios;
    int afp = !diskless          ? m->applied_settings.config.advertise_afp
              : m->have_settings ? m->settings.config.advertise_afp
                                 : 0;
    int debug = m->have_settings ? m->settings.config.discovery_debug : 0;
    if (m->discovery.child.group && (m->discovery_diskless != diskless || strcmp(name, m->discovery_name) ||
                                     !tc_shares_equal(shares, &m->discovery_shares) ||
                                     afp != m->discovery_afp || debug != m->discovery_debug))
        stop_role(&m->discovery, now, 1);
    if (!m->discovery.child.group && m->ownership_ready && !(m->blocked & BLOCK_DISCOVERY)) {
        char *argv[8 + TC_MAX_VOLUMES * 5];
        char log[352];
        size_t n = 0, i;
        argv[n++] = TC_SERVICE_BIN;
        argv[n++] = "discovery";
        if (diskless)
            argv[n++] = "--diskless";
        else {
            argv[n++] = "--netbios-name";
            argv[n++] = (char *)name;
        }
        if (debug)
            argv[n++] = "--debug-logging";
        for (i = 0; i < shares->count; i++) {
            argv[n++] = "--adisk-share";
            argv[n++] = (char *)shares->values[i].name;
            argv[n++] = (char *)shares->values[i].device;
            argv[n++] = (char *)shares->values[i].uuid;
            argv[n++] = afp ? "0x83" : "0x82";
        }
        argv[n] = NULL;
        if (diskless)
            snprintf(log, sizeof(log), "%s", TC_RAM_ROOT "/var/discovery.log");
        else
            snprintf(log, sizeof(log), "%s/logs/discovery.log", m->applied_storage.payload);
        const struct tc_volume *volume = diskless ? NULL :
            &m->applied_storage.inventory.volumes[m->applied_storage.payload_index];
        int unbounded = !diskless && (m->settings.config.debug || m->settings.config.discovery_debug);
        if (!start_role(&m->discovery, argv, log, now, 1, volume, unbounded)) {
            m->discovery_diskless = diskless;
            m->discovery_shares = *shares;
            strcpy(m->discovery_name, name);
            m->discovery_afp = afp;
            m->discovery_debug = debug;
        }
    }
}
/* A full lock directory makes smbd fail opens and abort. Before it fills,
 * stop smbd the usual graceful way and start it again with the directory
 * empty: clients reconnect, as after a dropped connection. Samba truncates
 * its volatile tdb files itself on a clean start, but only when no process
 * still holds one, and never its other files. */
static void check_locks(struct manager *m, long long now) {
    long long used, limit;
    char reason[64];
    if (m->locks_reset) {
        /* Only once the whole old group is gone, as staging clears them. */
        if (m->smb.child.group || !m->ownership_ready)
            return;
        /* No errno: clear_directory() fails on paths that set none. */
        if (tc_samba_clear_locks())
            timestamped_fprintf(stderr, "manager: could not empty %s; starting smbd anyway\n", TC_LOCKS_ROOT);
        m->locks_reset = 0;
        return;
    }
    if (!tc_lifecycle_answers(&m->smb.life) || now < m->locks_check_at)
        return;
    m->locks_check_at = now + TC_LOCKS_CHECK_MS;
    used = tc_samba_locks_bytes();
    limit = m->locks_reset_at && now < m->locks_reset_at + TC_LOCKS_RESET_GAP_MS ? TC_LOCKS_FULL_BYTES
                                                                                : TC_LOCKS_RESET_BYTES;
    if (used < limit)
        return;
    timestamped_fprintf(stderr, "manager: %s holds %lld KiB; restarting smbd with it empty\n", TC_LOCKS_ROOT,
                        used / 1024);
    /* One heartbeat per reset: a leak that comes back shows in telemetry. */
    snprintf(reason, sizeof(reason), "locks_reset:%lld", used / 1024);
    push_report(m, reason);
    m->locks_reset = 1;
    m->locks_reset_at = now;
    stop_role(&m->smb, now, 1);
}
static void reconcile_roles(struct manager *m, long long now) {
    /* Each program starts only from the copy its unit verified (image.h) and
     * with the files it published. */
    if (m->have_applied && unit_may_start(m, &m->samba_unit)) {
        char log[352];
        snprintf(log, sizeof(log), "%s/logs/smbd-console.log", m->applied_storage.payload);
        char *argv[] = {TC_SMBD_BIN, "-F", "--no-process-group", "-s", TC_SMBD_CONF, NULL};
        const struct tc_volume *volume = &m->applied_storage.inventory.volumes[m->applied_storage.payload_index];
        int unbounded = m->applied_settings.config.debug || m->applied_settings.config.discovery_debug;
        tc_samba_prepare_kernel(m->applied_settings.config.netbsd4);
        (void)start_role(&m->smb, argv, log, now, 1, volume, unbounded);
    }
    if (unit_may_start(m, &m->rsync_unit)) {
        char *rsync[] = {TC_RSYNC_BIN, "--daemon", "--no-detach", "--config=" TC_RSYNC_CONF, NULL};
        (void)start_role(&m->rsync, rsync, TC_RAM_ROOT "/var/rsync.log", now, 1, NULL, 0);
    }
    if (!m->have_settings || !m->settings.config.rsync)
        stop_role(&m->rsync, now, 1);
    /* RAM keeps rsync's files only while rsync may run. Once it is disabled
     * or no disk holds its payload, they go when nothing runs or stages
     * them; a staging run could otherwise write them again after the
     * unlink. Files an earlier manager left go the same way. */
    if (m->have_settings && (!m->settings.config.rsync || (!m->storage_schedule.dirty && m->storage.payload_index < 0)) &&
        m->ownership_ready && !m->rsync.child.group && !m->rsync_unit.job.group && !(m->blocked & BLOCK_RSYNC) &&
        tc_image_in_ram(&m->rsync_unit.image) && (!unlink(TC_RSYNC_BIN) || errno == ENOENT) &&
        (!unlink(TC_RSYNC_CONF) || errno == ENOENT))
        tc_image_removed(&m->rsync_unit.image);
    if (m->have_settings && m->settings.config.telemetry && m->ownership_ready &&
        !(m->blocked & BLOCK_TELEMETRY)) {
        char *argv[] = {TC_SERVICE_BIN, "telemetry", "--daemon", NULL};
        if (!m->telemetry.child.group)
            (void)start_role(&m->telemetry, argv, TC_RAM_ROOT "/var/telemetry.log", now, 1, NULL, 0);
    } else
        stop_role(&m->telemetry, now, 1);
    reconcile_discovery(m, now);
}
static void stopping(struct manager *m, long long now) {
    size_t i;
    for (i = 0; i < UNITS; i++) {
        stop_role(m->units[i]->role, now, 1);
        tc_child_stop(&m->units[i]->job, now, 1);
    }
    stop_role(&m->discovery, now, 1);
    stop_role(&m->telemetry, now, 1);
    tc_child_stop(&m->storage_job, now, 1);
    tc_child_stop(&m->settings_job, now, 1);
    tc_child_stop(&m->audit_job, now, 1);
    tc_child_stop(&m->mast_job, now, 1);
    tc_child_stop(&m->diskd_probe, now, 1);
    tc_child_stop(&m->acpd_reads, now, 1);
}
static int drained(struct manager *m, long long now) {
    struct tc_child *jobs[] = {&m->storage_job, &m->settings_job, &m->samba_unit.job, &m->rsync_unit.job,
                               &m->audit_job, &m->mast_job, &m->diskd_probe, &m->acpd_reads};
    size_t i;
    for (i = 0; i < sizeof(jobs) / sizeof(jobs[0]); i++) {
        if (jobs[i]->group && tc_child_poll(jobs[i], now))
            tc_child_close(jobs[i]);
        if (jobs[i]->group)
            return 0;
    }
    return !units_running(m) && !m->discovery.child.group && !m->telemetry.child.group;
}
int tc_manager_main(int argc, char **argv) {
    struct manager *m;
    int lock, result = 0;
    (void)argv;
    if (argc != 1)
        return 2;
    /* The installed image is a stable existing inode; no PID/lock marker file.
     * All exec children close this FD. Deployment stops us before replacement. */
    lock = open(TC_SERVICE_BIN, O_RDONLY);
    if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB)) {
        if (lock >= 0)
            close(lock);
        return 1;
    }
    fcntl(lock, F_SETFD, FD_CLOEXEC);
    m = calloc(1, sizeof(*m));
    if (!m) {
        close(lock);
        return 1;
    }
    m->storage.payload_index = m->applied_storage.payload_index = -1;
    {
        const struct unit_kind *kinds[] = {&samba_kind, &rsync_kind};
        struct managed *roles[] = {&m->smb, &m->rsync};
        size_t i;
        m->units[0] = &m->samba_unit;
        m->units[1] = &m->rsync_unit;
        for (i = 0; i < UNITS; i++) {
            struct unit *u = m->units[i];
            u->kind = kinds[i];
            u->role = roles[i];
            roles[i]->unit = u;
            u->crc32 = u->seen = u->logged_wait = -1;
            tc_lifecycle_init(&roles[i]->life, 1);
        }
    }
    tc_lifecycle_init(&m->discovery.life, 0);
    tc_lifecycle_init(&m->telemetry.life, 0);
    tc_audit_schedule_init(&m->audits);
    if (tc_events_init(&m->events)) {
        free(m);
        close(lock);
        return 1;
    }
    m->started_ms = m->hostname_wait_since = acp_monotonic_ms();
    tc_diskd_init(&m->handoff, m->started_ms);
    m->disk_work_at = m->netbios_at = -1;
    tc_acpd_quiet_init(&m->acpd_quiet);
    m->unmounted_since = -1;
    tc_storage_schedule_init(&m->storage_schedule);
    tc_mast_init(&m->mast);
    m->telemetry.duplex = 1;
    set_manager_title(m);
    timestamped_fprintf(stderr, "manager: starting native supervision\n");
    for (;;) {
        fd_set reads;
        int maxfd = -1;
        long long now = acp_monotonic_ms(), deadline = now + TC_MANAGER_PASS_MS;
        unsigned events = tc_events_take(&m->events);
        if (events & TC_EVENT_STOP)
            m->stopping = 1;
        /* Before the reap can close it: telemetry's last answer. */
        pump_channel(m, now);
        poll_role(&m->smb, "smbd", now, 1);
        poll_role(&m->rsync, "rsync", now, 1);
        poll_role(&m->discovery, "discovery", now, 1);
        poll_role(&m->telemetry, "telemetry", now, 1);
        pump_sample(m, now);
        if (m->stopping || acp_stop_requested) {
            if (!m->stopping)
                m->stopping = 1;
            stopping(m, now);
            if (drained(m, now))
                break;
        } else {
            observe_hostname(m, now);
            if (events & TC_EVENT_DISK)
                physical_event(m, now);
            if (events & TC_EVENT_RELOAD) {
                tc_storage_reload(&m->storage_schedule, now, storage_pending(m) != 0);
                tc_mast_request(&m->mast, now);
                m->settings_at = now;
                tc_audit_request(&m->audits, now);
            }
            pump_audit(m, now);
            pump_diskd(m, now);
            pump_inventory(m, now);
            pump_settings(m, now);
            pump_storage(m, now);
            {
                /* The device compilers build gnu89: no declaration in a for. */
                size_t unit;
                for (unit = 0; unit < UNITS; unit++)
                    pump_unit(m, m->units[unit], now);
            }
            check_locks(m, now);
            reconcile_roles(m, now);
            update_payload_title(m);
            report_verdicts(m);
        }
        FD_ZERO(&reads);
        tc_events_prepare(&m->events, &reads, &maxfd);
        struct tc_child *children[] = {&m->smb.child,       &m->rsync.child,  &m->discovery.child,
                                       &m->telemetry.child, &m->settings_job, &m->storage_job,
                                       &m->samba_unit.job,  &m->rsync_unit.job, &m->audit_job,
                                       &m->mast_job,        &m->diskd_probe,    &m->acpd_reads};
        size_t i;
        for (i = 0; i < sizeof(children) / sizeof(children[0]); i++)
            tc_child_prepare(children[i], &reads, &maxfd, &deadline);
        if (!m->stopping) {
            /* MaSt is read only once the handoff is ready (pump_inventory):
             * a past due time before then would spin this loop. */
            if (!m->mast_job.group && tc_diskd_ready(&m->handoff))
                lower(&deadline, tc_mast_due(&m->mast));
            if (!m->settings_job.group)
                lower(&deadline, m->settings_at);
            if (!m->audit_job.group)
                lower(&deadline, audit_due(m, now));
            if (!m->storage_job.group && !units_staging(m) && m->have_settings &&
                m->topology.initialized && !m->topology.pending && tc_diskd_ready(&m->handoff)) {
                /* The same due time pump_storage starts a pass at. */
                lower(&deadline, tc_storage_due(&m->storage_schedule, storage_pending(m) != 0));
            }
        }
        if (tc_wait_until(&reads, maxfd, now, deadline) < 0) {
            result = 1;
            m->stopping = 1;
        }
    }
    tc_events_close(&m->events);
    bufstall_restore();
    tc_samba_discard();
    tc_rsync_discard();
    tc_child_close(&m->diskd.child);
    free(m);
    close(lock);
    return result;
}
