from __future__ import annotations

import unittest

from tests.device_ps import ps_row, stop_stuck_line
from timecapsulesmb.device.processes import (
    StuckProcess,
    disk_jobs_running,
    disk_io_stalls,
    kernel_memory_waits,
    preflight_stalls,
    manager_unnamed_stuck_count,
    stop_failure,
    stuck_processes,
)

# PROCESS_SNAPSHOT_COMMAND rows: only service and diskd rows carry a command
# line.
SMBD_PARENT = ps_row(457, "smbd", ppid=146, stat="I", sl=20, wchan="select")
NETBSD6_KERNEL = ps_row(0, "system", ppid=0, stat="DKl", wchan="uvm")
NETBSD4_KERNEL_THREAD = ps_row(5, "amc6821c_thread", ppid=0, pgid=0, stat="DK", sl=127, wchan="amc6821c")
ZOMBIE = ps_row(97, "wcifsnd", ppid=119, pgid=2, stat="Z")
RUNNING = ps_row(3166, "smbd", ppid=457, pgid=457, stat="R")


def manager_row(words: str) -> str:
    return ps_row(146, "service", f"service: role=manager {words}".rstrip(), pgid=2, sl=1, wchan="select")


def row(pid: int, state: str, sleep: str, wchan: str, name: str) -> str:
    return ps_row(pid, name, ppid=457, pgid=457, stat=state, sl=int(sleep), wchan=wchan)


class StuckProcessesTests(unittest.TestCase):
    def test_reports_process_asleep_uninterruptibly_for_the_threshold(self) -> None:
        output = "\n".join([SMBD_PARENT, row(3166, "D", "120", "biowait", "smbd"), RUNNING])

        self.assertEqual(stuck_processes(output), [StuckProcess(3166, "smbd", "biowait", 120)])

    def test_ignores_uninterruptible_sleep_shorter_than_threshold(self) -> None:
        # A process doing slow disk I/O wakes between requests, and every wake
        # resets the kernel's sleep time.
        self.assertEqual(stuck_processes(row(3166, "D", "119", "biowait", "smbd")), [])

    def test_ignores_interruptible_sleeps_however_long(self) -> None:
        output = "\n".join([row(10, "I", "127", "select", "smbd"), row(11, "S", "127", "kqueue", "sshd")])

        self.assertEqual(stuck_processes(output), [])

    def test_ignores_kernel_threads_which_always_sleep_uninterruptibly(self) -> None:
        self.assertEqual(stuck_processes("\n".join([NETBSD6_KERNEL, NETBSD4_KERNEL_THREAD])), [])

    def test_ignores_running_and_zombie_processes(self) -> None:
        self.assertEqual(stuck_processes("\n".join([RUNNING, ZOMBIE])), [])

    def test_keeps_state_modifiers_after_d(self) -> None:
        # Session leaders and foreground processes add s or + after the state.
        output = "\n".join([row(20, "Ds", "121", "vnlock", "sh"), row(21, "D+", "127", "tstile", "tail")])

        self.assertEqual(
            stuck_processes(output),
            [StuckProcess(20, "sh", "vnlock", 121), StuckProcess(21, "tail", "tstile", 127, capped=True)],
        )

    def test_reports_every_stuck_process_in_listing_order(self) -> None:
        output = "\n".join(
            [
                row(30, "D", "127", "biowait", "smbd"),
                SMBD_PARENT,
                row(31, "D", "125", "needbuf", "service"),
            ]
        )

        self.assertEqual(
            [process.pid for process in stuck_processes(output)],
            [30, 31],
        )

    def test_skips_short_and_malformed_rows(self) -> None:
        output = "\n".join(["", "garbage", "  x 1 1 D 127 biowait 0:00.00 smbd", "  40 1 1 D many biowait 0:00.00 smbd",
                            "  41 1 1 D 127 biowait 0:00.00"])

        self.assertEqual(stuck_processes(output), [])

    def test_marks_sleep_at_ps_display_cap(self) -> None:
        stuck = stuck_processes(row(3166, "D", "127", "biowait", "smbd"))

        self.assertEqual(stuck, [StuckProcess(3166, "smbd", "biowait", 127, capped=True)])
        self.assertEqual(stuck[0].describe(), "smbd (pid 3166) waiting on biowait for 127+ s")
        self.assertEqual(
            StuckProcess(3166, "smbd", "biowait", 75).describe(),
            "smbd (pid 3166) waiting on biowait for 75 s",
        )

    def test_reads_waits_that_keep_waking_from_the_manager_title(self) -> None:
        # needbuf wakes four times a second, so ps shows a sleep time near 0.
        output = "\n".join(
            [
                manager_row("stuck=3166:smbd:needbuf:600,359:mDNSResponder:tstile:75"),
                row(3166, "D", "0", "needbuf", "smbd"),
            ]
        )

        stuck = stuck_processes(output)

        self.assertEqual(
            stuck,
            [StuckProcess(3166, "smbd", "needbuf", 600), StuckProcess(359, "mDNSResponder", "tstile", 75)],
        )
        self.assertEqual(stuck[0].describe(), "smbd (pid 3166) waiting on needbuf for 600 s")

    def test_manager_title_takes_precedence_over_ps_for_the_same_pid(self) -> None:
        output = "\n".join([row(3166, "D", "127", "biowait", "smbd"), manager_row("stuck=3166:smbd:biowait:900")])

        self.assertEqual(stuck_processes(output), [StuckProcess(3166, "smbd", "biowait", 900)])

    def test_manager_title_with_hostname_wait_and_more_than_it_names(self) -> None:
        output = manager_row("waiting=hostname stuck=40:smbd:biowait:121,41:smbd:biowait:121,+3")

        self.assertEqual([process.pid for process in stuck_processes(output)], [40, 41])
        self.assertEqual(manager_unnamed_stuck_count(output), 3)

    def test_unnamed_count_is_zero_without_a_manager_title_or_overflow(self) -> None:
        self.assertEqual(manager_unnamed_stuck_count(row(3166, "D", "127", "biowait", "smbd")), 0)
        self.assertEqual(manager_unnamed_stuck_count(manager_row("stuck=40:smbd:biowait:121")), 0)
        self.assertEqual(manager_unnamed_stuck_count(manager_row("")), 0)
        self.assertEqual(manager_unnamed_stuck_count(manager_row("stuck=40:smbd:biowait:121,+x")), 0)

    def test_ignores_manager_title_without_stuck_and_malformed_entries(self) -> None:
        output = "\n".join(
            [
                manager_row(""),
                manager_row("stuck=x:smbd:biowait:61,42:smbd:biowait,43:smbd:biowait:soon"),
            ]
        )

        self.assertEqual(stuck_processes(output), [])

    def test_only_the_manager_title_is_read(self) -> None:
        discovery = ps_row(911, "service", "service: role=discovery stuck=1:x:y:99", ppid=146, sl=1, wchan="select")

        self.assertEqual(stuck_processes(discovery), [])


if __name__ == "__main__":
    unittest.main()


class DiskIoStallTests(unittest.TestCase):
    """A stuck process that waits for the disk: one on a disk I/O wait
    channel, or a program that only ever works on a disk."""

    def test_a_process_on_a_disk_io_wait_channel_is_a_stall(self) -> None:
        for wchan in ("biowait", "biolock", "genput"):
            with self.subTest(wchan=wchan):
                self.assertEqual(
                    disk_io_stalls(row(3166, "D", "127", wchan, "smbd")),
                    [StuckProcess(3166, "smbd", wchan, 127, capped=True)],
                )

    def test_a_disk_program_stuck_on_any_wait_channel_is_a_stall(self) -> None:
        # The field cases: mount_hfs on a buffer at every boot, and diskd
        # behind a vnode lock while smbd waits on the same disk.
        for name, wchan in (("mount_hfs", "biolock"), ("diskd", "vnlock"), ("fsck_hfs", "tstile"), ("newfs_hfs", "vnlock")):
            with self.subTest(name=name):
                self.assertEqual([p.name for p in disk_io_stalls(row(421, "D", "127", wchan, name))], [name])

    def test_a_disk_program_waiting_for_kernel_memory_still_holds_up_the_disk(self) -> None:
        # diskd answers MaSt and ACPd's calls, and cannot while it sleeps.
        for name in ("diskd", "mount_hfs", "fsck_hfs", "newfs_hfs"):
            with self.subTest(name=name):
                stalls = disk_io_stalls(row(377, "D", "127", "vmmapva", name))
                self.assertEqual([p.name for p in stalls], [name])
                self.assertEqual(kernel_memory_waits(stalls), stalls)
        titled = disk_io_stalls(manager_row("stuck=377:diskd:vmmapva:600"))
        self.assertEqual(titled, [StuckProcess(377, "diskd", "vmmapva", 600)])

    def test_another_process_waiting_for_kernel_memory_is_stuck_but_holds_up_no_disk(self) -> None:
        listing = "\n".join([row(3166, "D", "127", "vmmapva", "smbd"), row(359, "D", "125", "tstile", "mDNSResponder")])
        self.assertEqual([p.pid for p in kernel_memory_waits(stuck_processes(listing))], [3166])
        self.assertEqual(disk_io_stalls(listing), [])

    def test_a_preflight_refuses_the_disk_stalls_and_every_wait_for_kernel_memory(self) -> None:
        # Any process waiting for kernel memory, disk program or not, beside
        # the disk stalls; another wait that is neither stays out.
        listing = "\n".join([
            row(3166, "D", "127", "vmmapva", "smbd"),
            row(359, "D", "125", "tstile", "mDNSResponder"),
            row(421, "D", "127", "biolock", "mount_hfs"),
            row(377, "D", "127", "vmmapva", "diskd"),
        ])
        self.assertEqual([p.pid for p in preflight_stalls(listing)], [3166, 421, 377])
        self.assertEqual([p.pid for p in disk_io_stalls(listing)], [421, 377])

    def test_a_preflight_leaves_out_a_memory_wait_under_the_stuck_threshold(self) -> None:
        # The kernel's sleep count resets at every wake-up: one that has not
        # lasted STUCK_SLEEP_SECONDS may still be served.
        listing = "\n".join([row(3166, "D", "119", "vmmapva", "smbd"), row(3170, "S", "127", "vmmapva", "smbd")])
        self.assertEqual(preflight_stalls(listing), [])

    def test_a_preflight_refuses_a_memory_wait_the_manager_title_names(self) -> None:
        listing = manager_row("stuck=3166:smbd:vmmapva:600")
        self.assertEqual(preflight_stalls(listing), [StuckProcess(3166, "smbd", "vmmapva", 600)])
        self.assertEqual(disk_io_stalls(listing), [])

    def test_a_disk_stall_the_manager_title_names_counts(self) -> None:
        listing = manager_row("stuck=3166:smbd:biowait:600")
        self.assertEqual(disk_io_stalls(listing), [StuckProcess(3166, "smbd", "biowait", 600)])

    def test_only_the_disk_stalls_are_returned(self) -> None:
        listing = "\n".join([
            row(359, "D", "125", "tstile", "mDNSResponder"),
            row(421, "D", "127", "biolock", "mount_hfs"),
        ])
        self.assertEqual([p.pid for p in stuck_processes(listing)], [359, 421])
        self.assertEqual([p.pid for p in disk_io_stalls(listing)], [421])

    def test_other_stuck_processes_and_short_or_interruptible_disk_waits_are_not_stalls(self) -> None:
        for listing in (
            row(359, "D", "125", "tstile", "mDNSResponder"),
            row(8893, "I", "127", "lockf", "smbd"),
            row(3166, "D", "60", "biowait", "smbd"),
            row(421, "S", "127", "biolock", "mount_hfs"),
            NETBSD4_KERNEL_THREAD,
            SMBD_PARENT,
        ):
            with self.subTest(listing=listing):
                self.assertEqual(disk_io_stalls(listing), [])


class StopFailureTests(unittest.TestCase):
    """What a failed stop left (its tc-stop lines), stuck on the disk by
    disk_io_stalls' rule or still exiting. The scripts that print the lines
    run in tests/test_appliance_process_shutdown.py."""

    def test_a_process_left_on_a_disk_wait_for_minutes_makes_the_stop_stuck(self) -> None:
        for wchan in ("biowait", "biolock", "genput"):
            with self.subTest(wchan=wchan):
                failure = stop_failure(stop_stuck_line(41, "smbd", sl=120, wchan=wchan))
                self.assertTrue(failure.stuck)
                self.assertEqual(failure.disk_waits, (StuckProcess(41, "smbd", wchan, 120),))

    def test_a_disk_program_left_asleep_for_minutes_on_any_wait_is_stuck(self) -> None:
        # diskd's TERM deadlock with ACPd leaves it asleep on the network.
        self.assertTrue(stop_failure(stop_stuck_line(55, "diskd", wchan="netio")).stuck)

    def test_any_other_process_left_is_a_busy_stop(self) -> None:
        for line in (
            # Asleep on the disk, but not for minutes: still writing.
            stop_stuck_line(41, "smbd", sl=119),
            # Stuck for minutes, but not on the disk.
            stop_stuck_line(41, "smbd", wchan="tstile"),
            # A kernel thread always sleeps this way.
            stop_stuck_line(5, "amc6821c_thread", stat="DK"),
            # Still exiting after SIGTERM.
            stop_stuck_line(33, "service", stat="S", sl=4, wchan="wait"),
            stop_stuck_line(30, "service", stat="R", sl=0, wchan="-"),
        ):
            with self.subTest(line=line):
                failure = stop_failure(line)
                self.assertFalse(failure.stuck)
                self.assertEqual(failure.disk_waits, ())

    def test_one_disk_wait_among_busy_processes_makes_the_stop_stuck(self) -> None:
        output = "\n".join([
            "process manager did not stop; retry after its active work finishes",
            stop_stuck_line(30, "service", stat="S", sl=0, wchan="wait"),
            stop_stuck_line(41, "smbd", sl=127, wchan="biowait"),
        ])
        failure = stop_failure(output)
        self.assertEqual([p.pid for p in failure.left], [30, 41])
        self.assertTrue(failure.stuck)
        self.assertEqual(failure.debug_fields(), {"stop_stuck": [
            {"comm": "service", "stat": "S", "sl": 0, "wchan": "wait"},
            {"comm": "smbd", "stat": "D", "sl": 127, "wchan": "biowait"},
        ]})

    def test_a_busy_stop_goes_to_telemetry_as_stop_busy(self) -> None:
        failure = stop_failure(stop_stuck_line(33, "service", stat="S", sl=4, wchan="wait"))
        self.assertEqual(failure.debug_fields(), {"stop_busy": [{"comm": "service", "stat": "S", "sl": 4, "wchan": "wait"}]})

    def test_the_manager_left_makes_the_stop_stuck_without_a_disk_wait(self) -> None:
        # The service stop's supervisor, after its budget; or a service it
        # never read, which may be the manager.
        for line in (
            stop_stuck_line(30, "service", stat="S", sl=0, wchan="wait", label="manager"),
            stop_stuck_line(32, "sh", stat="S", sl=0, wchan="wait", label="manager"),
            stop_stuck_line(41, "service", sl=3, label="unreadable"),
        ):
            with self.subTest(line=line):
                failure = stop_failure(line)
                self.assertEqual(failure.disk_waits, ())
                self.assertTrue(failure.supervisor_left)
                self.assertTrue(failure.stuck)

    def test_workers_boot_scripts_and_unread_shells_left_are_busy(self) -> None:
        for line in (
            stop_stuck_line(33, "service", stat="S", sl=4, wchan="wait", label="service"),
            stop_stuck_line(34, "sh", stat="S", sl=0, wchan="wait", label="boot"),
            stop_stuck_line(40, "sh", sl=3, label="unreadable"),
        ):
            with self.subTest(line=line):
                failure = stop_failure(line)
                self.assertFalse(failure.supervisor_left)
                self.assertFalse(failure.stuck)

    def test_the_label_goes_to_telemetry_when_the_stop_gave_one(self) -> None:
        output = "\n".join([
            stop_stuck_line(30, "service", stat="S", sl=0, wchan="wait", label="manager"),
            stop_stuck_line(41, "smbd", stat="S", sl=0, wchan="select"),
        ])
        self.assertEqual(stop_failure(output).debug_fields(), {"stop_stuck": [
            {"comm": "service", "stat": "S", "sl": 0, "wchan": "wait", "label": "manager"},
            {"comm": "smbd", "stat": "S", "sl": 0, "wchan": "select"},
        ]})

    def test_lines_from_a_terminal_keep_their_carriage_returns(self) -> None:
        # Disk Repair runs its script on a terminal: CR LF line ends.
        output = f"process smbd did not stop\r\n{stop_stuck_line(40, 'smbd')}\r\n"
        self.assertTrue(stop_failure(output).stuck)

    def test_only_a_whole_line_counts(self) -> None:
        # A timed-out command's summary quotes the script on one line; the
        # human lines name processes but carry no row; a malformed line is
        # no row either.
        line = stop_stuck_line(40, "smbd")
        for output in (
            "",
            "process smbd did not stop",
            "job tc-xattr-hfs-mi (pid 18) did not stop",
            f"Timed out waiting for ssh command to finish: /bin/sh -c '{line}'",
            f"  echo \"{line}\" >&2",
            'tc-stop: stuck pid=$stop_pid comm=$stop_ucomm stat=$stop_stat sl=$stop_sl wchan=$stop_wchan',
            "tc-stop: stuck pid=40 comm=smbd stat=D sl=127",
            f"{line} extra",
            f"{line} label=",
            f"{line} label=manager extra",
        ):
            with self.subTest(output=output):
                self.assertIsNone(stop_failure(output))


class DiskJobsRunningTests(unittest.TestCase):
    """Apple's disk checkers, matched by name alone: the listing reads no
    command line for them."""

    def test_every_fsck_program_is_a_disk_check_whatever_its_state(self) -> None:
        # A repair is busy on the disk: in D for moments, running, or asleep
        # between reads. So is a format, which a restart would cut off too.
        for name, stat in (("fsck_hfs", "D"), ("fsck_hfs", "R"), ("fsck_msdos", "S"), ("fsck_exfat", "S"), ("fsck", "I"),
                           ("newfs_hfs", "D"), ("newfs_hfs", "S")):
            with self.subTest(name=name, stat=stat):
                listing = ps_row(4211, name, ppid=4200, stat=stat, sl=2, wchan="biowait" if stat == "D" else "-")
                self.assertEqual([(p.pid, p.ucomm) for p in disk_jobs_running(listing)], [(4211, name)])

    def test_only_the_checkers_in_a_listing_are_returned(self) -> None:
        listing = "\n".join([
            SMBD_PARENT,
            ps_row(4200, "sh", stat="S"),
            ps_row(4211, "fsck_hfs", ppid=4200, stat="R"),
            ps_row(379, "diskd", "/usr/libexec/diskd -i lo0 -d local.", stat="S"),
        ])
        self.assertEqual([p.describe() for p in disk_jobs_running(listing)], ["fsck_hfs (pid 4211)"])

    def test_a_reaped_checker_or_another_program_is_not_a_disk_check(self) -> None:
        for listing in (
            ps_row(4211, "fsck_hfs", ppid=379, stat="Z"),
            ps_row(4212, "newfs_hfs", ppid=379, stat="Z"),
            ps_row(4213, "mount_hfs", ppid=379, stat="S"),
            ps_row(4214, "xfsck", stat="S"),
            "",
        ):
            with self.subTest(listing=listing):
                self.assertEqual(disk_jobs_running(listing), [])

    def test_diskds_other_erase_and_mount_steps_count_when_asked(self) -> None:
        # Wipe Internal Disk asks: it writes the disk itself. Only diskd's own
        # count, through its sh too, so our own gpt never looks like an erase.
        listing = "\n".join([
            ps_row(379, "diskd", "/usr/libexec/diskd -i lo0 -d local.", stat="S"),
            ps_row(500, "sh", ppid=379, stat="S"),
            ps_row(501, "newfs_hfs", ppid=500, stat="D", wchan="biowait"),
            ps_row(502, "mount_hfs", ppid=379, stat="S"),
            ps_row(503, "umount", ppid=379, stat="Z"),
            ps_row(600, "sh", stat="S"),
            ps_row(601, "gpt", ppid=600, stat="S"),
            ps_row(602, "fsck_hfs", ppid=600, stat="R"),
        ])
        self.assertEqual([p.describe() for p in disk_jobs_running(listing, diskd_jobs=True)],
                         ["newfs_hfs (pid 501)", "mount_hfs (pid 502)", "fsck_hfs (pid 602)"])
        self.assertEqual([p.describe() for p in disk_jobs_running(listing)], ["newfs_hfs (pid 501)", "fsck_hfs (pid 602)"])


class ListedWithoutCommandLinesTests(unittest.TestCase):
    """The snapshot reads command lines only for service and diskd processes."""

    def snapshot(self, processes: list[dict[str, object]]) -> tuple[str, list[str]]:
        import subprocess
        import tempfile
        from pathlib import Path

        from tests.device_ps import FakePs
        from timecapsulesmb.device.processes import PROCESS_SNAPSHOT_COMMAND

        with tempfile.TemporaryDirectory() as tmp:
            fake = FakePs(Path(tmp), processes)
            result = subprocess.run(
                fake.install(PROCESS_SNAPSHOT_COMMAND).replace("sleep 1", ":"), shell=True, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout, fake.command_reads()

    def test_finds_stuck_processes_and_the_manager_title_without_reading_other_command_lines(self) -> None:
        from tests.device_ps import process
        from timecapsulesmb.device.acpd import acpd_stuck_children
        from timecapsulesmb.device.processes import smbd_lock_waits

        output, reads = self.snapshot([
            process("146 S service service: role=manager started=3 stuck=900:smbd:needbuf:300,+2", ppid="1", pgid="2"),
            process("3166 D smbd /mnt/Memory/samba4/sbin/smbd -F", ppid="457", sl="127", wchan="biowait"),
            process("3167 I smbd /mnt/Memory/samba4/sbin/smbd -F", ppid="457", sl="40", wchan="lockf"),
            process("200 S ACPd /usr/sbin/ACPd", ppid="1"),
            process("201 S ACPd /usr/sbin/ACPd", ppid="200", wchan="nanoslp"),
            process("559 S diskd /sbin/diskd -i lo0 -d local.", ppid="1"),
        ])

        self.assertEqual(reads, ["146", "559"])
        self.assertEqual(stuck_processes(output), [
            StuckProcess(900, "smbd", "needbuf", 300),
            StuckProcess(3166, "smbd", "biowait", 127, capped=True),
        ])
        self.assertEqual(manager_unnamed_stuck_count(output), 2)
        self.assertEqual(smbd_lock_waits(output, 30), [3167])
        self.assertEqual(acpd_stuck_children(output), [201])

    def test_a_manager_asleep_in_the_kernel_is_kept_unread_and_reported_when_stuck(self) -> None:
        from tests.device_ps import process

        output, reads = self.snapshot([
            process("146 D service service: role=manager", ppid="1", sl="127", wchan="vmmapbsy", stat_later="D"),
        ])

        self.assertEqual(reads, [])
        self.assertEqual(stuck_processes(output), [StuckProcess(146, "service", "vmmapbsy", 127, capped=True)])
        self.assertEqual(manager_unnamed_stuck_count(output), 0)


class UnreadableServiceTests(unittest.TestCase):
    def test_lists_live_service_processes_whose_command_lines_were_not_read(self) -> None:
        from timecapsulesmb.device.processes import UNREADABLE_COMMAND, service_role_processes, service_unreadable

        rows = "\n".join([
            ps_row(10, "service", UNREADABLE_COMMAND, stat="D"),
            ps_row(11, "service", UNREADABLE_COMMAND, stat="Z"),
            # diskd's command line is read too, and can be unreadable.
            ps_row(12, "diskd", UNREADABLE_COMMAND, stat="D"),
            ps_row(13, "service", "service: role=manager"),
            ps_row(14, "service", "(service)"),
            ps_row(15, "service"),
        ])

        self.assertTrue(service_unreadable(rows))
        # A zombie, another program, or a command line that was read: none.
        self.assertFalse(service_unreadable("\n".join(rows.splitlines()[1:])))
        # An unread row holds no role.
        self.assertEqual([process.pid for process in service_role_processes(rows, "manager")], [13])


class ReadLockWaitsTests(unittest.TestCase):
    """read_lock_waits reads lock_waiters_command output: the service's
    register lines for each smbd in lockf, then fstat's rows for them."""

    HEADER = "USER     CMD          PID   FD MOUNT       INUM MODE         SZ|DV R/W"
    FSTAT = [
        HEADER,
        "root     smbd        7652   wd /             2 drwxr-xr-x     512 r",
        "root     smbd        7652    9 /mnt/Locks     7 -rw-r--r--    8192 rw",
        "root     smbd        7652   12 /Volumes/dk2 48811 -rw-rw-rw-  921344 r",
        "root     smbd        7652   13* /mnt/Locks     5 -rw-r--r--   12288 rw",
        "root     smbd        7652   14* unix stream c2859340 <-> c280f500",
        HEADER,
        "root     smbd        1894   12 /mnt/Locks     9 -rw-r--r--    8192 rw",
        "root     smbd        1894  377 /Volumes/dk2 50001 -rw-rw-rw-    4096 rw",
    ]

    def read(self, *register_lines: str):
        from timecapsulesmb.device.processes import read_lock_waits

        return read_lock_waits("\n".join([*register_lines, *self.FSTAT]))

    def test_a_flock_on_a_data_file_names_the_descriptor_and_its_file(self) -> None:
        line = "7652 wchan=lockf spsr=60000010 r0=0000000c r1=00000002 r2=beef0000 r3=00000011 pc=0012abcd"
        calls, evidence = self.read(line)

        self.assertEqual(calls, [{
            "pid": 7652, "call": "flock LOCK_EX", "fd": 12,
            "file": "/Volumes/dk2 48811 -rw-rw-rw- 921344 r",
        }])
        # Only the descriptor the call names: not the cwd, the TDBs or the socket.
        self.assertEqual(evidence.splitlines(), [line, self.HEADER, self.FSTAT[3]])

    def test_a_tdb_record_lock_wait_is_fcntl_f_setlkw(self) -> None:
        # fstat marks a close-on-exec descriptor with *; the same number in
        # another process is another file.
        calls, evidence = self.read(
            "7652 wchan=lockf spsr=20000010 r0=0000000d r1=00000009 r2=7fffd000 r3=00000000 pc=00034560",
            "1894 wchan=lockf spsr=20000010 r0=0000000c r1=00000009 r2=7fffd000 r3=00000000 pc=00034560",
        )

        self.assertEqual([(c["pid"], c["call"], c["fd"], c["file"]) for c in calls], [
            (7652, "fcntl F_SETLKW", 13, "/mnt/Locks 5 -rw-r--r-- 12288 rw"),
            (1894, "fcntl F_SETLKW", 12, "/mnt/Locks 9 -rw-r--r-- 8192 rw"),
        ])
        self.assertEqual(evidence.splitlines()[2:], [self.HEADER, self.FSTAT[7], self.FSTAT[4]])

    def test_a_shared_flock_is_named_as_one(self) -> None:
        calls, evidence = self.read("7652 wchan=lockf spsr=00000010 r0=0000000c r1=00000001 r2=00000000 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"]), ("flock LOCK_SH", 12))

    def test_asleep_inside_apples_xattr_call_takes_the_descriptor_from_r1(self) -> None:
        # syscall(377, fd, name, value): the kernel sleeps in lockf inside it.
        calls, evidence = self.read("7652 wchan=lockf spsr=00000010 r0=00000179 r1=0000000c r2=00012000 r3=00013000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"], calls[0]["file"]),
                         ("fsetxattr", 12, "/Volumes/dk2 48811 -rw-rw-rw- 921344 r"))

    def test_registers_that_fit_both_readings_take_the_one_whose_descriptor_is_a_file(self) -> None:
        # r0=377 r1=9: fsetxattr on fd 9 or fcntl(377, F_SETLKW). 7652 has no
        # fd 377, so its reading is the xattr call on its TDB at fd 9.
        calls, evidence = self.read("7652 wchan=lockf spsr=00000010 r0=00000179 r1=00000009 r2=00012000 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"]), ("fsetxattr", 9))
        # The other way round: 1894 has a file at fd 377 and none at fd 2.
        calls, evidence = self.read("1894 wchan=lockf spsr=00000010 r0=00000179 r1=00000002 r2=00000000 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"], calls[0]["file"]),
                         ("flock LOCK_EX", 377, "/Volumes/dk2 50001 -rw-rw-rw- 4096 rw"))

    def test_registers_that_fit_both_readings_with_files_for_both_or_neither_are_ambiguous(self) -> None:
        from timecapsulesmb.device.processes import read_lock_waits

        line = "1894 wchan=lockf spsr=00000010 r0=00000179 r1=00000009 r2=00000000 r3=00000000 pc=00001000"
        both = [
            self.HEADER,
            "root     smbd        1894    9 /mnt/Locks     7 -rw-r--r--    8192 rw",
            "root     smbd        1894  377 /Volumes/dk2 50001 -rw-rw-rw-    4096 rw",
        ]
        calls, evidence = read_lock_waits("\n".join([line, *both]))

        self.assertEqual(calls[0]["call"], "ambiguous: fcntl F_SETLKW on fd 377 or fsetxattr on fd 9")
        self.assertIsNone(calls[0]["fd"])
        self.assertIsNone(calls[0]["file"])
        # Both candidates' rows stay as evidence.
        self.assertEqual(evidence.splitlines(), [line, *both])
        # Neither descriptor open: still both readings, and no rows.
        calls, evidence = read_lock_waits(line)

        self.assertEqual(calls[0]["call"], "ambiguous: fcntl F_SETLKW on fd 377 or fsetxattr on fd 9")
        self.assertEqual(evidence, line)

    def test_a_process_no_longer_in_lockf_is_not_read_as_a_call(self) -> None:
        # Asleep in poll(fds, 2, ...) when read: r1 = 2 is not LOCK_EX here.
        calls, evidence = self.read("7652 wchan=poll spsr=00000010 r0=00020000 r1=00000002 r2=000003e8 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"], calls[0]["file"]),
                         ("not waiting in lockf (poll)", None, None))
        self.assertEqual(evidence.splitlines(), [
            "7652 wchan=poll spsr=00000010 r0=00020000 r1=00000002 r2=000003e8 r3=00000000 pc=00001000",
        ])

    def test_registers_not_saved_from_user_mode_are_not_read_as_a_call(self) -> None:
        # What a frame read with the other lane's layout gives: the pad word as spsr.
        calls, evidence = self.read("7652 wchan=lockf spsr=f111f111 r0=0000000c r1=00000002 r2=00000000 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["call"], calls[0]["fd"], calls[0]["file"]),
                         ("not a user-mode frame", None, None))

    def test_an_unknown_call_keeps_its_arguments_and_names_no_file(self) -> None:
        calls, evidence = self.read("7652 wchan=lockf spsr=00000010 r0=0000000c r1=00000008 r2=7fffd000 r3=00000000 pc=00001000")

        self.assertEqual(calls[0]["call"], "unrecognized (r0=0xc r1=0x8 r2=0x7fffd000)")
        self.assertIsNone(calls[0]["fd"])
        self.assertIsNone(calls[0]["file"])

    def test_a_descriptor_fstat_does_not_list_has_no_file(self) -> None:
        calls, evidence = self.read("7652 wchan=lockf spsr=00000010 r0=00000063 r1=00000002 r2=00000000 r3=00000000 pc=00001000")

        self.assertEqual((calls[0]["fd"], calls[0]["file"]), (99, None))
        # No row to keep, so no fstat header either.
        self.assertEqual(len(evidence.splitlines()), 1)

    def test_the_services_per_process_messages_are_kept_and_give_no_call(self) -> None:
        calls, evidence = self.read("/dev/kmem: Permission denied", "9999: No such process", "1894: changed during the read")

        self.assertEqual(calls, [])
        self.assertEqual(evidence.splitlines(), [
            "/dev/kmem: Permission denied", "9999: No such process", "1894: changed during the read",
        ])

    def test_reads_apples_fstat_rows_with_the_file_name_appended(self) -> None:
        # Verbatim from a NetBSD 4 device: a test program blocked in
        # flock(3, LOCK_EX) on an HFS file another process held.
        from timecapsulesmb.device.processes import read_lock_waits

        output = "\n".join([
            "4532 wchan=lockf spsr=20000010 r0=00000003 r1=00000002 r2=00000018 r3=00025e38 pc=00008908",
            "USER     CMD          PID   FD MOUNT       INUM MODE         SZ|DV R/W",
            "root     tc-locktest  4532   wd /              2 drwxr-xr-x     512 r ",
            "root     tc-locktest  4532    0 /            951 crw-rw-rw-    null r ",
            "root     tc-locktest  4532    1 /Volumes/dk2  930138 -rw-r--r--      28 w   tc-lt.out",
            "root     tc-locktest  4532    3 /Volumes/dk2  930139 -rw-r--r--       0 rw  tc-locktest-file",
            "root     tc-locktest  4532    4* pipe 0xc90525e0 <- 0xc90524b4 r",
        ])

        calls, evidence = read_lock_waits(output)

        self.assertEqual(calls, [{
            "pid": 4532, "call": "flock LOCK_EX", "fd": 3,
            "file": "/Volumes/dk2 930139 -rw-r--r-- 0 rw tc-locktest-file",
        }])

    def test_registers_without_fstat_rows_still_give_the_call(self) -> None:
        # Doctor leaves fstat out while a process is stuck in the kernel.
        from timecapsulesmb.device.processes import read_lock_waits

        line = "7652 wchan=lockf spsr=00000010 r0=0000000c r1=00000002 r2=00000000 r3=00000000 pc=00001000"
        calls, evidence = read_lock_waits(line + "\n")

        self.assertEqual((calls[0]["call"], calls[0]["fd"], calls[0]["file"]), ("flock LOCK_EX", 12, None))
        self.assertEqual(evidence, line)
