#ifndef TC_SAMBA_RUNTIME_H
#define TC_SAMBA_RUNTIME_H
#include "../service/service.h"
#include "../storage/shares.h"

#ifndef TC_RAM_ROOT
#define TC_RAM_ROOT "/mnt/Memory/samba4"
#endif
#ifndef TC_LOCKS_ROOT
#define TC_LOCKS_ROOT "/mnt/Locks"
#endif
/* What Samba's lock directory may hold before the manager restarts smbd with
 * it empty (boot.sh mounts room for 6 MiB of files there: tmpfs on NetBSD 6,
 * MFS on NetBSD 4). Full, it makes smbd fail opens and abort, which costs Macs
 * their backups. Each tdb file grows in one step of a quarter of its size
 * (tdb_expand_adjust()), and smbXsrv_open_global.tdb, the largest, holds about
 * two thirds of what is used. From 4 MiB, every file can still grow once
 * (5 MiB) or that one twice (5.5 MiB) while smbd stops. */
#ifndef TC_LOCKS_RESET_BYTES
#define TC_LOCKS_RESET_BYTES (4096LL * 1024)
#endif
/* Within TC_LOCKS_RESET_GAP_MS of a reset, smbd restarts again only past
 * this: from 4.75 MiB one step of every file reaches 5.9 MiB, about all the
 * 6 MiB holds, so a quick refill restarts smbd only when it would fill. */
#ifndef TC_LOCKS_FULL_BYTES
#define TC_LOCKS_FULL_BYTES (4864LL * 1024)
#endif
#ifndef TC_SERVICE_BIN
#define TC_SERVICE_BIN "/mnt/Flash/service"
#endif
#define TC_SMBD_BIN TC_RAM_ROOT "/sbin/smbd"
#define TC_SMBD_CONF TC_RAM_ROOT "/etc/smb.conf"
#define TC_RSYNC_BIN TC_RAM_ROOT "/sbin/rsync"
#define TC_RSYNC_CONF TC_RAM_ROOT "/etc/rsyncd.conf"
/* Each SMB connection's TCP receive buffer (smb.conf socket options; stock
 * NetBSD gives 32 KiB). smbd reads nothing while it waits for the disk, so
 * once the client's data in flight fills this buffer the TCP window shuts.
 * macOS gives up on a send after 5 s, then either reconnects or sends a short
 * WRITE (Samba patch 0072). NetBSD 6 takes 2 MiB, about what a Mac's Time
 * Machine writes keep in flight. NetBSD 4's Ethernet driver lends the stack
 * its own 2048 2 KiB receive buffers per port and drops packets once all are
 * lent. Issue 386's 1/2/4/8/12-connection controls, including stopped readers
 * and partial uploads, selected 224 KiB send/384 KiB receive for NetBSD 4:
 * improve reads over its fixed 32 KiB send default while bounding queued data.
 * This is a throughput/memory compromise, not a twelve-backup guarantee. */
#define TC_SMBD_SNDBUF_FIXED_NETBSD4 (224u * 1024)
#define TC_SMBD_RCVBUF(netbsd4) ((netbsd4) ? 384u * 1024 : 2048u * 1024)
/* NetBSD 6 starts sends at 32 KiB; raise Apple's automatic ceiling from
 * 256 KiB to 2 MiB for single-client reads (issue 386). Leave SO_SNDBUF unset
 * to preserve automatic growth. Fixed and automatic limits both allocate
 * physical backing as used; a grown automatic limit does not shrink on idle.
 * This does not enlarge the shared mbuf cluster pool. */
#define TC_SMBD_SNDBUF_MAX_NETBSD6 (2048u * 1024)
/* NetBSD refuses a socket buffer above kern.sbmax * MCLBYTES / (MSIZE +
 * MCLBYTES): 8/9 of kern.sbmax with ARM's 256-byte mbufs. Apple's kernels
 * start at 256 KiB. Keep NetBSD 4's tested 576 KiB ceiling despite its smaller
 * receive buffer: sbmax also bounds mbuf-memory accounting. */
#define TC_SMBD_SBMAX(netbsd4) ((netbsd4) ? 576u * 1024 : TC_SMBD_RCVBUF(netbsd4) / 8 * 9)
/* Open files for the whole system (kern.maxfiles; Apple's kernels allow
 * 1024). A Time Machine sparse bundle keeps a hundred or more band files open
 * in its smbd, each taking more than one entry, so several Macs at once fill
 * Apple's table; every open then fails and the Macs drop their disk images.
 * The kernel allocates entries as files open, so the limit costs nothing
 * until it is used. */
#define TC_MAXFILES 4096u
/* Processes for the whole system (kern.maxproc). Apple's kernels allow 84
 * (NetBSD's 20 + 16 * maxusers with maxusers 4). Each client connection adds
 * its smbd and up to two aio_fork helpers per share it uses, and a full table
 * fails every fork on the device, Apple's daemons' included. The table cannot
 * grow much past 84: the ARM pmap shares each L1 page table among 15 address
 * spaces and allocates ceil(maxproc / 15) of them once, at boot, so these
 * kernels hold 90 user address spaces whatever kern.maxproc says later, and
 * the fork() that needs a 91st takes a NULL L1 and panics. fork() refuses at
 * kern.maxproc, root included, so the limit is safe at 90 plus the processes
 * that never take an address space. Every NetBSD 6 process but proc0 has its
 * own: 90. NetBSD 4's kernel threads are processes on the kernel's pmap, and
 * each NetBSD 4 build runs on Time Capsules and on AirPort Extremes, which
 * lack the Time Capsule's fan thread and so set the build's limit. Counting
 * only the processes that exist from boot (the physical-I/O worker starts on
 * first use), the little-endian Extremes run 13: 103. The big-endian ones
 * run 9 (proc0, four core kernel threads, three USB, one flash): 99. */
#if defined(__ARMEB__)
#define TC_NETBSD4_MAXPROC 99u
#else
#define TC_NETBSD4_MAXPROC 103u
#endif
#define TC_MAXPROC(netbsd4) ((netbsd4) ? TC_NETBSD4_MAXPROC : 90u)

/* The payload this install wrote, as the Flash config names it: the UUID of
 * its volume (TC_PAYLOAD_VOLUME, spelled as mast.c does), the kind of disk
 * that is on (TC_PAYLOAD_DISK) and the CRC-32 of each binary there
 * (TC_SMBD_CRC32, TC_RSYNC_CRC32). Samba runs from that volume, or from the
 * same smbd on such a disk when no volume has the UUID
 * (storage/runtime.c payload_volumes), so a copy another release left on a
 * disk deploy could not reach never runs. One record: without the UUID and
 * both CRC-32s no volume is named ("", which no volume has). Whole words, so
 * two compare with memcmp. */
struct tc_payload_name {
    char volume[40];
    uint32_t smbd, rsync;
    int builtin; /* as tc_volume's: 1 internal, 0 USB; -1 when not recorded */
};
struct tc_runtime_config {
    int netbsd4, telemetry, rsync, internal_root, browse_compatibility;
    int any_protocol, require_signing, require_encryption, disable_encryption, netatalk, aio_fork;
    int debug, discovery_debug, advertise_afp;
    unsigned mount_attempts, mount_timeout, mount_poll, ata_idle;
    struct tc_payload_name payload;
};
int tc_runtime_config_load(struct tc_runtime_config *);
/* Before every smbd start, raise sbmax/maxfiles without lowering larger
 * values, cap maxproc exactly (higher values can panic the kernel), and on
 * NetBSD 6 enable send autosizing with its exact ceiling. Log failures and
 * continue applying the remaining settings; never change the shared pool. */
void tc_samba_prepare_kernel(int netbsd4);
int tc_samba_render(FILE *, const struct tc_runtime_config *, const struct tc_samba_identity *,
                    const char *payload, const struct tc_share_set *);
#endif
