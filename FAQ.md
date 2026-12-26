# Frequently Asked Questions (FAQ)

## General Questions

#### What Time Capsule models are supported?

Gen 5 Time Capsules - fully supported with automatic startup
![Time Capsule Model](https://github.com/user-attachments/assets/5d0b044f-2137-4bb7-8d65-3d1bb251754c)

Gen 1-4 Time Capsules - supported with manual activation after each reboot. Must `flash` the boot hook in order to automatically start up.

#### What AirPort Extreme models are supported?

AirPort Extreme models with attached USB storage are supported by the same deploy/runtime model, but they are less broadly validated than Time Capsule hardware. Use `tcapsule configure` and `tcapsule doctor` to confirm the specific device.

#### Is this safe to use?

Yep. This doesn't touch anything that will permanently brick a Time Capsule for 5th Gen devices. This also does not delete any of your previous data on the hard disk.

The `flash` boot hook install (for 1-4th gen devices) is the only risky part. It backs up a copy of your flash, but be careful- if the device loses power while flashing, it can brick the device. 

#### Will installing TimeCapsuleSMB overwrite my existing backups?

No. The normal Install/Update or `deploy` flow adds managed files in `/mnt/Flash` and a `.samba4` folder on the hard drive. It does not erase or format the disk, and it does not delete existing Time Machine `.sparsebundle` backups.

Time Machine may still create a new backup bundle if it cannot find or reuse the old one. That is different from TimeCapsuleSMB overwriting data.

## Setup and Configuration

#### What disk formats are supported?

HFS+ is currently supported. FAT32 disks are not currently supported. TimeCapsuleSMB does not mount or discover FAT32 volumes, so they will not appear as usable shares.

#### What is the "Device Password" mode?

TimeCapsuleSMB needs the device/root password during setup. That password is used to enable or access SSH from the app/CLI. The managed Samba runtime reads the current AirPort device password from `syPW` on the Time Capsule at boot and generates its RAM-only Samba auth files before `smbd` starts.

AirPort Utility commonly exposes this as **"With device password"** under disk sharing. This project does not validate the AirPort disk-sharing mode directly, but using the device password mode keeps the password model aligned with what the managed Samba runtime reads from AirPort config.

To check/change this:
1. Open AirPort Utility on your Mac
2. Select your Time Capsule
3. Go to the "Disks" tab
4. Look for the "Secure Shared Disks" setting
5. Ensure it's set to "With device password" mode

The current AirPort device password is the SMB password. If you change it in AirPort Utility, reboot the device so the managed runtime regenerates the RAM auth file.

#### Do I need to keep the TimeCapsuleSMB python folder after setup?

**Yes, it is recommended to keep the TimeCapsuleSMB folder** on your Mac for maintenance purposes, if you are using the python package. While you can delete it after initial setup, keeping it allows you to:  
- Run `tcapsule doctor` to diagnose issues
- Run `tcapsule fsck` to repair the disk
- Run `tcapsule activate` after reboots (for Gen 1-4 NetBSD 4 devices)
- Run `tcapsule uninstall` if you want to remove it from the Time Capsule

The folder contains all the scripts, binaries, and configuration files needed for ongoing maintenance. It is safe to delete it after setup, but keep it or re-download it in order to run maintenance commands. 

#### How do I connect to the Time Capsule after setup?

Once deployment is complete, you can connect via:
- **Finder:** Look in the "Network" folder
- **Direct URL:** `smb://<advertised-host>.local/<share-name>` or `smb://<yourtimecapsuleIP>/<share-name>`

**Credentials:**
- Username: `admin` in the docs/examples. The managed Samba config maps incoming SMB usernames to Unix `root`.
- Password: Your Time Capsule password

#### Can I keep using an existing Time Machine backup?

Yes. Install with the standard settings first and confirm the SMB connection works. Then move the existing `.sparsebundle` into the root of the SMB share Time Machine sees. With standard internal-disk settings, that is the `ShareRoot` folder. If you intentionally enabled "Share internal disk root", that is the disk root.

After the bundle is in the right place, reconnect Time Machine to the new SMB share and choose the existing backup when macOS offers it.

#### What if my old backup was inside a user folder?

Old Time Capsule setups could store backups under separate user folders. TimeCapsuleSMB uses one device-password SMB share, so move any `.sparsebundle` backups you want to keep out of those user folders and into the root of the SMB share.

If macOS still cannot reuse the backup, make sure the backup is not mounted, then reboot the Time Capsule first and your Mac second. After both are back up, reconnect Time Machine to the SMB share again.

#### Do I need to `uninstall` before updating?

No. You can safely run `deploy` over an old deployment. This is the quickest way to update to a new version.

## Troubleshooting

#### I'm not sure what went wrong

1. Reboot the device
2. Do a fresh `deploy` on top of the (maybe corrupt) old deploy

A reboot and clean deploy will fix 90% of issues. Uploads stream over SSH on every supported firmware generation and the deploy flow verifies each uploaded file size, but rerunning `deploy` is still the simplest way to replace any interrupted upload.

#### Time Machine backups are broken on macOS?

Time Machine network backups have known macOS-side regressions on macOS 26.4.x, macOS 15.7.5+, and macOS 14.8.5+. You may get an error like `The network backup disk could not be accessed because there was a problem with the network username or password. You may need to re-select the backup disk and enter the correct username and password.`

| macOS Version    |                      Release date |
| ---------------- | --------------------------------: |
| `26.4`           |                **March 24, 2026** |
| `15.7.5`         |                **March 24, 2026** |
| `14.8.5`         |                **March 24, 2026** |
| `26.4.1`         |                 **April 9, 2026** |
| `15.7.6`         |            **Only Beta releases** |
| `15.7.7`         |                  **May 11, 2026** |
| `14.8.7`         |                  **May 11, 2026** |
| `15.7.8`         |                 **July 27, 2026** |
| `14.8.8`         |                 **July 27, 2026** |
| `15.7.9`         |                   **Aug 6, 2026** |
| `14.8.9`         |                   **Aug 6, 2026** |

See this [Cult of Mac report](https://www.cultofmac.com/news/macos-tahoe-26-4-breaks-time-machine-network-backups) and this later [MacObserver report about a 26.5 fix](https://www.macobserver.com/news/macos-tahoe-26-4-breaks-time-machine-users-report-widespread-failures/) for context. Either update to macOS 26.5 or newer, or try the plist fix here: https://www.cultofmac.com/news/macos-tahoe-26-4-breaks-time-machine-network-backups

**Workaround:** Macs running these versions can still use the device as a standard Samba network share in Finder, but Time Machine backups will not work properly. You can also try the workaround mentioned in the article. See also this [community discussion regarding Error 80](https://community.qnap.com/t/time-machine-backup-fails-with-authentication-error-80-on-tbs-h574tx/5613/9).

#### Time Machine says the backup disk is full

This can happen when Time Machine needs to free space but cannot delete an incomplete backup. The logs may contain `BACKUP_FAILED_TARGETVOL_DISK_FULL (56)`, `Operation not permitted`, or `afpAccessDenied`. One known cause is an immutable file-provider entry under `~/Library/CloudStorage`, such as Google Drive's `My Drive` link.

If you are comfortable relying on your cloud provider for the contents of `~/Library/CloudStorage`, exclude that directory from future Time Machine backups. The fixed-path exclusion remains effective if a provider recreates its managed files:

```bash
sudo tmutil addexclusion -p "$HOME/Library/CloudStorage"
tmutil isexcluded "$HOME/Library/CloudStorage"
```

To clean up the existing backups:

1. Stop Time Machine and confirm that it is no longer running:
2. Find the mounted backup volume under `/Volumes`. Its name is normally similar to `Backups of Your Mac`.
3. List the incomplete histories at the top level of that volume. Replace the example path with the real mounted volume name:

   ```bash
   sudo find "/Volumes/Backups of Your Mac" -mindepth 1 -maxdepth 1 -type d \
     \( -name '*.interrupted' -o -name '*.inprogress' \) -print
   ```

4. Check the list carefully, then delete those same incomplete histories:

   ```bash
   sudo find "/Volumes/Backups of Your Mac" -mindepth 1 -maxdepth 1 -type d \
     \( -name '*.interrupted' -o -name '*.inprogress' \) -exec rm -rf -- {} +
   ```

If a specific incomplete history fails with `Operation not permitted`, clear its immutable flags and delete it again:

```bash
bad_backup="/Volumes/Backups of Your Mac/YYYY-MM-DD-HHMMSS.interrupted"
sudo find "$bad_backup" -flags +uchg -exec chflags -h nouchg {} +
sudo rm -rf -- "$bad_backup"
```

Delete only top-level timestamped directories ending in `.interrupted` or `.inprogress`. Do **not** delete the sparsebundle, its `bands` directory, or completed histories ending in `.previous`.

Restart the backup after enough space has been recovered.

#### If you have the OSStatus Error 80

OSStatus Error 80 can happen when macOS is trying to reuse an existing Time Machine backup and stale local backup state gets in the way.

Try these steps:

1. Make sure the Time Machine backup is not mounted or in use on any Mac.
2. In Finder, open the SMB share and find the affected `.sparsebundle`.
3. Right-click the `.sparsebundle`, choose "Show Package Contents", and delete the `lock` file if one is present.
4. Open Keychain Access and delete entries that reference the affected `.sparsebundle` or `.sparsebund` name, especially matching entries in the System keychain.

If Keychain Access cannot remove the entries, use Terminal to find and delete the matching generic password entries. Replace the example sparsebundle name with your real one:

```bash
sudo security find-generic-password -l "Bob's MacBook Pro.sparsebundle"
sudo security delete-generic-password -l "Bob's MacBook Pro.sparsebundle"
```

The `-l` option matches the keychain item label. You can also use `-a` for an account name or `-s` for a service name if the label does not match.

If macOS is searching a different keychain, list the available keychains and pass the specific keychain path at the end of the command:

```bash
security list-keychains
security find-generic-password -l "Bob's MacBook Pro.sparsebundle" ~/Library/Keychains/login.keychain-db
sudo security find-generic-password -l "Bob's MacBook Pro.sparsebundle" /Library/Keychains/System.keychain
sudo security delete-generic-password -l "Bob's MacBook Pro.sparsebundle" /Library/Keychains/System.keychain
```

If it still fails, check Keychain Access for older Time Machine entries that refer to the same Time Capsule or backup and remove only entries you recognize as related to this backup.

#### Time Machine says the disk "does not support the necessary functions"

The full message is "The selected network backup disk does not support the required capabilities" (or "the necessary functions"). Time Machine needs SMB 3, and the usual cause is a line in this Mac's `/etc/nsmb.conf` that turns SMB 3 off, such as `protocol_vers_map=2` ([#181](https://github.com/jamesyc/TimeCapsuleSMB/issues/181), [#372](https://github.com/jamesyc/TimeCapsuleSMB/issues/372)). Checkup reports it in its This Mac section.

Check the file, and the one in your user folder:

```bash
cat /etc/nsmb.conf ~/Library/Preferences/nsmb.conf
```

Delete the `protocol_vers_map` line (`sudo nano /etc/nsmb.conf`), or the whole file if that line is all it has (`sudo rm /etc/nsmb.conf`). Then remove the disk in Time Machine settings and add it again; restart the Mac if it is still rejected. With the share mounted in Finder, `smbutil statshares -a` should show `SMB_VERSION` as `SMB_3.x`.

#### The Time Capsule doesn't show up in Finder

It should work with mDNS/Bonjour after you install. Try restarting the device and/or restarting your Mac.

If it disappeared after a macOS update (macOS 26.x/27): make sure **Advertise AFP over Bonjour** is off and run Install / Update Samba again. Those macOS versions treat a Time Capsule that advertises AFP as an SMB1-only server and hide it. v3.1.0 never advertises AFP unless you turn that setting on.

If Bonjour discovery stopped after weeks of working (SMB by IP still works): the device's own Bonjour responder (Apple's `mDNSResponder`) has died. Nothing on the device restarts it, so reboot the Time Capsule. `doctor` reports this as "Apple mDNSResponder is not running (reboot the device…)".

To check the device, run:

```bash
.venv/bin/tcapsule doctor
```

Then check Bonjour directly:

```bash
dns-sd -B _smb._tcp local.
```

To inspect discovery results from the tool itself, run:

```bash
.venv/bin/tcapsule discover --json
```

If the system is working normally, you should see an `_smb._tcp` service with the Time Capsule's current device name.

Finder is not always the best first diagnostic tool. The service can be up and correct even when Finder browsing is being slow or temperamental.

If Finder still does not connect:

1. Try connecting directly:
   ```
   smb://<advertised-host>.local/<share-name>
   ```

2. Use the IP address from your `.env` file if hostname resolution fails:
   ```
   smb://<yourtimecapsuleIP>/<share-name>
   ```

The direct address separates “Bonjour browsing did something odd” from “SMB itself is broken.”

#### The Time Capsule reset itself!

Unfortunately, there are some report of the device resetting itself during a `deploy`/Install. This appears to be a rare side effect. 

The good news is, although this is scary, it's harmless and usually only happens once. You can run `deploy`/Install again after it resets, and it should work fine. 

What we know about the cause: the AirPort settings live on the same tiny flash partition as our boot files. If that filesystem is unclean when the device boots (a power loss or reboot right after a write), the firmware recreates it, which wipes both our runtime and the AirPort settings (the device password survives). `deploy` therefore syncs and waits before every reboot; avoid rebooting the device within a few minutes of an AirPort Utility change or a power loss.

For more information, see https://github.com/jamesyc/TimeCapsuleSMB/issues/177

A device that goes offline and stays offline without resetting its settings is a different problem: see "Install says *Apple ACPd is broken*" below.

#### Install says "Apple ACPd is broken"

ACPd is Apple's AirPort service on the device: AirPort Utility, file sharing setup and every restart go through it. Occasionally it gets stuck. This is a bug in Apple's firmware, not in TimeCapsuleSMB. A stuck ACPd can leave the device off the network after a restart, even though its light may stay green, and AirPort Utility cannot reach it.

To fix it, unplug the device, wait 10 seconds, plug it back in, wait 2 minutes, then run Install or Checkup again.

Install, Uninstall, Disk Repair, turning SSH off and the firmware tools check ACPd before they change anything, and stop with "Nothing was changed" when it is stuck or has quit. If ACPd gets stuck during a restart that TimeCapsuleSMB asked for, such as the one at the end of an install, the app asks you to unplug the device, wait 10 seconds and plug it back in. It keeps waiting, and the command finishes once the device starts up. If the device has not come back 10 minutes after that request, the command stops with "Apple ACPd is broken". An install has already put the update in place, and it starts when the device starts up again. On a NetBSD 4 device (Gen 1-4) without the firmware startup hook, run Activate once it has started up.

#### Install or Activate says "Apple ACPd quit"

ACPd, Apple's AirPort service, stopped running on the device. Without it the device cannot read its disks or its settings, so file sharing cannot start, and AirPort Utility cannot reach the device either. This is a bug in Apple's firmware, not in TimeCapsuleSMB. It has been seen on Gen 1-4 Time Capsules right after an install starts file sharing.

If file sharing had already started, it keeps working, and Checkup says "Sharing may work now". The device still cannot be updated or restarted over the network until it is unplugged.

ACPd does not start again by itself. Unplug the device, wait 10 seconds, plug it back in, wait 2 minutes, then run Checkup. On a NetBSD 4 device (Gen 1-4) without the firmware startup hook, run Activate if Checkup says Samba is not running. Activate, Install and Checkup all check for this and stop within about 15 seconds, instead of waiting minutes for file sharing that cannot start.

#### I get a "MaSt" error

We use ACP `MaSt` to check what hard drives are connected to the device. If the error says **Apple ACPd is broken**, the disks were not the problem: ACPd itself did not answer. See the previous question.

If you see the message `No internal disk was detected after 10 MaSt queries spaced 3 seconds apart`, ACPd answered, but no hard drive showed up in any of the 10 checks. On a Time Capsule, `No internal disk was detected.` can also mean that only a USB drive showed up, and that the install cannot use that drive as it is now, because it is full or not formatted for a Mac, for example.

- If you are using an AirPort Extreme with an external hard drive, make sure it is plugged in.
- If you have a Time Capsule, the device did not find its internal hard drive. It looks for the drive only while it starts, so unplug the device, wait 10 seconds, plug it back in, wait 2 minutes and try again. If the drive still does not show up, check that it is connected and seated. Wipe Internal Disk cannot help here, because it needs a drive the device can see.

If a USB drive is connected to that Time Capsule, Install / Update Samba asks whether to install on it instead. Choose this only if you want file sharing to depend on the USB drive: it stops when the drive is unplugged. Once the internal drive is back, the next Install / Update Samba moves the install to it. The files you saved stay on the drive they are on.

If a drive is detected but is not formatted with HFS+, the message is `A disk was found, but no valid HFS partition was detected.` instead.

`The AirPort service on the device did not return its list of disks` means the check itself failed, so it says nothing about your hard drives. Wait a minute and try again. If it keeps happening, restart the device. If it happened partway through an install, Samba is stopped, and file sharing stays off until you run the install again.

#### I get "Error 22" or "Invalid Argument" errors

**Error 22 / Invalid Argument errors usually indicate disk corruption.** 

This is usually not directly related to TimeCapsuleSMB, and can happen from things like "rebooting without doing a disk sync". This sometimes happens if you reboot while Samba is writing files to disk. 

Usually, this is not a severe issue, and a `fsck` fixes the disk. 

To fix this:
1. Run the disk repair command:
   ```bash
   .venv/bin/tcapsule fsck
   ```

2. If `fsck` doesn't resolve the issue, you may need to:
   - Back up your data if possible
   - Erase the disk using Apple AirPort Utility
   - Re-run the TimeCapsuleSMB setup

#### My Gen 1-4 device is not working after every reboot

This is normal for **NetBSD 4 devices** (older Gen 1-4 Time Capsules). The firmware doesn't persist the `/etc` boot hook needed to auto-start Samba.

**Solution:** Run `tcapsule activate` after rebooting older stock devices. A normal `tcapsule deploy` handles this automatically by rebooting, waiting for SSH to return, and then activating the deployed runtime.

Alternatively, you can `flash` the boot hook. Use the macOS app, or run the `flash` python command. 

#### Deploy says SMB listing failed right after reboot

That can happen if the device has come back on the network but is still finishing startup. These old Time Capsule CPUs are not fast.

Wait a little, then run:

```bash
.venv/bin/tcapsule doctor
```

#### Samba stopped after erasing the disk

Erasing the disk in AirPort Utility also removes TimeCapsuleSMB's files from it. Checkup and `activate` then report that the Samba files are missing. Run “Install / Update Samba” in the app, or `.venv/bin/tcapsule deploy`, to put them back.

#### The disk is failing

Install / Update Samba, Uninstall, Disk Repair and Checkup read the device's kernel log for disk errors the disk could not recover from, and whether the device could read TimeCapsuleSMB's own files from the disk: a read error, or a read so slow that it ran out of time. When file sharing is off and Checkup finds either, it reports a failure: the disk is probably failing, reinstalling will not fix it, and file sharing and Time Machine will not work reliably on it. When file sharing still works, Checkup reports the kernel's errors since the device started as a warning that the disk may be failing, and names the disk as the internal disk or a USB disk when the device can tell which one. AirPort Utility may still show the disk as OK, because its own check does not catch these errors.

1. Copy off the files you need. If file sharing still works, copy them over the network now. Otherwise take the disk out of the device and connect it to a Mac with a SATA-to-USB adapter; macOS reads the disk as it is.
2. Replace the disk.
3. Erase the new disk in AirPort Utility, then run “Install / Update Samba” in the app, or `.venv/bin/tcapsule deploy`. Time Machine starts a new, full backup on it.

Install / Update Samba, Uninstall, Disk Repair and Wipe Internal Disk ask before they go on with such a disk. Their warning says the disk may be failing, and names it as the internal disk or a USB disk when the device can tell which one. It asks you to copy off your files first, then to restart the device in AirPort Utility (or unplug it for 10 seconds if it does not restart) and run Checkup to see whether the errors come back. A restart clears the kernel log, so a clean Checkup after one does not prove the disk is fine: the errors come back only when something reads the damaged part of the disk again. When the errors are on the internal disk, the warning adds that Wipe Internal Disk sometimes gets the disk working again if a bad sector is the cause, and that it deletes everything on the disk. From the command line, `--yes` prints the warning and goes on.

#### A Seagate disk reports 3.86 GB

A Seagate drive that cannot load its firmware from its own platters, usually because its heads or the firmware area on the platters failed, runs from the code in its chip instead. It then reports 8,089,950 sectors (3950 MiB, which Windows shows as 3.86 GB) whatever its real size, gives its plain Seagate model name without Apple's "APPLE HDD", and cannot read its first sector. The 2 TB and 3 TB Seagate drives in the AirPort Time Capsule (802.11ac) fail this way, and so do other Seagate models: [this Tom's Hardware thread](https://forums.tomshardware.com/threads/seagate-1tb-st1000vm002-unallocated-3-86-gb.3657800/) shows a 1 TB drive doing the same.

TimeCapsuleSMB treats an internal disk at exactly 3950 MiB as this failure. Checkup reports it even when a USB disk serves in its place. Wipe Internal Disk refuses it, and Install / Update Samba stops on it unless a USB disk can hold the files. Restarting the device or reinstalling does not bring the disk back. A SATA-to-USB adapter does not help either, because the drive reports the same 3.86 GB to a Mac.

1. If you need the files on the disk, do not erase it. A data recovery service may be able to get them back.
2. Replace the disk. iFixit has a guide for the [AirPort Time Capsule (802.11ac)](https://www.ifixit.com/Guide/Airport+Time+Capsule+A1470+Hard+Drive+Replacement/61924).
3. Erase the new disk in AirPort Utility, then run “Install / Update Samba” in the app, or `.venv/bin/tcapsule deploy`. Time Machine starts a new, full backup on it.

#### The disk is not responding

A disk operation on the device has waited for minutes without finishing, such as Apple's `mount_hfs` mounting the disk at startup. Apple's AirPort service waits for the disk too, so the device cannot be updated or restarted over the network, and AirPort Utility may say the AirPort service is not answering. Install / Update Samba, Uninstall, Disk Repair, Wipe Internal Disk and Activate refuse to start, with nothing changed, and Checkup names the stuck processes.

1. Unplug the device, wait 10 seconds and plug it back in. Wait 2 minutes, then try again.
2. If the disk stops responding again, it is probably failing. Copy off the files you need: connect a USB disk to a Mac, or take an internal disk out and connect it to a Mac with a SATA-to-USB adapter. Then replace the disk, erase the new one in AirPort Utility and run “Install / Update Samba”.

#### Disk Repair says fsck_hfs crashed

Apple's disk checker (`fsck_hfs`) ended with a crash signal, such as SIGBUS (exit status 138), before it finished. It usually crashes at the same place on the same volume, so another Disk Repair on the device will not get further; file sharing comes back with the restart that follows the repair. To repair the volume, connect the disk to a Mac (an internal disk through a SATA-to-USB adapter) and run First Aid in Disk Utility.

#### A folder with "(AFP)" in its name appeared

Nothing is wrong, and nothing in the folder was deleted. This happens only to names that end in a dot or a space.

TimeCapsuleSMB up to v3.9.0 stored such names differently from Apple's own file sharing (AFP). A disk used with both can hold two folders that both appear as `Notes.`, and a Mac could only open the one saved with TimeCapsuleSMB. The first time something is saved in that folder, or it is renamed, moved or deleted, the other one is renamed to `Notes. (AFP)`, so you can open it too. Finder can cause this without you changing anything, because it saves a hidden `.DS_Store` file in folders it shows.

What to do: look inside the `(AFP)` folder, move anything you want to keep into the normal folder, and delete the rest.

- Files are different. If a file was stored both ways, the first save, rename, move or delete of the one you can open also deletes the AFP copy.
- Deleting a folder that contains such a pair of folders can fail the first time, because the `(AFP)` folder has just appeared in it. Delete it again.

#### SSH does not turn on

Turning on SSH restarts the device. When that fails, Configure and “Enable SSH” tell three cases apart:

- **The device has not come back:** the device did not answer before the wait ended. Some Time Capsules stop partway through a restart and stay off the network, Wi-Fi included, until they are unplugged. If this Mac stayed on the device's network, the app says so after 6 minutes and suggests unplugging the device, and it keeps waiting while you do. If it could not tell, check that this Mac is on the device's network first. Then unplug the device, wait 10 seconds, plug it back in, wait 2 minutes, and try again. If your network blocks Bonjour, the device may instead be back at a new address: look for it in your router's list of connected devices.
- **SSH did not turn on:** the device restarted and is back, but SSH stayed off for 4 minutes after that. Try again; if it still does not turn on, unplug the device, wait 10 seconds and plug it back in, then try again after 2 minutes.
- **This Mac moved to another network:** while the device restarted, macOS joined another network it knows, such as an iPhone hotspot, and stayed on it, so TimeCapsuleSMB could not see the device come back. Connect the Mac to the device's network again. Then, in Configure, try again: if SSH turned on, it does not restart the device again. After “Enable SSH”, run a Checkup instead. The same can happen at any restart, such as the one at the end of an install.

## Security and Privacy

#### Is this secure?

It's *probably* fine for a home network, but if you're very sensitive about security this is not the software for you. Use at your own risk. It's using a build of Samba 4.25.4 currently.

#### Can I keep separate private folders for different Time Capsule users?

Not in the same way as the original Time Capsule user-folder mode. TimeCapsuleSMB currently uses the Time Capsule device password for SMB access, and anyone who can connect to the share can see and delete the backup bundles.

For privacy, turn on Time Machine encryption for each Mac. Other household members may still see or delete the `.sparsebundle` file if they have SMB access, but they should not be able to open the backup contents without the encryption password.

#### What files are added to the Time Capsule?

The `deploy` script installs files in:
- `/mnt/Flash` on the Time Capsule (boot files)
  - `/mnt/Flash/rc.local`
  - `/mnt/Flash/boot.sh`
  - `/mnt/Flash/service`
  - `/mnt/Flash/dfree.sh`
  - `/mnt/Flash/tcapsulesmb.conf`
- `.samba4` folder on the root of the hard drive (which contains Samba files)

All other files/folders are stored on ramdisks and will be deleted after a reboot.

Inside `.samba4/private` you may find legacy `xattr.tdb` rows awaiting a later
deploy with their disk attached, or `xattr.tdb.orphaned.N` quarantines preserved
for recovery. A quarantine also holds any Mac metadata value larger than the
3,802 bytes one HFS attribute can store (Apple's firmware cannot store it
either); deploy lists those files, and a `._` file holding such a value is kept. Migration runs during deploy only. Boot and hotplug do not run it;
attach missing disks and rerun deploy to migrate their metadata. Older
`xattr-migration-completed.txt` files are ignored. See DETAIL.md for the storage
and conflict rules.

The `uninstall` script removes these managed files and optionally reboots the device, which gets rid of all the other files. 

## Getting Help

#### Where can I get help?

If you find any problems, please [file an issue here](https://github.com/jamesyc/TimeCapsuleSMB/issues). The developer is actively working on improvements.

#### What information should I include when reporting issues?

When filing an issue, please include:
1. Your Time Capsule model
2. macOS version you're using
3. Output of `tcapsule doctor`
4. Any error messages you're seeing
5. Steps to reproduce the problem

#### How do I get logs from my Mac?

Run:
```
mkdir -p /tmp/tm-debug
log stream --style compact --level debug --predicate '
  process IN {"backupd","backupd-helper","diskimagesiod","diskarbitrationd","NetAuthSysAgent"} OR
  process == "kernel" OR
  subsystem CONTAINS[c] "TimeMachine" OR
  subsystem CONTAINS[c] "smb"
  ' >> /tmp/tm-debug/tm-live.log 2>&1
```

The logs are then located at `/tmp/tm-debug/tm-live.log`

## Advanced Topics

#### Can I rebuild the binaries myself?

Yes! If you want to rebuild `smbd` yourself, run the scripts in `build/` on a NetBSD machine. The binaries are statically compiled, so you don't need anything else on the Time Capsule.

#### Can I customize the configuration?

In the macOS app, each saved device has advanced settings for the managed SMB runtime. These settings are saved to the local device profile first. Run **Install / Update** afterward to push runtime-affecting changes to the Time Capsule.

- **Mount wait**: default `30`. How long deploy, uninstall, fsck, and related operations wait for the AirPort disk to wake and mount.
- **ATA idle**: default `300`, at most `86400` (one day). Sets how many seconds the internal disk may go unused before it stops; `0` turns this timer off. The drive holds at most 5.5 hours, so a longer time runs as 5.5 hours. What it changes depends on the model ([measurements](DETAIL.md#when-the-internal-disk-stops)):
  - 5th generation: the disk stops after the time you set. TimeCapsuleSMB also stops Apple's statsd, which would otherwise wake the disk about once an hour.
  - 1st to 4th generation: Apple's firmware can stop an idle disk by itself after about 3 minutes. On the 4th generation model we tested, our timer made no difference we could measure, and `0` did not keep the disk running.
- **NBNS**: always on. Apple's native NetBIOS name responder runs automatically so older SMB/Windows-style network browsing can find the device.
- **Share internal disk root**: default off. When off, the internal disk share points at the managed `ShareRoot` folder. When on, it shares the whole internal disk root. External disks still share their mounted root.
- **Allow SMB Share Browsing**: default off. Relaxes anonymous browse restrictions so clients can enumerate shares more easily. Shares still require authentication.
- **Advertise AFP over Bonjour**: default off — leave it off; macOS 26.x/27 hides Time Capsules that advertise AFP. When off, Time Machine ADisk records advertise SMB-only `adVF=0x82`. When on, `_afpovertcp` is registered too and ADisk records use AFP+SMB `adVF=0x83`. Apple's AFP server stays running with either setting; this option controls advertising only. Which interfaces get SMB/ADISK follows the AirPort Utility switches (LAN always; WAN and guest only in router mode with "share disks over WAN"), the same way Apple's own file servers did.
- **Allow Any SMB Protocol**: default off. Offers SMB1 and accepts NTLMv1 logins, both insecure. Leave off unless an old client needs SMB1.
- **Enable debug logging**: default off. Enables verbose smbd/mDNS logging on the device. Use only for troubleshooting because it slows the device down and writes more logs.
- **Use Netatalk metadata**: default on. Selects the preferred legacy migration representation (`fruit:metadata = netatalk`); if unchecked, it selects `stream`. HFS runtime metadata is native after migration, while this setting remains the backend choice for a future non-HFS filesystem.

Share names and Bonjour names still come from the Time Capsule itself. For most users, the defaults are recommended.

#### Can I run my own script at boot?

Yes. Put a script at `/mnt/Flash/rc.user` on the device and make it executable. `boot.sh` starts it in the background at boot or when you run Activate, and it runs alongside Samba. TimeCapsuleSMB never installs, changes or removes the file, so it survives Install / Update Samba and Uninstall. Apple's firmware can still wipe the flash, so keep a copy on your Mac.

The flash is small, with roughly 500 KiB free, so keep the script and anything it stores small, and never write logs there. Many of Apple's programs are hard links to one binary, so replace one only with a rename. [DETAIL.md](DETAIL.md#the-optional-user-hook) has the details.

## Maintenance

#### How do I update TimeCapsuleSMB?

Download a new zip file from the releases page: https://github.com/jamesyc/TimeCapsuleSMB/releases

If using the macOS app, just open the app and click "Install / Update Samba". 

To use git to update to a newer version:
1. `git pull` in the TimeCapsuleSMB folder
2. Run `tcapsule deploy` again
3. Run `tcapsule doctor` to verify

#### How do I completely remove TimeCapsuleSMB?

For the macOS app, click "Uninstall" in the Maintenance section.

To remove TimeCapsuleSMB:
```bash
.venv/bin/tcapsule uninstall
```

This removes the managed payload and boot files. After a reboot, your Time Capsule will be restored to its factory condition (though Apple SMB/AFP settings may vary).

#### What if I want to keep the project folder but remove it from my Mac?

The deployed runtime can keep working without the local TimeCapsuleSMB folder, because the managed runtime files are stored on the Time Capsule. Keep the local folder if you want to update, redeploy, run `doctor`, run `fsck`, activate older Gen 1-4 devices, or uninstall cleanly.

#### What about the `flash` command?

The `flash` command will flash a NetBSD 4 device to automatically run `/mnt/Flash/rc.local` after reboot without running `activate`. This is the only command that's dangerous and can permanently brick your device, so use at your own caution. That being said, I added a lot of safety checks to `flash`, and I do not have any reports of it permanently bricking a device.
