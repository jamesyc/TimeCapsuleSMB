#!/bin/sh
set -eu

PATH=/bin:/sbin:/usr/bin:/usr/sbin
RAM_ROOT=/mnt/Memory/samba4
LOCKS_ROOT=/mnt/Locks

[ "$#" -eq 0 ] || { echo 'boot.sh takes no arguments' >&2; exit 2; }

# Optional user hook. TimeCapsuleSMB never installs, changes or removes
# /mnt/Flash/rc.user, so additions survive deploy, update and uninstall.
# It runs in the background and cannot delay Samba.
if [ -x /mnt/Flash/rc.user ]; then
    /mnt/Flash/rc.user </dev/null >/dev/null 2>&1 &
fi

# Only one-time platform preparation belongs in shell. These operations must
# preserve an already running installation: the C manager takes its singleton
# lock and reconciles old process groups before clearing any Samba lock files.
mkdir -p "$RAM_ROOT/sbin" "$RAM_ROOT/etc" "$RAM_ROOT/var" "$RAM_ROOT/private" \
    "$RAM_ROOT/var/run/ncalrpc" "$RAM_ROOT/var/cores" || exit 1
chmod 755 "$RAM_ROOT" "$RAM_ROOT/sbin" "$RAM_ROOT/etc" "$RAM_ROOT/var" \
    "$RAM_ROOT/var/run" "$RAM_ROOT/var/run/ncalrpc" || exit 1
chmod 700 "$RAM_ROOT/private" "$RAM_ROOT/var/cores" || exit 1
exec >>"$RAM_ROOT/var/rc.local.log" 2>&1

# ACPd starts Apple daemons that would take over from ours or wake the disk,
# so boot.sh replaces each with a guard that exits at once. /sbin and
# /usr/libexec are on the RAM root, recreated at every boot. For a daemon the
# runtime still runs (diskd, wcifsnd), a hard link from /usr/libexec keeps the
# process named after it (the multi-call binary dispatches on argv[0]'s
# basename), and without that link /sbin keeps Apple's binary. A second
# argument of nolink skips the link for a daemon nothing runs. Renaming the
# guard into place never writes through the shared inode.
tc_guard() {
    { [ "${2-}" = nolink ] || ln -f /sbin/ACPd "/usr/libexec/$1"; } &&
        cat >"/sbin/.$1.$$" &&
        chmod 555 "/sbin/.$1.$$" &&
        mv -f "/sbin/.$1.$$" "/sbin/$1" &&
        return 0
    rm -f "/sbin/.$1.$$"
    echo "boot: $1 guard unavailable; ACPd may start Apple's $1"
}
# ACPd starts diskd at boot and whenever it applies a sharing setting. The
# manager already runs diskd on loopback. ACPd keeps one table of diskd.* RPC
# names: the second diskd fails to register, and when it exits ACPd deletes the
# names it tried, which are the manager diskd's. After a few starts
# diskd.useVolume is gone until reboot, so deploy and disk activation fail.
# The manager executes the native link directly. No start through this guard owns the handoff.
tc_guard diskd <<'EOF'
#!/bin/sh
# TimeCapsuleSMB diskd guard: see /mnt/Flash/boot.sh.
{ echo "$(/bin/date '+%Y-%m-%d %H:%M:%S') diskd guard: ignored ACPd start: $*" \
    >>/mnt/Memory/samba4/var/runtime.log; } 2>/dev/null
exit 0
EOF
# ACPd starts wcifsnd, without arguments, at boot (one to three times in the
# first minute) and on address changes, and carries on when it exits at once.
# A second wcifsnd takes UDP
# 137/138/922 from the one discovery owns, whose name registrations then fail
# until the manager stops the other. Discovery starts /usr/libexec/wcifsnd
# (/sbin/wcifsnd when that link is missing); every start of /sbin/wcifsnd is
# ACPd's.
tc_guard wcifsnd <<'EOF'
#!/bin/sh
# TimeCapsuleSMB wcifsnd guard: see /mnt/Flash/boot.sh.
{ echo "$(/bin/date '+%Y-%m-%d %H:%M:%S') wcifsnd guard: ignored ACPd start" \
    >>/mnt/Memory/samba4/var/runtime.log; } 2>/dev/null
exit 0
EOF
# Only 5th generation firmware has statsd. ACPd starts it once per boot when
# the ACP property sttE is on, and never restarts it. About once an hour
# statsd builds reports for Apple; one claims the internal volume and walks the
# whole share for Time Machine backups. It skips that walk only while Apple's
# disk power switch (the GPIO behind ACP dSpn) has the disk powered off. The
# ATA idle timer puts the drive in standby without that switch, so statsd
# would wake the disk each time. Nothing else on the device calls statsd: the
# statsd.inet.reachability and statsd.wifi.stats handlers in ACPd only feed it
# (build/native/README.md, F23).
if [ -e /sbin/statsd ]; then
    tc_guard statsd nolink <<'EOF'
#!/bin/sh
# TimeCapsuleSMB statsd guard: see /mnt/Flash/boot.sh.
{ echo "$(/bin/date '+%Y-%m-%d %H:%M:%S') statsd guard: ignored ACPd start" \
    >>/mnt/Memory/samba4/var/runtime.log; } 2>/dev/null
exit 0
EOF
    # A statsd that ACPd started before the guard would run until the next boot.
    /usr/bin/pkill -x statsd 2>/dev/null || :
fi

tc_prepare_locks() {
    mkdir -p "$LOCKS_ROOT" || return 1
    tc_mounts=$(/sbin/mount) || return 1
    while IFS= read -r tc_mount; do
        case "$tc_mount" in *" on $LOCKS_ROOT "*) return 0 ;; esac
    done <<MOUNTS
$tc_mounts
MOUNTS
    tc_release=$(/usr/bin/uname -r) || return 1
    case "$tc_release" in
        6.*|7.*)
            # Preserve the existing NetBSD 6 plain-directory fallback. Never
            # mount over lock files left by a still-running fallback instance.
            for tc_entry in "$LOCKS_ROOT"/* "$LOCKS_ROOT"/.[!.]* "$LOCKS_ROOT"/..?*; do
                if [ -e "$tc_entry" ] || [ -L "$tc_entry" ]; then return 0; fi
            done
            /sbin/mount_tmpfs -s 6m tmpfs "$LOCKS_ROOT" && return 0
            echo 'boot: Locks tmpfs unavailable; using existing directory'
            return 0
            ;;
        *)
            # NetBSD 4 has a tiny root RAM filesystem. Its separate mfs uses
            # 512-byte sectors, and its UFS keeps 7% for itself: 13312 sectors
            # (6.5 MiB) holds about 6 MiB of files, as NetBSD 6's tmpfs does.
            # rootfs fallback is unsafe.
            /sbin/mount_mfs -s 13312 swap "$LOCKS_ROOT" || return 1
            ;;
    esac
}

if ! tc_prepare_locks; then
    echo 'boot: Locks filesystem unavailable'
    exit 1
fi

# Keep Apple's buffer cache settings (vm.bufcache 15). A smaller cache leaves
# NetBSD's getnewbuf() fewer buffers to recycle, and it can then sleep forever
# in needbuf (kern/60584), which stalled Time Machine backups (PR 353).

mkdir -p /root || exit 1
for tc_prefix in /root/tc-netbsd7 /root/tc-netbsd4 /root/tc-netbsd4le /root/tc-netbsd4be; do
    # Already prepared prefixes can be in use by live Samba workers. Fresh
    # deployments remove obsolete software before boot; boot never unlinks it.
    if [ -e "$tc_prefix" ] || [ -L "$tc_prefix" ]; then continue; fi
    ln -s "$RAM_ROOT" "$tc_prefix" || exit 1
done

echo 'boot: starting native manager'
exec /mnt/Flash/service manager >>"$RAM_ROOT/var/runtime.log" 2>&1
