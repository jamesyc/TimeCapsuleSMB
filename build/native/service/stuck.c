#include "stuck.h"

int tc_stuck_uninterruptible(int stat, int flag, const char *wmesg, size_t wmesg_length) {
    if ((flag & TC_P_SYSTEM) || stat != TC_LSSLEEP)
        return 0;
#ifdef TC_STUCK_TEST_WMESG
    /* Device validation builds only: an interruptible wait we can create
     * (sleep(1)'s nanosleep) counts as uninterruptible. */
    {
        size_t n = strlen(TC_STUCK_TEST_WMESG);
        if (wmesg_length >= n && !memcmp(wmesg, TC_STUCK_TEST_WMESG, n))
            return 1;
    }
#else
    (void)wmesg;
    (void)wmesg_length;
#endif
    return !(flag & TC_L_SINTR);
}

void tc_stuck_word(char *out, size_t size, const char *text) {
    size_t i;
    if (!size)
        return;
    for (i = 0; i + 1 < size && text[i]; i++) {
        unsigned char c = (unsigned char)text[i];
        out[i] = (isalnum(c) || c == '.' || c == '-' || c == '_') ? (char)c : '_';
    }
    out[i] = 0;
}

static void emit(tc_stuck_emit_fn fn, void *context, size_t *written, enum tc_stuck_change change,
                 const struct tc_stuck_entry *entry, long long now) {
    struct tc_stuck_event event;
    event.change = change;
    event.entry = *entry;
    event.duration_ms = now - entry->since;
    fn(&event, context);
    (*written)++;
}

size_t tc_stuck_step(struct tc_stuck *s, const struct tc_stuck_sample *sample, long long now, tc_stuck_emit_fn fn,
                     void *context) {
    /* Static: the manager is one process, and this keeps 14 KB off its stack. */
    static struct tc_stuck_entry next[TC_STUCK_MAX];
    unsigned char matched[TC_STUCK_MAX];
    size_t i, j, count = 0, written = 0;
    memset(matched, 0, sizeof(matched));
    for (i = 0; i < sample->count && count < TC_STUCK_MAX; i++) {
        const struct tc_stuck_thread *t = &sample->threads[i];
        struct tc_stuck_entry *e = &next[count++];
        const struct tc_stuck_entry *old = NULL;
        /* The kernel's own count covers a sleep that began before this
         * manager saw it; a timed wait resets it, and the first sighting
         * then holds. */
        long long kernel_since = now - (long long)t->slept * 1000;
        for (j = 0; j < s->count; j++)
            if (!matched[j] && s->entries[j].thread.pid == t->pid && s->entries[j].thread.lid == t->lid) {
                matched[j] = 1;
                old = &s->entries[j];
                break;
            }
        /* CPU time going backwards is a new process under a reused PID. */
        if (old && t->cpu_us >= old->window_cpu && t->cpu_us - old->window_cpu <= TC_STUCK_CPU_US) {
            *e = *old;
            if (kernel_since < e->since)
                e->since = kernel_since;
            if (now - e->window_at >= TC_STUCK_MS) {
                e->window_at = now;
                e->window_cpu = t->cpu_us;
            }
        } else {
            /* It ran in between: the earlier episode is over. */
            if (old && old->stuck)
                emit(fn, context, &written, TC_STUCK_CLEARED, old, now);
            memset(e, 0, sizeof(*e));
            e->since = kernel_since;
            e->window_at = now;
            e->window_cpu = t->cpu_us;
        }
        e->thread = *t;
        if (!e->stuck && now - e->since >= TC_STUCK_MS) {
            e->stuck = 1;
            emit(fn, context, &written, TC_STUCK_STARTED, e, now);
        }
        if (e->stuck && !e->reported && now - e->since >= TC_STUCK_REPORT_MS) {
            e->reported = 1;
            emit(fn, context, &written, TC_STUCK_REPORT, e, now);
        }
    }
    /* Awake, or gone, since the last sample. */
    for (j = 0; j < s->count; j++)
        if (!matched[j] && s->entries[j].stuck)
            emit(fn, context, &written, TC_STUCK_CLEARED, &s->entries[j], now);
    memcpy(s->entries, next, count * sizeof(next[0]));
    s->count = count;
    return written;
}

static void add(struct tc_stuck_sample *out, const struct tc_proc *p, int lid, unsigned slept,
                const char *wmesg) {
    struct tc_stuck_thread *t;
    if (out->count >= TC_STUCK_MAX) {
        out->truncated = 1;
        return;
    }
    t = &out->threads[out->count++];
    memset(t, 0, sizeof(*t));
    t->pid = p->pid;
    t->group = p->group;
    t->lid = lid;
    t->slept = slept;
    t->cpu_us = p->cpu_us;
    snprintf(t->wmesg, sizeof(t->wmesg), "%s", wmesg);
    snprintf(t->comm, sizeof(t->comm), "%s", p->comm);
}

int tc_stuck_read(struct tc_stuck_sample *out, const struct tc_proctable *table) {
    static struct tc_proc_thread threads[TC_THREAD_MAX];
    size_t i;
    int j, count;
    out->count = 0;
    out->truncated = 0;
    for (i = 0; i < table->count; i++) {
        const struct tc_proc *p = &table->procs[i];
        if (p->flag & TC_P_SYSTEM)
            continue;
        if (p->threads <= 1) {
            if (tc_stuck_uninterruptible(p->stat, p->flag, p->wmesg, strlen(p->wmesg)))
                add(out, p, 0, p->slept, p->wmesg);
            continue;
        }
        /* The process entry shows one representative thread. NetBSD 4's
         * thread entry has no CPU time, so threads use the process's. A
         * process that exited since the table was read has no threads. */
        count = tc_proctable_threads(p->pid, threads, TC_THREAD_MAX);
        for (j = 0; j < count; j++)
            if (tc_stuck_uninterruptible(threads[j].stat, threads[j].flag, threads[j].wmesg,
                                         strlen(threads[j].wmesg)))
                add(out, p, threads[j].lid, threads[j].slept, threads[j].wmesg);
    }
    return 0;
}

/* Appends to a title, keeping *used at size once it is full. */
static void title_append(char *out, size_t size, size_t *used, const char *format, ...) {
    va_list args;
    int n;
    if (*used >= size)
        return;
    va_start(args, format);
    n = vsnprintf(out + *used, size - *used, format, args);
    va_end(args);
    *used = n < 0 || (size_t)n >= size - *used ? size : *used + (size_t)n;
}

void tc_manager_title(char *out, size_t size, long long started_ms, int waiting, const char *payload,
                      const char *rsync, const char *wait, long long unmounted_ms, const struct tc_stuck *stuck, size_t limit,
                      long long now, const char *diskd) {
    const struct tc_stuck_entry *order[TC_STUCK_MAX];
    size_t used = 0, i, shown = 0, more = 0;
    if (!size)
        return;
    title_append(out, size, &used, "role=manager");
    if (started_ms >= 0)
        title_append(out, size, &used, " started=%lld", started_ms / 1000);
    if (diskd)
        title_append(out, size, &used, " diskd=%s", diskd);
    if (waiting)
        title_append(out, size, &used, " waiting=hostname");
    if (payload)
        title_append(out, size, &used, " payload=%s", payload);
    if (rsync)
        title_append(out, size, &used, " rsync=%s", rsync);
    if (wait)
        title_append(out, size, &used, " wait=%s", wait);
    if (unmounted_ms >= 0)
        title_append(out, size, &used, " unmounted=%lld", unmounted_ms / 1000);
    for (i = 0; i < stuck->count; i++)
        if (stuck->entries[i].stuck)
            order[shown++] = &stuck->entries[i];
    if (shown) {
        size_t a, b;
        for (a = 1; a < shown; a++)
            for (b = a; b > 0 && order[b]->since < order[b - 1]->since; b--) {
                const struct tc_stuck_entry *swap = order[b];
                order[b] = order[b - 1];
                order[b - 1] = swap;
            }
        if (shown > limit) {
            more = shown - limit;
            shown = limit;
        }
        for (i = 0; i < shown; i++) {
            char comm[TC_STUCK_COMM], wmesg[TC_STUCK_WMESG];
            tc_stuck_word(comm, sizeof(comm), order[i]->thread.comm);
            tc_stuck_word(wmesg, sizeof(wmesg), order[i]->thread.wmesg);
            title_append(out, size, &used, "%s%ld:%s:%s:%lld", i ? "," : " stuck=", (long)order[i]->thread.pid, comm,
                         wmesg, (now - order[i]->since) / 1000);
        }
        if (more)
            title_append(out, size, &used, "%s+%lu", shown ? "," : " stuck=", (unsigned long)more);
    }
}

enum tc_stall_change tc_stall_step(struct tc_stall *s, const struct tc_stuck *stuck, long long now) {
    long long since = now;
    size_t i;
    for (i = 0; i < stuck->count; i++)
        if (stuck->entries[i].since < since)
            since = stuck->entries[i].since;
    if (now - since < TC_STALL_MS) {
        if (!s->open)
            return TC_STALL_NONE;
        s->open = 0;
        return TC_STALL_OVER;
    }
    if (s->gap && now - s->last >= 2LL * TC_STALL_GAP_MAX_MS)
        s->gap = 0;
    if (s->gap && now - s->last < s->gap)
        return TC_STALL_NONE;
    s->gap = !s->gap ? TC_STALL_GAP_MS : s->gap * 2 < TC_STALL_GAP_MAX_MS ? s->gap * 2 : TC_STALL_GAP_MAX_MS;
    s->last = now;
    s->since = since;
    s->open = 1;
    return TC_STALL_SNAPSHOT;
}

static void stall_entry(char *out, size_t size, size_t *used, const struct tc_proc *p,
                        const struct tc_proc_thread *t, int seconds) {
    int stat = t ? t->stat : p->stat;
    char comm[TC_PROC_COMM], wmesg[TC_PROC_WMESG];
    tc_stuck_word(comm, sizeof(comm), p->comm);
    tc_stuck_word(wmesg, sizeof(wmesg), t ? t->wmesg : p->wmesg);
    title_append(out, size, used, "%s%ld", *used ? ", " : "", (long)p->pid);
    if (t)
        title_append(out, size, used, ".%d", t->lid);
    /* Process 0's threads have no names of their own. */
    if (p->pid)
        title_append(out, size, used, " %s", comm);
    title_append(out, size, used, " %s", stat == TC_LSRUN || stat == TC_LSONPROC ? "running" : *wmesg ? wmesg : "-");
    if (seconds)
        title_append(out, size, used, " %u", t ? t->slept : p->slept);
}

static int stall_blocked(int stat, int flag, const char *wmesg) {
    return stat == TC_LSRUN || stat == TC_LSONPROC || tc_stuck_uninterruptible(stat, flag, wmesg, strlen(wmesg));
}

void tc_stall_line(char *out, size_t size, const struct tc_proctable *table, enum tc_stall_part part) {
    static struct tc_proc_thread threads[TC_THREAD_MAX];
    size_t used = 0, i;
    if (!size)
        return;
    out[0] = 0;
    for (i = 0; i < table->count; i++) {
        const struct tc_proc *p = &table->procs[i];
        int kernel = (p->flag & TC_P_SYSTEM) != 0, count = 0, blocked = 0, j;
        if (tc_proc_exited(p) || kernel != (part == TC_STALL_KERNEL))
            continue;
        if (p->threads > 1)
            count = tc_proctable_threads(p->pid, threads, TC_THREAD_MAX);
        if (count <= 0) {
            blocked = !kernel && stall_blocked(p->stat, p->flag, p->wmesg);
            if (kernel || blocked == (part == TC_STALL_BLOCKED))
                stall_entry(out, size, &used, p, NULL, part != TC_STALL_WAITING);
            continue;
        }
        for (j = 0; j < count; j++) {
            int now_blocked = !kernel && stall_blocked(threads[j].stat, threads[j].flag, threads[j].wmesg);
            blocked |= now_blocked;
            if (kernel || (part == TC_STALL_BLOCKED && now_blocked))
                stall_entry(out, size, &used, p, &threads[j], 1);
        }
        if (part == TC_STALL_WAITING && !blocked)
            stall_entry(out, size, &used, p, NULL, 0);
    }
}
