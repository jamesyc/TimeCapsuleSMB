# TimeCapsuleSMB detail reference

This file covers what runs on the Time Capsule, what each setting and command does, and what to do when Apple's firmware fails. [README.md](README.md) has the quick start. Firmware internals for maintainers are in [build/native/README.md](build/native/README.md#firmware-facts).

## What works today

TimeCapsuleSMB works end to end on the AirPort Time Capsule:
- static Samba 4.25.4, built from NetBSD 7 sources for NetBSD 6-era AirPort storage devices and from NetBSD 4 sources for older ones
- one static `service` image with manager, discovery, telemetry, and diagnostic roles
- startup from `/mnt/Flash/rc.local` at boot
- a native manager for `smbd`, discovery, telemetry, and optional rsync
- SMB on port `445`
- Finder info, extended attributes and resource forks stored natively on HFS, where Apple's AFP server sees them too
- a deploy-time migrator for legacy `xattr.tdb` records and `._` AppleDouble files
- Bonjour records for `_smb._tcp`, `_adisk._tcp`, and `_afpovertcp._tcp` when AFP advertising is on; Apple's `_device-info._tcp`, `_airport._tcp` and USB printer records are left alone
- SMB logins with the AirPort device password (`/usr/bin/acp -q syPW`); the docs use the username `admin`
- no guest access
- device compatibility detection during deploy
- `tcapsule activate` to start the runtime by hand on NetBSD 4
- `tcapsule fsck` for disk repair
- `tcapsule wipe-internal-disk` to format the internal disk, including disks AirPort Utility's Erase Disk cannot format
- `tcapsule uninstall` to remove the managed files; `tcapsule flash --restore` restores a patched firmware bank

Tested so far:
- NetBSD 6 works end to end and starts on its own after a reboot.
- 1st-generation NetBSD 4 hardware without the firmware boot-hook patch works, with `tcapsule activate` after each reboot.
- Other NetBSD 4 generations without the patch may start on their own if their firmware runs `/mnt/Flash/rc.local` early in boot. This is not confirmed.

What clients see:
- `_smb._tcp`, and `_adisk._tcp` for Time Machine
- `_airport._tcp` for AirPort Utility, published by Apple's ACPd and never touched by us
- NBNS name answers from Apple's `wcifsnd` when the network allows it
- a Bonjour name managed by Apple's mDNSResponder, which also handles conflict renames; the Samba server string comes from the AirPort name (`syNm`)
- a Samba NetBIOS name from `/bin/hostname`, falling back to `syNm`
- one share per Apple `MaSt` volume, at `smb://<advertised-host>.local/<share name>`, with names cleaned up and made unique
  - the share takes the name as macOS sends it, with accents combined by Apple's Unicode 3.2 table, while `_adisk._tcp` keeps the disk's HFS spelling, as Apple's `diskd` does
  - a name Samba keeps for itself (`global`, `globals`, `homes`, `printers`, `IPC$`), or one that matches another share under Samba's case rules, gets ` (dkN)` added; a `%` before a letter Samba expands in share names becomes `_`

Logins:
- any SMB username works with the AirPort device password; the docs use `admin`
- at boot, the runtime writes a `root` Samba account hash to RAM and maps every incoming username to Unix `root`
- files are accessed as `root`, because non-root identities failed to switch privileges on this firmware
- a password changed in AirPort Utility takes effect at the next boot or activation

## Device profile

Target families:

- NetBSD 6.x `evbarm`: 5th-generation Time Capsules and AirPort storage devices of the same era
- NetBSD 4.x `evbarm`: older little-endian AirPort storage devices
- NetBSD 4.x `armeb`: older big-endian AirPort storage devices
- AirPort Extremes with USB storage use the same deploy and runtime, with less testing than Time Capsules

Every generation shares these limits:
- the root filesystem is tiny
- flash is tiny
- `/mnt/Memory` holds about `16 MiB`
- the runtime has to fit in RAM, and its lock and cache databases grow while clients are connected

Mount points:
- `/` on `/dev/md0a`
- `/mnt/Flash` on `/dev/flash2a`
- `/mnt/Memory` on `tmpfs`
- the internal HDD, usually `/dev/dk2` or `/dev/dk3`, mounted by Apple at `/Volumes/dk2` or `/Volumes/dk3`

Sizes measured on a device:
- `/`: about `15.5 MiB`, about `4.7 MiB` free
- `/mnt/Flash`: about `1 MiB`, about `933 KiB` free
- `/mnt/Memory`: `16 MiB`, with little left once Samba is staged
- `/Volumes/dk2`: the 2 TB data disk

Most design decisions in this repo follow from these limits.

Deploy picks the payload by NetBSD major version and ELF byte order. The reported architecture and AirPort model only narrow the device names it shows.
- little-endian NetBSD 6.x: `netbsd6_samba4`, for 5th-generation Time Capsules and AirPort devices of that era
- little-endian NetBSD 4.x: `netbsd4le_samba4`, for 3rd and 4th-generation Time Capsules and 3rd to 5th-generation AirPort Extremes
- big-endian NetBSD 4.x: `netbsd4be_samba4`, for 1st and 2nd-generation Time Capsules and AirPort Extremes
  - tested 1st-generation hardware without the firmware boot-hook patch needs `activate` after each reboot
  - other generations may start on their own if their firmware runs `/mnt/Flash/rc.local`; this is not confirmed

## Why the architecture looks like this

### Flash is too small

The flash filesystem cannot hold Samba.

### Root is too small

The root filesystem cannot hold it either.

### RAM is too small to keep anything

`/mnt/Memory` holds about `16 MiB`, and the staged Samba runtime takes most of it. Programs can run from it, but nothing there survives a reboot.

### The HDD is large but can disappear

The device can mount the internal HDD itself and read and write it freely. Apple may unmount or sleep the disk later, though, so `smbd` cannot run from `/Volumes/dk2`.

### Where everything lives

- on the HDD, kept across reboots:
  - `/Volumes/dkX/.samba4/smbd`
  - `/Volumes/dkX/.samba4/rsync`
  - `/Volumes/dkX/.samba4/rsyncd.conf`
  - `/Volumes/dkX/.samba4/private/`
  - `/Volumes/dkX/.samba4/private/xattr.tdb`
  - `/Volumes/dkX/.samba4/cache`
  - `/Volumes/dkX/.samba4/logs/`
- on flash, a small boot hook:
  - `/mnt/Flash/rc.local`
  - `/mnt/Flash/boot.sh`
  - `/mnt/Flash/dfree.sh`
  - `/mnt/Flash/service`
  - `/mnt/Flash/tcapsulesmb.conf`
- on the RAM disk, rebuilt at each boot:
  - `/mnt/Memory/samba4`
  - `/mnt/Locks`

The disk holds the files, programs run from RAM, and flash holds only the small files that must always be mounted.

Deploy writes four lines about the install into `/mnt/Flash/tcapsulesmb.conf`: the UUID of the volume it installed on (`TC_PAYLOAD_VOLUME`), whether that volume is on the internal disk or a USB disk (`TC_PAYLOAD_DISK`) and the CRC-32 of each binary (`TC_SMBD_CRC32`, `TC_RSYNC_CRC32`). The manager runs Samba from that volume. Apple's firmware computes a volume's UUID partly from the device name its disk got (such as `sd1`), so a USB disk that comes back under another name has a new one. When no volume has the saved UUID, the manager looks on the other volumes of the same kind of disk and uses one whose `smbd` matches the CRC-32. While it finds none Samba stays off, so a copy that another release left on a disk never runs. `doctor` uses `TC_PAYLOAD_DISK` to tell you to reconnect the USB disk when it is unplugged.

This matters when a disk comes back. Say the internal disk was missing, you installed on a USB disk, and the internal disk works again with its old copy of Samba. Samba keeps running from the USB disk. The next deploy moves it back to the internal disk.

Names:
- `.samba4` is the payload directory on the HDD, and its name is fixed
- the RAM runtime is always at `/mnt/Memory/samba4`
- share names are not configured; the runtime builds them from Apple's `MaSt` volume names

## Why Samba 4.8, then 4.25

Samba 4.8 was the first version that worked as a Time Machine target on this hardware. The current release ships Samba 4.25.4.

### Samba 3

Samba 3.x proved the device could serve files, and its binary was a small 6 MB. But directory listing failed on NetBSD 6, so `ls` did not work in the share. Samba 3.x was also the first version with SMB2, and that support was incomplete and buggy.

### Samba 4.0

I tried 4.0 because its SMB2 support should have been better than 3.x, but it had the same directory listing bug. It was much harder to compile than 3.x and much easier than 4.2-4.8. That made it a good stepping stone, because compiling 4.8 from scratch at first drove me crazy.

### Samba 4.2

Samba 4.2 built, but it crashed on the device with a `talloc` / `loadparm` use-after-free on the first client session.

The NetBSD 10 toolchain also produced directory API calls that the NetBSD 6 box did not support.

### Samba 4.3

Samba 4.3 ran as an authenticated network share without bugs, but it could not be a Time Machine target. It proved the architecture and deployment model; 4.8 was the first version whose shares worked with Time Machine.

### Samba 4.8

Samba 4.8 was the first stable target, with a working Time Machine stack through `vfs_fruit`.

### Samba 4.25

Samba 4.25.4 is the shipped version. It keeps the static-module build and uses the newer `samba4x` build lanes.

The shipped build includes:
- `catia`
- `fruit`
- `streams_xattr`
- `acl_xattr`
- `xattr_tdb`
- `aio_fork`, on by default, with at most two children per client connection and share; `TC_VFS_AIO_FORK_DISABLED=true` leaves it out
- `fruit:time machine = yes`

## NetBSD 6 build path

The Time Capsule runs NetBSD 6, so the first builds used NetBSD 6 sources. They failed: the NetBSD 6 tree cannot produce earmv4 output. I presume Apple used its own toolchain.

### NetBSD 10 build path

My VM ran NetBSD 10. Static NetBSD 10 binaries ran on the device and worked for Samba 3.x, but later tests showed that important directory APIs failed on the Time Capsule, so NetBSD 10 could not build a full Samba.

### NetBSD 7 build path

The first working build used:
- the NetBSD 7 source tree
- a static `earmv4` build
- Samba 4.8.x

It builds reproducibly, runs on the Time Capsule, serves files, and supports Time Machine through `vfs_fruit`.

The shipped Samba 4.25.4 uses the same NetBSD 7 / NetBSD 4 SDK split. The build scripts are under [build/](build); see [What the build pipeline produces](#what-the-build-pipeline-produces).

## Mac metadata on HFS

Finder info, tags, other Mac extended attributes, and resource forks are stored on the HFS disk the same way Apple's AFP server stores them, so a file's metadata is the same over SMB, AFP and SSH. The Samba module stack is:

```text
catia → fruit → streams_xattr → acl_xattr → xattr_tdb
```

On HFS, `fruit` maps `AFP_AfpInfo` to the native FinderInfo and `AFP_Resource` to the real resource fork (`file/..namedfork/rsrc`). `xattr_tdb` writes other streams as native HFS xattrs and never opens `xattr.tdb`. Apple's firmware stores at most 3,802 bytes in one HFS attribute, and a larger Apple xattr is refused. FAT32 volumes are not supported.

### Migrating older metadata

Releases before native storage kept Mac metadata in `.samba4/private/xattr.tdb` and in `._filename` AppleDouble files. Deploy migrates both. Boot and disk hotplug never do.

- Deploy stops every writer, Apple's `afpserver` included, and copies the metadata into native HFS storage. After it installs the new software, it verifies each value, removes the migrated `._` files and retires the old database.
- An interrupted deploy can be rerun: the old files are only read until their values are verified. When databases disagree about an attribute, the newest file wins.
- A disk that is not attached keeps its rows in the database. Attach it and deploy again to migrate them.
- Doctor lists a legacy database that is still there, as information: some of its metadata is not migrated yet.
- `xattr.tdb.migration-progress.json`, beside the database, lists the finished volumes so later deploys skip them. If it is lost, the next deploy scans those volumes again.
- Rows for files that are gone from a fully scanned disk are kept: the database is renamed `xattr.tdb.orphaned.N`. Only Uninstall and Wipe Internal Disk delete these files.
- The migration keeps 21 bytes per database row in the device's memory. If the device cannot spare that much for all databases together (its free memory, less an eighth of its RAM), deploy sets the oldest one aside and tries again with the rest. Setting aside renames a database to `xattr.tdb.orphaned.N`, so later deploys do not read it.
- If the migration crashes while it reads a database, or finds a damaged record in one, deploy sets that one and all older ones aside and goes on with the newer ones. It sets all of them aside when it cannot tell which one failed, cannot open one, or fails during cleanup. Deploy finishes the install either way and names the databases it set aside. Metadata that only they held and that was not copied yet is not visible over SMB. During cleanup that is only metadata for disks that are not attached.
- After a crash or a damaged database, deploy first looks for disk errors in the kernel log. If the disk has any, the install stops and says the disk is probably failing.
- To try a renamed database again, rename it back to `xattr.tdb` and deploy. The migration takes the database's values as the right ones, so tags and other metadata changed over SMB since then go back to the old values.
- A value too large for HFS stays where it was, in a set-aside database or in its `._` file, which Samba hides. macOS sandbox containers carry such values (8-41 KB `com.apple.data-container-personality`). Deploy lists them when it finishes.
- The logs are `.samba4/logs/xattr-migration-copy.log` and `xattr-migration-cleanup.log`. A damaged `._` file stays as it is, and deploy lists it.

## How we use Apple's mDNSResponder

The device's own `mDNSResponder` is the only mDNS responder on the device, and TimeCapsuleSMB never kills it: ACPd does not restart it, so only a reboot would bring it back. Our `service discovery` role registers our records through the daemon's `dns_sd` socket.

Apple's `diskd` registers `_smb._tcp`, `_adisk._tcp` and `_afpovertcp._tcp` for Apple's own file servers, which would send Finder to Apple's SMB and AFP. `diskd` also provides the disk list (`acp -q MaSt`) and mounts volumes (`diskd.useVolume`), so it has to keep running. The manager starts it as `/usr/libexec/diskd -i lo0 -d local.`, which keeps both of those working and limits its registrations to loopback.

`boot.sh` replaces `/sbin/diskd` with a guard that ignores every start through that path. The manager uses the native hard link directly. A second diskd started by ACPd would break the first one's RPC names until the next reboot. `/sbin/wcifsnd` gets a guard too, so ACPd cannot take the NBNS ports from the `wcifsnd` that discovery runs. Uninstall leaves the guards in place until the next reboot brings back the stock daemons.

On 5th generation models `boot.sh` also guards `/sbin/statsd`, Apple's diagnostics reporter, and stops one that is already running. ACPd starts it once at boot, and only when the ACP setting `sttE` is on. About once an hour statsd walks the whole share looking for Time Machine backups. Apple's firmware skips that walk while it has the disk powered off, but the ATA idle timer (`TC_ATA_IDLE_SECONDS`) only puts the drive in standby, so each walk would wake the disk. Nothing else on the device uses statsd. Older models have no statsd.

| Process | Owner | Role |
| --- | --- | --- |
| `/sbin/mDNSResponder -d` | Apple (child of ACPd) | the only responder: host `A`/`AAAA` per interface, `_airport` (via ACPd), `_device-info`, printers (via `printd`), and everything we register. Never killed. |
| `ACPd` | Apple | registers `_airport._tcp` and follows the AirPort Utility WAN switches; serves `acp -q`/`acp rpc` |
| `/usr/libexec/diskd -i lo0 -d local.` | Apple binary, started by the manager | disk list (`MaSt`), `diskd.useVolume`, spin-down; its `_smb`/`_adisk`/`_afpovertcp` stay on loopback |
| `printd` | Apple | printer discovery and `_riousbprint`/`_pdl-datastream` registration |
| `wcifsfs` | Apple | Apple's SMB server, always stopped so Samba owns SMB |
| `/usr/libexec/wcifsnd` | Apple binary, child of `service discovery` | NBNS on UDP `137`/`138`; runs only while the network allows NBNS |
| `afpserver` | Apple | kept running whatever the AFP advertising setting |
| `service discovery` | ours, `/mnt/Flash/service` | registers Bonjour records through mDNSResponder and runs the `wcifsnd` child |

Who publishes what:

| Service | Source | Interfaces |
| --- | --- | --- |
| `_smb._tcp` (port 445, empty TXT) | ours | every link allowed file sharing |
| `_adisk._tcp,_airport` (port 9, `sys=waMA=…,adVF=0x1010` + one `dkN=adVF=…,adVN=…,adVU=…` per disk) | ours | same as `_smb` |
| `_afpovertcp._tcp` (port 548) | ours, only with `MDNS_ADVERTISE_AFP=1` | same as `_smb` |
| `_airport._tcp` | Apple (ACPd) | Apple's rules |
| `_device-info._tcp` (`model=TimeCapsule6,116` …) | Apple | Apple's |
| host `A`/`AAAA` | Apple | fe80 + every IPv4 incl. 169.254, no GUA |
| printers | Apple (printd) | Apple's |

The hostname is Apple's (`AirPort-Time-Capsule.local`, from `syDN`, else `syNm`, else `Base-Station-<MAC>`), and our records point at it.

### Where file sharing is visible

Discovery uses the rules Apple's own file servers used. The LAN gets SMB and ADisk, plus AFP when enabled. WAN and guest links get them only in NAT mode with "Share disks over WAN" turned on in AirPort Utility. The guest network never gets file sharing, and any other link gets nothing. At startup nothing is shared until those settings have been read; if a later read fails, the last good result stays. `service --print-link-plan` prints the current plan.

Samba listens on every IPv4 and IPv6 address, including scoped IPv6 link-local. Bonjour controls where `_smb` is visible, and Apple's firewall controls whether WAN and guest clients can reach it.

## Bonjour discovery boundaries

`timecapsulesmb.discovery.bonjour.discover_snapshot_merged_detailed()` returns one normalized record per service instance, so a device with three services gives three records. Each service type has its own job:
- `_airport._tcp.local.` identifies the Apple device, and configure lists devices from it alone
- `_smb._tcp.local.` identifies the Samba service, and doctor's Bonjour checks use it; doctor also reads `waMA` from the `_airport`/`_adisk` TXT to find the device's own host
- `_device-info._tcp.local.` can have the same name, hostname and IP as `_smb._tcp.local.`, and stays a separate raw record

Do not merge `_airport`, `_smb` and `_device-info` records inside `bonjour.discover_snapshot_merged_detailed()`. A merged record has one name and hostname with several meanings, and configure and doctor then print duplicate-looking or misleading lines. Callers filter the raw results by the service prefix they need: `_airport` for configure, `_smb` for doctor.

## Bonjour names

Apple's rules, read from the firmware:

- The device's Bonjour name is its AirPort name (`syNm`) when that fits in 63 bytes. A longer name gets a name Apple builds from the model and MAC. `_airport`, `_smb` and `_adisk` share that one name and are renamed together.
- When another device on the network already uses the name, Apple renames this one "Name (2)" and its host `Name-2`. Only ASCII letters ignore case: "Home" and "home" conflict, "Été" and "été" do not.
- An AirPort does not save that rename. At its next restart or network change it goes back to its original name, so two AirPorts with the same name can swap names, and Time Machine can reach the wrong one. A Mac does save its renames. Give each AirPort its own name in AirPort Utility.

Doctor warns when another device advertises this device's name. A renamed name that nobody else uses is reported for information only.

## Saved device identity

Each saved device is identified by its AirPort MAC address (`TC_AIRPORT_MAC`). Its name and address can change. Every command first checks that the device at the saved address (`TC_HOST`) has that MAC. If the device has moved, the command finds it by MAC over Bonjour and uses the new address for that run; the app offers to save it, and the CLI says to run `tcapsule configure`. A different AirPort at the saved address is refused (`device_identity_mismatch`), so a neighbor's AirPort with the same password is never reconfigured. Adding a device the app already has stops with `device_already_saved`, and the app continues with the saved profile.

## Registered mDNS records

- `boot.sh` prepares directories, installs the diskd, wcifsnd and statsd guards and the locks filesystem, then runs `service manager`, which starts Apple's loopback `diskd`
- the manager starts `/mnt/Flash/service discovery` with the Samba name and one ADisk row per share; discovery reads everything else from ACP, the interface table and the flash config
- discovery registers again when the network changes, and deregisters everything at shutdown so the daemon sends goodbye packets
- while the volume Samba was installed on is not connected or lacks the Samba files, none of our records are registered; Apple's `_airport` and `_device-info` stay up either way
- a name conflict or registration error is retried with backoff; we never start the daemon ourselves

## Boot flow

`rc.local` starts `boot.sh` in the background so Apple's startup can continue. `boot.sh` prepares RAM directories, the diskd, wcifsnd and statsd guards, and a 6 MiB locks filesystem (`/mnt/Locks`: tmpfs on NetBSD 6, MFS on NetBSD 4). It leaves Apple's kernel settings alone and then runs `/mnt/Flash/service manager`.

### The optional user hook

`/mnt/Flash/rc.user` is a program of your own. It can be any executable file. A script has to be written for `/bin/sh`: the devices have no bash. If the file exists and is executable, `boot.sh` starts it in the background at boot or when you run Activate, before the manager, and it runs alongside Samba. Its input and output go to `/dev/null`. TimeCapsuleSMB never installs, changes or removes the file, so it survives deploys and uninstalls.

The hook runs again on every Activate, not only at boot. If it leaves a background process running, that process is started again: stop the previous instance, or guard it with a pid file, or the number of instances grows with every activation.

`/mnt/Flash` keeps its files across reboots. `/etc`, `/sbin` and `/mnt/Memory` are in RAM and start fresh at every boot, so keep what the script needs on the flash. Changes it makes in RAM last until the next reboot. Apple's firmware can still wipe `/mnt/Flash`: it recreates the filesystem when it finds it damaged at boot. Keep a copy of the script on your Mac.

The flash is small: about 1 MiB, with roughly 500 KiB free once TimeCapsuleSMB is installed. Apple keeps the base station's settings there too, and Install / Update Samba stops if its own files no longer fit, so keep the script and anything it stores small. A file of a few MiB will not fit.

Never write a log to `/mnt/Flash`: every write wears out its flash cells. A log in `/` or `/mnt/Memory` is fine, since both are RAM disks, but keep it very small and never let it grow without a limit.

Many of Apple's daemons are hard links to one multi-call binary: `ACPd`, `afpserver`, `diskd`, `printd`, `iCloudd`, `hostapd`, etc. are all the same file. Writing into one of those paths changes every one of them. To replace one, write the new file in `/sbin` and rename it over the old path, as `boot.sh` does for its guards. Both names are in the same directory, so `mv` renames: the path gets a new inode and the other names keep Apple's binary.

```sh
printf '#!/bin/sh\nexit 0\n' > /sbin/.afpserver.$$ && chmod 555 /sbin/.afpserver.$$ && mv -f /sbin/.afpserver.$$ /sbin/afpserver
```

With that guard, every start of `/sbin/afpserver` exits at once until the next reboot. While it is in place AFP is off, Time Machine over AFP included. The guard does not stop an `afpserver` that is already running, so make it the first thing the script does: on the devices we checked, ACPd started `afpserver` about 15 seconds after `boot.sh`. If you turned on [Advertise AFP over Bonjour](#advertise-afp-over-bonjour), turn it off, or Macs see an AFP service that refuses connections. The manager never stops `afpserver` itself, whatever the AFP advertising setting.

### Native manager

The [manager](build/native/service/manager.c) handles everything that repeats:

- It watches for disk and network changes, and reads Apple's disk list (`MaSt`) and the mount table before using a volume.
- It mounts volumes through Apple's `diskd.useVolume`, keeps Apple's `mDNSResponder` and `afpserver` running, and runs `diskd` on loopback.
- It uses the payload on the volume that `TC_PAYLOAD_VOLUME` names, or the same `smbd` on a disk of that kind when no volume has that UUID (see [Where everything lives](#where-everything-lives)).
- It copies `smbd`, the login files and the Samba config into RAM, checks `smbd` against `TC_SMBD_CRC32`, and runs `smbd` as its child. A configuration change reloads Samba; a new `smbd` restarts it.
- It expects `smbd` to listen on TCP `445` for IPv4 and IPv6. One that gets only one of them keeps serving and stays advertised, and doctor says so. The manager restarts it to get the other: 2 minutes after it starts or loses a listener, then after longer waits up to an hour. While a client is connected, the restart waits until the client leaves, or 24 hours at most.
- It starts `service discovery` and `service telemetry --daemon` from the Flash image, and restarts any child that exits, with backoff.
- It stops Apple's SMB server (`wcifsfs`) and any `wcifsnd` that discovery did not start.
- It stops DHCPv6 clients (`dhclient`, which asks for an IPv6 address or DNS servers) that Apple's firmware has abandoned. On some networks the firmware can leave one behind, with the shell that started it, whenever the WAN port's link comes up. After a few dozen the process table is full, and then neither SSH nor `smbd` can take a new connection. The client in use and the IPv4 one keep running.
- It stops a DHCPv6 release (`dhclient -6 -r`) that never finishes. Apple's AirPort service runs one when an Ethernet port comes up, to give back an IPv6 address, and waits for it. If there is no address to give back, the release waits forever, and AirPort Utility and TimeCapsuleSMB get no answer from the AirPort service until the device restarts. The manager stops a release that has slept for 60 seconds. Commands that need the AirPort service, firmware backups included, wait for one too and stop it by the same rule, because an older manager does not and a deploy stops the manager while it works. They look for one at their start, before they ask for a restart, and again when the device has not started that restart after a minute. The firmware commands also look when the AirPort service leaves one of their checksum reads unanswered, so a release that begins during a write does not make a good write look unverified. Doctor waits up to 2 minutes, or 75 seconds more for a release that began late, and stops nothing. A dry run does not look. The AirPort service can stop answering for other reasons, which this does not fix.
- It stops Samba and rsync when no valid payload is left.

Internal shares point at `ShareRoot` unless the disk-root option is on; external shares point at the volume root.

A full lock directory makes `smbd` fail to open files and can stop a backup partway. When the files in `/mnt/Locks` reach 4 MiB, the manager logs it, restarts `smbd` with the directory emptied, and sends a `locks_reset` heartbeat. Clients reconnect as they would after a dropped connection.

The manager's process title shows what it found:
- `payload=missing`: the disk Samba was installed on is not connected, or the files are gone from it, as after an erase. Connect the disk again, or reinstall.
- `payload=damaged`: `smbd` on the disk does not match its CRC-32. Reinstall.
- `payload=unreadable`: the disk could not read it. The disk is failing.
- `unmounted=`: a disk has not mounted for 10 minutes. Restart the device, then run Disk Repair.
- `stuck=`: a process has been asleep in the kernel for 2 minutes or more.

Doctor reads these.

Logs:

- RAM: `var/rc.local.log`, `var/runtime.log`, `var/telemetry.log` and `var/rsync.log` under `/mnt/Memory/samba4`. Each keeps only its most recent lines.
- Discovery: `<payload>/logs/discovery.log`, or a RAM copy while no payload is available.
- Samba: `/mnt/Memory/samba4/var/log.smbd`, in RAM. `smbd` opens and writes its log before it answers a login, and a stalled disk would hold the answer back until the Mac gives up on the share. A restart of the device empties it. With debug logging on, the log is `<payload>/logs/log.smbd` instead.
- What `smbd` prints outside its log: `<payload>/logs/smbd-console.log`.

## Optional rsync daemon

Deploy always copies the rsync binary and its configuration to the payload (`/Volumes/dkX/.samba4/rsync` and `rsyncd.conf`). It runs only when turned on: Enable rsync in the app, or `tcapsule deploy --enable-rsync`, saved as `RSYNC_ENABLED=1` in `/mnt/Flash/tcapsulesmb.conf`. It is off by default.

When it is on, the manager copies rsync to RAM, checks it against `TC_RSYNC_CRC32`, and runs it as a daemon on TCP `873`, on IPv4 and IPv6. Each SMB share is also an rsync module with the same name and folder, so `rsync rsync://<device>/` lists the shares Finder shows: an internal disk's `ShareRoot`, or the whole disk with [Share internal disk root](#share-internal-disk-root) on, and each external disk's whole volume. rsync treats two names that differ only in letter case or spaces as one, so when two disks have such names (`My Disk` and `MyDisk`), the second module gets the disk's device name, `MyDisk (dk4)`, until the first disk leaves. Every module is writable, runs as `root` and asks for no password, so turn rsync on only on a network you trust. `tcapsule deploy --enable-rsync` prints that warning on every run except a `--json` dry run. Its log is `/mnt/Memory/samba4/var/rsync.log`.

When a disk comes or goes, or a setting changes the shares, the manager rewrites the modules. rsync reads its configuration at each new connection, so a transfer in progress keeps running. rsync restarts for a new copy of its binary. It also restarts, as `smbd` does, when it gets only one of its IPv4 and IPv6 listeners: after its start window, or 2 minutes after it loses one, and only once no transfer is running, or after 24 hours. A connection that sends nothing for 10 minutes is closed, and the log shows client addresses without looking up their names.

A module for a whole disk is chrooted at the folder above the disk (`path = /Volumes/./dkN`), which makes rsync remove `..` from the paths a client sends. It hides `.samba4`, the payload the manager runs as `root`, at any depth, under every spelling HFS opens as `.samba4`: any letter case, with the invisible Unicode characters HFS skips anywhere in the name. A name that only holds the same letters, such as `2019.06 Samba Beach Trip 4`, stays visible, unless it also holds one of those invisible characters. Symlinks uploaded to such a module are stored with rsync's `/rsyncd-munged/` prefix, so they do not resolve on the device or over SMB; rsync removes the prefix when it sends them back. A symlink already on the disk, made over SMB or some other way, is followed, and can lead past what the module hides. rsync does not check the name of a backup it makes against what a module hides, so the daemon refuses any transfer that passes `--suffix`, a pull too. `-b` works with its `~` suffix, and so does `--backup-dir`. A `ShareRoot` module is chrooted at `ShareRoot` itself, which holds no payload, and stores symlinks as they are.

rsync runs separately from Samba. A failed rsync never stops file sharing; it is retried after 5, 15, then 60 s. Doctor reports `rsync=missing`, `rsync=damaged` (reinstall) or `rsync=unreadable` (a failing disk). Turning rsync off in a later deploy stops the daemon and leaves its files on the disk.

## SMB runtime layout

After a successful boot, `/mnt/Memory/samba4` holds:
- `sbin/smbd`
- `sbin/rsync`, when rsync is on
- `etc/smb.conf`
- `etc/rsyncd.conf`, when rsync is on
- `var/`
- `private/`

The login files are written at boot and exist only in RAM:
- `/mnt/Memory/samba4/private/smbpasswd`
- `/mnt/Memory/samba4/private/username.map`

Persistent Samba data such as `xattr.tdb` stays in `/Volumes/dkX/.samba4/private/`. NetBSD 4 keeps the Samba cache on the HDD (`/Volumes/dkX/.samba4/cache`) because its RAM disk is too small; NetBSD 6 keeps it in `/mnt/Memory/samba4/var`.

Generated `smb.conf` settings:
- `netbios name = <name from the device hostname>`
- `server string = <name from Apple syNm>`
- `security = user`
- `min protocol = SMB2` and `max protocol = SMB3` by default; the protocol and encryption options change these
- `guest ok = no`
- `valid users = root`
- `force user = root`
- `force group = wheel`
- `reset on zero vc = yes`
- one share per `MaSt` volume
  - internal disk: `path = /Volumes/dkN/ShareRoot`
  - external disk: `path = /Volumes/dkN`
- `pid directory = /mnt/Memory/samba4/var`
- `lock directory = /mnt/Locks`
- `state directory = /mnt/Memory/samba4/var`
- `cache directory = /mnt/Memory/samba4/var` on NetBSD 6, `/Volumes/dkX/.samba4/cache` on NetBSD 4
- `private dir = /mnt/Memory/samba4/private`
- `log file = /mnt/Memory/samba4/var/log.smbd`
- `max log size = 128`: with `log.smbd.old` and older logs that `smbd` still has open, about 512 KiB of RAM at most
- `deadtime = 720`
- `max smbd processes = 12`: room for eight backup clients plus their reconnects. Twelve backups at once have not been tested.
- `socket options` with larger receive buffers than the firmware default (and larger send buffers on NetBSD 4), so a Mac can keep sending Time Machine data while `smbd` waits for the disk
- `server smb3 signing algorithms` and `server smb3 encryption algorithms` ordered by cost on these CPUs. On NetBSD 6, signing a 128 MiB read takes 9.4 CPU seconds with HMAC-SHA256 and 12.0 with AES-128-CMAC; encrypting it takes 20.9 with AES-128-CCM and 45.6 with AES-128-GCM. Unsigned traffic, macOS's default, is not affected. A Mac offers only AES-128-CMAC and AES-128-GMAC for SMB 3.1.1 signing, and Samba removed AES-128-GMAC signing in 4.25.3 (CVE-2026-126983), so a Mac signs with AES-128-CMAC: 12.0 CPU seconds per 128 MiB on NetBSD 6, 20.0 on NetBSD 4 big-endian and 12.3 on NetBSD 4 little-endian. HMAC-SHA256 is used only by clients that offer it. For encryption a Mac offers AES-128-CCM, AES-128-GCM, AES-256-CCM and AES-256-GCM, and the device picks AES-128-CCM.
- `vfs objects = catia fruit streams_xattr acl_xattr xattr_tdb`, plus `aio_fork` (at most two helpers per connection and share) unless `TC_VFS_AIO_FORK_DISABLED=true`
- `fruit:resource = file`; HFS shares use the native resource fork regardless
- `fruit:veto_appledouble = yes`
- `fruit:metadata = netatalk` by default, or `stream` when Netatalk metadata is turned off
- `fruit:time machine = yes`
- `mangled names = no`: names are listed as stored, so a Mac can open files named after DOS devices such as `AUX` or `con.txt`
- `fruit:encoding = native`: the characters a Mac encodes in a name are stored as themselves, as AFP stores them. A Mac sends the last dot or space of a name as U+F029 or U+F028. Releases up to v3.9.0 stored that code point, so a disk can hold names of both kinds, and `smbd` looks for both. Saving a file gives it and the folders above it the real character on disk; reading changes nothing. If a folder holds the same name in both spellings, the one with the code point opens, as it did in those releases, and a file is listed only once. The first save, rename, move or delete of that one over SMB also deals with the other, which AFP, SSH or rsync stored: a file is deleted, and a folder is renamed to `NAME (AFP)`, which can then be opened over SMB. So deleting the folder that holds such a pair of folders fails the first time ("Directory not empty"), because `NAME (AFP)` has just appeared in it, and works the second time. A Mac can keep a saved file open for about a minute, and the renaming waits for it to close the file. Finder also saves a `.DS_Store` file in folders it shows, which renames them. `smbd`'s log names what it deletes or moves aside (`tc_rename_on_save`); the log is capped, so it holds only the latest.
- `acl_xattr:ignore system acls = yes`
- `xattr_tdb:file = /Volumes/dkX/.samba4/private/xattr.tdb`; HFS shares do not use it
- `veto files = /.samba4/` on every share, which hides the payload when a share exposes the disk root

Before each `smbd` start the manager raises three kernel limits that are too low for several Macs backing up at once: the socket buffer ceiling (`kern.sbmax`), the open-file table (`kern.maxfiles`, 1024 to 4096; one sparse bundle keeps a hundred or more band files open), and the process table (`kern.maxproc`, set to the highest value each kernel runs safely: 90 on NetBSD 6, 103 on little-endian and 99 on big-endian NetBSD 4). Doctor records their values.

Login mapping:
- the RAM `smbpasswd` has one `root` entry, made from the AirPort password (`syPW`)
- the RAM `username.map` contains `!root = root` and `root = *`, so every SMB username maps to Unix `root`

The runtime config at `/mnt/Memory/samba4/etc/smb.conf` is rebuilt at every boot. `/mnt/Memory` is a RAM disk, so edits there, such as a one-off `log level = ...`, are lost at the next reboot, along with the RAM logs.

## Symbolic links

Symlinks are stored as native POSIX links, the same as Apple's AFP server and SSH create, so every protocol sees the same link:

- macOS clients see links as links and create them as usual. XSym link files from older releases keep working.
- Windows `mklink` works. `mklink /D` (a directory symlink) is refused with "Access is denied"; directory links made by other clients can be followed and removed.
- Linux clients can create links with any `symlink=` mount option, or with `mfsymlinks`. FIFOs, sockets and device nodes are refused (`EOPNOTSUPP`).
- `touch -h` does not change a link's times on HFS, the same as over AFP.

The devices' HFS driver can panic its journal when many links are created quickly, so each conversion to a native link ends with `sync()`.

## Discovery controller

The discovery controller is the `service discovery` role of `bin/service/service`, built from [build/native/discovery/](build/native/discovery/), [build/native/common/](build/native/common/) and Apple's unchanged `dns_sd` client code in [build/native/dnssd/](build/native/dnssd/). Each payload family has its own static binary, installed and run from `/mnt/Flash`.

At runtime it:
- registers `_smb._tcp`, `_adisk._tcp` and, with `MDNS_ADVERTISE_AFP=1`, `_afpovertcp._tcp` on every link allowed file sharing
- announces each `_adisk` record again 5 and 20 minutes after registering it, so a Mac that missed the first announcements replaces an old TXT such as Apple's, which advertises AFP. Deploy and activate also tell the Mac that ran them to refresh its cached copy.
- accepts Apple's conflict renames such as "Name (2)" as they are
- starts Apple's `wcifsnd` when the network allows NBNS, and registers the machine name and `WORKGROUP` with it once per child
- shows `nbns=disabled|waiting|starting|ready|none`, the payload state and the Samba name in its process title, which doctor reads
- logs registrations and network changes to `discovery.log`

`service --print-link-plan` prints the live plan.

## Native NBNS scope

Apple's firmware `wcifsnd`, run by `service discovery`, provides NBNS. It cannot be turned off. Old `NBNS_ENABLED` flash values and saved app preferences are ignored, and the removed `--no-nbns` CLI flag is rejected.

Discovery starts `wcifsnd` only when an SMB link has an IPv4 address Apple's daemon answers on: anything except `0.0.0.0`, and a 169.254 address only when the interface has no other IPv4 address. Without a DHCP server, the firmware leaves `0.0.0.0` beside the 169.254 address, so the device answers NBNS nowhere. The title then says `nbns=none`, and doctor reports NBNS as off and skips its NBNS query. A DHCP lease starts it. Apple's `wcifsnd` reads the device's IPv4 addresses only when it starts, so discovery starts it again whenever they change on any interface (a new lease, an alias added or removed). The firmware does the same when the LAN address changes. NBNS gives name registration and conflict handling. It does not give SMB1, NetBIOS sessions, or every legacy Windows browsing feature.

`uninstall` stops discovery and its `wcifsnd`. Apple's own NBNS comes back with the next reboot.

## Service and telemetry helpers

The `service` image on flash also computes NT password hashes, prints `--print-*` diagnostics, and runs telemetry. Telemetry sends a heartbeat a minute after it starts and every 12 hours. A heartbeat carries the device's serial number and hardware (MAC) address, its model, name, release, uptime and network mode, and resource counts: how many processes run and the names of the largest groups of them, which processes use the most memory or open files, open files, free memory, whether the kernel logged that its process or file table was full, whether the device's own SSH and SMB servers answer (checked every 90 minutes, and again 5 minutes after a check fails), and how many earlier heartbeats failed to send and why. When the process or file table nears its limit, the kernel logs a full table, or SSH or SMB stops answering, telemetry sends one more heartbeat: at most one an hour at first, then 2, 4, 8 and 12 hours apart. It downloads and runs a debug program only after checking the server's signed authorization. [build/native/README.md](build/native/README.md) has the sources, commands, protocol and cleanup rules.

## Setup workflow

1. Prepare this computer:
   - [`./tcapsule bootstrap`](./tcapsule)
2. Write the local config, and turn SSH on if needed:
   - [src/timecapsulesmb/cli/configure.py](src/timecapsulesmb/cli/configure.py)
3. Deploy, which reboots the device:
   - [src/timecapsulesmb/cli/deploy.py](src/timecapsulesmb/cli/deploy.py)
4. On NetBSD 4, optionally back up and inspect the firmware, then install the boot hook with `tcapsule flash --patch` and power-cycle the device after a successful write:
   - [src/timecapsulesmb/cli/flash.py](src/timecapsulesmb/cli/flash.py)
5. On NetBSD 4, run activate when the boot hook is missing or Samba does not start after a reboot:
   - [src/timecapsulesmb/cli/activate.py](src/timecapsulesmb/cli/activate.py)
6. Check the result:
   - [src/timecapsulesmb/cli/doctor.py](src/timecapsulesmb/cli/doctor.py)
7. Repair the HDD before redeploying, if needed:
   - [src/timecapsulesmb/cli/fsck.py](src/timecapsulesmb/cli/fsck.py)
8. Remove it later, if needed:
   - [src/timecapsulesmb/cli/uninstall.py](src/timecapsulesmb/cli/uninstall.py)

`tcapsule set-ssh` turns SSH on or off by itself. Normal setup does not need it.

`tcapsule configure` writes `.env` in the repo root unless `--config` or `TCAPSULE_CONFIG` names another path.

`.env` values:
- `TC_HOST`
- `TC_PASSWORD`
- `TC_SSH_OPTS`
- `TC_AIRPORT_MAC`
- `TC_LAN_ROUTER_MAC`
- `TC_INTERNAL_SHARE_USE_DISK_ROOT`
- `TC_SMB_BROWSE_COMPATIBILITY`
- `TC_MDNS_ADVERTISE_AFP`
- `TC_ANY_PROTOCOL`
- `TC_REQUIRE_SMB_SIGNING`
- `TC_REQUIRE_SMB_ENCRYPTION`
- `TC_DISABLE_SMB_ENCRYPTION`
- `TC_FRUIT_METADATA_NETATALK`
- `TC_VFS_AIO_FORK_DISABLED`
- `TC_DEBUG_LOGGING`
- `TC_ATA_IDLE_SECONDS`
- `TC_CONFIGURE_ID`

`.bootstrap` values:
- `INSTALL_ID`
- `TELEMETRY=false`, when telemetry is off

## macOS app Advanced checkboxes

The Advanced panel saves these choices in the device profile on the Mac. Run Install / Update Samba afterward to write them to `/mnt/Flash/tcapsulesmb.conf`; changing a checkbox does not change the device by itself. The defaults below are for a new profile.

### NBNS (always on, no checkbox)

On whenever the network allows it (see [Native NBNS scope](#native-nbns-scope)). Apple's `wcifsnd` answers NetBIOS name queries for the Samba machine name and `WORKGROUP` on UDP `137`/`138`. Clients that use Bonjour do not need it.

### Enable rsync

Off by default. Starts the bundled rsync daemon on TCP `873` with a writable module for each SMB share; it runs as `root` and asks for no password. Turn it on only on a LAN you trust; see [Optional rsync daemon](#optional-rsync-daemon).

### Share internal disk root

Off by default. When off, an internal disk's share is `/Volumes/dkN/ShareRoot`. When on, the share is the whole `/Volumes/dkN`. External disks always share their volume root, and the `.samba4` payload stays hidden from SMB clients either way.

### Allow SMB Share Browsing

Off by default. Changes Samba's `restrict anonymous` from `2` to `0`, so clients that browse anonymously can list the shares. Guests still cannot open files: every share requires a login.

### Advertise AFP over Bonjour

Off by default, and leave it off. macOS 26 and later treats a Time Capsule that advertises AFP as an SMB1-only server and hides it from Finder and Time Machine. When on, discovery adds `_afpovertcp._tcp` on port `548`, and the ADisk flags change from SMB-only `adVF=0x82` to AFP+SMB `adVF=0x83`. Apple's `afpserver` runs with either setting; the checkbox changes only what is advertised.

### Use Netatalk metadata

On by default. Selects `fruit:metadata = netatalk`; off selects `fruit:metadata = stream`. On HFS it only decides which legacy copy wins during migration. After that, Finder info is native either way.

### Enable debug logging

Off by default. Sets Samba to `log level = 10`, moves `log.smbd` from RAM to the payload disk, rotates it at about 2 GiB and lets the other payload logs grow without limit. Use it only while troubleshooting: it slows the device down, a login then waits for the disk whenever the log does, and doctor warns while it is on.

### Enable vfs_aio_fork

On by default. Lets each client connection use up to two helper processes per share for disk I/O, which these kernels need because they have no threads. Unchecking it saves `TC_VFS_AIO_FORK_DISABLED=true`.

### Allow Any SMB Protocol

Off by default. Allows SMB1 and NTLMv1 logins (`server min protocol = NT1`, `ntlm auth = ntlmv1-permitted`), as Apple's firmware did, for old clients such as Windows XP, scanners and media players. SMB1 Unix extensions stay off. SMB1 and NTLMv1 are insecure, so leave this off unless an old client needs it. It cannot be combined with Require SMB Encryption.

### Require SMB Signing

Off by default. Writes `server signing = mandatory`, so every client must sign, SMB1 clients too when Allow Any SMB Protocol is on. Left off, the client decides: Samba signs a session whenever the client asks, and a Mac asks when its `nsmb.conf` (`/etc/nsmb.conf`, or `~/Library/Preferences/nsmb.conf` for one user) has `signing_required=yes`. Signing costs device CPU: a Mac signs with AES-128-CMAC, whose cost is in the `server smb3 signing algorithms` entry above. There is no option to turn signing off, because Samba cannot turn it off for SMB2 or SMB3.

Signing halves a Mac's throughput or worse, and encryption cuts it to about a third. A 256 MiB file copied from a Mac over SMB 3.1.1, written and then read back on a fresh mount, two runs each:

| Device | Unsigned | Signed (AES-128-CMAC) | Encrypted (AES-128-CCM) |
|---|---|---|---|
| NetBSD 6, write | 17.5 MiB/s | 8.7 MiB/s | 5.7 MiB/s |
| NetBSD 6, read | 21.9 MiB/s | 9.9 MiB/s | 5.9 MiB/s |
| NetBSD 4 little-endian, write | 13.6 MiB/s | 5.9 MiB/s | 3.9 MiB/s |
| NetBSD 4 little-endian, read | 12.3 MiB/s | 5.7 MiB/s | 4.1 MiB/s |

NetBSD 4 big-endian was not measured; its C AES makes AES-128-CMAC cost more CPU there (see the `server smb3 signing algorithms` entry).

### Require SMB Encryption

Off by default. Requires encrypted SMB3 (`server smb encrypt = required`, `server min protocol = SMB3_00`). Selecting it disables Allow Any SMB Protocol and Turn Off SMB Encryption. Its speed is in the table under Require SMB Signing. With both encryption options off, the device offers encryption and the client decides whether to use it.

### Turn Off SMB Encryption

Off by default. Writes `server smb encrypt = off`: the device stops offering encryption, and a client that requires encryption, such as `smbclient --client-protection=encrypt`, cannot connect. It does not change signing. It is saved as `TC_DISABLE_SMB_ENCRYPTION=true`. An older `.env` that has `TC_FORCE_DISABLE_SMB_SIGNING_AND_ENCRYPTION` instead is read as this setting. Reading never changes the file: the next `configure` or settings save in the app writes it under the new name. It cannot be combined with Require SMB Encryption.

## App updates

The macOS app updates itself with Sparkle from the latest GitHub release's `appcast.xml`. It checks at every launch and once a day while it stays open, or once a week while an update waits to install (Settings, "Check for updates automatically"), and Check for Updates... in the app menu checks at once. An update downloads in the background, then a window offers Install and Relaunch, Install on Quit or Skip This Version. The window waits while the app is behind other apps, while you are typing, and while a dialog or a device operation is open. Quitting without an answer installs the update. If you quit during the download, the next launch asks first and shows its progress. If you cannot write to the app's folder, the window offers Install Update instead, which asks for an administrator password, and quitting installs nothing. Each launch then asks before downloading until that version is installed. If you untick "Automatically download and install updates in the future" in that window, the app asks before each download, and Remind Me Later asks again at the next launch. Prereleases and drafts are never offered. The app and the CLI stop when their version is below `min_supported_version` in `version.json`, and the CLI prints one line when a newer release exists.

The app tracks each update as a state machine, from download through install. The diagnostics export shows its state as Update Flow, with Update Memory, Skipped Update and Last Update Error. [RELEASE.md](RELEASE.md) lists the states.

The device page shows the version installed on the device and offers Install / Update Samba when it is older than the app. This check runs in the background and only with a saved password that works, so the page never asks for anything.

## CLI command reference

Run the CLI as `tcapsule COMMAND [ARGS...]`. In a fresh checkout, start with the repo's launcher:

```bash
./tcapsule bootstrap
```

After bootstrap, use the virtualenv command:

```bash
.venv/bin/tcapsule <command>
```

Commands:
- `activate`
- `api`
- `bootstrap`
- `configure`
- `deploy`
- `discover`
- `doctor`
- `flash`
- `fsck`
- `paths`
- `set-ssh`
- `uninstall`
- `validate-install`
- `wipe-internal-disk`

Shared behavior:
- every command but `api` stops when `version.json` says this version is no longer supported, and prints one line when a newer release exists
- commands that read the device config accept `--config PATH`, which overrides `TCAPSULE_CONFIG` and the repo's `.env`
- commands that can prompt usually accept `--no-input`, which makes them fail instead of asking
- commands that change the device or reboot it accept `--yes` to skip the confirmation
- `--json` works only with `--dry-run` on commands whose JSON output is a plan
- every command checks that the device at the saved address is the saved AirPort (see [Saved device identity](#saved-device-identity))

### `bootstrap`

`tcapsule bootstrap` prepares this computer. It checks the selected Python, creates or reuses `.venv`, installs the repo into it, upgrades its dependencies to their newest releases, and checks the host tools it needs. On Linux it needs `ssh` and `smbclient`, and installs a missing one through the package manager. On macOS doctor uses Apple's own SMB client, so bootstrap needs only `ssh`, which comes with macOS, and installs nothing. OpenSSH 8.4 or newer is required, which macOS 12 and later have, as do Debian 11, Ubuntu 22.04, RHEL 9 and later. Bootstrap checks an installed `ssh` before it creates `.venv`, since no package manager offers a newer one. On Fedora, RHEL and their derivatives, SSH gets an OpenSSL config that allows the SHA-1 signature the Time Capsule's host key uses.

Arguments:
- `--python PYTHON`: the Python used to create a new `.venv`, by default the one running the command. It must be Python 3.9 or newer. An existing `.venv` keeps its interpreter.

Bootstrap does not read device credentials from `.env`. It creates or keeps the install ID in `.bootstrap`.

### `paths`

`tcapsule paths` prints the local TimeCapsuleSMB paths: the distribution root, config path, state directory, package root, artifact manifest, and each deployable artifact with a basic check. Use it when an install has been moved, wrapped, or run from another directory.

Arguments:
- `--config PATH`: resolve paths as if this config file were selected
- `--json`: print the same data as JSON

### `validate-install`

`tcapsule validate-install` checks the local install without touching the device: the distribution root, the state and config paths, the packaged files, and the artifact metadata the app and CLI expect.

Arguments:
- `--config PATH`: resolve local paths with this config path
- `--json`: print `{ "ok": ..., "checks": ... }`, and exit nonzero if a check fails

### `discover`

`tcapsule discover` browses Bonjour for Apple AirPort storage services and prints both the raw browse results and the resolved records. It uses native `dns-sd` when installed and Python zeroconf otherwise, so it also works on Linux.

Arguments:
- `--config PATH`: load a config for telemetry context only; discovery does not need `.env`
- `--timeout SECONDS`: browse timeout, `6` by default
- `--json`: print the results as JSON
- `--select`: after printing, ask for a device number and print only that device's host

### `configure`

`tcapsule configure` creates or updates `.env`. In interactive mode it looks for AirPorts over Bonjour, asks for the SSH target and device password, checks SSH, turns SSH on through ACP when needed, probes the device, fills in defaults (including the AirPort MAC), and writes the config. The password is saved as `TC_PASSWORD` for this computer's SSH and ACP access. Samba gets its password from the AirPort (`syPW`) at boot.

Arguments:
- `--config PATH`: read and write this config instead of `.env`
- `--no-input`: do not prompt; the arguments or existing config must supply everything
- `--password-env NAME`: read the device password from environment variable `NAME`
- `--password-file PATH`: read the device password from a file, without trailing newlines
- `--password-stdin`: read the device password from stdin, without trailing newlines
- `--host HOST`: the device SSH target, for example `root@192.168.1.10`. A custom SSH port is rejected here; put it in `TC_SSH_OPTS`.
- `--skip-discovery`: skip Bonjour and use the given or saved SSH target
- `--yes`: approve turning SSH on through ACP when it is off
- `--enable-ssh`: turn SSH on through ACP when it is off
- `--no-enable-ssh`: fail when SSH is off
- `--json`: print a machine-readable result; requires `--no-input`
- `--require-smb-signing` / `--no-require-smb-signing`: write `TC_REQUIRE_SMB_SIGNING=true|false`
- `--require-smb-encryption` / `--no-require-smb-encryption`: write `TC_REQUIRE_SMB_ENCRYPTION=true|false`
- `--disable-smb-encryption` / `--no-disable-smb-encryption`: write `TC_DISABLE_SMB_ENCRYPTION=true|false` (Turn Off SMB Encryption); `--force-disable-smb-signing-and-encryption`, `--disable-smb-security` and their `--no-` forms are older spellings, and two that contradict each other are refused

Hidden advanced arguments:
- `--internal-share-use-disk-root` / `--no-internal-share-use-disk-root`: write `TC_INTERNAL_SHARE_USE_DISK_ROOT=true|false`
- `--smb-browse-compatibility` / `--no-smb-browse-compatibility`: write `TC_SMB_BROWSE_COMPATIBILITY=true|false`
- `--mdns-advertise-afp` / `--no-mdns-advertise-afp`: write `TC_MDNS_ADVERTISE_AFP=true|false`
- `--any-protocol` / `--no-any-protocol`: write `TC_ANY_PROTOCOL=true|false`
- `--netatalk` / `--no-netatalk`: write `TC_FRUIT_METADATA_NETATALK=true|false`
- `--enable-vfs-aio-fork` / `--disable-vfs-aio-fork`: write `TC_VFS_AIO_FORK_DISABLED=false|true`
- `--debug-logging` / `--no-debug-logging`: turn debug logging on or off
- `--ata-idle-seconds SECONDS`: write `TC_ATA_IDLE_SECONDS`, a whole number up to `86400`; `0` turns the disk timer off

`TC_ANY_PROTOCOL=true` and `TC_DISABLE_SMB_ENCRYPTION=true` each conflict with `TC_REQUIRE_SMB_ENCRYPTION=true`. Configure refuses either combination before writing `.env`.

Non-interactive examples:

```bash
TC_PASS='airport-password' .venv/bin/tcapsule configure --no-input --host root@192.168.1.10 --password-env TC_PASS --enable-ssh --yes
printf '%s\n' 'airport-password' | .venv/bin/tcapsule configure --no-input --host root@192.168.1.10 --password-stdin --json
```

### `set-ssh`

`tcapsule set-ssh` turns the firmware's SSH flag on or off for the device in `.env`. With no mode given, it turns SSH on when it is off, or asks whether to turn it off when it is on.

Arguments:
- `--config PATH`: use another config
- `--enable`: turn SSH on through ACP if port 22 is closed; nothing happens if it is open
- `--disable`: remove the `dbug` property over SSH and reboot; nothing happens if SSH is already off. It refuses while a volume exists only until the next restart (see [Volumes that exist only in memory](#volumes-that-exist-only-in-memory)).
- `--status`: only report whether SSH is on; cannot be combined with `--no-wait`. When this computer cannot tell, it says why and exits with 1, and so does `--disable`. What answers on another network with the same addresses is another computer, so there the answer does not count
- `--yes`: skip the question when no mode was given and SSH is already on or does not answer
- `--no-input`: fail instead of asking when no mode was given
- `--no-wait`: return right after the change, without waiting for the port or the reboot

Turning SSH on restarts the device. If SSH does not open, the error says which case it was. With `ssh_enable_timeout`, the device did not answer before the wait ended: check that this computer is on the device's network, then unplug the device, wait 10 seconds, plug it in, and try again after 2 minutes. With `restart_stuck`, the device went off the network and nothing answered at its address while this computer stayed on that network. It may have stopped partway through the restart: unplug it, wait 10 seconds, plug it in, and try again after 2 minutes. On a network that blocks Bonjour, it may instead be back at a new address: look for it in the router's list of connected devices. With `ssh_closed_after_restart`, it came back with SSH still off: try again. With `client_left_network`, this computer moved to another network while the device restarted and did not come back, so it could not see the device restart: connect it to the device's network again, then run `tcapsule doctor`.

After `configure` turns SSH on, it logs in to check the device. If no login gets through within the time it has, the error is `ssh_enabled_not_checked`: SSH is on, so wait 2 minutes and run `configure` again, which does not restart the device a second time. `set-ssh --disable` changes the setting over SSH and restarts the device once the device confirms the change. If that connection breaks or times out before the confirmation, the error is `ssh_disable_unconfirmed` and the device is not restarted. It may or may not have saved the change, and running `set-ssh --disable` again is safe either way.

Use `configure` for first-time setup, and `set-ssh` to turn SSH on or off by itself.

### `deploy`

`tcapsule deploy` installs or updates TimeCapsuleSMB on the device. It checks the local artifacts, checks the device is compatible, picks a writable HFS volume for the payload, migrates old metadata, uploads the payload and boot files, writes `/mnt/Flash/tcapsulesmb.conf`, and reboots. On NetBSD 4 it checks the runtime once SSH is back and starts it only if the firmware did not. See [Deploy details](#deploy-details).

Arguments:
- `--config PATH`: use another config
- `--no-wait`: request the reboot and return without waiting for SSH or checking the runtime
- `--yes`: answer yes to every question, such as the reboot and installing to a USB disk
- `--no-input`: fail instead of asking; a real deploy then needs `--yes`
- `--dry-run`: print the plan without changing the device
- `--json`: print the dry-run plan as JSON; requires `--dry-run`
- `--allow-unsupported`: continue when the device is not a supported model
- `--enable-rsync`: write `RSYNC_ENABLED=1` so the manager starts rsync; the rsync files are uploaded either way. The `.env` has no rsync setting, so CLI doctor does not compare it
- `--mount-wait SECONDS`: how long each volume mount may take, `30` by default
- `--require-smb-signing`, `--require-smb-encryption` and `--disable-smb-encryption`, each with a `--no-` form: override the saved setting for this deploy only; `.env` is not changed, so doctor warns `settings_not_applied` until `tcapsule configure` saves the same value

Hidden advanced arguments:
- each other saved profile setting (internal-share root, SMB browsing, AFP advertising, Allow Any SMB Protocol, Netatalk metadata, debug logging, `vfs_aio_fork`) has an on/off override pair; without one, the saved `.env` value is used. Doctor warns about an override as it does for the ones above, except for debug logging, which CLI doctor does not compare

Plan modes:

```bash
.venv/bin/tcapsule deploy --dry-run
.venv/bin/tcapsule deploy --dry-run --json
```

### `activate`

`tcapsule activate` starts an installed NetBSD 4 runtime without uploading anything. If the runtime is already up, it leaves it running; otherwise it stops any running launcher and runs `/mnt/Flash/rc.local` again. It refuses installs older than v3.3.0 (`runtime_outdated`) and asks for a deploy first.

Arguments:
- `--config PATH`: use another config
- `--yes`: do not ask before restarting the Samba services
- `--no-input`: fail instead of asking; a real activation then needs `--yes`
- `--dry-run`: print the steps without changing the device
- `--json`: print the dry-run plan as JSON; requires `--dry-run`

`activate` works only on NetBSD 4 AirPort devices. NetBSD 6 devices use `deploy` for installs and updates.

### `flash`

`tcapsule flash` manages the NetBSD 4 firmware banks. By default it only reads: it backs up and analyzes both flash banks, saves a manifest, and prints the firmware state. Writing needs an explicit mode. `--patch` writes Apple's newest firmware for the model into the primary bank, with the TimeCapsuleSMB boot hook in place of Apple's boot script. When the primary already holds that build, only the boot script changes; otherwise the patch updates the firmware, as AirPort Utility's update would. `--restore` writes the primary bank back to the Apple build it holds, without the boot hook. After a patch that updated the firmware, that is the new build, not the one the device had before. To go back to an older version, select the device in AirPort Utility, hold Option and click its version number, then choose the version from the menu. If the menu does not list it, choose Other… and pick a firmware file you downloaded.

Without `--force`, `--patch` refuses unless both banks are valid backups, so a write that stops halfway always leaves a bank to start from. It also refuses, and `--restore` with it, when two reads of the secondary bank disagree, even if the bank otherwise checks out. When only the secondary bank is invalid and the device runs from a valid primary, `--restore` rewrites the secondary with the newest Apple firmware for the model, or the version or file named with `--firmware-version` or `--firmware-template`. This works only on models whose flash drivers were checked for it (syAP 106, 109, 113 and 116). It asks for no reboot. If the primary was waiting for a power cycle or restart, it still is. Back up again before patching.

Every run prints which bank the device starts from, read from the bank footers the way Apple's bootloader reads them, and says when the device still needs a power cycle or restart after a write. Each footer is read twice over SSH and once more by ACPd. If the primary bank fails its checksum, a restart lets Apple's firmware copy the backup bank over it. If neither bank passes its checksum, the run says not to restart the device. Patch and restore refuse to write, even with `--force`, while the primary fails its checksum or two reads of the primary disagree.

A write can leave the device already running what the bank then holds: a patch written after a restore and before the restart, or a restore written after a patch and before the power cycle. Nothing follows such a write, and `--reboot` is skipped. A patch that updates the firmware always needs a power cycle, since the device runs the old build until it starts again.

A write answered at its prompt checks ACPd and reads the bank and the running boot script again first, since the prompt can wait for hours, and refuses if ACPd cannot take the write or either changed. With `--yes` the run checks and reads them once. Ctrl-C is ignored while the firmware is written and read back. If the write itself fails, read the banks again with `--read-only` before you restart or unplug the device: the run cannot tell how far the write got.

Firmware comes from Apple's update catalog and is cached on this computer after the first download. Apple's catalog lists each build by an http URL, and the run downloads it over HTTPS from the same path. When the connection to Apple's server fails, for the catalog or a build, the run downloads nothing more and uses only the catalog and builds already cached, so without a network it fails after one timeout instead of one per build. A download that cannot be saved to the cache, on a full disk for example, is still used.

Arguments:
- `--config PATH`: use another config
- `--read-only`: back up and analyze the banks without planning a patch; this is the default, and it takes neither `--firmware-version` nor `--firmware-template`
- `--patch`: write Apple's newest firmware for the model, with the TimeCapsuleSMB LOGIN hook, into the primary bank. It needs that build from Apple's catalog, or a copy cached by an earlier run
- `--restore`: write the primary back to the Apple build it holds, without the boot hook, or rewrite the secondary when only it is invalid
- `--check-apple`: compare each bank whose firmware can be read with every firmware version Apple's update catalog lists for the model; a bank that cannot be read is listed as not compared. A bank matches when its bytes equal one of them, or equal one with only the LOGIN script replaced by the boot hook. A bank that matches none but passes its checksum holds firmware the catalog does not list, such as the version the device shipped with; the secondary bank often does
- `--download-only`: back up and analyze the banks, then download and check Apple's firmware without writing it
- `--yes`: do not ask before a `--patch` or `--restore` write; valid only with those
- `--no-input`: fail instead of asking; writes then need `--yes`
- `--reboot`: after a verified `--restore` write to the primary bank, request a software reboot, unless the device already runs Apple's boot script. A restore with nothing to write still reboots a device that runs the boot hook its primary no longer holds. A restore that rewrites the secondary bank asks for no reboot and says so
- `--no-wait`: with `--restore --reboot`, return after requesting the reboot
- `--json`: print the analysis and plan as JSON; read-only modes only
- `--backup-dir PATH`: back up into exactly `PATH` instead of a new timestamped directory
- `--force`: with `--patch`, write the primary bank even when the banks are not both valid backups, or when the reads of the secondary disagree. It never writes while the primary fails its checksum or its reads disagree
- `--firmware-template PATH`: use a local Apple `.basebinary` file instead of picking one from Apple's catalog. `--patch` writes that file's build with the boot hook, and the prompt and result name the build by the file's name
- `--firmware-version VERSION`: pick an Apple firmware version, for example `7.8.1`. `--patch` writes that version with the boot hook instead of the newest. `--restore` puts back only the version the primary bank holds, so any other version fails. When `--restore` rewrites an invalid secondary bank, it writes the version named instead of the newest. A version Apple's catalog does not list for the model is refused, and the error lists the versions it does. A bank patched from a firmware file outside Apple's catalog is restored with `--firmware-template` and that file

Hidden argument:
- `--poweroff`: rejected; after a patch, power-cycle the device by hand

Mode rules:
- `--patch --reboot` is rejected; a patch cannot request a software reboot
- `--reboot` works only with `--restore`
- `--no-wait` works only with `--restore --reboot`
- `--firmware-template` and `--firmware-version` cannot be used together, since the file is the build
- `--json` works only in read-only modes
- `--patch` needs `zopfli` gzip support on this computer

### `doctor`

`tcapsule doctor` checks this computer and the device without deploying, rebooting or changing the configuration. [Doctor command](#doctor-command) lists the checks.

The results come in two sections, each with its own status. **This computer** covers its tools, `nsmb.conf`, the SSH login, and its view of the device over the network. **Device** covers what runs on the device, checked over SSH, including logged-in SMB checks through an SSH tunnel. A failure in either section fails doctor.

Arguments:
- `--config PATH`: use another config
- `--skip-ssh`: skip SSH and every check on the device
- `--skip-bonjour`: skip the Bonjour checks
- `--skip-smb`: skip the SMB listing and file checks
- `--json`: print one JSON result at the end

Run `doctor` after a deploy or a reboot. Its SMB checks create, change and remove a hidden `.doctor-fileops-*` directory on a share. A timeout, interruption or early failure can leave that directory behind; use `--skip-smb` when doctor must not write through SMB.

### `fsck`

`tcapsule fsck` runs `fsck_hfs` on the device against one HFS volume. It mounts and wakes Apple's volumes, picks a volume or asks for one, stops TimeCapsuleSMB and Apple's file sharing (and gives up if anything will not stop, with `manager_stop_timeout` when the manager is still running or a process left running has waited minutes on the disk), unmounts the disk, runs `fsck_hfs`, and reboots. Unless `--no-reboot` is given, it refuses to start while a volume exists only in memory, because the reboot would take it (see [Volumes that exist only in memory](#volumes-that-exist-only-in-memory)). With or without `--no-reboot`, it refuses before stopping anything when a process has waited minutes on the disk (`disk_not_responding`), because that process would not stop and file sharing would be left half off. It refuses the same way, with `kernel_memory_low`, when a process has waited minutes for kernel memory (see [A disk can stop responding behind ACPd](#a-disk-can-stop-responding-behind-acpd)). With `--no-reboot` there is no ACP step whose preflight looks at port 22, so fsck looks there first: an address on an interface this computer no longer has, SSH turned off, or a device that does not answer each gets its own error. A port that only times out while ACP answers may be a slow link, so fsck goes on.

- `fsck` lists every HFS volume the device knows, including one that is not mounted now. A volume the device could not mount when it started or when the disk was connected is missing from that list, so `fsck` cannot repair it: connect the disk to a Mac and run First Aid in Disk Utility. When there is more than one, or only a USB volume on a Time Capsule whose internal disk is out, it does not pick a volume by itself. It asks, and with `--yes` it stops until you name the volume with `--volume`.
- A repair can take an hour or more on a large disk, and then checks the volume again. Progress shows each `fsck_hfs` step as it starts.
- If the SSH session drops, `fsck_hfs` keeps running on the device and file sharing stays off until it ends; the command reports `fsck_session_dropped`. A second repair is refused while one is running.
- If `fsck_hfs` crashes (for example with SIGBUS, exit status 138), running it again on the device will stop at the same place. Connect the disk to a Mac (an internal disk through a SATA-to-USB adapter) and run First Aid in Disk Utility.

Arguments:
- `--config PATH`: use another config
- `--yes`: do not ask before the repair
- `--no-input`: fail instead of asking; a repair then needs `--yes`
- `--no-reboot`: run `fsck_hfs` and do not reboot afterward
- `--no-wait`: do not wait for the device and SSH to come back after the reboot
- `--volume VOLUME`: the HFS volume, for example `dk2` or `/dev/dk2`; with several volumes and no `--volume`, it asks

Run it when doctor or a failure points at the filesystem, or before a deploy to a damaged disk.

### `wipe-internal-disk`

`tcapsule wipe-internal-disk` erases the device's internal disk and formats it as AirPort Utility's Erase Disk does, including disks Erase Disk cannot format. Apple's partitioning tool gives up on some partition tables (one made for a bigger disk, a broken one, or a Windows-style MBR) without reporting an error, and Erase Disk then formats volumes that exist only in memory and vanish at the next boot. Wipe Internal Disk first zeroes 10 MiB at each end of the disk, which clears any such table, then asks Apple's disk service for the same Quick erase AirPort Utility uses.

Steps:
- It reads the disk list and partition tables without mounting or changing anything.
- It refuses a failed Seagate internal disk, which reports exactly 3950 MiB (FAQ.md, "A Seagate disk reports 3.86 GB"), any other internal disk that reports under 15 GB with no partitions (a drive misreporting its size; Apple's erase would format it at that size), a disk the firmware has lost, and any disk while Apple's disk service is busy. It also refuses while another disk has Apple's APconfig, APswap or APdata partitions, because Apple's erase would format that disk instead. Unplug such a USB disk first. It never wipes a USB disk.
- If the device lists no internal disk, it stops. On a Time Capsule, unplug the device for 10 seconds and plug it back in, because the kernel looks for the internal disk only while it starts.
- It asks, with No as the default, naming the disk and what is on it, and warns when the disk shows signs of failing.
- It stops file sharing, zeroes both ends of the disk, checks the writes, and asks for the Quick erase. The new disk gets APconfig, APswap and APdata partitions, and the volume keeps its old name when it can, else "Data".
- It waits up to 30 minutes for the format, reboots, checks the new volume, and starts file sharing again. If the device restarts without finding the disk at all, the disk is already formatted: power-cycle the device and do not wipe again. If the wiped disk held the Samba files, run `tcapsule deploy` next.

Arguments:
- `--config PATH`: use another config
- `--dry-run`: read the disk and print the plan, including the wipe offsets, without changing anything
- `--yes`: do not ask before wiping
- `--no-input`: fail instead of asking; a wipe then needs `--yes`

#### Volumes that exist only in memory

When Apple's `gpt` cannot replace a disk's partition table, AirPort Utility's Erase Disk still formats and mounts the data volume but writes no table. The volume works and Time Machine can back up to it, but the next restart takes it and everything on it. This happens with a table `gpt` rejects (`gpt: error: bogus map`), and with a Windows-style MBR whose partition reaches the last sector.

Doctor finds these volumes from this boot's erase log and the disk's current table, and fails with `disk_volumes_in_memory` (internal disk) or `usb_disk_volumes_in_memory`. Install, Disk Repair, Uninstall and Disable SSH refuse to run while one exists, because each ends by restarting the device.

Copy off anything you need from the volume first. For the internal disk, run Wipe Internal Disk. For a USB disk, disconnect it, erase it on a Mac, and connect it again. Volumes erased before TimeCapsuleSMB was installed cannot be detected.

### `uninstall`

`tcapsule uninstall` removes TimeCapsuleSMB's files from the device. It stops the manager (giving up if a process will not stop, with `manager_stop_timeout` when the manager is still running or one left running has waited minutes on the disk), removes the payload directories from the mounted HFS volumes, removes the loader files under `/mnt/Flash` and the runtime state, runs `sync`, and reboots so Apple's services and the root filesystem start clean. After a waited reboot it checks the files are gone. Unless `--no-reboot` or `--dry-run` is given, it stops before mounting anything while a volume exists only in memory. With `--no-reboot` it looks at port 22 first, as fsck does without a restart. It does not restore a firmware bank changed by `flash --patch`; `flash --restore` does that.

Arguments:
- `--config PATH`: use another config
- `--mount-wait SECONDS`: how long each volume mount may take, `30` by default
- `--no-wait`: request the reboot and return without checking the result
- `--yes`: do not ask before rebooting, or when a disk may be failing
- `--no-input`: fail instead of asking; an uninstall that reboots then needs `--yes`
- `--no-reboot`: remove the files without rebooting
- `--dry-run`: print the plan without connecting to the device
- `--json`: print the dry-run plan as JSON; requires `--dry-run`

`uninstall` does not turn Apple's AFP or SMB settings back on.

### `api`

`tcapsule api` is the backend for the macOS app. It reads one JSON object from stdin, runs the operation, and writes app events as NDJSON to stdout. The object has:
- `operation`: the operation name (required)
- `params`: a JSON object, `{}` by default
- `request_id`: an identifier copied onto each event

Arguments:
- `--pretty-error`: also print request parsing errors to stderr

Use the commands above; `api` is for the app.

## Local test coverage

`make install` installs `coverage.py` through the `dev` dependency group. `./tcapsule bootstrap` installs only the editable package and its dependencies.

Test and coverage commands:
- `make test`: C compile checks and the pytest suite
- `make test-parallel`: the same, with pytest running in parallel through `pytest-xdist`
- `make coverage`: pytest with branch coverage, printing the missing lines
- `make coverage-html`: the same report as HTML in `htmlcov/index.html`
- `make coverage-native`: native C coverage; see [native checks](build/native/README.md#builds-and-checks)
- `cd macos/TimeCapsuleSMB && swift test`: the macOS app and helper unit tests

`make test` does not run the Swift tests. Run both when a change touches both the backend and the app.

Defaults and fixed values:
- `TC_INTERNAL_SHARE_USE_DISK_ROOT=false`
- `TC_SMB_BROWSE_COMPATIBILITY=false`
- `TC_MDNS_ADVERTISE_AFP=false`
- `TC_ANY_PROTOCOL=false`
- `TC_REQUIRE_SMB_SIGNING=false`
- `TC_REQUIRE_SMB_ENCRYPTION=false`
- `TC_DISABLE_SMB_ENCRYPTION=false`
- `TC_FRUIT_METADATA_NETATALK=true`
- `TC_VFS_AIO_FORK_DISABLED=false`
- `TC_DEBUG_LOGGING=false`
- `TC_ATA_IDLE_SECONDS=300`
- `TC_SSH_OPTS` includes the old SSH algorithms AirPort firmware needs
- the docs use the SMB username `admin`
- the payload directory is always `.samba4`

The Samba NetBIOS name and server string come from `/usr/bin/acp -q syNm` and `/bin/hostname` on the device at runtime. They are not set in `.env`.

Validation:
- `TC_HOST` must not be empty.
- `TC_PASSWORD` is required by doctor, flash and `set-ssh` (except `--status`). Deploy and activate ask for it when it is missing. fsck and uninstall can log in with an SSH key or agent instead.
- `TC_SSH_OPTS` is written by `configure` with the old SSH options AirPort firmware needs.
- The share, browsing, AFP, protocol and security, Netatalk metadata, `vfs_aio_fork` and debug settings above must be `true` or `false`.
- Required encryption cannot be combined with `TC_ANY_PROTOCOL=true` or `TC_DISABLE_SMB_ENCRYPTION=true`.
- `TC_ATA_IDLE_SECONDS` is an optional whole number up to `86400` (one day), `300` by default; `0` turns the timer off. configure and the app refuse a larger one. Deploy and doctor read one saved by an older release as `300`, as the device does, and the next configure saves it that way. [When the internal disk stops](#when-the-internal-disk-stops) has what each model does with it.
- Releases up to v3.9.0 also had `TC_ATA_STANDBY`, which set the same drive timer after `TC_ATA_IDLE_SECONDS` did. A saved standby time that worked (`0`, or `5` to `19800`) is read as `TC_ATA_IDLE_SECONDS`; any other is ignored. The next configure drops the old key.
- `TC_CONFIGURE_ID` is a local revision ID and is not checked.

How `configure` works:
- It starts by looking for the Time Capsule over mDNS.
- If SSH answers, it checks the SSH target and password and probes the device.
- If SSH is off, it turns SSH on with its built-in Python ACP client, reboots the device through ACP, waits for SSH, and then probes the device.
- A wrong password over ACP asks for the password again. Any other ACP failure stops configure with that error.
- On NetBSD 4, it uses the byte order and the device's `acp` identity to name the exact generation when it can.
- It checks the `.env` values before writing them, and `deploy`, `activate` and `doctor` stop early on invalid values.

The binaries and build tooling are in the repo, so you can swap binaries, rebuild them, or trace the boot and runtime layout yourself.

#### When the internal disk stops

Two things can stop an idle internal disk:

- The drive's own timer, which TimeCapsuleSMB sets from `TC_ATA_IDLE_SECONDS` when it starts, with `atactl setidle`. That command takes 5 to 19800 seconds (5.5 hours), so a longer time runs as `19800` and 1 to 4 as `5`.
- Apple's `diskd`, which checks every 20 seconds and stops a disk that has gone without transfers for as long as the ACP property `diSD` says. That is 180 seconds on both of our test devices. TimeCapsuleSMB does not change it.

Any access to the disk starts both counts again. Which one stops the disk depends on the model. We measured one Time Capsule of each kind:

| | NetBSD 4 (4th generation, WD20EARS disk) | NetBSD 6 (5th generation, ST2000DM001 disk) |
|---|---|---|
| Internal disk | `sd0` | `wd0` |
| Apple's 180-second limit | stops the disk | did not stop the disk in runs of 210 to 231 seconds; we do not know why |
| Timer at `0` | stopped after 185 seconds | still running after 231 seconds |
| Timer at `60` | still running after 120 seconds | stopped after 60 seconds |
| Timer at `240` | stopped after 201 seconds | not measured |
| Timer at `300`, the default | stopped after 366 seconds | not measured |
| What `TC_ATA_IDLE_SECONDS` does | no effect we could measure; `0` does not keep the disk running | decides when the disk stops |

We do not know why the 300-second run on NetBSD 4 took longer than Apple's limit; something may have used the disk in between. The 1st to 3rd generation also run NetBSD 4 and were not measured, and a different disk may follow the timer. Their internal disk is `wd0` on the 1st and 2nd generation and `sd0` on the 3rd.

On the 5th generation `boot.sh` also stops Apple's statsd, which would otherwise wake the disk about once an hour ([why](#how-we-use-apples-mdnsresponder)).

## Host-side architecture

Package areas:
- [src/timecapsulesmb/cli/](src/timecapsulesmb/cli): command entrypoints and the app's `api` helper
- [src/timecapsulesmb/app/](src/timecapsulesmb/app): the app API: request handling, operation contracts, progress and result events, confirmations, and recovery guidance
- [src/timecapsulesmb/services/](src/timecapsulesmb/services): configure, deploy, activation, maintenance, storage, reboot, doctor and runtime workflows shared by the CLI and the app
- [src/timecapsulesmb/core/](src/timecapsulesmb/core): config parsing, defaults, and common models
- [src/timecapsulesmb/transport/](src/timecapsulesmb/transport): local commands, and SSH commands, tunnels and uploads
- [src/timecapsulesmb/discovery/](src/timecapsulesmb/discovery): Bonjour device discovery
- [src/timecapsulesmb/integrations/](src/timecapsulesmb/integrations): a self-contained Python ACP client for turning SSH on and rebooting
- [src/timecapsulesmb/checks/](src/timecapsulesmb/checks): local, network, Bonjour and SMB checks
- [src/timecapsulesmb/device/](src/timecapsulesmb/device): device probes, `MaSt` parsing, payload volume choice, and generation and compatibility detection
- [src/timecapsulesmb/deploy/](src/timecapsulesmb/deploy): deploy planning, remote actions, uploads, dry-run output, artifact lookup, and post-deploy checks
- [src/timecapsulesmb/assets/](src/timecapsulesmb/assets): boot templates and artifact metadata
- [src/timecapsulesmb/telemetry/](src/timecapsulesmb/telemetry): client telemetry for the commands
- [macos/TimeCapsuleSMB/](macos/TimeCapsuleSMB): the Swift macOS app, its helper launcher, saved device profiles, workflows, translations, and Swift tests
- [build/](build): build tooling

Where to start:
- device discovery: `discovery/`
- install behavior: `services/deploy.py`, then `deploy/planner.py` and `deploy/executor.py` for the plan and the transfers
- the app contract and progress events: `app/`, then the matching service
- boot behavior on the device: the boot templates in `assets/` and [build/native/](build/native/)
- replacing or rebuilding binaries: the artifact manifest and `build/`

## Doctor command

[src/timecapsulesmb/cli/doctor.py](src/timecapsulesmb/cli/doctor.py) checks:
- `.env` values, the local tools, and the checksums of the checked-in binaries
- SSH, device compatibility and payload family, and the installed release in `/mnt/Flash/tcapsulesmb.conf`
- settings on this computer that differ from the device's installed ones, as a warning (`settings_not_applied`). They may have changed here, or the device may have been installed from another computer or the CLI. The device keeps the installed values until the next deploy. The app compares the device profile's settings, rsync and debug logging included. The CLI compares the `.env` and leaves out rsync, which the `.env` does not hold, and debug logging, which is usually set for one deploy with `--debug-logging` or changed on the device for a test. Each compares the values its own deploy writes. The device applies a change to `/mnt/Flash/tcapsulesmb.conf` without a restart: the manager rereads its Samba, rsync, disk and AFP settings every 30 seconds, and discovery rereads AFP and debug logging whenever it rebuilds its Bonjour plan, every 30 seconds or when a route changes.
- the manager's verdicts (`payload=missing`, `damaged`, `unreadable`, `unmounted=`; see [Native manager](#native-manager)); any of them is doctor's whole result
- this boot's kernel disk errors, reported as the cause (`disk_failing`) when Samba is off
- each disk's SMART status and volume sizes as AirPort Utility shows them; a failing SMART status is a warning
- the USB disk Samba is installed on, when it is why file sharing is off: it is not connected (`payload_missing_from_disk`), mounted read-only (`usb_disk_read_only`) or listed without mounting (`disk_not_mounting`). Kernel errors of that disk replace the last two with `disk_failing`
- on a Time Capsule, an internal disk that is not detected (`internal_disk_not_detected`), not in use, for example because its volume did not mount (`internal_disk_not_in_use`), mounted read-only (`internal_disk_read_only`) or without a usable volume (`disk_no_hfs_partition`). It is a warning while Samba can run from a USB disk, or when Samba is installed on one that has a problem of its own (the item above), and a failure otherwise. Missing Samba files are on that disk or cannot go there, so doctor reports them as well only when a USB disk can take a new install (`payload_missing_from_disk`). A disk that has failed for good is then a warning, because the install is what brings file sharing back. In the first 3 minutes after a start, an internal disk that is not ready is only information (`internal_disk_not_in_use_yet`)
- an internal disk that is out and also shows signs of failing. Doctor then says only that, with `disk_failing` for kernel errors or `internal_disk_failing` for a bad SMART status. Disk Repair, a wipe or an unplug would put the files on it at risk
- a disk being checked (`disk_check_running`) or formatted (`disk_format_running`). Until that ends doctor reads no disk, because a restart would interrupt it. It still says what the disk list shows by itself, a failing SMART status or a failed Seagate, and that the work may be why file sharing is off
- a process list that came back incomplete twice (`process_list_unreadable`), as a warning. A disk check or a stuck process could then be missed, so doctor reads no disk
- on an AirPort Extreme, no disk at all (`no_disk_detected`)
- an install on a USB disk although the internal disk works, as information (`samba_on_usb_disk`)
- debug logging: a warning while it is on, because it slows the device down
- processes stuck in the kernel, a disk that has stopped responding (`disk_not_responding`), and processes stuck waiting for kernel memory (`kernel_memory_low`)
- Apple ACPd's health (see [Firmware problems](#firmware-problems))
- volumes that exist only in memory (`disk_volumes_in_memory`)
- `smbd`, the discovery role, Apple's `mDNSResponder`, the loopback `diskd` and its guards, NBNS, and rsync when it is on
- an `smbd` that has waited 2 minutes or more for a file lock, which only a restart clears
- that Apple's `printd` still advertises a shared USB printer
- the RAM copies of the binary, config and login files, the mounted share volumes, and the service sockets
- the IPv4 and IPv6 SMB addresses and TCP 445 reachability
- the device's own Bonjour records (found by its MAC), their names and hosts, the `_adisk` Time Machine flags and disk rows, and another device using the same name
- that each `_adisk` disk's AFP flag matches the `MDNS_ADVERTISE_AFP` value installed in `/mnt/Flash/tcapsulesmb.conf`, or this computer's setting when that file does not set it. When a flag differs from the installed value, doctor on a Mac first asks mDNSResponder to recheck its cached copy of the record and looks again 7 seconds later, since a Mac that missed the device's announcements keeps an old copy for up to 75 minutes.
- NBNS name lookup, when the device has an address NBNS answers on
- a logged-in share listing (`smbutil view` on a Mac, `smbclient -L` elsewhere), at least one share in it, and temporary SMB file operations (on a Mac, through a mount hidden from Finder)
- that the non-HFS `xattr_tdb:file` setting points at the disk, not the RAM disk

Results print as each check finishes; `--json` prints one result at the end. For the first 180 seconds after the manager starts, doctor waits, checking every 10 seconds, while Samba, mDNS and NBNS start.

```bash
.venv/bin/tcapsule doctor
.venv/bin/tcapsule doctor --json
.venv/bin/tcapsule doctor --skip-ssh
.venv/bin/tcapsule doctor --skip-bonjour
.venv/bin/tcapsule doctor --skip-smb
```

Run it after setup, after a deploy, and after a reboot.

## Deploy details

[src/timecapsulesmb/cli/deploy.py](src/timecapsulesmb/cli/deploy.py) calls shared modules in [src/timecapsulesmb/deploy/](src/timecapsulesmb/deploy) and [src/timecapsulesmb/device/](src/timecapsulesmb/device). In order, deploy:

- loads `.env` and checks it before touching the device
- checks the binaries against the artifact manifest
- checks the device is compatible, before uploading anything
- refuses a device whose ACPd is unhealthy or whose disk is not responding (see [Firmware problems](#firmware-problems))
- reads Apple's `MaSt` disk list from the device. When it lists no usable volume, deploy first reads the process list: Apple's disk service stuck on the disk lists nothing, or a disk with no partitions, and that gives `disk_not_responding` instead of a missing or unformatted disk. When the disk service waits for kernel memory instead, the code is `kernel_memory_low`. A Time Capsule that lists only a USB disk deploy cannot use gives `deploy_internal_disk_not_detected`
- picks one writable HFS volume for the payload:
  - the USB volume the device runs Samba from now, when the internal disk works but shows signs of failing (SMART, or kernel errors this boot)
  - else the first writable internal (`builtin=true`) HFS volume. When a USB disk is connected too, an internal disk without room for the install counts as unusable
  - else the first writable external HFS volume, starting with the one the device runs Samba from now. On a Time Capsule, deploy says why the internal disk cannot be used and asks before it moves the install to the USB disk. If the kernel logged errors on the internal disk this boot, it says that instead, and to copy the files off first. `--yes` prints the same warning and goes on. An install the device already runs from that USB disk is updated without the question
  - else it fails, and the code is the reason: `deploy_disk_read_only` for a volume mounted read-only, which Disk Repair may fix, `deploy_disk_full` for one with no room for a folder, `deploy_disk_not_writable` for one that refused the test write for another reason, `deploy_disk_not_confirmed` for one the device would not keep mounted, and `deploy_disk_not_mounted` for one that did not mount. A disk the device lists but cannot read gives `deploy_disk_not_usable`. On a Time Capsule the code is about the internal disk, or about the USB disk when the internal one has failed. The kernel's disk errors replace it with `disk_failing` only when they are about the same disk. A bad SMART status on an internal disk that cannot be used gives `internal_disk_failing`
- stops before changing anything while a volume exists only in memory (see [Volumes that exist only in memory](#volumes-that-exist-only-in-memory))
- builds the plan and the configuration on this computer before stopping anything
- asks before stopping or replacing anything, unless `--yes` is given; answering no leaves the device as it was
- reads the disk list again after the questions. If the chosen volume is gone, or another disk has taken its name, it stops with `deploy_disk_changed` before changing anything. It looks once more after stopping Samba, and a volume gone by then gives `deploy_disk_not_mounted`
- checks with `df` that the payload volume has room for `smbd`, `rsync` and their files, plus 1 MiB, counting the old software and Samba's logs it is about to delete from every payload folder on that volume, a v2 `samba4` included. If not, it stops before changing anything with `deploy_disk_full`. When `df` can't be read, the deploy carries on. A Time Machine backup still writing until Samba stops can fill a disk that just passed, which gives `deploy_disk_filled_up` below
- stops the current and older TimeCapsuleSMB processes and Apple's file servers, disables `rc.local`, deletes Samba's logs, and runs `sync`. If the manager is still running 20 seconds after it was asked to stop, or a process left running has waited minutes on the disk, the deploy stops with `manager_stop_timeout`. Otherwise the deploy fails with the error the stop printed: run it again once that process has finished its work. A `sync` that times out while a process is stuck on the disk gives `disk_not_responding`
- migrates old metadata (see [Migrating older metadata](#migrating-older-metadata)). An install on a USB disk leaves an internal disk that cannot be used or is failing alone: it migrates and deletes nothing there
- removes known obsolete programs, keeping data, metadata, quarantined databases, other logs, SSH keys and Apple's settings
- checks the free space on flash, with a small margin
- uploads `smbd`, `rsync` and `rsyncd.conf` to the payload, and the `service` image, `boot.sh` and `dfree.sh` to flash
- checks the uploaded sizes and sets file and directory permissions, then runs `sync`
- names a write the device refuses by the device's own answer, in every step that writes the payload, the flash files, `tcapsulesmb.conf` or `rc.local`. An HFS volume that fills up during the upload gives `deploy_disk_filled_up`. An input/output error gives `disk_failing` when the kernel logged disk errors this boot, and `deploy_disk_io_error` otherwise. A read-only volume, or a folder `mkdir` could not create there, gives `deploy_disk_refused_folder`. Both of those cards offer Disk Repair after running the install again. A full flash gives `insufficient_flash_space`. An input/output error on the flash, or a flash that has become read-only, gives `flash_write_failed`, and repairing the disk does not help with it. Any other error, such as one on `/mnt/Memory`, is shown as the device printed it
- uses two codes of its own once Samba is stopped, because their cards say that Samba is not running now: `deploy_disks_unreadable` when Apple's AirPort service does not return the disk list, and `deploy_cannot_start_programs` when the device cannot start another program
- uploads no password files; the device writes them to RAM at boot from the AirPort password (`syPW`). So when SSH rejects a password the AirPort service accepts, the device may not have applied its current password yet. Deploy, Activate, flash, configure, uninstall, Wipe Internal Disk, Disk Repair, `set-ssh` and Checkup all say so (`ssh_password_not_applied`), and a restart applies it
- writes the new `/mnt/Flash/tcapsulesmb.conf` and `rc.local` last, then runs `sync` again
- reboots
- after the reboot, checks that:
  - `smbd` listens on TCP `445`
  - Apple's `mDNSResponder` runs and is alone on UDP `5353`, `diskd` runs on loopback, and `service discovery` has a valid plan and the expected NBNS state
  - rsync listens on TCP `873`, on IPv4 and IPv6, when on, and no rsync daemon runs when off
- on NetBSD 4, once SSH is back, runs `/mnt/Flash/rc.local` only when the firmware boot hook is missing, and otherwise waits for the runtime the firmware started

Running deploy again after an interruption finishes the install; there is no rollback. User data, unmigrated metadata, quarantined databases and logs are kept. A connection lost during the install reports `install_interrupted`, which asks for another run. `--no-wait` returns after requesting the reboot and does not check the runtime.

Doctor does the full Bonjour, SMB listing, SMB file, share, NBNS, metadata and installed-version checks.

On NetBSD 4:
- tested 1st-generation hardware without the firmware boot-hook patch keeps no `/etc` hook, so it needs `tcapsule activate` after each reboot
- other NetBSD 4 generations may start on their own if their firmware runs `/mnt/Flash/rc.local` early in boot; this is not proven
- `activate` does not rerun `/mnt/Flash/rc.local` when `smbd`, discovery and rsync (if on) are already up

```bash
.venv/bin/tcapsule deploy --dry-run
.venv/bin/tcapsule deploy --dry-run --json
.venv/bin/tcapsule activate --dry-run
.venv/bin/tcapsule activate
```

Dry runs print the exact steps without changing the device.

Debug logging:
- `tcapsule deploy --debug-logging` writes `SMBD_DEBUG_LOGGING=1` and `MDNS_DEBUG_LOGGING=1` to the flash config, and sets Samba to `log level = 10`, `log file = <payload>/logs/log.smbd` and `max log size = 2097151`, the largest value Samba's 32-bit arithmetic holds (about 2 GiB).
- `log.smbd` is normally in RAM and capped at `128 KiB`, and the other payload logs are cut to their last `16 KiB` once they pass `32 KiB`. With `--debug-logging`, Samba renames `log.smbd` to `log.smbd.old` at about 2 GiB and starts a new one, so the two take about 4 GiB, and the other payload logs grow without limit.
- Every deploy deletes `log.smbd` and `log.smbd.old` from each payload on the device. Under about 2 GiB free, each new block on an HFS volume takes 10 to 30 seconds, and deleting a large log makes writes fast again. A delete that fails does not stop the install; one that hangs for 5 minutes does.
- `--no-debug-logging` turns it off for that deploy, and the next deploy goes back to the saved setting. `tcapsule configure --no-debug-logging` saves it.
- The flag is left out of the command help because it is only for debugging.

## Client telemetry

Every `tcapsule` command, and every app operation through `tcapsule api`, sends a `<command>_started` and a `<command>_finished` event (for example `deploy_started` and `deploy_finished`).

Identity:
- `.bootstrap` holds a stable `INSTALL_ID` for this install
- `.env` holds a `TC_CONFIGURE_ID` that changes with each configure
- on a Mac, a command's finished event has the bundle ID of the app it was started from, and whether it ran over SSH

Sending:
- events go to the HTTPS telemetry endpoint
- started events are sent in the background
- finished events are sent before the command exits, so they are not lost
- `TELEMETRY=false` in `.bootstrap` turns telemetry off

## Uninstall

Uninstall:
- stops the manager first, so it cannot restart `smbd` during removal
- mounts the current `MaSt` HFS volumes and removes `.samba4` from each
- if the device does not return its disk list, warns and removes `.samba4` from the volumes that are already mounted. Files may remain on a disk that was not mounted, and running uninstall again later removes them. If ACPd does not answer at all or a disk has stopped responding, uninstall still refuses
- if a Time Capsule's internal disk is not detected, or a listed volume does not mount, says so and removes the rest. Running uninstall again once the disk is back removes what stayed on it
- with no HFS volume mounted, still removes the loader files and runtime state, and reports that only flash and RAM were cleaned
- removes the loader files under `/mnt/Flash`, the RAM runtime, and compatibility symlinks, but not a firmware bank changed by `flash --patch`
- asks before rebooting
- after a waited reboot, checks that every payload directory, flash loader, RAM path and compatibility symlink it planned to remove is gone

## Artifact resolution

The deployable binaries are in [bin/](bin). Their paths are not hardcoded in the host code; three files own them:
- [src/timecapsulesmb/assets/artifact-manifest.json](src/timecapsulesmb/assets/artifact-manifest.json)
- [src/timecapsulesmb/deploy/artifact_resolver.py](src/timecapsulesmb/deploy/artifact_resolver.py)
- [src/timecapsulesmb/deploy/artifacts.py](src/timecapsulesmb/deploy/artifacts.py)

Deploy and doctor look artifacts up by name, and checksums and paths are checked in one place.

## What the build pipeline produces

The build pipeline under [build/](build) is for maintainers.

Outputs:
- [bin/samba4/smbd](bin/samba4/smbd)
- [bin/samba4-netbsd4le/smbd](bin/samba4-netbsd4le/smbd)
- [bin/samba4-netbsd4be/smbd](bin/samba4-netbsd4be/smbd)
- [bin/service/service](bin/service/service)
- [bin/service-netbsd4le/service](bin/service-netbsd4le/service)
- [bin/service-netbsd4be/service](bin/service-netbsd4be/service)
- [bin/rsync/rsync](bin/rsync/rsync)
- [bin/rsync-netbsd4le/rsync](bin/rsync-netbsd4le/rsync)
- [bin/rsync-netbsd4be/rsync](bin/rsync-netbsd4be/rsync)
- [bin/xattr-migrate/xattr-hfs-migrate](bin/xattr-migrate/xattr-hfs-migrate)
- [bin/xattr-migrate-netbsd4le/xattr-hfs-migrate](bin/xattr-migrate-netbsd4le/xattr-hfs-migrate)
- [bin/xattr-migrate-netbsd4be/xattr-hfs-migrate](bin/xattr-migrate-netbsd4be/xattr-hfs-migrate)

The `service` image runs from `/mnt/Flash`; `smbd` and rsync are copied to RAM from the payload.

Building needs a NetBSD VM, a root-owned cross-build tree under `/root`, and `su` for the build steps. NetBSD 6-era devices build from NetBSD 7, and NetBSD 4-era devices from NetBSD 4. NetBSD 10 was useful only for early experiments.

Build scripts:
- NetBSD 7 SDK: [build/download.sh](build/download.sh), [build/bootstrap.sh](build/bootstrap.sh)
- NetBSD 4 SDKs: [build/downloadoldle.sh](build/downloadoldle.sh), [build/bootstrapoldle.sh](build/bootstrapoldle.sh), [build/downloadoldbe.sh](build/downloadoldbe.sh), [build/bootstrapoldbe.sh](build/bootstrapoldbe.sh)
- Samba 4.25.4: [build/downloadsamba4x.sh](build/downloadsamba4x.sh) and [build/samba4x.sh](build/samba4x.sh); [build/downloadsamba4xoldle.sh](build/downloadsamba4xoldle.sh), [build/samba4xoldle.sh](build/samba4xoldle.sh), [build/downloadsamba4xoldbe.sh](build/downloadsamba4xoldbe.sh), [build/samba4xoldbe.sh](build/samba4xoldbe.sh); or [build/samba4xall.sh](build/samba4xall.sh) for all three
- rsync: [build/downloadrsync.sh](build/downloadrsync.sh), [build/rsync.sh](build/rsync.sh), [build/rsyncoldle.sh](build/rsyncoldle.sh), [build/rsyncoldbe.sh](build/rsyncoldbe.sh)
- `service`: [build/service.sh](build/service.sh), [build/serviceoldle.sh](build/serviceoldle.sh), [build/serviceoldbe.sh](build/serviceoldbe.sh)

The plain scripts build the NetBSD 7 lane; `*oldle.sh` and `*oldbe.sh` build the NetBSD 4 little-endian and big-endian lanes. The VM-side [build/Makefile](build/Makefile) has per-family and all-lane targets.

Output directories:
- NetBSD 7 SDK: `/root/tc-earmv4-netbsd7`
- NetBSD 4 little-endian SDK: `/root/tc-earmv4-netbsd4`
- NetBSD 4 big-endian SDK: `/root/tc-armeb-netbsd4`
- NetBSD 7 runtime outputs: `/root/tc-netbsd7`
- NetBSD 4 little-endian runtime outputs: `/root/tc-netbsd4le`
- NetBSD 4 big-endian runtime outputs: `/root/tc-netbsd4be`

## Important historical findings

### The internal disk can be mounted locally

The Time Capsule can mount `/dev/dk2` itself with `mount_hfs`; a Mac does not have to start Apple's file sharing first. The rest of the project depends on this.

### Running `smbd` from the HDD is a bad idea

Apple may unmount or sleep the HDD at any time, so `smbd` runs from RAM.

### Running the `service` image from the HDD would be unsafe

The manager and discovery have to keep running when the HDD is unmounted. The runtime runs the `service` image from `/mnt/Flash`, which also saves RAM.

### Apple's SMB advertisements send Finder to Apple's servers

If Apple's own SMB and AFP stack gets its advertisements back, Finder may connect to Apple's servers and bypass our Samba. Apple's `diskd` registers those names whatever the settings say.

Releases before v3.1.0 killed Apple's `mDNSResponder` and ran their own responder. Since v3.1.0 we keep Apple's daemon (it owns `_airport`, `_device-info` and the host records, and nothing restarts it), run `diskd` on loopback so its registrations never reach the LAN, and register our own names through the daemon.

### The firmware lacks common small commands

The device has no `grep`, `dirname`, `find` or `strings`, among others. Shell scripts that run on it must make do without them.

### Non-root Unix identities fail

Earlier Samba builds on this firmware failed to switch privileges when users mapped to non-root identities, so every login maps to `root`.

## Firmware problems

These failures come from Apple's firmware. TimeCapsuleSMB detects them and says what to do, but none can be fixed over the network. [build/native/README.md](build/native/README.md#apple-acpd) has the measured details.

### Apple ACPd can hang during its own restart

ACPd is Apple's AirPort management service. On some devices it accepts a restart request, shuts down its own services, and never restarts the system. SSH may still answer, but AirPort Utility, file sharing and Bonjour are gone until the device is unplugged. The warning sign is a second ACPd process stuck under the first.

Before every restart and every flash write, TimeCapsuleSMB checks ACPd. It refuses with `acpd_broken` ("Nothing was changed") on the warning sign, on an ACPd that does not answer, and after a restart that never happened. When a restart it requested has not happened about 75 seconds after the request, it asks you to unplug the device, wait 10 seconds and plug it back in, and keeps waiting. The operation carries on when the device starts up again. If the device has not come back 10 minutes after it went down, the operation fails with `acpd_broken`. That check reads a marker over SSH, so the restart that turns SSH on cannot use it. There, and whenever the marker cannot be read, ACP refusing every connection for 6 minutes counts as the same hang: the system is up and nothing listens on ACP's port, while a restart that finishes listens again seconds after it starts. Refusals while this computer is on another network do not count. Another host that took the address refuses too, so this error says what was seen (ACP refused every connection for 6 minutes) instead of calling ACPd broken. Doctor reports the same problems. TimeCapsuleSMB never retries a restart request that reached the device. If the connection for the request could not be made, nothing was sent. It then finds out why, tries once more if the port opens by now, and otherwise stops at once with `reboot_not_requested`. If this computer leaves the device's network or sleeps before the request is sent, TimeCapsuleSMB waits up to 10 minutes for it to come back, reads the device's uptime again and then sends the request. If the computer stays away, the error says so, and its steps are to reconnect and restart the device in AirPort Utility.

Some devices also stop partway through a restart with SSH gone, so the marker cannot be read. If nothing answers at the device's address 6 minutes after it went down, SSH's port included, and this computer is still on the device's network, TimeCapsuleSMB suggests unplugging the device and keeps waiting. It adds that on a network that blocks Bonjour the device may instead be at a new address. Nothing answering means three reads since the last answer timed out, found the host down or gone from the network, or found no address for its name. A refused port, a connection the device reset, a rejected password or another AirPort at the address is an answer. Any other error, such as a firewall on this computer refusing the connection, says nothing either way: one leaves the count as it was, and three in a row mean the address no longer counts as silent. If something answers at the address again, or the reads keep saying nothing, it takes the request back, since the device may be starting up, and asks once more if the address falls silent. The terminal prints each of these changes until the second time the request is taken back, then one line saying the device keeps answering and going quiet, and nothing more about it until the wait ends. If the device has not come back 10 minutes after the first request, the operation fails with `restart_stuck`. On a Mac, "No route to host" can mean two things. If the Mac looked for the device and got no reply, it counts as silence, as it always does on Linux. If macOS or a security app turned the connection down before the Mac looked, it says nothing either way, like the errors above. The Mac's routing table tells the two apart. If the last three reads were turned down when the wait is over, it ends with `acp_no_route`, still saying whether the update was installed. Another network with the same addresses is told apart by the hardware address of the router on the interface that reaches the device, read before the restart and during the wait (`netstat` and `arp` on macOS, `/proc/net/route` and `/proc/net/arp` on Linux). When that router cannot be read, or this computer has lost the device's network by the end of the wait, the operation fails with `reboot_not_finished`, and the unplug is only suggested for a computer on the device's network.

Every later command that cannot use SSH or ACP works out why in the same way, and so do Checkup and a repeated `configure` (`src/timecapsulesmb/checks/connection.py` lists the steps). It contacts nothing but the device, on ports 22 and 5009, and otherwise only reads this computer's own network settings. It first compares this computer's router with the one recorded the last time it reached the device: `configure` writes it to `TC_LAN_ROUTER_MAC`, and the app saves its own after each operation that reaches the device. Behind another router the error is `device_off_network`, whatever answers at the address, unless ACP does: then the router was replaced. If nothing answers behind the same router, the error is `device_silent` (the device is off, unplugged or stuck). With no router to compare it is `device_unreachable`. A computer with no network connection at all gets `client_offline`. A computer that reached the device through another router or a bridge counts as away once it has lost every network it had then. After the last check it reads this computer's networks and router again, and starts over if they changed. If they change three times in a row, or the computer sleeps during a check, the error is `check_interrupted`. A device saved by a `.local` name resolves to nothing while it is off, and also while it is up on a network that drops multicast, so a name that does not resolve gives `device_unreachable` whatever the router. `device_silent`, and `acpd_broken` for an ACP port that does not answer while SSH's does, lead to unplugging the device. So before either one it tries both ports again after about 3 seconds, and a few lost packets do not decide it.

On a Mac, macOS can refuse the connections of the app a command was started from, such as iTerm2 or Visual Studio Code, while the device is up. They get "No route to host" at once, and so may an `ssh` started from the same app. A device that is off gives this error too, but then the Mac has looked for it and marks the address in its routing table (`route -n get`). Without that mark the command reports `acp_no_route` and lists what to check, because it cannot tell which app started it, and a firewall, VPN or security app can refuse Python in Terminal too. The app reports the same error for its own connections, and its steps cover both causes. macOS 14 and older have no Local Network setting, so there the same refusal gives `local_network_filtered`. A device at an IPv6 address on the Mac's own network times out when it is off, so there the error always means a refusal. Where nothing tells the two apart, such as for an address behind a router, the command reports `device_unreachable`, and its next steps name Local Network access and leave out unplugging the device. `doctor` still runs its Bonjour checks after a refusal, because Apple's own programs get through. Its own port 445 connections get refused like the others, so it reports that check as skipped unless an address answers. When SSH works and only ACP's port cannot be reached from this computer, `doctor` warns with `acp_unreachable` and runs every other check: file sharing may work, but commands that restart the device refuse to run. Linux refuses no program this way.

Turning SSH on restarts the device, so `configure` and `set-ssh` first make sure that it is off. A port 22 that refuses the connection means it is, as long as ACP answers there too. If the connection failed another way, they ask `ssh` for the same address, since a slow link or a firewall can stop TimeCapsuleSMB's own connection alone. It is the `ssh` on your `PATH`, and it sends no password: a refused login, or a connection the device cuts short, shows that SSH is on, and then nothing is restarted. If `ssh` gets no answer either, SSH may be off, or on and slow. Then the app says so in the question it asks before every such restart, and `configure` and `set-ssh` with no mode ask as well. `--yes` answers the question, `set-ssh --no-input` changes nothing, and `set-ssh --enable` goes ahead. When SSH is clearly off, `configure` turns it on without asking. If this computer itself blocks port 22, nothing is restarted, whatever the options: both commands say that it does. Most other commands stop with `ssh_not_answering`. `uninstall`, and `fsck` without a restart, try SSH anyway, because SSH waits longer than the first check. A device that was found at a new address gets the same questions there. If SSH refused at first and stops answering while the question is open, the question is asked once more. If the device's MAC address is known, it is read again just before the change, and another AirPort at the address is left alone.

After turning SSH off, `set-ssh --disable` waits for port 22 to refuse a connection on the restarted device. If it only fails to answer for a minute, it asks `ssh`, and when that does not settle it either, it says that it could not check, and why. The device's uptime has to show that it stayed up since the restart, so if port 22 refuses but ACP does not answer for that minute, the error is about the AirPort service. After turning SSH on, a port 22 that has not opened in 4 minutes gets the same check, so only a device that refuses the connection is reported as one whose SSH stayed off. When this computer refuses the connection to port 22 itself, waiting does not help, so every restart asks `ssh` at each try instead. A computer that leaves the device's network during this check can come back: the time it is away does not count, for up to 10 minutes. The checks after an install or `activate` wait the same way when they lose the SSH connection. A check that is under way when their time ends gets up to a minute to finish, and its answer counts. If file sharing did not start, they take up to another minute to find out why, and read the disk's errors first. If the computer stays away, the error is `restart_not_checked`: the device restarted, but nobody could look at the result. Any other step that loses its SSH connection while this computer is on another network says so (`device_off_network`) before the SSH error.

A command or Checkup that starts in the first minute of another command's restart changes nothing and reports `device_restarting`. After such a Checkup the dashboard shows what it showed before, and after such an install it shows the install as unchecked.

Unplug the device, wait 10 seconds, plug it back in, wait 2 minutes, and try again.

### Apple ACPd can quit after file sharing starts

On some NetBSD 4 devices, ACPd exits soon after file sharing starts following a restart, and NetBSD 4 never starts it again. A Samba that was already serving keeps serving, but the disk list, AirPort Utility, updates and restarts stop working. If Samba had not started, file sharing stays off. Install, Activate and Disk Repair report `acpd_quit`, and doctor says whether sharing still works.

Unplug the device and plug it back in, then run Checkup. On NetBSD 4, run Activate if Checkup says Samba is not running. When this follows an install, the update is already on the device and does not need installing again.

### A disk can stop responding behind ACPd

When a disk stops answering, the processes waiting for it hang in the kernel. ACPd waits on Apple's disk service, so it stops answering as well, and the failure looks like ACPd's. TimeCapsuleSMB checks for a stuck disk first and reports `disk_not_responding` ("A disk on the device has stopped responding").

Unplug the device, wait 10 seconds, plug it back in, wait 2 minutes, and try again. If the problem comes back, the disk is failing. Copy its files off (a USB disk connects to a Mac as it is, an internal disk through a SATA-to-USB adapter) and replace it.

A process can also hang waiting for kernel memory (wait channel `vmmapva`) instead of the disk, and no signal stops it while it waits. It can be any process: smbd, mDNSResponder and Apple's disk service have all done it. A stuck smbd keeps the install, uninstall, Disk Repair, Wipe Internal Disk and Activate from stopping Samba, and a stuck disk service holds up ACPd as well. While any process waits there, those commands, flash and `set-ssh` refuse to start, and Checkup fails, with `kernel_memory_low` ("The device has run short of memory"). Try restarting the device in AirPort Utility. If that does not work, unplug it for 10 seconds and plug it back in.

## Known risks and caveats

- Use TimeCapsuleSMB only on a local network.
- Every login accesses files as `root`.
- `/mnt/Memory` is tight: about `1-2 MiB` may be free after staging.
- The code assumes AirPort storage firmware behavior, including:
  - AirPort-style IPv4 and interface layout
  - HFS partitions named `dk…`, found through Apple's `MaSt`
  - the `ShareRoot` layout on internal volumes
- Apple's firmware may still mount disks late or change their state in unusual cases.
- Apple's ACPd can hang during its own restart and leave the device off the network until it is unplugged (see [Firmware problems](#firmware-problems)).

## Verification commands

Checks to run from a Mac.

Browse SMB advertisements:

```bash
dns-sd -B _smb._tcp local.
```

Resolve the SMB service:

```bash
dns-sd -L "<advertised-instance-name>" _smb._tcp local.
```

List the shares with a login:

```bash
smbutil view //admin:<password>@<configured-or-advertised-host>
```

Mount a share:

```bash
mount_smbfs //admin:<password>@<configured-or-advertised-host>/<share-name> /tmp/tc-auth-mount
```

The listing should show `IPC$` and at least one share named after a `MaSt` volume.

A guest login should fail with an authentication error:

```bash
smbutil view //guest:@<configured-or-advertised-host>
```

## Files worth reading

- [README.md](README.md): overview and quick start
- [FAQ.md](FAQ.md): common questions and troubleshooting
- [build/native/README.md](build/native/README.md): the on-device service and firmware facts

## Summary

TimeCapsuleSMB:
- builds reproducibly
- deploys from checked-in binaries
- survives a reboot on NetBSD 6
- on NetBSD 4, starts at boot with the firmware boot-hook patch, or with `activate` after each reboot on tested unpatched 1st-generation hardware
- advertises itself over Bonjour
- logs in with the AirPort password; the docs use the SMB username `admin`
- serves the internal disk through Samba 4.25.4
- works as a Time Machine destination through `vfs_fruit`

The core features work. What remains is polish.
