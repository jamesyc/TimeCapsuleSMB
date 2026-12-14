/* entropy.c: one seed read, then no descriptor per call; and sha512.c,
 * which it, the heartbeat ids and the report tokens hash with. */
#include "entropy.h"
#include "../../../build/native/vendor/sha512.h"
#include <assert.h>
#include <sys/resource.h>
#include <sys/wait.h>

static struct rlimit saved;

/* Leaves only stdin, stdout and stderr: open() fails with EMFILE. Only the
 * soft limit, which descriptors_back() restores before exit: a sanitizer
 * build's leak check opens /proc then. */
static void no_descriptors(void) {
    struct rlimit three;
    int fd;
    assert(!getrlimit(RLIMIT_NOFILE, &saved));
    three = saved;
    three.rlim_cur = 3;
    assert(!setrlimit(RLIMIT_NOFILE, &three));
    fd = open("/dev/null", O_RDONLY);
    assert(fd < 0 && errno == EMFILE);
}

static void descriptors_back(void) {
    assert(!setrlimit(RLIMIT_NOFILE, &saved));
}

/* What a new process (fork without exec) that reads seed from urandom
 * returns first from tc_random_bytes and tc_unique_bytes: 16 bytes each. */
static void first_bytes(const unsigned char seed[32], unsigned char random[16], unsigned char unique[16]) {
    unsigned char both[32];
    int pipes[2], status;
    pid_t child;
    assert(!pipe(pipes));
    child = fork();
    assert(child >= 0);
    if (!child) {
        tc_entropy_seed(seed);
        assert(!tc_random_bytes(both, 16));
        tc_entropy_seed(seed);
        tc_unique_bytes(both + 16, 16);
        _exit(write(pipes[1], both, sizeof(both)) == (ssize_t)sizeof(both) ? 0 : 1);
    }
    close(pipes[1]);
    assert(read(pipes[0], both, sizeof(both)) == (ssize_t)sizeof(both));
    close(pipes[0]);
    assert(waitpid(child, &status, 0) == child && WIFEXITED(status) && !WEXITSTATUS(status));
    memcpy(random, both, 16);
    memcpy(unique, both + 16, 16);
}

/* FIPS 180-2's SHA-512 examples: "abc" (one block), the two-block
 * message (its padding needs a second block), and the empty message. */
static void sha512_known_answers(void) {
    static const struct { const char *in, *hex; } cases[] = {
        {"abc", "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
                "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f"},
        {"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrs"
         "mnopqrstnopqrstu",
         "8e959b75dae313da8cf4f72814fc143f8f7779c6eb9f7fa17299aeadb6889018"
         "501d289e4900f7e4331b99dec4b5433ac7d329eeb6dd26545e96e55b874be909"},
        {"", "cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce"
             "47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e"},
    };
    unsigned char digest[64];
    char hex[129];
    size_t i, j;
    for (i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        assert(!tc_sha512(digest, (const unsigned char *)cases[i].in, strlen(cases[i].in)));
        for (j = 0; j < sizeof(digest); j++) snprintf(hex + 2 * j, 3, "%02x", digest[j]);
        assert(!strcmp(hex, cases[i].hex));
    }
}

int main(int argc, char **argv) {
    unsigned char a[48], b[48], none[8];
    size_t same = 0, i;
    sha512_known_answers();
    if (argc == 2 && !strcmp(argv[1], "repeated")) {
        /* Two processes whose urandom gives the same seed, as two boots
         * that read it before the kernel gathered anything new would: their
         * random bytes repeat, their unique bytes do not. */
        static const unsigned char seed[32] = {1, 2, 3};
        unsigned char random_a[16], random_b[16];
        first_bytes(seed, random_a, a);
        first_bytes(seed, random_b, b);
        assert(!memcmp(random_a, random_b, 16));
        assert(memcmp(a, b, 16));
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "unseeded")) {
        /* Out of descriptors before any seed: a failure, not a guess. */
        no_descriptors();
        errno = 0;
        assert(tc_random_bytes(none, sizeof(none)) == -1 && errno == EMFILE);
        /* Unique bytes still come, from the clock, pid and counter, and
         * two calls in the same instant differ. */
        tc_unique_bytes(a, 16);
        tc_unique_bytes(b, 16);
        assert(memcmp(a, b, 16));
        descriptors_back();
        return 0;
    }
    assert(!tc_random_bytes(a, sizeof(a)));
    /* Seeded: later calls need no descriptor, and never repeat (a 48-byte
     * request takes two hash blocks, each output differing). */
    no_descriptors();
    assert(!tc_random_bytes(b, sizeof(b)));
    for (i = 0; i < sizeof(a); i++) same += a[i] == b[i];
    assert(same < 8 && memcmp(a, a + 32, 16) && memcmp(b, b + 32, 16));
    /* Seeded, unique bytes need no descriptor either. */
    tc_unique_bytes(a, 16);
    tc_unique_bytes(b, 16);
    assert(memcmp(a, b, 16));
    descriptors_back();
    return 0;
}
