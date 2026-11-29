#include "device_faults.h"
#include <assert.h>
#include <limits.h>
#include <syslog.h>

static const char *scenario;
static pid_t owner, collector;
static int injected, forks, pipe_calls, fd_sets, clocks, waits;
/* The deadline scenarios run the production 20 s ACP timeout on a clock that
 * only the collector's own select() waits move, so no test waits 20 s and a
 * loaded host cannot move the deadline. */
static struct timespec virtual_base;
static long long virtual_ms;
static int advanced_key;
static int virtual_clock(void) {
    return getpid() == owner && !strncmp(scenario, "deadline_", 9);
}

/* deadline_skip is deadline_each with ACP_STOP_EARLY. */
static int each_like(void) {
    return !strcmp(scenario, "deadline_each") || !strcmp(scenario, "deadline_skip") ||
           !strcmp(scenario, "deadline_edge");
}

static int once(const char *name) {
    if (getpid() == owner && !injected && !strcmp(scenario, name)) {
        injected = 1;
        return 1;
    }
    return 0;
}

int test_pipe(int fds[2]) {
    pipe_calls++;
    if (once("pipe") || once("pipe_skip")) { errno = EMFILE; return -1; }
    return pipe(fds);
}

pid_t test_fork(void) {
    forks++;
    if (once("fork") || once("fork_skip")) { errno = EAGAIN; return -1; }
    collector = fork();
    if (collector > 0 && (once("cancel_after_fork") || once("cancel_before_group"))) acp_stop_requested = 1;
    return collector;
}

int test_fcntl(int fd, int command, ...) {
    int argument;
    va_list args;
    if (command == F_GETFL) return fcntl(fd, command);
    va_start(args, command); argument = va_arg(args, int); va_end(args);
    if (command == F_SETFL && once("nonblock")) { errno = EIO; return -1; }
    if (getpid() == owner && command == F_SETFD) {
        fd_sets++;
        if (fd_sets == 1 && once("read_cloexec")) { errno = EIO; return -1; }
        if (fd_sets == 2 && once("write_cloexec")) { errno = EIO; return -1; }
    }
    return fcntl(fd, command, argument);
}

int test_setpgid(pid_t pid, pid_t group) {
    /* The parent must not race the child's group creation. */
    assert(getpid() != owner && pid == 0 && group == 0);
    if (!strcmp(scenario, "child_group")) { errno = EPERM; return -1; }
    /* Exercise cancellation while the child still shares the guard's group. */
    if (!strcmp(scenario, "cancel_before_group")) sleep(5);
    return setpgid(pid, group);
}

int test_clock_gettime(clockid_t clock, struct timespec *value) {
    assert(clock == CLOCK_MONOTONIC);
    clocks++;
    if (clocks == 1 && once("initial_clock")) { errno = EIO; return -1; }
    if (clocks == 2 && once("running_clock")) { errno = EIO; return -1; }
    if (!virtual_clock()) return clock_gettime(clock, value);
    if (!virtual_base.tv_sec && clock_gettime(clock, &virtual_base)) return -1;
    value->tv_sec = virtual_base.tv_sec + virtual_ms / 1000;
    value->tv_nsec = virtual_base.tv_nsec + (virtual_ms % 1000) * 1000000;
    if (value->tv_nsec >= 1000000000) { value->tv_sec++; value->tv_nsec -= 1000000000; }
    return 0;
}

int test_select(int count, fd_set *readable, fd_set *writable, fd_set *errors, struct timeval *timeout) {
    if (once("select_error")) { errno = EBADF; return -1; }
    if (once("select_eintr")) { errno = EINTR; return -1; }
    if (virtual_clock() && each_like()) {
        if (forks == 3) {
            /* The third answer is due at 36 s. Neither select() nor read()
             * sees it before the shared budget stops the child at 30 s. */
            virtual_ms += timeout->tv_sec * 1000LL + timeout->tv_usec / 1000;
            return 0;
        }
        int ready = select(count, readable, writable, errors, timeout);
        if (ready > 0 && advanced_key != forks) {
            virtual_ms += 12000;
            advanced_key = forks;
        }
        return ready;
    }
    if (virtual_clock() && !strcmp(scenario, "deadline_success")) {
        /* The reply arrives 18 s into the wait. Real waits for the child to
         * write or exit leave the clock alone. */
        int ready = select(count, readable, writable, errors, timeout);
        if (ready > 0 && !injected) {
            injected = 1;
            virtual_ms += 18000;
        }
        return ready;
    } else if (virtual_clock() && !strcmp(scenario, "deadline_timeout")) {
        /* A hung ACP never becomes ready; each wait takes its full timeout. */
        struct timeval now = {0, 0};
        int ready = select(count, readable, writable, errors, &now);
        if (ready) return ready;
        injected = 1;
        virtual_ms += timeout->tv_sec * 1000LL + timeout->tv_usec / 1000;
        return 0;
    }
    return select(count, readable, writable, errors, timeout);
}

ssize_t test_read(int fd, void *buffer, size_t count) {
    if (once("read_error")) { errno = EIO; return -1; }
    if (once("read_eintr")) { errno = EINTR; return -1; }
    if (once("read_eagain")) { errno = EAGAIN; return -1; }
    /* The collector reads on every pass, so a fixture that answers at once
     * would otherwise be read before the virtual 36 s. */
    if (virtual_clock() && each_like() && forks == 3) { errno = EAGAIN; return -1; }
    if (!strcmp(scenario, "byte_reads")) count = 1;
    return read(fd, buffer, count);
}

pid_t test_waitpid(pid_t child, int *status, int options) {
    assert(child == collector);
    assert(options & WNOHANG); /* No blocking wait is allowed even after KILL. */
    waits++;
    if (!strcmp(scenario, "reap_stuck")) { injected = 1; return 0; }
    if (once("wait_eintr")) { errno = EINTR; return -1; }
    return waitpid(child, status, options);
}

/* The reason each failing scenario must leave on its request, with the errno
 * the fault injected for the start failures. */
static void expected_reason(enum acp_abort_reason *reason, int *error) {
    static const struct { const char *name; enum acp_abort_reason reason; int error; } table[] = {
        {"pipe", ACP_REASON_PIPE, EMFILE}, {"fork", ACP_REASON_FORK, EAGAIN},
        {"nonblock", ACP_REASON_PIPE, EIO}, {"read_cloexec", ACP_REASON_PIPE, EIO},
        {"write_cloexec", ACP_REASON_PIPE, EIO}, {"cancel_before_group", ACP_REASON_CANCELLED, 0},
        {"cancel_after_fork", ACP_REASON_CANCELLED, 0}, {"cancel_before_fork", ACP_REASON_CANCELLED, 0},
        {"child_group", ACP_REASON_EXEC, 0}, {"initial_clock", ACP_REASON_LOCAL, 0},
        {"running_clock", ACP_REASON_LOCAL, 0}, {"select_error", ACP_REASON_LOCAL, 0},
        {"read_error", ACP_REASON_OUTPUT, 0}, {"reap_stuck", ACP_REASON_TIMEOUT, 0},
        {"deadline_timeout", ACP_REASON_TIMEOUT, 0},
    };
    size_t i;
    *reason = ACP_REASON_NONE;
    *error = 0;
    for (i = 0; i < sizeof(table) / sizeof(table[0]); i++)
        if (!strcmp(scenario, table[i].name)) {
            *reason = table[i].reason;
            *error = table[i].error;
        }
}

static int open_fds(void) {
    int fd, count = 0;
    for (fd = 0; fd < 128; fd++) if (fcntl(fd, F_GETFD) >= 0) count++;
    return count;
}

int main(int argc, char **argv) {
    int before, result, status, success, repeat, timed;
    long long started, elapsed;
    char output[256];
    pid_t guard;
    assert(argc == 2);
    scenario = argv[1]; owner = getpid();
    openlog("acp-collector-test", LOG_NDELAY, LOG_USER);
    guard = fork();
    assert(guard >= 0);
    if (!guard) {
        /* Do not hide a driver assertion failure by keeping pytest's capture
         * pipes open after the driver exits. */
        close(STDIN_FILENO); close(STDOUT_FILENO); close(STDERR_FILENO);
        for (;;) pause();
    }
    /* The guard shares telemetry's group, outside the collector's group. */
    before = open_fds();
    if (each_like()) {
        /* deadline_edge: the budget left when the third child starts (at
         * 24 s) is exactly its own 20 s, so it times out on its own. */
        int edge = !strcmp(scenario, "deadline_edge");
        int skip = edge || !strcmp(scenario, "deadline_skip");
        char values[4][256];
        struct acp_request requests[4] = {0};
        const char *keys[] = {"syAP", "syAM", "syNm", "waMA"};
        size_t i;
        for (i = 0; i < 4; i++) {
            requests[i].key = keys[i];
            requests[i].output = values[i];
            requests[i].capacity = sizeof(values[i]);
        }
        /* deadline_skip has budget to spare, so the third key's own 20 s
         * runs out first (at 44 s): a timeout. deadline_each's 30 s budget
         * runs out first, at 30 s, while the third child still runs. */
        assert(acp_collect_run(requests, 4, 20000, edge ? 44000 : skip ? 60000 : 30000, skip ? ACP_STOP_EARLY : 0) ==
               -1);
        assert(requests[0].status == ACP_OK && !strcmp(values[0], "0x77") && requests[0].reason == ACP_REASON_NONE);
        assert(requests[1].status == ACP_OK && !strcmp(values[1], "TimeCapsule8,119"));
        /* The budget stopping a running child is not that key timing out,
         * and does not stop an ACP_STOP_EARLY collection by itself. */
        assert(requests[2].status == ACP_ABORT && !values[2][0] &&
               requests[2].reason == (skip ? ACP_REASON_TIMEOUT : ACP_REASON_BUDGET));
        assert(requests[3].status == ACP_ABORT && !values[3][0] &&
               requests[3].reason == (skip ? ACP_REASON_SKIPPED : ACP_REASON_BUDGET));
        assert(forks == 3 && virtual_ms == (skip ? 44000 : 30000));
        assert(open_fds() == before);
        errno = 0;
        assert(waitpid(collector, &status, WNOHANG) == -1 && errno == ECHILD);
        assert(kill(guard, 0) == 0);
        kill(guard, SIGKILL);
        assert(waitpid(guard, &status, 0) == guard);
        return 0;
    }
    if (!strcmp(scenario, "fork_skip") || !strcmp(scenario, "pipe_skip")) {
        /* A full process table (fork) or file table (pipe): after the first
         * child fails to start, nothing more is tried in an ACP_STOP_EARLY
         * collection. */
        int pipe_failed = !strcmp(scenario, "pipe_skip");
        char values[3][256];
        struct acp_request requests[3] = {0};
        const char *keys[] = {"syAP", "syAM", "syNm"};
        size_t i;
        for (i = 0; i < 3; i++) {
            requests[i].key = keys[i];
            requests[i].output = values[i];
            requests[i].capacity = sizeof(values[i]);
        }
        assert(acp_collect_run(requests, 3, 20000, 30000, ACP_STOP_EARLY) == -1);
        if (pipe_failed)
            assert(pipe_calls == 1 && forks == 0 && requests[0].reason == ACP_REASON_PIPE && requests[0].error == EMFILE);
        else
            assert(forks == 1 && requests[0].reason == ACP_REASON_FORK && requests[0].error == EAGAIN);
        assert(requests[1].reason == ACP_REASON_SKIPPED && requests[2].reason == ACP_REASON_SKIPPED);
        assert(open_fds() == before);
        kill(guard, SIGKILL);
        assert(waitpid(guard, &status, 0) == guard);
        return 0;
    }
    if (!strcmp(scenario, "exit_stop") || !strcmp(scenario, "exit_run")) {
        /* The first key's acp exits with TC_TEST_ACP_EXIT. 126 and 127 are
         * a child that could not run acp (setup or exec failed): the next
         * child would fail the same way, so an ACP_STOP_EARLY collection
         * asks nothing more. 1 is acp's answer for an unset property, which
         * says nothing about the next key, and neither does acp killed by a
         * signal (TC_TEST_ACP_MODE crash): that key fails, the rest run.
         * Without ACP_STOP_EARLY every key runs whatever the first one did. */
        int stop = !strcmp(scenario, "exit_stop"), crashed = !strcmp(getenv("TC_TEST_ACP_MODE"), "crash");
        int code = crashed ? -1 : atoi(getenv("TC_TEST_ACP_EXIT"));
        int exec_failed = crashed || code == 126 || code == 127, stops = code == 126 || code == 127;
        char values[3][256];
        struct acp_request requests[3] = {0};
        const char *keys[] = {"syAP", "syAM", "syNm"};
        size_t i;
        for (i = 0; i < 3; i++) {
            requests[i].key = keys[i];
            requests[i].output = values[i];
            requests[i].capacity = sizeof(values[i]);
            requests[i].trim_whitespace = 1;
        }
        result = acp_collect_run(requests, 3, 20000, 30000, stop ? ACP_STOP_EARLY : 0);
        assert(result == (exec_failed ? -1 : 1));
        assert(requests[0].exit_status == code && !values[0][0] && requests[0].error == 0);
        if (exec_failed)
            assert(requests[0].status == ACP_ABORT && requests[0].reason == ACP_REASON_EXEC);
        else
            assert(requests[0].status == ACP_UNAVAILABLE && requests[0].reason == ACP_REASON_NONE);
        if (stop && stops) {
            assert(forks == 1);
            for (i = 1; i < 3; i++)
                assert(requests[i].status == ACP_ABORT && requests[i].reason == ACP_REASON_SKIPPED &&
                       requests[i].exit_status == -1 && !values[i][0]);
        } else {
            assert(forks == 3);
            assert(requests[1].status == ACP_OK && !strcmp(values[1], "TimeCapsule8,119"));
            assert(requests[2].status == ACP_OK && !strcmp(values[2], "Test Capsule"));
            assert(requests[1].reason == ACP_REASON_NONE && requests[2].reason == ACP_REASON_NONE);
        }
        assert(open_fds() == before);
        errno = 0;
        assert(waitpid(collector, &status, WNOHANG) == -1 && errno == ECHILD);
        kill(guard, SIGKILL);
        assert(waitpid(guard, &status, 0) == guard);
        return 0;
    }
    if (!strcmp(scenario, "invalid_request")) {
        /* A request the collector cannot run is its own failure (LOCAL), for
         * every key of the batch, the valid ones too, and nothing is forked.
         * A zero budget is valid: the keys are not asked (BUDGET). */
        static const struct { const char *key; int form; int no_output; long long timeout, budget; } bad[] = {
            {"syA", ACP_QUERY, 0, 20000, 30000},   {"syAPx", ACP_QUERY, 0, 20000, 30000},
            {"sy-P", ACP_QUERY, 0, 20000, 30000},  {NULL, ACP_QUERY, 0, 20000, 30000},
            {"syAP", 2, 0, 20000, 30000},          {"syAP", ACP_QUERY, 1, 20000, 30000},
            {"syAP", ACP_QUERY, 0, 0, 30000},      {"syAP", ACP_QUERY, 0, 20000, -1},
            {"syAP", ACP_QUERY, 0, LLONG_MAX, 30000}, {"syAP", ACP_QUERY, 0, 20000, LLONG_MAX},
        };
        char values[2][256];
        struct acp_request requests[2];
        struct acp_collector c;
        size_t i, j;
        for (i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
            memset(requests, 0, sizeof(requests));
            requests[0].key = "syAM";
            requests[1].key = bad[i].key;
            requests[1].form = (enum acp_read_form)bad[i].form;
            for (j = 0; j < 2; j++) {
                strcpy(values[j], "stale");
                requests[j].output = values[j];
                requests[j].capacity = sizeof(values[j]);
            }
            if (bad[i].no_output) requests[1].capacity = 0;
            assert(acp_collect_begin(&c, requests, 2, bad[i].timeout, bad[i].budget, ACP_STOP_EARLY) == -1);
            for (j = 0; j < 2; j++)
                assert(requests[j].status == ACP_ABORT && requests[j].reason == ACP_REASON_LOCAL &&
                       requests[j].exit_status == -1);
            assert(!strcmp(values[1], bad[i].no_output ? "stale" : "") && !values[0][0]);
            /* The collector is finished: nothing to wait on, pumps say aborted. */
            assert(acp_collect_fd(&c) == -1 && acp_collect_deadline_ms(&c) == -1 && acp_collect_pump(&c) == -1);
            assert(acp_collect_run(requests, 2, bad[i].timeout, bad[i].budget, 0) == -1);
            assert(requests[0].reason == ACP_REASON_LOCAL && requests[1].reason == ACP_REASON_LOCAL);
        }
        memset(requests, 0, sizeof(requests));
        for (j = 0; j < 2; j++) {
            requests[j].key = j ? "syAM" : "syAP";
            requests[j].output = values[j];
            requests[j].capacity = sizeof(values[j]);
        }
        assert(acp_collect_run(requests, 2, 20000, 0, 0) == -1);
        assert(requests[0].reason == ACP_REASON_BUDGET && requests[1].reason == ACP_REASON_BUDGET);
        assert(forks == 0 && pipe_calls == 0);
        assert(open_fds() == before);
        kill(guard, SIGKILL);
        assert(waitpid(guard, &status, 0) == guard);
        return 0;
    }
    if (!strcmp(scenario, "deadline_pump") || !strcmp(scenario, "deadline_pump_edge")) {
        /* The fd/pump driver discovery runs from its own select() loop, on
         * the virtual clock: syAP answers 12 s in, syAM never answers
         * (TC_TEST_ACP_MODE=hang for it). With a 30 s budget syAM's own 20 s
         * would end at 32 s, so the budget cuts it at 30 s (BUDGET, not a
         * timeout) and syNm is never asked (BUDGET). With 32 s the two end
         * together: syAM timed out on its own, and syNm is still not asked.
         * Each wait for the hung child lasts until the collector's next
         * deadline; the waits for the answering child are real. */
        int edge = !strcmp(scenario, "deadline_pump_edge");
        char values[3][256];
        struct acp_request requests[3] = {0};
        struct acp_collector c;
        const char *keys[] = {"syAP", "syAM", "syNm"};
        int answered = 0;
        size_t i;
        for (i = 0; i < 3; i++) {
            requests[i].key = keys[i];
            requests[i].output = values[i];
            requests[i].capacity = sizeof(values[i]);
            requests[i].trim_whitespace = 1;
        }
        result = acp_collect_begin(&c, requests, 3, 20000, edge ? 32000 : 30000, 0);
        while (result == 0) {
            int fd = acp_collect_fd(&c), ready = 0;
            fd_set reads;
            struct timeval wait = {0, c.next == 0 ? 5000 : 0};
            FD_ZERO(&reads);
            if (fd >= 0) FD_SET(fd, &reads);
            ready = select(fd >= 0 ? fd + 1 : 0, &reads, NULL, NULL, &wait);
            assert(ready >= 0 || errno == EINTR);
            if (c.next == 0 && ready > 0 && !answered) {
                answered = 1;
                virtual_ms += 12000;
            } else if (c.next == 1 && ready <= 0) {
                virtual_ms += acp_collect_deadline_ms(&c) - acp_monotonic_ms();
            }
            result = acp_collect_pump(&c);
        }
        assert(result == -1 && c.finished);
        assert(requests[0].status == ACP_OK && !strcmp(values[0], "0x77"));
        assert(requests[1].status == ACP_ABORT && !values[1][0] &&
               requests[1].reason == (edge ? ACP_REASON_TIMEOUT : ACP_REASON_BUDGET));
        assert(requests[2].status == ACP_ABORT && requests[2].reason == ACP_REASON_BUDGET &&
               requests[2].exit_status == -1);
        assert(forks == 2 && virtual_ms == (edge ? 32000 : 30000));
        /* The cut child was stopped and reaped, its pipe closed. */
        errno = 0;
        assert(waitpid(collector, &status, WNOHANG) == -1 && errno == ECHILD);
        assert(open_fds() == before);
        assert(acp_collect_pump(&c) == -1 && acp_collect_fd(&c) == -1);
        kill(guard, SIGKILL);
        assert(waitpid(guard, &status, 0) == guard);
        return 0;
    }
    success = !strcmp(scenario, "normal") || !strcmp(scenario, "byte_reads") ||
              !strcmp(scenario, "select_eintr") || !strcmp(scenario, "read_eintr") ||
              !strcmp(scenario, "read_eagain") || !strcmp(scenario, "wait_eintr") ||
              !strcmp(scenario, "deadline_success");
    if (!strcmp(scenario, "cancel_before_fork")) acp_stop_requested = 1;
    /* Repeated calls catch descriptors retained within a live scheduler. */
    for (repeat = 0; repeat < 3; repeat++) {
        injected = forks = pipe_calls = fd_sets = clocks = waits = 0;
        collector = 0;
        strcpy(output, "stale value must not escape");
        /* Only the deadline scenarios read the clock here: the clock faults
         * count the collector's own reads. */
        timed = !strncmp(scenario, "deadline_", 9);
        started = timed ? acp_monotonic_ms() : 0;
        {
            struct acp_request request;
            enum acp_abort_reason reason;
            int error;
            memset(&request, 0, sizeof(request));
            request.key = "syAP";
            request.trim_whitespace = 1;
            request.output = output;
            request.capacity = sizeof(output);
            (void)acp_collect_run(&request, 1, (long long)TC_ACP_TIMEOUT_SECONDS * 1000,
                                  (long long)TC_ACP_COLLECTION_BUDGET_SECONDS * 1000, 0);
            result = request.status;
            /* Why it aborted, on the first run of the scenario. */
            if (repeat == 0) {
                expected_reason(&reason, &error);
                assert(request.reason == reason && request.error == error);
            }
        }
        elapsed = timed ? acp_monotonic_ms() - started : 0;
        assert(result == (success ? ACP_OK : ACP_ABORT));
        /* The production timeout: an 18 s reply is kept, and a hung ACP is
         * stopped at 20 s, not before and not after (the collector waits in
         * 100 ms steps). */
        if (!strcmp(scenario, "deadline_success")) assert(elapsed == 18000);
        if (!strcmp(scenario, "deadline_timeout")) assert(elapsed >= 20000 && elapsed <= 20100);
        assert(success ? !strcmp(output, "0x77") : output[0] == '\0');
        assert(kill(guard, 0) == 0);
        if (!strcmp(scenario, "cancel_before_fork")) assert(!pipe_calls && !forks);
        else if (strcmp(scenario, "normal") && strcmp(scenario, "byte_reads") &&
                 strcmp(scenario, "child_group")) assert(injected);
        if (!strcmp(scenario, "reap_stuck")) {
            assert(acp_stop_requested && waits > 0);
            /* The fault hid child readiness. Reap it with the real syscall so
             * the test itself leaves no zombie; production had to return. */
            assert(waitpid(collector, &status, 0) == collector);
            /* SIGTERM when a loaded host had not yet run the fixture's
             * signal(SIGTERM, SIG_IGN); the KILL then reached a zombie. */
            assert(WIFSIGNALED(status) && (WTERMSIG(status) == SIGKILL || WTERMSIG(status) == SIGTERM));
        } else if (collector > 0) {
            errno = 0;
            assert(waitpid(collector, &status, WNOHANG) == -1 && errno == ECHILD);
        }
        assert(open_fds() == before);
        if (!success) break;
    }
    kill(guard, SIGKILL);
    assert(waitpid(guard, &status, 0) == guard);
    return 0;
}
