#include "runtime.h"
#include "../common/acp.h"
#include "../common/worker.h"
#include <sys/stat.h>
#include <sys/statvfs.h>
#ifndef TC_ATACTL_PATH
#define TC_ATACTL_PATH "/sbin/atactl"
#endif
#if defined(__NetBSD__)
#include <sys/mount.h>
#endif

/* Whether an HFS volume from a disk wedge is mounted under the volumes root.
 * MNT_NOWAIT reads the kernel's mount list without asking a disk. */
static int data_mount(const char *from, const char *on, const char *type) {
    return !strcmp(type, "hfs") && !strncmp(from, "/dev/dk", 7) &&
           !strncmp(on, TC_VOLUMES_ROOT "/", sizeof(TC_VOLUMES_ROOT));
}
int tc_storage_data_mounted(void) {
#ifdef TC_NATIVE_TEST
    const char *fixture = getenv("TC_TEST_MOUNTS");
    if (fixture) {
        /* Host tests list "root device writable" per mount, all HFS wedges. */
        FILE *f = fopen(fixture, "r");
        char line[768], root[256], device[16], from[32];
        int rw, found = 0;
        if (!f)
            return -1;
        while (fgets(line, sizeof(line), f)) {
            if (sscanf(line, "%255s %15s %d", root, device, &rw) != 3) {
                found = -1;
                break;
            }
            snprintf(from, sizeof(from), "/dev/%s", device);
            if (data_mount(from, root, "hfs"))
                found = 1;
        }
        if (ferror(f))
            found = -1;
        fclose(f);
        return found;
    }
#endif
#if defined(__NetBSD__)
    struct statvfs *mounts;
    int count = getmntinfo(&mounts, MNT_NOWAIT), i;
    if (count <= 0)
        return -1;
    for (i = 0; i < count; i++)
        if (data_mount(mounts[i].f_mntfromname, mounts[i].f_mntonname, mounts[i].f_fstypename))
            return 1;
    return 0;
#else
    (void)data_mount;
    return -1;
#endif
}
int tc_volume_mounted(const struct tc_volume *volume, int *writable) {
    *writable = 0;
#ifdef TC_NATIVE_TEST
    {
        const char *fixture = getenv("TC_TEST_MOUNTS");
        if (fixture) {
            FILE *f = fopen(fixture, "r");
            char line[768];
            int found = 0;
            if (!f)
                return -1;
            while (fgets(line, sizeof(line), f)) {
                char root[256], device[16];
                int rw;
                if (sscanf(line, "%255s %15s %d", root, device, &rw) != 3) {
                    fclose(f);
                    return -1;
                }
                if (!strcmp(root, volume->root) && !strcmp(device, volume->device)) {
                    found = 1;
                    *writable = rw != 0;
                }
            }
            if (ferror(f))
                found = -1;
            fclose(f);
            return found;
        }
    }
#endif
#if defined(__NetBSD__)
    {
        struct statvfs *mounts;
        int count = getmntinfo(&mounts, MNT_NOWAIT), i;
        char device[32];
        if (count <= 0)
            return -1;
        snprintf(device, sizeof(device), "/dev/%s", volume->device);
        for (i = 0; i < count; i++) {
            if (strcmp(mounts[i].f_mntonname, volume->root))
                continue;
            if (strcmp(mounts[i].f_mntfromname, device) || strcmp(mounts[i].f_fstypename, "hfs"))
                return 0;
            *writable = (mounts[i].f_flag & MNT_RDONLY) == 0;
            return 1;
        }
        return 0;
    }
#else
    /* Host builds exercise injected mounts; never claim host volumes. */
    (void)volume;
    return -1;
#endif
}

int tc_storage_guard(const struct tc_volume *volume) {
    int writable, fd;
    struct stat st;
    if (tc_volume_mounted(volume, &writable) != 1) {
        errno = ENODEV;
        return -1;
    }
    if (!writable) { errno = EROFS; return -1; }
    fd = open(volume->root, O_RDONLY | O_NOFOLLOW);
    if (fd < 0)
        return -1;
    if (fstat(fd, &st) || !S_ISDIR(st.st_mode)) {
        close(fd);
        return -1;
    }
    return fd;
}
int tc_storage_guard_valid(const struct tc_volume *volume, int guard) {
    struct stat held, current;
    int writable;
    /* Apple can remount a bumped USB disk with identical dkN/dev/inode/fsid.
     * A retained old vnode still fails fstat (measured EBADF on NetBSD 4).
     * This descriptor is held only during the operation, not while idle. */
    return guard >= 0 && !tc_worker_cancelled() && !fstat(guard, &held) && !lstat(volume->root, &current) &&
           held.st_dev == current.st_dev && held.st_ino == current.st_ino &&
           tc_volume_mounted(volume, &writable) == 1 && writable;
}

static int previous_index(const struct tc_storage_snapshot *previous, const struct tc_volume *volume) {
    size_t i;
    if (!previous) return -1;
    for (i = 0; i < previous->inventory.count; i++) {
        const struct tc_volume *old = &previous->inventory.volumes[i];
        if (!strcmp(old->uuid, volume->uuid) && !strcmp(old->device, volume->device) &&
            !strcmp(old->disk, volume->disk) && !strcmp(old->root, volume->root)) return (int)i;
    }
    return -1;
}
int tc_storage_refresh_needed(const struct tc_storage_snapshot *previous, const struct tc_inventory *inventory) {
    size_t i;
    for (i = 0; i < inventory->count; i++) {
        const struct tc_volume *volume = &inventory->volumes[i];
        int old = previous_index(previous, volume), writable, mounted;
        uint32_t bit;
        if (old < 0) return 1;
        bit = 1u << old;
        mounted = tc_volume_mounted(volume, &writable); /* MNT_NOWAIT: no HDD stat. */
        if (mounted < 0) continue; /* An unavailable probe is not disk removal. */
        if (!!(previous->mounted & bit) != mounted ||
            (mounted && !!(previous->readonly & bit) != !writable)) return 1;
        if (!((previous->retry_prepare | previous->retry_payload) & bit) && !(previous->readonly & bit) &&
            (volume->users == 0 || !mounted)) return 1;
    }
    return 0;
}
static int activate(const struct tc_volume *volume, const struct tc_runtime_config *config) {
    char argument[288], error[160];
    unsigned attempt;
    /* acp exits 22 for every failed RPC; only its stderr names the cause
     * (-6727: ACPd lost diskd's RPC names, see boot.sh's diskd guard). The
     * shell keeps that line and drops the plist acp prints on success. */
    char *argv[] = {"/bin/sh", "-c", "exec " TC_ACP_PATH " rpc diskd.useVolume \"$1\" 2>&1 >/dev/null", "sh",
                    argument, NULL};
    if (snprintf(argument, sizeof(argument), "path:s:%s", volume->root) >= (int)sizeof(argument))
        return -1;
    /* Preserve the established product's diskd activation operation. Do not
     * substitute mount_hfs or experimental ACP notification/write commands. */
    for (attempt = 0; attempt < config->mount_attempts; attempt++) {
        long long started = acp_monotonic_ms(), deadline = started + (long long)config->mount_timeout * 1000;
        int writable;
        fprintf(stderr, "storage: claim %s attempt=%u/%u\n", volume->root, attempt + 1,
                config->mount_attempts);
        if (tc_command_capture(argv, error, sizeof(error), 30)) {
            error[strcspn(error, "\n")] = 0;
            fprintf(stderr, "storage: claim %s failed: %s\n", volume->root, *error ? error : "acp printed no error");
        } else {
            for (;;) {
                long long now = acp_monotonic_ms(), next;
                if (tc_volume_mounted(volume, &writable) == 1)
                    return writable ? 0 : -1;
                if (now >= deadline || tc_worker_cancelled())
                    break;
                next = now + (long long)config->mount_poll * 1000;
                if (next > deadline)
                    next = deadline;
                while (acp_monotonic_ms() < next && !tc_worker_cancelled())
                    usleep(100000);
            }
        }
        if (tc_worker_cancelled())
            return -1;
    }
    return -1;
}

/* The share's folder is a directory: an internal disk's ShareRoot is made on
 * first use, and a volume root always is one. The Time Machine marker is
 * Apple's to write (build/native/README.md, F20). The caller checks the guard
 * again after this write. */
static int prepare_share(const struct tc_volume *volume, int internal_root, int guard) {
    char path[288];
    if (tc_share_path(path, sizeof(path), volume, internal_root))
        return -1;
    if (!tc_storage_guard_valid(volume, guard) || tc_make_dir(path, 0755))
        return -1;
    return 0;
}

/* The volumes this install's payload can be on: the one with its UUID, or,
 * when none listed has that, those on the kind of disk it was put on. diskd
 * makes the UUID from the kernel's name for the partition, among others, so a
 * USB disk that attaches under another sdN comes back with a new one
 * (README.md, "Disks and HFS"). None for a config that names no volume. */
static uint32_t payload_volumes(const struct tc_inventory *inventory, const struct tc_payload_name *name) {
    uint32_t kind = 0;
    size_t i;
    if (!*name->volume) return 0;
    for (i = 0; i < inventory->count; i++) {
        if (!strcmp(inventory->volumes[i].uuid, name->volume)) return 1u << i;
        if (inventory->volumes[i].builtin == name->builtin) kind |= 1u << i;
    }
    return kind;
}

int tc_storage_payload_absent(const struct tc_storage_snapshot *snapshot) {
    return snapshot->payload_index < 0 &&
           !((snapshot->readonly | snapshot->retry_prepare | snapshot->retry_payload) &
             payload_volumes(&snapshot->inventory, &snapshot->name));
}

uint32_t tc_storage_unmounted(const struct tc_storage_snapshot *snapshot) {
    uint32_t payload = payload_volumes(&snapshot->inventory, &snapshot->name);
    return snapshot->retry_prepare & ~snapshot->mounted & (payload ? payload : UINT32_MAX);
}

/* 0 present, 1 successfully absent, -1 failed/incomplete inspection. A volume
 * with another UUID than the payload's may be any disk: only a whole payload
 * with the smbd deploy wrote counts there. Its bytes are read for that, at
 * each full pass, and what is wrong with any other copy does not matter, so
 * nothing retries it. */
static int payload_at(const struct tc_volume *volume, const struct tc_payload_name *name) {
    int named = !strcmp(volume->uuid, name->volume);
    uint32_t crc;
    char path[320];
    struct stat st;
    int guard = tc_storage_guard(volume), result = -1, saved;
    if (guard < 0) return named ? -1 : 1;
    snprintf(path, sizeof(path), "%s/" TC_PAYLOAD_DIR "/smbd", volume->root);
    if (stat(path, &st)) { result = errno == ENOENT ? 1 : -1; goto out; }
    if (access(path, X_OK)) goto out;
    if (!S_ISREG(st.st_mode)) { errno = EACCES; goto out; }
    snprintf(path, sizeof(path), "%s/" TC_PAYLOAD_DIR "/private", volume->root);
    if (lstat(path, &st)) goto out;
    if (!S_ISDIR(st.st_mode)) { errno = ENOTDIR; goto out; }
    if (!named) {
        snprintf(path, sizeof(path), "%s/" TC_PAYLOAD_DIR "/smbd", volume->root);
        if (tc_file_crc32(path, &crc) || crc != name->smbd) goto out;
    }
    /* Only Samba's files make a payload: rsync is optional, and its own
     * staging reports a missing rsync without holding Samba. */
    result = 0;
out:
    saved = errno;
    if (!tc_storage_guard_valid(volume, guard)) { result = -1; errno = ESTALE; }
    else errno = saved; /* Lifetime-pipe polling can set EAGAIN on success. */
    close(guard);
    return result < 0 && !named ? 1 : result;
}

/* The longest and shortest timers atactl accepts; it refuses others. */
#define ATA_TIMER_MAX 19800
#define ATA_TIMER_MIN 5

/* atactl's setidle and setstandby set the same timer, but setstandby also stops
 * the disk at once, just before smbd is copied from it. */
static void tune_disk(const struct tc_volume *volume, const struct tc_runtime_config *config) {
    char timer[24];
    unsigned seconds = config->ata_idle;
    /* The internal SATA disk is wdN behind an AHCI controller and sdN behind
     * the Marvell one of some NetBSD 4 models, whose driver attaches it as
     * SCSI. A USB disk is sdN too: builtin tells them apart. Let atactl
     * resolve the bare name to the raw disk: /dev/wdN selects the block
     * device, which cannot be opened while its HFS volume is mounted. */
    char *argv[] = {TC_ATACTL_PATH, (char *)volume->disk, "setidle", timer, NULL};
    if (!volume->builtin || (strncmp(volume->disk, "wd", 2) && strncmp(volume->disk, "sd", 2)) ||
        !isdigit((unsigned char)volume->disk[2]))
        return;
    if (seconds > ATA_TIMER_MAX) seconds = ATA_TIMER_MAX;
    if (seconds && seconds < ATA_TIMER_MIN) seconds = ATA_TIMER_MIN;
    snprintf(timer, sizeof(timer), "%u", seconds);
    (void)tc_command_run(argv, 20); /* logs a failure; the share works without the timer */
}

static void storage_error(const struct tc_volume *volume, const char *stage) {
    fprintf(stderr, "storage: retry uuid=%s root=%s stage=%s error=%s\n",
            volume->uuid, volume->root, stage, strerror(errno ? errno : EIO));
}

int tc_storage_prepare(struct tc_storage_snapshot *snapshot, const struct tc_inventory *inventory,
                       const struct tc_storage_snapshot *previous, const struct tc_runtime_config *config,
                       int tune_ata, uint32_t requested) {
    size_t i, j;
    int full = requested == UINT32_MAX, found;
    uint32_t payload;
    memset(snapshot, 0, sizeof(*snapshot));
    snapshot->inventory = *inventory;
    snapshot->payload_index = -1;
    snapshot->name = config->payload;
    payload = payload_volumes(inventory, &snapshot->name);
    for (i = 0; i < inventory->count; i++) {
        const struct tc_volume *volume = &inventory->volumes[i];
        uint32_t bit = 1u << i;
        int old = previous_index(previous, volume), writable, mounted, guard;
        int active = old >= 0 && (previous->available & (1u << old));
        if (!full && old >= 0) {
#define COPY_OUTCOME(field) if (previous->field & (1u << old)) snapshot->field |= bit
            COPY_OUTCOME(available); COPY_OUTCOME(mounted); COPY_OUTCOME(readonly);
            COPY_OUTCOME(retry_prepare); COPY_OUTCOME(retry_payload);
#undef COPY_OUTCOME
            if (!(requested & (1u << old))) {
                if (previous->payload_index == old) snapshot->payload_index = (int)i;
                continue;
            }
        }
        if (tc_worker_cancelled()) return -1;
        mounted = tc_volume_mounted(volume, &writable);
        if (mounted < 0) return -1;
        snapshot->mounted &= ~bit; snapshot->readonly &= ~bit;
        snapshot->retry_payload &= ~bit;
        if (mounted) snapshot->mounted |= bit;
        if (mounted && !writable) {
            snapshot->readonly |= bit;
            snapshot->available &= ~bit; snapshot->retry_prepare &= ~bit;
            continue;
        }
        if (full || !active || !mounted || (snapshot->retry_prepare & bit)) {
            snapshot->available &= ~bit;
            snapshot->retry_prepare |= bit;
            if ((mounted != 1 || volume->users == 0 || !active) && activate(volume, config)) {
                storage_error(volume, "activate"); continue;
            }
            snapshot->mounted |= bit;
            guard = tc_storage_guard(volume);
            if (guard < 0) { storage_error(volume, "root guard"); continue; }
            int ready = !prepare_share(volume, config->internal_root, guard) && tc_storage_guard_valid(volume, guard);
            close(guard);
            if (!ready) { storage_error(volume, "share preparation"); continue; }
            snapshot->available |= bit;
            snapshot->retry_prepare &= ~bit;
            if (tune_ata || !active) {
                for (j = 0; j < i; j++)
                    if ((snapshot->available & (1u << j)) && !strcmp(inventory->volumes[j].disk, volume->disk)) break;
                if (j == i) tune_disk(volume, config);
            }
        }
        if (!(payload & bit) || snapshot->payload_index >= 0) continue;
        found = payload_at(volume, &snapshot->name);
        if (!found)
            snapshot->payload_index = (int)i;
        else if (found < 0) {
            snapshot->retry_payload |= bit;
            storage_error(volume, "payload inspection");
        }
    }
    if (tc_shares_build(&snapshot->shares, inventory, snapshot->available, config->internal_root,
                        config->advertise_afp)) return -1;
    if (snapshot->payload_index >= 0)
        snprintf(snapshot->payload, sizeof(snapshot->payload), "%s/" TC_PAYLOAD_DIR,
                 inventory->volumes[snapshot->payload_index].root);
    return tc_worker_cancelled() ? -1 : 0;
}
