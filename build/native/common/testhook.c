#include "testhook.h"

#ifdef TC_NATIVE_TEST
/* 1 with errno set to error when the variable names call: "call" every
 * time, "call:N" the first N times, which *failed counts. */
static int counted_failure(const char *variable, const char *call, int error, unsigned long *failed) {
    const char *which = getenv(variable);
    size_t length = strlen(call);
    if (!which || strncmp(which, call, length) || (which[length] && which[length] != ':')) return 0;
    if (which[length] && *failed >= strtoul(which + length + 1, NULL, 10)) return 0;
    ++*failed;
    errno = error;
    return 1;
}

int tc_test_enobufs(const char *call) {
    static unsigned long failed;
    return counted_failure("TC_TEST_ENOBUFS", call, ENOBUFS, &failed);
}

int tc_test_emfile(const char *call) {
    static unsigned long failed;
    return counted_failure("TC_TEST_EMFILE", call, EMFILE, &failed);
}
#endif
