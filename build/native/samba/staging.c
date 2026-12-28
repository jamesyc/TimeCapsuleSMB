#include "staging.h"
#include "../common/worker.h"
#include <sys/stat.h>
#include <dirent.h>

static int clear_directory(const char *path, unsigned depth) {
    DIR *dir;
    struct dirent *entry;
    struct stat st;
    int result = 0;
    if (lstat(path, &st))
        return errno == ENOENT ? 0 : -1;
    if (!S_ISDIR(st.st_mode) || depth > 8)
        return -1;
    dir = opendir(path);
    if (!dir)
        return -1;
    for (;;) {
        char child[1024];
        errno = 0;
        entry = readdir(dir);
        if (!entry) {
            if (errno)
                result = -1;
            break;
        }
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, ".."))
            continue;
        if (tc_worker_cancelled() ||
            snprintf(child, sizeof(child), "%s/%s", path, entry->d_name) >= (int)sizeof(child) ||
            lstat(child, &st)) {
            result = -1;
            break;
        }
        if (S_ISDIR(st.st_mode)) {
            if (clear_directory(child, depth + 1) || rmdir(child)) {
                result = -1;
                break;
            }
        } else if (unlink(child)) {
            result = -1;
            break;
        }
    }
    closedir(dir);
    return result;
}
/* Counted from the files rather than statvfs(): a NetBSD tmpfs's free count
 * also shrinks with free memory, and st_blocks is the space a file takes on
 * tmpfs and on NetBSD 4's MFS alike. A file gone between readdir() and lstat()
 * takes none. */
static long long directory_bytes(const char *path, unsigned depth) {
    DIR *dir = opendir(path);
    struct dirent *entry;
    struct stat st;
    long long total = 0;
    if (!dir)
        return -1;
    while ((entry = readdir(dir))) {
        char child[1024];
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, "..") ||
            snprintf(child, sizeof(child), "%s/%s", path, entry->d_name) >= (int)sizeof(child) || lstat(child, &st))
            continue;
        total += (long long)st.st_blocks * 512;
        if (S_ISDIR(st.st_mode) && depth == 0) {
            long long inner = directory_bytes(child, 1);
            if (inner > 0)
                total += inner;
        }
    }
    closedir(dir);
    return total;
}
long long tc_samba_locks_bytes(void) {
    return directory_bytes(TC_LOCKS_ROOT, 0);
}
int tc_samba_clear_locks(void) {
    if (clear_directory(TC_LOCKS_ROOT, 0))
        return -1;
    if (unlink(TC_RAM_ROOT "/var/smbd.pid") && errno != ENOENT)
        return -1;
    return 0;
}

int tc_samba_settings_read(struct tc_samba_settings *settings, const char *hostname) {
    memset(settings, 0, sizeof(*settings));
    if (tc_runtime_config_load(&settings->config)) {
        fputs("settings: invalid or unavailable runtime configuration\n", stderr);
        return -1;
    }
    if (tc_samba_identity_read(&settings->identity, hostname)) {
        fputs("settings: device identity unavailable\n", stderr);
        return -1;
    }
    if (device_nt_hash(settings->nt_hash)) {
        fputs("settings: device authentication unavailable\n", stderr);
        return -1;
    }
    return 0;
}

static FILE *prepare_file(const char *path) {
    char next[512];
    int fd;
    snprintf(next, sizeof(next), "%s.next", path);
    if (unlink(next) && errno != ENOENT) {
        fprintf(stderr, "prepare configuration failed: %s: %s\n", next, strerror(errno));
        return NULL;
    }
    fd = open(next, O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0) {
        fprintf(stderr, "create configuration failed: %s: %s\n", next, strerror(errno));
        return NULL;
    }
    FILE *file = fdopen(fd, "w");
    if (!file)
        close(fd);
    return file;
}
static int finish(FILE *file) {
    int failed = ferror(file) || fflush(file) || fsync(fileno(file));
    if (fclose(file))
        failed = 1;
    return failed ? -1 : 0;
}
/* smbd dumps core in cores/smbd beside its log (source3/lib/dumpcore.c). The
 * log is in RAM, which cannot hold a core, so the name there leads to the
 * payload's folder. With that disk gone smbd finds no folder and writes none. */
static int link_cores(const char *directory) {
    static const char link[] = TC_RAM_ROOT "/var/cores/smbd", next[] = TC_RAM_ROOT "/var/cores/smbd.next";
    if ((unlink(next) && errno != ENOENT) || symlink(directory, next) || rename(next, link)) {
        fprintf(stderr, "link core folder failed: %s: %s\n", link, strerror(errno));
        (void)unlink(next);
        return -1;
    }
    return 0;
}
/* rsync's modules are the SMB shares, each under the share's name serving the
 * share's folder (tc_shares_build), so rsync://host/ lists what Finder shows.
 * Anyone on the network writes to every module as root, so each module keeps
 * clients inside its folder and away from what the manager runs as root.
 *
 * Every module sets "use chroot = yes". Without a chroot, rsync's daemon guards
 * against symlink races with openat()-family calls that Apple's kernels do not
 * have, and rsync patch 0001 leaves those out: nothing would replace the chroot.
 * Left unset, rsync silently drops the chroot when a test chroot fails; set, a
 * failure refuses the connection.
 *
 * A folder below its volume's root (an internal disk's ShareRoot) is chrooted
 * at that folder. Nothing of ours is inside, ".." cannot leave it, and
 * uploaded symlinks are stored as they are.
 *
 * A whole volume holds a payload folder at its top: its own TC_PAYLOAD_DIR,
 * or one a client could plant there, since the runtime takes the payload from
 * any volume (runtime.c). Its module:
 * - is chrooted one level up ("/Volumes/./dk2"). With the module's path inside
 *   the chroot not "/", rsync removes ".." from the paths clients name and
 *   roots absolute option paths at the module (rsyncd.conf(5), "use chroot");
 *   with "/", "a/../.samba4/smbd" reaches the payload.
 * - munges symlinks, which rsync follows inside the chroot: an uploaded link
 *   is stored as "/rsyncd-munged/...", and the chroot's /rsyncd-munged is
 *   outside the module, where no client can create it.
 * - excludes the payload folder by rules that match at any depth: rsync checks
 *   --link-dest, --copy-dest, --compare-dest, --fuzzy, --partial-dir and
 *   --delay-updates paths as text relative to the destination, so a rule
 *   anchored at the module's top misses "../.samba4". Each rule matches a path
 *   component; its twin ending in a slash and three stars, what is below it.
 *   The rules cover every name HFS opens as TC_PAYLOAD_DIR, while rsync
 *   compares bytes (payload_rule).
 *
 * The rules still follow a symlink that is already on the disk: rsync
 * munges only the links it receives. rsync is for a network the user trusts
 * (DETAIL.md). */

/* What HFS+ skips anywhere in a name, as UTF-8 byte patterns: U+200C-U+200F
 * and U+202A-U+202E, U+206A-U+206F, and U+FEFF. Both device kernels open
 * ".sam<U+200C>ba4" as ".samba4". */
static const char *const hfs_ignored[] = {"\xe2\x80[\x8c-\x8f\xaa-\xae]", "\xe2\x81[\xaa-\xaf]", "\xef\xbb\xbf"};

static int append(char *out, size_t size, size_t *used, const char *text) {
    size_t length = strlen(text);
    if (*used + length >= size)
        return -1;
    memcpy(out + *used, text, length + 1);
    *used += length;
    return 0;
}
/* One rule for TC_PAYLOAD_DIR as HFS+ looks it up. HFS folds ASCII case, so
 * each letter matches either case. With ignored NULL the rule is the name
 * itself. Otherwise it requires that ignored character in gap (0 before the
 * first character, strlen(TC_PAYLOAD_DIR) after the last) and allows any
 * bytes in every gap, so with one rule per gap and per hfs_ignored entry the
 * set matches every spelling with skipped characters anywhere. An ordinary
 * name holding the same letters in order matches none: each such rule needs
 * one of those invisible characters. No rule holds "**", which in rsync
 * crosses slashes. */
static int payload_rule(char *out, size_t size, const char *ignored, size_t gap) {
    const char *c = TC_PAYLOAD_DIR;
    size_t used = 0, i;
    out[0] = '\0';
    for (i = 0;; c++, i++) {
        char token[5] = {*c, '\0'};
        if (ignored && (append(out, size, &used, "*") ||
                        (i == gap && (append(out, size, &used, ignored) || append(out, size, &used, "*")))))
            return -1;
        if (!*c)
            return 0;
        if (isalpha((unsigned char)*c))
            snprintf(token, sizeof(token), "[%c%c]", tolower((unsigned char)*c), toupper((unsigned char)*c));
        if (append(out, size, &used, token))
            return -1;
    }
}
static int write_payload_rules(FILE *output) {
    char rule[128];
    size_t k, gap;
    if (payload_rule(rule, sizeof(rule), NULL, 0) || fprintf(output, "exclude = %s %s/***", rule, rule) < 0)
        return -1;
    for (k = 0; k < sizeof(hfs_ignored) / sizeof(hfs_ignored[0]); k++)
        for (gap = 0; gap <= strlen(TC_PAYLOAD_DIR); gap++)
            if (payload_rule(rule, sizeof(rule), hfs_ignored[k], gap) ||
                fprintf(output, " %s %s/***", rule, rule) < 0)
                return -1;
    return fputc('\n', output) == EOF ? -1 : 0;
}

/* The longest module name: a share's section and a " (dkN-M)" suffix. */
#define RSYNC_MODULE_MAX (TC_SHARE_NAME_MAX + 32)
/* rsync's own test for two section names: its loadparm merges sections whose
 * names match ignoring ASCII case and whitespace (strwicmp, then the second
 * section's lines replace the first's), while a client must name a module
 * exactly. Two shares Samba keeps apart, "My Disk" and "MyDisk", would so
 * become one module serving the second disk under the first name. */
static int rsync_names_match(const char *a, const char *b) {
    for (;;) {
        while (isspace((unsigned char)*a))
            a++;
        while (isspace((unsigned char)*b))
            b++;
        if (!*a || !*b)
            return !*a && !*b;
        if (toupper((unsigned char)*a) != toupper((unsigned char)*b))
            return 0;
        a++;
        b++;
    }
}
static int rsync_name_taken(const char *name, char written[][RSYNC_MODULE_MAX], size_t count) {
    size_t i;
    for (i = 0; i < count; i++)
        if (rsync_names_match(name, written[i]))
            return 1;
    return 0;
}
/* The module name for share: the share's, as Samba's section has it, which is
 * what a Mac asks for. One that rsync would merge with a module written
 * before it takes the suffix shares.c gives a name Samba would merge, so
 * every share stays reachable; its SMB name does not change. */
static void rsync_module_name(char out[RSYNC_MODULE_MAX], const struct tc_share *share,
                              char written[][RSYNC_MODULE_MAX], size_t count) {
    char section[TC_SHARE_NAME_MAX];
    unsigned collision = 0;
    tc_share_section(section, share->name);
    snprintf(out, RSYNC_MODULE_MAX, "%s", section);
    while (rsync_name_taken(out, written, count)) {
        if (!collision)
            snprintf(out, RSYNC_MODULE_MAX, "%s (%s)", section, share->device);
        else
            snprintf(out, RSYNC_MODULE_MAX, "%s (%s-%u)", section, share->device, collision);
        collision++;
    }
    if (collision)
        fprintf(stderr, "stage: share %s is rsync module %s: rsync would merge it with another\n", section, out);
}
static int write_rsync_module(FILE *output, const struct tc_share *share, const char *name) {
    const char *leaf = strrchr(share->path, '/');
    if (!share->whole_volume)
        return fprintf(output, "\n[%s]\npath = %s\nuse chroot = yes\nmunge symlinks = no\n", name, share->path) < 0
                   ? -1
                   : 0;
    if (share->path[0] != '/' || !leaf[1]) {
        fprintf(stderr, "stage: rsync cannot chroot above %s\n", share->path);
        return -1;
    }
    if (fprintf(output, "\n[%s]\npath = %.*s/./%s\nuse chroot = yes\nmunge symlinks = yes\n", name,
                (int)(leaf - share->path), share->path, leaf + 1) < 0)
        return -1;
    return write_payload_rules(output);
}
/* The payload's rsyncd.conf holds the daemon's global settings, which deploy
 * writes; any module section in it (an older deploy wrote one) is left out,
 * and the shares' modules follow. */
static int stage_rsync_config(const char *payload, const struct tc_share_set *shares) {
    static char modules[TC_MAX_VOLUMES][RSYNC_MODULE_MAX];
    char source[352], line[2048];
    int failed = 0, globals = 1;
    size_t i;
    FILE *input, *output;
    snprintf(source, sizeof(source), "%s/rsyncd.conf", payload);
    input = fopen(source, "r");
    if (!input) {
        fprintf(stderr, "stage: %s unreadable: %s\n", source, strerror(errno));
        return -1;
    }
    output = prepare_file(TC_RSYNC_CONF);
    if (!output) {
        fclose(input);
        return -1;
    }
    while (globals && fgets(line, sizeof(line), input)) {
        char *p = line;
        if (!strchr(line, '\n') && !feof(input)) {
            failed = 1;
            break;
        }
        while (isspace((unsigned char)*p))
            p++;
        if (*p == '[')
            globals = 0;
        else
            fputs(line, output);
    }
    if (ferror(input))
        failed = 1;
    fclose(input);
    for (i = 0; !failed && i < shares->count; i++) {
        rsync_module_name(modules[i], &shares->values[i], modules, i);
        if (write_rsync_module(output, &shares->values[i], modules[i]))
            failed = 1;
    }
    if (finish(output))
        failed = 1;
    /* Each failure names its cause: rsync is left out of the run for it. */
    if (failed)
        fprintf(stderr, "stage: %s could not be staged (a line too long, a module, or a read or write failed)\n",
                source);
    return failed ? -1 : 0;
}

/* Each program's files, published apart: Samba's three and rsync's one. */
static const char *const samba_files[] = {TC_SMBD_CONF, TC_RAM_ROOT "/private/smbpasswd",
                                          TC_RAM_ROOT "/private/username.map"};
static const char *const rsync_files[] = {TC_RSYNC_CONF};

static void discard(const char *const *files, size_t count) {
    size_t i;
    char path[512];
    for (i = 0; i < count; i++) {
        snprintf(path, sizeof(path), "%s.next", files[i]);
        unlink(path);
    }
}
static int publish(const char *const *files, size_t count) {
    size_t i;
    char path[512];
    for (i = 0; i < count; i++) {
        snprintf(path, sizeof(path), "%s.next", files[i]);
        if (rename(path, files[i])) {
            fprintf(stderr, "publish configuration failed: %s: %s\n", files[i], strerror(errno));
            return -1;
        }
    }
    return 0;
}
void tc_samba_discard(void) {
    discard(samba_files, sizeof(samba_files) / sizeof(samba_files[0]));
}
int tc_samba_publish(void) {
    return publish(samba_files, sizeof(samba_files) / sizeof(samba_files[0]));
}
void tc_rsync_discard(void) {
    discard(rsync_files, 1);
}
int tc_rsync_publish(void) {
    return publish(rsync_files, 1);
}

/* Sets result->crc32 to the CRC-32 the payload's checksums file records for
 * name. Deploy writes it with the binaries, one "NAME XXXXXXXX" line each, so
 * a payload carries the checksums of its own files. -1 without the file (a
 * payload from before checksums: nothing to check). Returns 0;
 * TC_COPY_DISK_DAMAGED when the disk cannot read the file or it has no valid
 * line for name, since that is damage too (logged unless the last run saw
 * it); or -1 for another failure to open it. */
static int payload_checksum(const char *payload, const char *name, const struct tc_stage_copy *how,
                            struct tc_stage_result *result) {
    char path[352], text[256], *line, *save = NULL;
    size_t length, n = strlen(name);
    int failed, unreadable = 0;
    FILE *file;
    result->crc32 = -1;
    snprintf(path, sizeof(path), "%s/checksums", payload);
    file = tc_test_eio("TC_TEST_EIO_OPEN", path) ? NULL : fopen(path, "r");
    if (!file && errno == ENOENT)
        return 0;
    if (!file && errno != EIO) {
        fprintf(stderr, "stage: %s unreadable: %s\n", path, strerror(errno));
        return -1;
    }
    if (!file)
        unreadable = errno;
    else {
        length = fread(text, 1, sizeof(text) - 1, file);
        if (ferror(file))
            unreadable = errno ? errno : EIO;
        failed = unreadable || fgetc(file) != EOF;
        fclose(file);
        text[length] = 0;
        for (line = failed ? NULL : strtok_r(text, "\n", &save); line; line = strtok_r(NULL, "\n", &save))
            if (!strncmp(line, name, n) && line[n] == ' ' && strlen(line + n + 1) == 8 &&
                strspn(line + n + 1, "0123456789abcdef") == 8) {
                result->crc32 = (long long)strtoul(line + n + 1, NULL, 16);
                return 0;
            }
    }
    /* A file the disk could not read (EIO) is the disk's damage, as an
     * unreadable binary is; one without the line is the payload's. */
    result->read = tc_read_damage(unreadable) ? TC_STAGE_UNREADABLE_CHECKSUMS : TC_STAGE_BAD_CHECKSUMS;
    if (how->seen != result->read) {
        if (unreadable)
            fprintf(stderr, "stage: %s unreadable: %s\n", path, strerror(unreadable));
        else
            fprintf(stderr, "stage: %s is damaged: no checksum for %s\n", path, name);
    }
    return TC_COPY_DISK_DAMAGED;
}

int tc_stage_disk_unreadable(long long read) {
    return read == TC_COPY_UNREADABLE || read == TC_COPY_STALLED || read == TC_STAGE_UNREADABLE_CHECKSUMS;
}

/* Which of the files a run needs the payload lacks: result->missing, a bit
 * for each in order (0 for none), returned. Each is logged unless the last
 * run found it missing too: it lasts until a reinstall. */
static int payload_missing(const char *const *paths, size_t count, const struct tc_stage_copy *how,
                           struct tc_stage_result *result) {
    struct stat st;
    size_t i;
    result->missing = 0;
    for (i = 0; i < count; i++) {
#ifdef TC_NATIVE_TEST
        /* Host tests take the payload's disk away once the run has looked
         * for the file TC_TEST_UNMOUNT_AT names. */
        const char *at = getenv("TC_TEST_UNMOUNT_AT"), *mounts = getenv("TC_TEST_MOUNTS");
        if (at && mounts && !strcmp(at, paths[i]))
            (void)truncate(mounts, 0);
#endif
        if (stat(paths[i], &st) && errno == ENOENT) {
            if (!(how->missing & 1 << i))
                fprintf(stderr, "stage: %s is missing\n", paths[i]);
            result->missing |= 1 << i;
        }
    }
    return result->missing;
}

/* A run's hold on the payload's volume: the guard says whether it is still
 * the disk the run started on (tc_storage_guard_valid). */
struct stage_run {
    const struct tc_volume *volume;
    int guard;
};
/* Starts a run: nothing found yet, and the payload's volume held. -1 when
 * there is no payload or it is not mounted. */
static int stage_open(struct stage_run *run, const struct tc_storage_snapshot *storage, struct tc_stage_result *result) {
    result->copy = result->missing = -1;
    result->crc32 = result->read = result->copy_ms = -1;
    if (storage->payload_index < 0 || (size_t)storage->payload_index >= storage->inventory.count)
        return -1;
    run->volume = &storage->inventory.volumes[storage->payload_index];
    run->guard = tc_storage_guard(run->volume);
    return run->guard < 0 ? -1 : 0;
}
/* Ends a run: one that got through still needs its disk to be the one it
 * started on. A failed run leaves none of its files, and the binary only
 * when it did not copy it. Whether the payload lacks a file, or what its
 * damage read, counts only from a disk that stayed: a disk going away reads
 * as both. */
static int stage_close(struct stage_run *run, int failed, const struct tc_stage_copy *how,
                       struct tc_stage_result *result, void (*discard)(void), const char *binary) {
    if (!tc_storage_guard_valid(run->volume, run->guard)) {
        failed = 1;
        result->missing = -1;
        if (result->copy == TC_COPY_DISK_DAMAGED) {
            result->copy = -1;
            result->read = -1;
        }
    }
    close(run->guard);
    if (failed) {
        discard();
        if (how->copy)
            unlink(binary);
    }
    return failed ? -1 : 0;
}

/* Copies a program's binary to RAM, checked against its payload's checksum.
 * After damage (how->probe), the disk copy is first checked where it is: one
 * that has not changed is neither copied into RAM again nor logged again. */
static int copy_binary(const char *payload, const char *name, const char *source, const char *destination,
                       const struct tc_stage_copy *how, struct tc_stage_result *result) {
    uint32_t crc = 0;
    int checked = payload_checksum(payload, name, how, result);
    if (checked)
        return result->copy = checked;
    if (how->probe) {
        if (tc_file_crc32(source, &crc)) {
            long long unread = tc_read_damage(errno);
            if (!unread) {
                fprintf(stderr, "copy open source failed: %s: %s\n", source, strerror(errno));
                return result->copy = -1;
            }
            result->read = unread;
            if (how->seen != unread)
                fprintf(stderr, "copy verify failed: %s: %s\n", source, strerror(errno));
            return result->copy = TC_COPY_DISK_DAMAGED;
        }
        if (result->crc32 >= 0 && crc != (uint32_t)result->crc32) {
            result->read = crc;
            if (how->seen != (long long)crc)
                fprintf(stderr, "copy verify failed: %s: CRC-32 read %08x, deployed %08x\n", source, (unsigned)crc,
                        (unsigned)result->crc32);
            return result->copy = TC_COPY_DISK_DAMAGED;
        }
    }
    result->copy = tc_copy_file(source, destination, 0755, result->crc32, &result->read, &result->copy_ms);
    /* Each copy's time: how far healthy disks are from the read budget. */
    if (!result->copy)
        fprintf(stderr, "stage: copied %s in %lld ms\n", name, result->copy_ms);
    return result->copy;
}

int tc_samba_stage(const struct tc_storage_snapshot *storage, const struct tc_samba_settings *settings,
                   const struct tc_stage_copy *how, struct tc_stage_result *result) {
    const struct tc_runtime_config *config = &settings->config;
    struct stage_run run;
    char path[512];
    int failed = 1;
    FILE *file;
    static const char *directories[] = {TC_RAM_ROOT, TC_RAM_ROOT "/sbin", TC_RAM_ROOT "/etc",
                                        TC_RAM_ROOT "/var", TC_RAM_ROOT "/private",
                                        TC_RAM_ROOT "/var/cores"};
    size_t i;
    if (stage_open(&run, storage, result))
        return -1;
    if (strlen(settings->nt_hash) != 32 || strspn(settings->nt_hash, "0123456789ABCDEF") != 32)
        goto out;
    for (i = 0; i < sizeof(directories) / sizeof(directories[0]); i++)
        if (tc_make_dir(directories[i], i >= 4 ? 0700 : 0755))
            goto out;
    snprintf(path, sizeof(path), "%s/logs", storage->payload);
    if (tc_make_dir(path, 0755))
        goto out;
    snprintf(path, sizeof(path), "%s/logs/cores", storage->payload);
    if (tc_make_dir(path, 0700))
        goto out;
    snprintf(path, sizeof(path), "%s/logs/cores/smbd", storage->payload);
    if (tc_make_dir(path, 0700) || link_cores(path))
        goto out;
    if (config->netbsd4) {
        snprintf(path, sizeof(path), "%s/cache", storage->payload);
        if (tc_make_dir(path, 0700))
            goto out;
    }
    /* A 15 MiB RAM disk cannot hold two smbd images. The manager must stop
     * the old generation before asking for replacement; there is no rollback
     * generation. A failed job is retried from the payload after cleanup. */
    if (how->copy) {
        const char *needed[] = {storage->smbd_source};
        if (payload_missing(needed, 1, how, result) ||
            copy_binary(storage->payload, "smbd", storage->smbd_source, TC_SMBD_BIN, how, result))
            goto out;
    }
    file = prepare_file(TC_SMBD_CONF);
    if (!file)
        goto out;
    int render_failed =
        tc_samba_render(file, config, &settings->identity, storage->payload, &storage->shares);
    if (finish(file) || render_failed)
        goto out;
    file = prepare_file(TC_RAM_ROOT "/private/smbpasswd");
    if (!file)
        goto out;
    fprintf(file, "root:0:XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX:%s:[U          ]:LCT-%08lX:\n", settings->nt_hash,
            (unsigned long)time(NULL));
    if (finish(file))
        goto out;
    file = prepare_file(TC_RAM_ROOT "/private/username.map");
    if (!file)
        goto out;
    fputs("!root = root\nroot = *\n", file);
    if (finish(file))
        goto out;
    failed = 0;
out:
    /* Only an image whose generation was already stopped may be removed. */
    return stage_close(&run, failed, how, result, tc_samba_discard, TC_SMBD_BIN);
}

int tc_rsync_stage(const struct tc_storage_snapshot *storage, const struct tc_stage_copy *how,
                   struct tc_stage_result *result) {
    struct stage_run run;
    char conf[352], source[352];
    int failed = 1;
    static const char *directories[] = {TC_RAM_ROOT, TC_RAM_ROOT "/sbin", TC_RAM_ROOT "/etc"};
    const char *needed[] = {conf, source};
    size_t i;
    if (stage_open(&run, storage, result))
        return -1;
    for (i = 0; i < sizeof(directories) / sizeof(directories[0]); i++)
        if (tc_make_dir(directories[i], 0755))
            goto out;
    /* What rsync needs from the payload, which only a reinstall puts back
     * (the binary only for a copy); then the small configuration, so a
     * payload that cannot give it costs no copy of the binary. */
    snprintf(conf, sizeof(conf), "%s/rsyncd.conf", storage->payload);
    snprintf(source, sizeof(source), "%s/rsync", storage->payload);
    if (payload_missing(needed, how->copy ? 2 : 1, how, result))
        goto out;
    if (stage_rsync_config(storage->payload, &storage->shares))
        goto out;
    if (how->copy && copy_binary(storage->payload, "rsync", source, TC_RSYNC_BIN, how, result))
        goto out;
    failed = 0;
out:
    return stage_close(&run, failed, how, result, tc_rsync_discard, TC_RSYNC_BIN);
}
