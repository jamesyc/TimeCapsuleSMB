#ifndef TC_TELEMETRY_ENTROPY_H
#define TC_TELEMETRY_ENTROPY_H
#include "../common/platform.h"

/* Unpredictable bytes for the debug nonce and the DNS query ids, with no
 * descriptor per call: a heartbeat sent while the device is out of
 * descriptors still gets them. The first call reads a 32-byte seed from
 * /dev/urandom (each call retries until one read works); every 32 bytes
 * after that are the first half of SHA-512 of the seed, and the second half
 * replaces the seed, so earlier output cannot be recovered from the state.
 * A process forked from a seeded one without exec holds its parent's seed
 * and would repeat its parent's bytes: telemetry's roles are exec'd, and
 * the manager, which seeds itself for report tokens, forks workers that
 * never call this; one that did would need a reseed this file does not
 * have. 0, or -1 with errno set while no seed could be read. */
int tc_random_bytes(unsigned char *out, size_t n);
/* n (at most 64) bytes for an identifier no other call returns: the
 * heartbeat ids and the manager's report tokens, which the server takes
 * for a replay of the row they name. SHA-512 of the monotonic clock, the
 * time, the pid, a call counter and, once a seed is read, 32 bytes of
 * tc_random_bytes: unique within this process, and across processes and
 * boots unless every one of those repeats. urandom alone would repeat
 * wherever its stream does (read early in a boot, before the kernel has
 * gathered much), the clock and pid alone wherever a boot runs as the last
 * one did. */
void tc_unique_bytes(unsigned char *out, size_t n);
#ifdef TC_NATIVE_TEST
/* Sets the seed, as a process whose urandom repeats another's reads it. */
void tc_entropy_seed(const unsigned char value[32]);
/* Forgets the seed, as a new process starts. */
void tc_entropy_restart(void);
#endif
#endif
