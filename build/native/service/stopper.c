#include "stopper.h"
#include <signal.h>
#include <string.h>

/* Whether a process is a target; *block: what it holds back while it runs. */
static int is_target(const struct tc_process_info *p, const struct tc_stop_ours *o, unsigned *block) {
    switch (p->role) {
    case TC_PROC_WCIFSFS:
        *block = BLOCK_SMB | BLOCK_DISCOVERY; /* Apple's file server on TCP 445 */
        return 1;
    case TC_PROC_WCIFSND:
        *block = BLOCK_DISCOVERY;
        return tc_proc_foreign_wcifsnd(p->parent, o->discovery);
    case TC_PROC_SMBD:
        *block = BLOCK_SMB;
        return p->group != o->smb_group;
    case TC_PROC_RSYNC:
        *block = BLOCK_RSYNC;
        return p->group != o->rsync_group;
    case TC_PROC_DISCOVERY:
        *block = BLOCK_DISCOVERY;
        return p->pid != o->discovery;
    case TC_PROC_TELEMETRY:
        *block = BLOCK_TELEMETRY;
        return p->pid != o->telemetry;
    case TC_PROC_STUCK_RELEASE:
        *block = 0; /* it takes nothing of ours */
        return 1;
    default:
        return 0; /* the stock diskd is the handoff's */
    }
}
size_t tc_stopper_step(struct tc_stopper *s, const struct tc_process_table *table, const struct tc_stop_ours *ours,
                       long long now, struct tc_stop_signal *out, unsigned *blocked) {
    static struct tc_stop_entry next[TC_PROCESS_MAX];
    size_t i, j, count = 0;
    *blocked = 0;
    for (i = 0; i < table->count; i++) {
        const struct tc_process_info *p = &table->processes[i];
        struct tc_stop_entry e = {{p->pid, p->born}, now, 0};
        unsigned block;
        if (!is_target(p, ours, &block))
            continue;
        for (j = 0; j < s->count; j++)
            if (s->entries[j].id.pid == p->pid && s->entries[j].id.born == p->born)
                e = s->entries[j];
        out[count] = (struct tc_stop_signal){p->pid, p->group, p->role, SIGTERM, 0, now - e.since};
        if (now - e.since >= TC_STALE_KILL_MS) {
            out[count].sig = SIGKILL;
            out[count].first_kill = !e.killed;
        }
        next[count++] = e;
        *blocked |= block;
    }
    memcpy(s->entries, next, count * sizeof(next[0]));
    s->count = count;
    return count;
}
void tc_stopper_sent(struct tc_stopper *s, const struct tc_stop_signal *sent) {
    size_t i;
    if (sent->sig != SIGKILL)
        return;
    for (i = 0; i < s->count; i++)
        if (s->entries[i].id.pid == sent->pid)
            s->entries[i].killed = 1;
}
