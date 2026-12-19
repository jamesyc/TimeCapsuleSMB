#include "inspect.h"
#include "../common/worker.h"
#include "../samba/runtime.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#if defined(__NetBSD__) && !defined(TC_NATIVE_TEST)
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/sysctl.h>
#include <limits.h>
#include <netinet/in.h>
#include <netinet/tcp_fsm.h>
#endif

static int argument(const char *command, const char *text) {
    size_t length = strlen(text);
    const char *found = command;
    while ((found = strstr(found, text)) != NULL) {
        if ((found == command || isspace((unsigned char)found[-1])) &&
            (!found[length] || isspace((unsigned char)found[length])))
            return 1;
        found++;
    }
    return 0;
}
static int starts_with_arguments(const char *command, const char *prefix) {
    size_t length = strlen(prefix);
    return !strncmp(command, prefix, length) && (!command[length] || isspace((unsigned char)command[length]));
}
static enum tc_process_role classify(const char *name, const char *command) {
    if (!strcmp(name, "smbd"))
        return TC_PROC_SMBD;
    /* Only the daemon holds TCP 873, so only a daemon outside the managed
     * group is stale. One-shot clients and the "rsync --server ..." (or
     * "rsync --server --daemon .") processes sshd starts for a remote client
     * are the user's transfers; stopping them kills the transfer (issue #346).
     * The daemon's connection children keep its argv and group. */
    if (!strcmp(name, "rsync"))
        return argument(command, "--daemon") && !argument(command, "--server") ? TC_PROC_RSYNC : TC_PROC_OTHER;
    if (!strcmp(name, "wcifsfs"))
        return TC_PROC_WCIFSFS;
    if (!strcmp(name, "wcifsnd"))
        return TC_PROC_WCIFSND;
    if (!strcmp(name, "diskd"))
        return argument(command, "-i lo0") ? TC_PROC_DISKD_LOOPBACK : TC_PROC_DISKD;
    if (!strcmp(name, "discoveryd") && !argument(command, "--print-link-plan") &&
        !argument(command, "--print-mast") && !argument(command, "--version"))
        return TC_PROC_DISCOVERY;
    if (!strcmp(name, "telemetry") && argument(command, "--daemon"))
        return TC_PROC_TELEMETRY;
    /* Never the IPv4 client, which ACPd runs as `dhclient -q -d`: without it
     * the device loses its address. */
    if (!strcmp(name, "dhclient"))
        return starts_with_arguments(command, "/sbin/dhclient -6 -r") ? TC_PROC_STUCK_RELEASE : TC_PROC_OTHER;
    if (!strcmp(name, "service")) {
        if (starts_with_arguments(command, "service: role=discovery") ||
            (starts_with_arguments(command, TC_SERVICE_BIN " discovery") &&
             (argument(command, "--diskless") || argument(command, "--netbios-name"))))
            return TC_PROC_DISCOVERY;
        if (starts_with_arguments(command, "service: role=telemetry") ||
            starts_with_arguments(command, TC_SERVICE_BIN " telemetry --daemon"))
            return TC_PROC_TELEMETRY;
    }
    /* Apple's mDNSResponder and afpserver are deliberately never managed here.
     * AFP preference controls only discovery; killing either breaks OEM work. */
    return TC_PROC_OTHER;
}
/* A dhclient asleep in its event loop for so long that, if it is a release, it
 * is stuck. One in `wait` is running its script, however long that takes. */
static int dhclient_idle(const struct tc_proc *p) {
    return !strcmp(p->comm, "dhclient") && !strcmp(p->wmesg, "select") && p->slept >= TC_RELEASE_STUCK_SECONDS;
}
/* The roles classify() decides from the command line, not the name alone. */
static int needs_command(const struct tc_proc *p) {
    return !strcmp(p->comm, "rsync") || !strcmp(p->comm, "diskd") || !strcmp(p->comm, "discoveryd") ||
           !strcmp(p->comm, "telemetry") || !strcmp(p->comm, "service") || dhclient_idle(p);
}
int tc_process_table_build(struct tc_process_table *table, const struct tc_proctable *snapshot, tc_argv_fn argv) {
    size_t i;
    memset(table, 0, sizeof(*table));
    for (i = 0; i < snapshot->count; i++) {
        const struct tc_proc *p = &snapshot->procs[i];
        /* A user's command line can run to kilobytes (an rsync file list).
         * Every role is decided by the name and the leading arguments. */
        char command[2048] = "";
        enum tc_process_role role;
        if (p->pid <= 1 || tc_proc_exited(p))
            continue;
        if (needs_command(p)) {
            int read = argv(p->pid, command, sizeof(command));
            if (read > 0 || (read < 0 && dhclient_idle(p)))
                continue;
            /* An empty diskd argv would read as stock and draw a TERM. */
            if (read < 0 || (!strcmp(p->comm, "diskd") && !command[0]))
                return -1;
        }
        role = classify(p->comm, command);
        if (role == TC_PROC_OTHER)
            continue;
        if (table->count == TC_PROCESS_MAX)
            return -1;
        table->processes[table->count].pid = p->pid;
        table->processes[table->count].parent = p->parent;
        table->processes[table->count].group = p->group;
        table->processes[table->count].born = p->born;
        table->processes[table->count].role = role;
        table->count++;
    }
    return 0;
}
unsigned tc_wildcard_listener_families(const char *text, unsigned port) {
    unsigned result = 0;
    while (*text) {
        const char *end = strchr(text, '\n');
        size_t length = end ? (size_t)(end - text) : strlen(text);
        char line[2048], wildcard[32], ipv4[32], ipv6[32], ipv6_wildcard[32], *endpoint;
        if (length >= sizeof(line)) {
            text += length + (end != NULL);
            continue;
        }
        memcpy(line, text, length);
        line[length] = 0;
        text += length + (end != NULL);
        if (strstr(line, "<->") || strstr(line, "-->"))
            continue;
        endpoint = line + strlen(line);
        while (endpoint > line && isspace((unsigned char)endpoint[-1]))
            *--endpoint = 0;
        while (endpoint > line && !isspace((unsigned char)endpoint[-1]))
            endpoint--;
        snprintf(wildcard, sizeof(wildcard), "*:%u", port);
        snprintf(ipv4, sizeof(ipv4), "0.0.0.0:%u", port);
        snprintf(ipv6, sizeof(ipv6), "[::]:%u", port);
        snprintf(ipv6_wildcard, sizeof(ipv6_wildcard), "[*]:%u", port);
        if (strcmp(endpoint, wildcard) && strcmp(endpoint, ipv4) && strcmp(endpoint, ipv6) &&
            strcmp(endpoint, ipv6_wildcard))
            continue;
        if (strstr(line, " internet stream tcp "))
            result |= 1;
        if (strstr(line, " internet6 stream tcp "))
            result |= 2;
    }
    return result;
}
static int process_fstat(pid_t pid, char *buffer, size_t buffer_size) {
    char number[32];
    char *argv[] = {TC_FSTAT_PATH, "-p", number, NULL};
    snprintf(number, sizeof(number), "%ld", (long)pid);
    return tc_command_capture(argv, buffer, buffer_size, 5);
}
int tc_native_nbns_sockets_present(const char *text, pid_t pid, unsigned control_port) {
    unsigned found = 0;
    while (*text) {
        const char *end = strchr(text, '\n');
        size_t length = end ? (size_t)(end - text) : strlen(text);
        char line[2048], *endpoint;
        long owner;
        int offset = 0;
        if (length >= sizeof(line)) return 0;
        memcpy(line, text, length);
        line[length] = 0;
        text += length + (end != NULL);
        if (sscanf(line, "%*s %*s %ld %*s %n", &owner, &offset) != 1 ||
            !offset || owner != (long)pid || !strstr(line + offset, "internet dgram udp ") ||
            strstr(line, "<->") || strstr(line, "-->")) continue;
        endpoint = line + strlen(line);
        while (endpoint > line && isspace((unsigned char)endpoint[-1])) *--endpoint = 0;
        while (endpoint > line && !isspace((unsigned char)endpoint[-1])) endpoint--;
        if (!strcmp(endpoint, "*:137") || !strcmp(endpoint, "0.0.0.0:137")) found |= 1;
        if (!strcmp(endpoint, "*:138") || !strcmp(endpoint, "0.0.0.0:138")) found |= 2;
        char control[32];
        snprintf(control, sizeof(control), "*:%u", control_port);
        if (!strcmp(endpoint, control)) found |= 4;
    }
    return found == 7;
}
#if defined(__NetBSD__) || defined(TC_NATIVE_TEST)
static void count_client(unsigned local, const unsigned *ports, int *counts, size_t n) {
    size_t i;
    for (i = 0; i < n; i++)
        if (ports[i] && local == ports[i])
            counts[i]++;
}
#endif
#if defined(__NetBSD__) && !defined(TC_NATIVE_TEST)
static int pcb_clients(const char *name, const unsigned *ports, int *counts, size_t n) {
    int mib[CTL_MAXNAME];
    size_t length = CTL_MAXNAME - 4, size = 0, i;
    struct kinfo_pcb *pcbs;
    if (sysctlnametomib(name, mib, &length) < 0)
        return -1;
    mib[length] = PCB_ALL;
    mib[length + 1] = 0;
    mib[length + 2] = sizeof(struct kinfo_pcb);
    mib[length + 3] = INT_MAX;
    if (sysctl(mib, (u_int)(length + 4), NULL, &size, NULL, 0) < 0)
        return -1;
    /* Room for connections opened between the two reads. */
    size += 8 * sizeof(struct kinfo_pcb);
    if (!(pcbs = malloc(size)))
        return -1;
    if (sysctl(mib, (u_int)(length + 4), pcbs, &size, NULL, 0) < 0) {
        free(pcbs);
        return -1;
    }
    for (i = 0; i < size / sizeof(*pcbs); i++) {
        const struct kinfo_pcb *pcb = &pcbs[i];
        unsigned local;
        if (pcb->ki_tstate != TCPS_ESTABLISHED)
            continue;
        if (pcb->ki_family == AF_INET)
            local = ntohs(((const struct sockaddr_in *)(const void *)&pcb->ki_src)->sin_port);
        else if (pcb->ki_family == AF_INET6)
            local = ntohs(((const struct sockaddr_in6 *)(const void *)&pcb->ki_src)->sin6_port);
        else
            continue;
        count_client(local, ports, counts, n);
    }
    free(pcbs);
    return 0;
}
int tc_tcp_clients(const unsigned *ports, int *counts, size_t n) {
    memset(counts, 0, n * sizeof(*counts));
    return pcb_clients("net.inet.tcp.pcblist", ports, counts, n) ||
                   pcb_clients("net.inet6.tcp6.pcblist", ports, counts, n)
               ? -1
               : 0;
}
#elif defined(TC_NATIVE_TEST)
int tc_tcp_clients(const unsigned *ports, int *counts, size_t n) {
    const char *path = getenv("TC_TEST_CONNECTIONS"), *root = getenv("TC_TEST_ROOT");
    char line[128], state[32], events[1024];
    unsigned local;
    FILE *file;
    if (root && snprintf(events, sizeof(events), "%s/record-connections", root) < (int)sizeof(events) &&
        !access(events, F_OK) && snprintf(events, sizeof(events), "%s/events", root) < (int)sizeof(events) &&
        (file = fopen(events, "a"))) {
        fputs("{\"kind\": \"command\", \"role\": \"connections\"}\n", file);
        fclose(file);
    }
    memset(counts, 0, n * sizeof(*counts));
    if (!path)
        return -1;
    if (!(file = fopen(path, "r")))
        return errno == ENOENT ? 0 : -1;
    while (fgets(line, sizeof(line), file))
        if (sscanf(line, "%u %31s", &local, state) == 2 && !strcmp(state, "established"))
            count_client(local, ports, counts, n);
    fclose(file);
    return 0;
}
#else
int tc_tcp_clients(const unsigned *ports, int *counts, size_t n) {
    (void)ports;
    (void)counts;
    (void)n;
    return -1;
}
#endif
int tc_process_wildcard_listeners(pid_t pid, unsigned port, unsigned *families) {
    char buffer[32768];
    if (process_fstat(pid, buffer, sizeof(buffer)))
        return -1;
    *families = tc_wildcard_listener_families(buffer, port);
    return 0;
}
