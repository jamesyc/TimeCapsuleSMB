#ifndef TC_TESTHOOK_H
#define TC_TESTHOOK_H
#include "platform.h"

/* What host tests make happen that no host does on its own, each driven by
 * an environment variable the test sets. Device builds (no TC_NATIVE_TEST)
 * get constants, so no hook leaves code on the device. Three kinds:
 *
 *   toggle   tc_test_file(variable): 1 while the file the variable names
 *            exists, so a test turns a failure on and off while the
 *            process runs.
 *   counted  tc_test_enobufs(call), tc_test_emfile(call): 1, with errno
 *            set, when the variable names call: "call" every time,
 *            "call:N" the first N times (testhook.c keeps the counts).
 *   trace    tc_test_trace(line): line appended to the file TC_TEST_TRACE
 *            names, for an event no output of the process shows.
 *
 * The toggle and the trace keep no state and are defined here, so a module
 * a test compiles alone needs nothing more. */
#ifdef TC_NATIVE_TEST
static inline int tc_test_file(const char *variable) {
    const char *path = getenv(variable);
    return path && !access(path, F_OK);
}

static inline void tc_test_trace(const char *line) {
    const char *path = getenv("TC_TEST_TRACE");
    FILE *f = path ? fopen(path, "a") : NULL;
    if (!f) return;
    fprintf(f, "%s\n", line);
    fclose(f);
}

/* A device out of mbufs: the call TC_TEST_ENOBUFS names fails with
 * ENOBUFS: "connect" or "send" for DNS and HTTP, "probe-send" or
 * "probe-recv" for the health probes. */
int tc_test_enobufs(const char *call);
/* A process out of descriptors: the call TC_TEST_EMFILE names fails with
 * EMFILE: "lock" for the telemetry workspace lock. */
int tc_test_emfile(const char *call);
#else
#define tc_test_file(variable) 0
#define tc_test_trace(line) ((void)0)
#define tc_test_enobufs(call) 0
#define tc_test_emfile(call) 0
#endif

/* A full process table: fork() fails with EAGAIN while the file
 * TC_TEST_FORK_FAIL names exists. */
#define TC_TEST_FORK_FAILS() tc_test_file("TC_TEST_FORK_FAIL")
#endif
