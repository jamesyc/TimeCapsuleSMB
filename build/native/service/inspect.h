#ifndef TC_SERVICE_INSPECT_H
#define TC_SERVICE_INSPECT_H
#include "proctable.h"
#ifndef TC_FSTAT_PATH
#define TC_FSTAT_PATH "/usr/bin/fstat"
#endif

enum tc_process_role {
    TC_PROC_OTHER,
    TC_PROC_SMBD,
    TC_PROC_DISCOVERY,
    TC_PROC_TELEMETRY,
    TC_PROC_RSYNC,
    TC_PROC_WCIFSFS,
    TC_PROC_WCIFSND,
    TC_PROC_DISKD,
    TC_PROC_DISKD_LOOPBACK,
    TC_PROC_STUCK_RELEASE /* Apple's `dhclient -6 -r` that will never exit */
};
/* ACPd's main thread runs `dhclient -6 -r` and waits for it with no timeout,
 * and accepts no connection on TCP 5009 meanwhile (README F25). With no lease
 * to release it has nothing scheduled and sleeps in select() for good. With
 * one it wakes to send again, at most about 35 s apart, so one sleep of this
 * many seconds tells the two apart. */
#define TC_RELEASE_STUCK_SECONDS 60
struct tc_process_info {
    pid_t pid, parent, group;
    unsigned long long born;
    enum tc_process_role role;
};
struct tc_process_table {
    struct tc_process_info processes[TC_PROCESS_MAX];
    size_t count;
};
/* Reads a command line like tc_proctable_argv(): 0, 1 when the process has
 * exited, -1 on any other failure. */
typedef int (*tc_argv_fn)(pid_t, char *out, size_t size);
/* The managed-role processes in snapshot. Only roles that depend on the
 * command line read it; one that exited since the snapshot is left out, and
 * any other failure to read one fails the whole table (-1): an empty command
 * line would make the loopback diskd look foreign. A dhclient that cannot be
 * read is only left out: it may be the IPv4 client, and it holds up nothing
 * of ours. */
int tc_process_table_build(struct tc_process_table *, const struct tc_proctable *snapshot, tc_argv_fn argv);
/* A wcifsnd with this parent is not our discovery's own (none runs when
 * discovery is 0): the process table's drain check and the stopper agree. */
static inline int tc_proc_foreign_wcifsnd(pid_t parent, pid_t discovery) {
    return !discovery || parent != discovery;
}
/* Bit 1 = IPv4 wildcard, bit 2 = IPv6 wildcard. */
unsigned tc_wildcard_listener_families(const char *text, unsigned port);
int tc_process_wildcard_listeners(pid_t, unsigned port, unsigned *families);
/* Each program's clients: into counts[i], the established TCP connections,
 * IPv4 and IPv6, whose local port is ports[i], which only that program
 * listens on; a zero port is left out. Each table is read once for every
 * port. -1 when the kernel's tables cannot be read (counts are then
 * meaningless), else 0. Reads net.inet.tcp.pcblist and
 * net.inet6.tcp6.pcblist with sysctl(3), which blocks on no process (an
 * argv read can wait on a process stuck on the disk), and needs no process
 * title: our smbd sets none. Host tests read TC_TEST_CONNECTIONS, one
 * "PORT STATE" line per connection, and record each read in the events file
 * while TC_TEST_ROOT/record-connections exists. */
int tc_tcp_clients(const unsigned *ports, int *counts, size_t n);
/* Apple's wcifsnd must own its NBNS sockets and the private control listener. */
int tc_native_nbns_sockets_present(const char *fstat_text, pid_t pid, unsigned control_port);
#endif
