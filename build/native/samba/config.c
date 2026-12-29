#include "runtime.h"
#include "../common/config.h"
#include <sys/utsname.h>

static int boolean(const struct config_item *item, int fallback) {
    return item->present ? config_bool_value(item->value, -1) : fallback;
}
static unsigned number(const struct config_item *item, unsigned fallback, unsigned minimum,
                       unsigned maximum) {
    char *end;
    unsigned long n;
    if (!item->present || !*item->value || strspn(item->value, "0123456789") != strlen(item->value))
        return fallback;
    errno = 0;
    n = strtoul(item->value, &end, 10);
    return errno || *end || n < minimum || n > maximum ? fallback : (unsigned)n;
}
/* Eight lowercase hex digits, as deploy writes a CRC-32. */
static int crc32_value(const struct config_item *item, uint32_t *crc) {
    if (strlen(item->value) != 8 || strspn(item->value, "0123456789abcdef") != 8)
        return -1;
    *crc = (uint32_t)strtoul(item->value, NULL, 16);
    return 0;
}
/* A volume no disk has is as good as none, so the UUID's form is not checked. */
static void payload_name(struct tc_payload_name *name, const struct config_item *volume,
                         const struct config_item *smbd, const struct config_item *rsync,
                         const struct config_item *disk) {
    struct tc_payload_name read = {0};
    if (strlen(volume->value) < sizeof(read.volume) && !crc32_value(smbd, &read.smbd) &&
        !crc32_value(rsync, &read.rsync)) {
        strcpy(read.volume, volume->value);
        read.builtin = !strcmp(disk->value, "internal") ? 1 : !strcmp(disk->value, "usb") ? 0 : -1;
        *name = read;
    }
}

int tc_runtime_config_load(struct tc_runtime_config *config) {
    /* Native NBNS is automatic; stale NBNS_ENABLED values must not block startup. */
    struct config_item items[] = {{"TELEMETRY", "", 0},
                                  {"RSYNC_ENABLED", "", 0},
                                  {"INTERNAL_SHARE_USE_DISK_ROOT", "", 0},
                                  {"SMB_BROWSE_COMPATIBILITY", "", 0},
                                  {"ANY_PROTOCOL", "", 0},
                                  {"REQUIRE_SMB_ENCRYPTION", "", 0},
                                  {"DISABLE_SMB_ENCRYPTION", "", 0},
                                  {"FRUIT_METADATA_NETATALK", "", 0},
                                  {"VFS_AIO_FORK_ENABLED", "", 0},
                                  {"SMBD_DEBUG_LOGGING", "", 0},
                                  {"MDNS_DEBUG_LOGGING", "", 0},
                                  {"MDNS_ADVERTISE_AFP", "", 0},
                                  {"DISKD_USE_VOLUME_ATTEMPTS", "", 0},
                                  {"DISKD_USE_VOLUME_MOUNT_TIMEOUT_SECONDS", "", 0},
                                  {"DISKD_USE_VOLUME_MOUNT_POLL_SECONDS", "", 0},
                                  {"ATA_IDLE_SECONDS", "", 0},
                                  {"REQUIRE_SMB_SIGNING", "", 0},
                                  {"TC_PAYLOAD_VOLUME", "", 0},
                                  {"TC_SMBD_CRC32", "", 0},
                                  {"TC_RSYNC_CRC32", "", 0},
                                  {"TC_PAYLOAD_DISK", "", 0}};
    struct utsname system;
    memset(config, 0, sizeof(*config));
    if (config_read_snapshot(TC_FLASH_CONFIG_PATH, items, sizeof(items) / sizeof(items[0])))
        return -1;
    config->netbsd4 =
        uname(&system) == 0 && !strncmp(system.sysname, "NetBSD", 6) && system.release[0] == '4';
#ifdef TC_NATIVE_TEST
    /* TC_TEST_NETBSD4 makes the host stand in for a NetBSD 4 device. */
    if (getenv("TC_TEST_NETBSD4"))
        config->netbsd4 = 1;
#endif
    config->telemetry = boolean(&items[0], 1);
    config->rsync = boolean(&items[1], 0);
    config->internal_root = boolean(&items[2], 0);
    config->browse_compatibility = boolean(&items[3], 0);
    config->any_protocol = boolean(&items[4], 0);
    config->require_encryption = boolean(&items[5], 0);
    config->disable_encryption = boolean(&items[6], 0);
    config->netatalk = boolean(&items[7], 1);
    config->aio_fork = boolean(&items[8], 1);
    config->debug = boolean(&items[9], 0);
    config->discovery_debug = boolean(&items[10], 0);
    config->advertise_afp = boolean(&items[11], 0);
    config->mount_attempts = number(&items[12], 2, 1, 10);
    config->mount_timeout = number(&items[13], 31, 0, 3600);
    config->mount_poll = number(&items[14], 3, 1, 60);
    config->ata_idle = number(&items[15], 300, 0, 86400);
    config->require_signing = boolean(&items[16], 0);
    payload_name(&config->payload, &items[17], &items[18], &items[19], &items[20]);
    if (config->telemetry < 0 || config->rsync < 0 || config->internal_root < 0 ||
        config->browse_compatibility < 0 || config->any_protocol < 0 || config->require_signing < 0 ||
        config->require_encryption < 0 || config->disable_encryption < 0 || config->netatalk < 0 ||
        config->aio_fork < 0 || config->debug < 0 || config->discovery_debug < 0 || config->advertise_afp < 0 ||
        (config->require_encryption && config->disable_encryption))
        return -1;
    return 0;
}

int tc_samba_render(FILE *file, const struct tc_runtime_config *config,
                    const struct tc_samba_identity *identity, const char *payload,
                    const struct tc_share_set *shares) {
    size_t i;
    if (!file || !payload || !*payload || !identity->netbios[0] || !shares->count)
        return -1;
    fprintf(file,
            "[global]\n    netbios name = %s\n    workgroup = WORKGROUP\n"
            "    server string = %s\n"
            "    security = user\n    map to guest = Never\n    restrict anonymous = %d\n"
            "    guest account = nobody\n    ea support = yes\n"
            "    passdb backend = smbpasswd:" TC_RAM_ROOT "/private/smbpasswd\n"
            "    username map = " TC_RAM_ROOT "/private/username.map\n    dos charset = ASCII\n",
            identity->netbios, identity->server, config->browse_compatibility ? 0 : 2);
    if (config->require_encryption)
        fputs("    server smb encrypt = required\n    server min protocol = SMB3_00\n    server max protocol "
              "= SMB3\n",
              file);
    /* Samba's own minimum is SMB 2.0.2 since 4.11, so any protocol must name
     * NT1 to offer SMB1, as Apple's firmware does. Many SMB1-only clients
     * (Windows XP's default, old scanners and media players) log in only with
     * NTLMv1, which Samba refuses by default. SMB1 Unix extensions stay off:
     * they would let a Linux client make POSIX links and change owners and
     * modes past fruit and the native link handling. */
    else if (config->any_protocol)
        fputs("    server min protocol = NT1\n    ntlm auth = ntlmv1-permitted\n"
              "    smb1 unix extensions = no\n",
              file);
    else
        fputs("    min protocol = SMB2\n    max protocol = SMB3\n", file);
    /* Samba signs an SMB2/3 session whenever the client asks, and its
     * standalone default already leaves signing up to the client;
     * "disabled" changes nothing for SMB2/3. Only "mandatory" has an effect:
     * it makes every client sign, SMB1 ones included. */
    if (config->require_signing)
        fputs("    server signing = mandatory\n", file);
    /* The default (if_required) offers encryption and lets the client choose
     * it; "off" stops offering it, so a client that insists cannot connect. */
    if (config->disable_encryption)
        fputs("    server smb encrypt = off\n", file);
    fprintf(file,
            "    server multi channel support = no\n    load printers = no\n    disable spoolss = yes\n"
            "    dfree command = /mnt/Flash/dfree.sh\n    pid directory = " TC_RAM_ROOT "/var\n"
            "    lock directory = " TC_LOCKS_ROOT "\n    state directory = " TC_RAM_ROOT "/var\n"
            "    cache directory = %s%s\n    private dir = " TC_RAM_ROOT "/private\n"
            "    dbwrap_tdb_max_dead:* = 0\n",
            config->netbsd4 ? payload : TC_RAM_ROOT, config->netbsd4 ? "/cache" : "/var");
    /* smbd writes its log from the loop that answers clients, and opens it
     * again before it answers a new connection and each login. On the data
     * disk a stall held those replies back until the Mac gave up on the mount,
     * so the log is in RAM, where a restart of the device loses it. log.smbd
     * and log.smbd.old take up to about 256 KiB there, and as much again can
     * stay in use after they are replaced: smbd's parent, notifyd and cleanupd
     * look for a new log only once every 100 messages of their own.
     *
     * A debug log is too large for RAM and stays on the disk, with that risk.
     * It rotates at about 2 GiB, so the two files take about 4 GiB. 2097151
     * KiB is the most Samba's 32-bit "max log size" * 1024 holds
     * (lib/util/debug.c). */
    if (config->debug)
        fprintf(file, "    log file = %s/logs/log.smbd\n    max log size = 2097151\n    log level = 10\n",
                payload);
    else
        fputs("    log file = " TC_RAM_ROOT "/var/log.smbd\n    max log size = 128\n", file);
    fputs("    smb ports = 445\n", file);
    fputs("    socket options = TCP_NODELAY", file);
    /* NetBSD 6 autosizes sends; an explicit SO_SNDBUF would disable it. */
    if (config->netbsd4)
        fprintf(file, " SO_SNDBUF=%u", TC_SMBD_SNDBUF_FIXED_NETBSD4);
    fprintf(file, " SO_RCVBUF=%u\n", TC_SMBD_RCVBUF(config->netbsd4));
    /* Order each list by its cost on these CPUs. No lane's nettle has
     * assembly for GHASH, so GCM is the slowest encryption, and SHA-256 runs
     * faster than AES on both. Device smbd CPU seconds per 128 MiB signed
     * read: NetBSD 6 HMAC-SHA256 9.4, AES-CMAC 12.0; NetBSD 4 with nettle's C
     * AES (what the big-endian lane runs) 10.3, 20.0, and with the
     * little-endian lane's ARMv5 AES 10.2, 12.3. Encrypted: NetBSD 6
     * AES-128-CCM 20.9, AES-256-CCM 25.4, AES-128-GCM 45.6, AES-256-GCM 46.7;
     * NetBSD 4 with C AES 37.2, 47.5, 62.8, 68.1, and with ARMv5 AES 23.1 and
     * 28.6 for the two CCMs. Samba picks its first algorithm that the client
     * offers. A Mac offers only AES-128-CMAC and AES-128-GMAC for SMB 3.1.1
     * signing, and Samba has no GMAC signing (CVE-2026-126983), so a Mac signs
     * with AES-128-CMAC; HMAC-SHA256 serves clients that offer it. */
    fputs("    server smb3 signing algorithms = HMAC-SHA256 AES-128-CMAC\n"
          "    server smb3 encryption algorithms = AES-128-CCM AES-256-CCM AES-128-GCM AES-256-GCM\n",
          file);
    /* aio_fork's helper buffers cover Samba's default 8 MiB SMB2 reads and
     * writes (patch 0031), so the SMB2 sizes stay at their defaults. */
    if (config->aio_fork)
        fputs("    aio read size = 1\n    aio write size = 1\n", file);
    else
        fputs("    aio read size = 0\n    aio write size = 0\n", file);
    /* Eight active backup clients need connection slots for replacements while
     * their old smbds drain during durable reconnect. This counts connection
     * children, not Macs or aio_fork helpers. */
    fprintf(file,
            "    deadtime = 720\n    max open files = 512\n    max smbd processes = 12\n"
            "    smb3 directory leases = no\n    reset on zero vc = yes\n    fruit:aapl = yes\n"
            "    fruit:model = %s\n    fruit:nfs_aces = no\n"
            "    fruit:veto_appledouble = yes\n    fruit:wipe_intentionally_left_blank_rfork = yes\n"
            "    fruit:delete_empty_adfiles = yes\n",
            identity->model);
    /* Active share definitions can survive a Samba worker's reload. Global
     * mappings are refreshed, so an old tree can detect a removed/replaced
     * Apple volume or changed export root even without real open descriptors.
     * This opaque identity uses the configured path, not a resolved vnode. */
    for (i = 0; i < shares->count; i++)
        fprintf(file, "    tc:volume %s = %s|%s\n", shares->values[i].device,
                shares->values[i].uuid, shares->values[i].path);
    /* tc:native symlinks (Samba patches 0045, 0058-0060): AFP and SSH store real POSIX
     * symlinks on these disks. Present them to SMB clients as symlink reparse
     * points and turn an XSym file or reparse placeholder a client just
     * created into a native link. The conversion moves the original aside as
     * .tc-xsym.<ino>.<pid> for a moment; veto that name so no client lists it,
     * even if a crash leaves one behind, and let folder deletion remove it. */
    for (i = 0; i < shares->count; i++) {
        const struct tc_share *share = &shares->values[i];
        char section[TC_SHARE_NAME_MAX];
        tc_share_section(section, share->name);
        fprintf(file,
                "\n[%s]\n    path = %s\n    browseable = yes\n    read only = no\n"
                "    guest ok = no\n    valid users = root\n    veto files = /.samba4/.tc-xsym.*/\n"
                "    delete veto files = yes\n"
                "    vfs objects = catia fruit streams_xattr acl_xattr xattr_tdb%s\n",
                section, share->path, config->aio_fork ? " aio_fork" : "");
        /* Each helper holds up to an 8 MiB buffer. One Mac used at most two
         * helpers in benchmarks on both device families, and more were no
         * faster; two bound the memory to 16 MiB per client per mounted share. */
        if (config->aio_fork)
            fputs("    aio_fork:max_children = 2\n", file);
        /* Samba's default, "mangled names = illegal", lists DOS device names
         * (AUX, CON, NUL, PRN, COM1-4 and LPT1-4, alone or with an extension)
         * under 8.3 aliases such as AHY9U3~9, and a search for the real name
         * then finds nothing. macOS looks up each path component with such a
         * search, so a Mac could create a folder named Aux but not open it
         * (issue 347). Apple's firmware has no device-name list, and
         * fruit:encoding already maps the characters NTFS forbids, so list every
         * name as stored. It also maps the last dot or space of a name, which a
         * Mac sends as U+F029 or U+F028; patch 0086 finds a file stored under
         * either spelling, and 0088 renames it to the real one when it is saved. */
        fprintf(file,
                "    acl_xattr:ignore system acls = yes\n    smbd max xattr size = 3802\n"
                "    streams_xattr:max xattrs per stream = 35\n    fruit:resource = file\n"
                "    fruit:metadata = %s\n    fruit:encoding = native\n    mangled names = no\n"
                "    fruit:time machine = yes\n    tc:native symlinks = yes\n"
                "    xattr_tdb:file = %s/private/xattr.tdb\n"
                "    tc:volume uuid = %s\n"
                "    tc:volume device = %s\n"
                "    force user = root\n    force group = wheel\n    create mask = 0666\n"
                "    directory mask = 0777\n    force create mode = 0666\n    force directory mode = 0777\n",
                config->netatalk ? "netatalk" : "stream", payload, share->uuid, share->device);
    }
    return ferror(file) ? -1 : 0;
}
