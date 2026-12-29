from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import timecapsulesmb.device.probe as probe
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.release import RELEASE_TAG
from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.integrations import acp
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.processes import PS_LISTING_END, UNREADABLE_COMMAND, parse_ps_rows
from timecapsulesmb.device.probe import (
    SshAccessStatus,
    flash_runtime_config_present_conn,
    probe_manager_startup_age_conn,
    read_deployed_version_conn,
    read_runtime_ram_diagnostics_conn,
    read_runtime_payload_dir_conn,
    read_runtime_log_tails_conn,
    runtime_ram_root_present_conn,
)
from tests.acp_replies import acp_ran, device_acp, ended_at_deadline, failed_get
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshError,
    SshLocalNetworkFilteredError,
    SshNetworkError,
)
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection


DEVICE_MAC = "02:00:00:00:00:01"
# The real read: conftest replaces probe.read_airport_acp for every test.
REAL_READ_AIRPORT_ACP = probe.read_airport_acp
# Samba's normal log is in RAM; each share names the payload.
SMB_CONF = ("[global]\n    log file = /mnt/Memory/samba4/var/log.smbd\n[Data]\n    path = /Volumes/dk2/ShareRoot\n"
            "    xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb\n")
# With debug logging on, and in releases up to v3.9.1.
PAYLOAD_LOG_SMB_CONF = SMB_CONF.replace("/mnt/Memory/samba4/var/log.smbd", "/Volumes/dk2/.samba4/logs/log.smbd")


class ProbeTests(unittest.TestCase):
    def test_read_runtime_payload_dir_conn_derives_payload_from_active_smb_conf(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout=SMB_CONF,
        )

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = read_runtime_payload_dir_conn(connection)

        self.assertEqual(result, "/Volumes/dk2/.samba4")
        run_ssh_mock.assert_called_once()
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[0], connection)
        self.assertIn(probe.RUNTIME_SMB_CONF, args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_read_deployed_version_conn_sources_flash_runtime_config(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout="release_tag=v2.1.0-rc4b\ncli_version_code=20118\n",
        )

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = read_deployed_version_conn(connection)

        self.assertEqual(result.release_tag, "v2.1.0-rc4b")
        self.assertEqual(result.cli_version_code, 20118)
        self.assertEqual(result.detail, "ok")
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[0], connection)
        self.assertIn(probe.FLASH_RUNTIME_CONFIG, args[1])
        self.assertIn("TC_DEPLOY_RELEASE_TAG", args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def run_deployed_version_script(self, config_text: str | None) -> probe.DeployedVersionProbeResult:
        """Run the probe's shell against a Flash config the way the device
        does, with the setting names also set in the environment."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "tcapsulesmb.conf"
            if config_text is not None:
                config.write_text(config_text)
            script = probe.deployed_version_script().replace(probe.FLASH_RUNTIME_CONFIG, str(config))
            env = {"PATH": "/usr/bin:/bin", "MDNS_ADVERTISE_AFP": "stale", "ATA_IDLE_SECONDS": "stale"}
            proc = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, env=env, check=True)
        return probe.parse_deployed_version(proc.stdout)

    def test_deployed_version_script_reads_the_settings_deploy_wrote(self) -> None:
        from timecapsulesmb.core.runtime_settings import COMPARED_FLASH_KEYS
        from timecapsulesmb.services.deploy import render_flash_runtime_config

        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2"})
        text = render_flash_runtime_config(config, None, payload={}, mdns_advertise_afp=True, require_smb_signing=True)

        result = self.run_deployed_version_script(text)

        self.assertEqual(result.release_tag, RELEASE_TAG)
        self.assertEqual(set(result.installed), set(COMPARED_FLASH_KEYS))
        self.assertEqual(result.installed["MDNS_ADVERTISE_AFP"], "1")
        self.assertEqual(result.installed["REQUIRE_SMB_SIGNING"], "1")
        self.assertEqual(result.installed["ATA_IDLE_SECONDS"], "300")

    def test_deployed_version_script_leaves_out_settings_the_config_lacks(self) -> None:
        partial = "TC_DEPLOY_RELEASE_TAG=v3.0.0\nTC_DEPLOY_CLI_VERSION_CODE=30000\nMDNS_ADVERTISE_AFP=0\n"
        for name, text, expected in (
            ("partial_config", partial, {"MDNS_ADVERTISE_AFP": "0"}),
            ("no_config", None, {}),
        ):
            with self.subTest(name):
                self.assertEqual(self.run_deployed_version_script(text).installed, expected)

    def test_installed_settings_read_as_the_device_reads_them(self) -> None:
        # common/config.c config_bool_value and samba/config.c number().
        cases = {
            "MDNS_ADVERTISE_AFP": [("1", "1"), ("true", "1"), ("YES", "1"), ("0", "0"), ("False", "0"), ("no", "0"),
                                   ("maybe", "maybe")],
            # number() runs the disk with 300 for a value it ignores.
            "ATA_IDLE_SECONDS": [("300", "300"), ("0300", "300"), ("0", "0"), ("86400", "86400"),
                                 ("86401", "300"), ("", "300"), ("soon", "300")],
        }
        for key, pairs in cases.items():
            for written, read in pairs:
                with self.subTest(key=key, written=written):
                    result = probe.parse_deployed_version(f"release_tag=v1\ncli_version_code=1\nsetting.{key}={written}\n")
                    self.assertEqual(result.installed[key], read)

    def test_parse_deployed_version_keeps_only_compared_settings(self) -> None:
        result = probe.parse_deployed_version(
            "release_tag=v3.8.7\ncli_version_code=30807\nsetting.MDNS_ADVERTISE_AFP=1\n"
            "setting.TELEMETRY=true\nsetting.ATA_STANDBY=\n"
        )
        self.assertEqual(result.installed, {"MDNS_ADVERTISE_AFP": "1"})
        # Hashable, as a frozen result should be.
        self.assertIsInstance(hash(result), int)

    def test_flash_runtime_config_present_conn_returns_true_when_file_exists(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = flash_runtime_config_present_conn(connection)

        self.assertTrue(result)
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[0], connection)
        self.assertIn(probe.FLASH_RUNTIME_CONFIG, args[1])
        self.assertIn("[ -f", args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_flash_runtime_config_present_conn_returns_false_when_file_is_missing(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout="")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
            result = flash_runtime_config_present_conn(connection)

        self.assertFalse(result)

    def test_read_deployed_version_conn_reports_missing_metadata(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="release_tag=\ncli_version_code=\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
            result = read_deployed_version_conn(connection)

        self.assertIsNone(result.release_tag)
        self.assertIsNone(result.cli_version_code)
        self.assertEqual(result.detail, "missing version metadata")

    def test_runtime_ram_root_present_conn_returns_true_when_directory_exists(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = runtime_ram_root_present_conn(connection)

        self.assertTrue(result)
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[0], connection)
        self.assertIn(probe.RUNTIME_RAM_ROOT, args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_runtime_ram_root_present_conn_returns_false_when_directory_is_missing(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout="")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
            result = runtime_ram_root_present_conn(connection)

        self.assertFalse(result)

    def _probe_manager_age(self, stdout: str, returncode: int = 0) -> tuple[probe.ManagerStartupAgeProbeResult, mock.Mock]:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=returncode, stdout=stdout)
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            return probe_manager_startup_age_conn(connection), run_ssh_mock

    @staticmethod
    def _manager_age_output(*rows: str, now_ms: str = "60000") -> str:
        # The probe's output: each ps_rows row (pid ppid pgid stat sl wchan
        # time ucomm command) behind ps=, then the clock reading. Every
        # fixture row is a row, so a check that ignores one ignores it for
        # what it is.
        assert len(parse_ps_rows("\n".join(rows))) == len(rows), rows
        return "".join(f"ps={row}\n" for row in rows) + f"now_ms={now_ms}\n"

    _MANAGER_PEERS = (
        " 4390 9751 4390 S 0 - 2:47:30 service       service: role=telemetry --daemon",
        " 9070 9751 9070 Ss 0 - 2:47:29 smbd",
        " 9807 9751 9807 S 0 - 2:47:27 service       service: role=discovery nbns=ready mode=payload",
    )

    def test_probe_manager_startup_age_conn_says_whether_acpd_runs_from_a_finished_listing(self) -> None:
        manager = " 9751 1 9751 S 0 - 2:47:31 service       service: role=manager started=24"
        acpd_row = "  190 1 15 Sa 8 kqread 0:00.00 ACPd"
        sshd = "  107 1 15 S 0 select 0:00.32 sshd"
        for name, rows, running, pids in (
            ("running", (manager, sshd, acpd_row, PS_LISTING_END), True, (190,)),
            ("quit", (manager, sshd, PS_LISTING_END), False, ()),
            ("cut short", (manager, sshd, acpd_row), None, ()),
            ("quit, no manager", (sshd, PS_LISTING_END), False, ()),
            ("running, no manager", (sshd, acpd_row, PS_LISTING_END), True, (190,)),
            ("no row parsed", (PS_LISTING_END,), None, ()),
        ):
            with self.subTest(name):
                output = "".join(f"ps={row}\n" for row in rows) + "now_ms=60000\n"
                result, _ = self._probe_manager_age(output)
                self.assertIs(result.acpd_running, running)
                self.assertEqual(result.acpd_pids, pids)
                # The clock is read whether or not a manager runs.
                self.assertEqual(result.now_monotonic_ms, 60000)
                if manager in rows:
                    self.assertEqual(result.started_monotonic_s, 24)

    def test_probe_manager_startup_age_conn_subtracts_the_title_start_from_the_monotonic_clock(self) -> None:
        result, run_ssh_mock = self._probe_manager_age(self._manager_age_output(
            *self._MANAGER_PEERS, "  250 1 250 Ss 0 - 0:41 service       service: role=manager started=19", now_ms="60999"
        ))

        self.assertEqual(result.manager_started_seconds_ago, 41.0)
        self.assertEqual(result.detail, "manager started 41s ago")
        self.assertEqual((result.started_monotonic_s, result.now_monotonic_ms), (19, 60999))
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[1], probe.MANAGER_STARTUP_AGE_COMMAND)
        self.assertTrue(args[1].startswith(probe.PROCESS_SNAPSHOT_COMMAND))
        self.assertIn('"${RUNTIME_SERVICE_BIN:-/mnt/Flash/service}" --print-monotonic-ms', args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_probe_manager_startup_age_conn_ignores_a_wall_clock_step_in_the_elapsed_time(self) -> None:
        # Field case (v3.3.0 telemetry): the device booted with its clock a day
        # behind and sntpd stepped it, so ps said 1-00:02:57 (86577 s) for a
        # manager that started 55 s earlier.
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 142 1 142 S 0 - 1-00:02:57 service service: role=manager started=5", now_ms="60000"
        ))

        self.assertEqual(result.manager_started_seconds_ago, 55.0)

    def test_probe_manager_startup_age_conn_measures_a_manager_started_after_boot(self) -> None:
        # NetBSD 4 deploys reboot first and activate starts the manager later:
        # its age is not the device's uptime.
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 758 1 758 S 0 - 0:20 service service: role=manager started=600", now_ms="620400"
        ))

        self.assertEqual(result.manager_started_seconds_ago, 20.0)

    def test_device_hostname_probe_parses_name_hosts_title_and_boot_wait(self) -> None:
        result = probe.parse_device_hostname_probe(
            "hostname=capsule\n"
            "ps=  250 1 250 Ss 0 - 0:41 service       service: role=manager waiting=hostname\n"
            "ps=  251 1 251 S 0 - 0:41 service       service: role=discovery nbns=ready\n"
            "hosts=127.0.0.1\tlocalhost localhost.\n"
            "hosts=127.0.0.1\tcapsule capsule.local\n"
            "found=4330\n"
            "found=12\n"
        )

        self.assertEqual(result.hostname, "capsule")
        self.assertTrue(result.manager_waiting)
        self.assertTrue(result.mapped)
        self.assertEqual(result.stale_names, ())
        # A manager restarted during the boot logs again; its line is the last.
        self.assertEqual(result.boot_wait_ms, 12)
        self.assertIsNone(result.error)

    def test_device_hostname_probe_ignores_lookalike_and_dead_managers(self) -> None:
        result = probe.parse_device_hostname_probe(
            "hostname=capsule\n"
            "ps=  250 1 250 Z 0 - 0:05 service service: role=manager waiting=hostname\n"
            "ps=  251 1 251 S 0 - 0:05 service service: role=manager-helper waiting=hostname\n"
            "ps=  252 1 252 S 0 - 0:05 sh sh -c echo service: role=manager waiting=hostname\n"
            "ps=  253 1 253 S 0 - 0:05 service service: role=manager\n"
        )

        self.assertFalse(result.manager_waiting)
        self.assertIsNone(result.boot_wait_ms)

    def test_device_hostname_probe_decides_what_counts_as_a_mapping(self) -> None:
        cases = {
            ("192.0.2.1 capsule",): True,
            ("::1 capsule.local # Apple",): True,
            ("127.0.0.1 localhost # capsule",): False,  # only a comment
            ("capsule 127.0.0.1",): False,  # the address field is not a name
            ("127.0.0.1\tcapsule2 capsule2.local",): False,
            (): False,
        }
        for lines, mapped in cases.items():
            with self.subTest(lines=lines):
                self.assertEqual(probe.DeviceHostnameProbeResult("capsule", lines).mapped, mapped)
        self.assertFalse(probe.DeviceHostnameProbeResult("", ("127.0.0.1\t capsule",)).mapped)

    def test_device_hostname_probe_lists_our_lines_for_other_names_only(self) -> None:
        result = probe.DeviceHostnameProbeResult("new", (
            "127.0.0.1\told old.local",
            "127.0.0.1\tnew new.local",
            "127.0.0.1 other other.local",   # not our exact form
            "127.0.0.1\tlocalhost old",       # Apple's line
            "",
            "192.168.1.170 tcsmb-192-168-1-170",  # an SSH client's line
        ))

        self.assertEqual(result.stale_names, ("old",))
        # While the name is unset (ACPd cleared it) no mapping counts as earlier.
        self.assertEqual(probe.DeviceHostnameProbeResult("", ("127.0.0.1\tnew new.local",)).stale_names, ())

    def test_device_hostname_probe_splits_lines_only_at_lf_like_the_manager(self) -> None:
        # A CR or a vertical tab stays inside its /etc/hosts line, as it does
        # for the manager, which splits only at LF and uses the kernel name as
        # it is.
        self.assertEqual(probe.parse_device_hostname_probe("hostname= new \n").hostname, " new ")
        result = probe.parse_device_hostname_probe(
            "hostname=new\n"
            "hosts=127.0.0.1\told old.local\r\n"
            "hosts=127.0.0.1\x0bnew\n"
        )

        self.assertEqual(result.hosts_lines, ("127.0.0.1\told old.local\r", "127.0.0.1\x0bnew"))
        self.assertEqual(result.stale_names, ())
        self.assertFalse(result.mapped)

    def test_device_hostname_probe_conn_reports_timeouts_and_failures(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=SshCommandTimeout("slow")):
            self.assertEqual(probe.probe_device_hostname_conn(connection).error, "device hostname probe timed out")
        failed = subprocess.CompletedProcess([], 255, stdout="", stderr="")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=failed):
            self.assertEqual(probe.probe_device_hostname_conn(connection).error, "device hostname probe failed (rc=255)")
        ok = subprocess.CompletedProcess([], 0, stdout="hostname=capsule\nhosts=127.0.0.1\tcapsule capsule.local\n", stderr="")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=ok) as run_ssh:
            result = probe.probe_device_hostname_conn(connection)
        self.assertTrue(result.mapped)
        self.assertEqual(run_ssh.call_args.args[1], probe.DEVICE_HOSTNAME_PROBE_COMMAND)

    def test_probe_manager_startup_age_conn_reads_the_start_among_other_title_words(self) -> None:
        for title in (
            "service: role=manager started=19 waiting=hostname",
            "service: role=manager started=19 stuck=3166:smbd:needbuf:600,+5",
            "service: role=manager waiting=hostname started=19",
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.manager_started_seconds_ago, 41.0)

    def test_probe_manager_startup_age_conn_reads_the_payload_state_from_the_title(self) -> None:
        # payload=missing: every disk was inspected and none holds a payload.
        # payload=damaged: a payload binary failed its deployed checksum.
        for title, problem in (
            ("service: role=manager started=19 payload=missing", probe.DISK_PAYLOAD_MISSING),
            ("service: role=manager started=19 waiting=hostname payload=missing stuck=3166:smbd:needbuf:600",
             probe.DISK_PAYLOAD_MISSING),
            ("service: role=manager started=19 payload=damaged", probe.DISK_PAYLOAD_DAMAGED),
            ("service: role=manager started=19 payload=damaged stuck=3166:smbd:needbuf:600", probe.DISK_PAYLOAD_DAMAGED),
            ("service: role=manager started=19", None),
            ("service: role=manager started=19 payload=present", None),
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.payload_problems, (problem,) if problem else ())
                self.assertEqual(result.manager_started_seconds_ago, 41.0)

    def test_probe_manager_startup_age_conn_reads_a_damaged_rsync_from_the_title(self) -> None:
        # rsync=damaged: Samba serves without rsync, which only a reinstall
        # starts again. It says nothing about the Samba payload.
        for title, problems in (
            ("service: role=manager started=19 rsync=damaged", (probe.RSYNC_DAMAGED,)),
            ("service: role=manager started=19 payload=damaged rsync=damaged unmounted=7",
             (probe.DISK_PAYLOAD_DAMAGED, probe.RSYNC_DAMAGED)),
            ("service: role=manager started=19 payload=damaged", (probe.DISK_PAYLOAD_DAMAGED,)),
            ("service: role=manager started=19 rsync=present", ()),
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.payload_problems, problems)

    def test_probe_manager_startup_age_conn_reads_a_disk_that_could_not_read_the_files_from_the_title(self) -> None:
        # payload=unreadable, rsync=unreadable: the disk returned an error, or
        # too slowly, reading a binary. Each says only what it names.
        for title, problems in (
            ("service: role=manager started=19 payload=unreadable", (probe.DISK_PAYLOAD_UNREADABLE,)),
            ("service: role=manager started=19 rsync=unreadable", (probe.RSYNC_UNREADABLE,)),
            ("service: role=manager started=19 payload=unreadable rsync=unreadable stuck=211:service:biowait:130",
             (probe.DISK_PAYLOAD_UNREADABLE, probe.RSYNC_UNREADABLE)),
            ("service: role=manager started=19 payload=damaged rsync=unreadable",
             (probe.DISK_PAYLOAD_DAMAGED, probe.RSYNC_UNREADABLE)),
            ("service: role=manager started=19 payload=unreadables", ()),
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.payload_problems, problems)

    def test_the_apps_verdict_fixture_matches_the_table(self) -> None:
        # The macOS app checks its own table against this fixture.
        from tests.fixtures import payload_problems
        self.assertEqual(payload_problems.FIXTURE_PATH.read_text(), payload_problems.render())

    def test_every_verdict_in_the_table_has_its_own_token_step_code_and_flag(self) -> None:
        # Every consumer goes through this list: what tells them apart must
        # be unique, and only rsync's leaves Samba on.
        problems = probe.DISK_PAYLOAD_PROBLEMS
        for field in ("token", "step_id", "code", "debug_key"):
            with self.subTest(field):
                self.assertEqual(len({getattr(problem, field) for problem in problems}), len(problems))
        self.assertEqual([problem.token for problem in problems if not problem.samba_off],
                         ["rsync=missing", "rsync=damaged", "rsync=unreadable"])
        # Those that turn Samba off come first: a title carrying both is
        # reported for Samba.
        self.assertEqual([problem.samba_off for problem in problems], sorted((p.samba_off for p in problems), reverse=True))
        # A disk that could not read the files is fixed by a new disk, for
        # Samba and rsync alike; the others by a reinstall.
        self.assertEqual([problem.token for problem in probe.DISK_UNREADABLE_PROBLEMS],
                         ["payload=unreadable", "rsync=unreadable"])
        for problem in problems:
            with self.subTest(problem.token):
                # Checkup's line is the cause, then its one fix: a reinstall,
                # or for files the disk could not read, data off and a new
                # disk (never a reinstall alone, which writes to it in vain).
                self.assertEqual(problem.message.count(";"), 1)
                cause, fix = problem.message.split("; ")
                self.assertEqual(cause, problem.cause)
                if problem.replaces_disk:
                    self.assertTrue(fix.startswith("copy off the files you need"))
                    self.assertIn("replace the disk", fix)
                else:
                    self.assertEqual(fix, 'run "Install / Update Samba" in the macOS app, or tcapsule deploy from '
                                          "the command line")

    def test_probe_manager_startup_age_conn_reads_when_a_disk_stopped_mounting_from_the_title(self) -> None:
        # unmounted=S: a disk MaSt lists has not mounted since S, on the
        # started= clock; the manager writes it only after 10 minutes.
        for title, since in (
            ("service: role=manager started=19 unmounted=1260", 1260),
            ("service: role=manager started=19 payload=missing unmounted=0 stuck=211:diskd:biowait:600", 0),
            ("service: role=manager started=19", None),
            ("service: role=manager started=19 unmounted=", None),
            ("service: role=manager started=19 unmounted=12x", None),
            ("service: role=manager started=19 unmounted=5 unmounted=6", None),
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.unmounted_since, since)
                self.assertEqual(result.manager_started_seconds_ago, 41.0)

    def test_probe_manager_startup_age_conn_reads_which_programs_wait_on_one_family_from_the_title(self) -> None:
        # wait=PROGRAM:FAMILY:UNTIL[,...]: a program answering on one family
        # while its restart waits for its deadline or its clients
        # (build/native/service/lifecycle.h). A malformed entry is left out.
        for title, waits in (
            ("service: role=manager started=19 wait=smbd:IPv6:clients",
             (probe.ListenerWait("smbd", "IPv6", "clients"),)),
            ("service: role=manager started=19 rsync=missing wait=smbd:IPv4:deadline,rsync:IPv6:clients unmounted=3",
             (probe.ListenerWait("smbd", "IPv4", "deadline"), probe.ListenerWait("rsync", "IPv6", "clients"))),
            ("service: role=manager started=19", ()),
            ("service: role=manager started=19 wait=smbd:IPv6:later,rsync:both:clients,smbd", ()),
            ("service: role=manager started=19 wait=smbd:IPv6:clients wait=rsync:IPv6:clients", ()),
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    *self._MANAGER_PEERS, f"  250 1 250 Ss 0 - 0:41 service       {title}", now_ms="60000"
                ))
                self.assertEqual(result.listener_waits, waits)
        self.assertEqual(probe.ListenerWait("smbd", "IPv6", "clients").served, "IPv4")
        self.assertEqual(probe.ListenerWait("smbd", "IPv4", "clients").served, "IPv6")

    def test_probe_manager_startup_age_conn_reads_an_unmounted_disk_without_an_age(self) -> None:
        # A failed clock read loses the age, never the disk state.
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Ss 0 - 0:41 service service: role=manager started=19 unmounted=900", now_ms=""
        ))
        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.unmounted_since, 900)

    def test_probe_manager_startup_age_conn_reports_a_missing_payload_without_an_age(self) -> None:
        # A failed clock read loses the age, never the payload state.
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Ss 0 - 0:41 service service: role=manager started=19 payload=missing", now_ms=""
        ))
        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.payload_problems, (probe.DISK_PAYLOAD_MISSING,))

    def test_probe_manager_startup_age_conn_reports_no_missing_payload_without_a_manager(self) -> None:
        result, _ = self._probe_manager_age(self._manager_age_output(*self._MANAGER_PEERS))
        self.assertEqual(result.detail, "manager is not running")
        self.assertEqual(result.payload_problems, ())

    def test_manager_payload_problem_reads_only_the_process_list(self) -> None:
        # Polled while a deploy or activation waits: ps alone, no exec of the
        # service for a clock reading.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        manager = "  250 1 250 Ss 0 - 0:41 service       service: role=manager started=19{}"
        cases = (
            ("missing", [*self._MANAGER_PEERS, manager.format(" payload=missing")], 0, probe.DISK_PAYLOAD_MISSING),
            ("damaged", [*self._MANAGER_PEERS, manager.format(" payload=damaged")], 0, probe.DISK_PAYLOAD_DAMAGED),
            ("rsync", [*self._MANAGER_PEERS, manager.format(" rsync=damaged")], 0, probe.RSYNC_DAMAGED),
            ("both", [*self._MANAGER_PEERS, manager.format(" payload=damaged rsync=damaged")], 0, probe.DISK_PAYLOAD_DAMAGED),
            ("present", [*self._MANAGER_PEERS, manager.format("")], 0, None),
            ("no manager", list(self._MANAGER_PEERS), 0, None),
            ("two managers", [manager.format(" payload=missing"), manager.replace("250", "251").format(" payload=missing")], 0, None),
            ("ps failed", [manager.format(" payload=missing")], 1, "unread"),
        )
        for name, rows, returncode, expected in cases:
            with self.subTest(name):
                proc = subprocess.CompletedProcess(args=["ssh"], returncode=returncode, stdout="".join(f"{row}\n" for row in rows))
                with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
                    problems = probe.manager_payload_problems(connection)
                    if expected == "unread":
                        self.assertIsNone(problems)
                    else:
                        self.assertIs(problems[0] if problems else None, expected)
                self.assertEqual(run_ssh_mock.call_args.args[1], probe.PROCESS_SNAPSHOT_COMMAND)
                self.assertFalse(run_ssh_mock.call_args.kwargs["check"])

    def test_manager_payload_problem_is_none_when_ps_times_out(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=SshCommandTimeout("ps")):
            self.assertIsNone(probe.manager_payload_problems(connection))

    def test_manager_state_says_whether_acpd_runs_only_from_a_listing_that_finished(self) -> None:
        # ACPd is near the end of ps's output, so only a listing that reached
        # the end line can say it is gone; any other says nothing about it.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        manager = "  300 1 571 S 0 select 0:04.81 service service: role=manager started=24 payload=missing"
        acpd_row = "  190 1 15 Ia 127 netio 0:01.19 ACPd"
        end = PS_LISTING_END
        cases = (
            ("running", [manager, acpd_row, end], True),
            ("quit", [manager, "  107 1 15 S 0 select 0:00.32 sshd", end], False),
            ("zombie only", [manager, "  107 1 15 S 0 select 0:00.32 sshd", "  190 1 15 Z 0 - 0:00.00 ACPd", end], False),
            ("cut short", [manager], None),
            ("ps failed", [], None),
        )
        for name, rows, running in cases:
            with self.subTest(name):
                proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="".join(f"{row}\n" for row in rows))
                with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
                    state = probe.read_manager_state(connection)
                self.assertIs(state.acpd_running, running)
                self.assertEqual(state.problems, (probe.DISK_PAYLOAD_MISSING,) if rows else ())

    def test_manager_state_is_none_when_ps_could_not_be_read(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=SshCommandTimeout("ps")):
            self.assertIsNone(probe.read_manager_state(connection))
        failed = subprocess.CompletedProcess(args=["ssh"], returncode=255, stdout="")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=failed):
            self.assertIsNone(probe.read_manager_state(connection))

    def test_acpd_counts_as_quit_after_two_listings_in_a_row_without_it(self) -> None:
        gone = probe.ManagerState((), acpd_running=False)
        verdicts = probe.ManagerVerdicts()
        verdicts.update_state(gone)
        self.assertFalse(verdicts.acpd_quit)  # one listing could fall between two ACPds
        verdicts.update_state(gone)
        self.assertTrue(verdicts.acpd_quit)
        self.assertTrue(verdicts.lasting().acpd_quit)  # no wait brings it back
        for between in (probe.ManagerState((), acpd_running=True), probe.ManagerState((), acpd_running=None), None):
            with self.subTest(between=between):
                verdicts = probe.ManagerVerdicts()
                verdicts.update_state(gone)
                verdicts.update_state(between)  # a listing with ACPd, cut short, or unread
                verdicts.update_state(gone)
                self.assertFalse(verdicts.acpd_quit)

    def test_manager_state_carries_the_titles_verdicts_into_the_count(self) -> None:
        verdicts = probe.ManagerVerdicts((probe.RSYNC_DAMAGED,))
        verdicts.update_state(None)  # unread: the verdicts stay
        self.assertEqual(verdicts.problems, (probe.RSYNC_DAMAGED,))
        verdicts.update_state(probe.ManagerState((probe.DISK_PAYLOAD_DAMAGED,), acpd_running=True))
        self.assertEqual(verdicts.problems, (probe.DISK_PAYLOAD_DAMAGED,))

    def test_manager_verdicts_keep_the_last_reading_that_worked(self) -> None:
        verdicts = probe.ManagerVerdicts((probe.RSYNC_DAMAGED,))
        self.assertIsNone(verdicts.samba_off)
        self.assertIs(verdicts.rsync, probe.RSYNC_DAMAGED)
        self.assertIsNone(verdicts.ending(samba_ready=False))
        self.assertIs(verdicts.ending(samba_ready=True), probe.RSYNC_DAMAGED)
        verdicts.update(None)  # ps failed: says nothing new
        self.assertEqual(verdicts.problems, (probe.RSYNC_DAMAGED,))
        verdicts.update((probe.DISK_PAYLOAD_DAMAGED, probe.RSYNC_DAMAGED))
        self.assertIs(verdicts.samba_off, probe.DISK_PAYLOAD_DAMAGED)
        self.assertIs(verdicts.ending(samba_ready=False), probe.DISK_PAYLOAD_DAMAGED)
        verdicts.update(())  # read, and cleared
        self.assertEqual(verdicts.problems, ())
        self.assertIsNone(verdicts.rsync)

    def test_payload_problems_name_their_cause_and_the_reinstall(self) -> None:
        # Checkup's line names the cause and the reinstall; an operation's error
        # names the cause, and its code's next steps the reinstall.
        reinstall = 'run "Install / Update Samba" in the macOS app, or tcapsule deploy from the command line'
        for problem, cause, code in (
            (probe.DISK_PAYLOAD_MISSING, "no mounted disk holds this install's Samba files",
             "payload_missing_from_disk"),
            (probe.DISK_PAYLOAD_DAMAGED, "the Samba files on the disk are damaged and no longer match what was installed",
             "payload_damaged_on_disk"),
            (probe.RSYNC_DAMAGED, "the rsync file on the disk is damaged and no longer matches what was installed, so rsync is off",
             "rsync_damaged_on_disk"),
        ):
            with self.subTest(problem.token):
                self.assertEqual(problem.message, f"{cause}; {reinstall}")
                # An operation's error says Samba runs when the verdict leaves it on.
                said = cause if problem.samba_off else f"file sharing and Time Machine are running, but {cause}"
                self.assertEqual(problem.error, f"{said[0].upper()}{said[1:]}.")
                self.assertEqual(problem.code, code)
                self.assertIn("Run `tcapsule deploy`.", cli_steps("activate", problem.code))
                self.assertEqual(problem.error_type("x").code, code)

    def test_probe_manager_startup_age_conn_counts_the_second_the_manager_started_in(self) -> None:
        # started= is whole seconds; the age is too, so a reading in the same
        # second is 0, never negative.
        for now_ms, age in (("19000", 0.0), ("19999", 0.0), ("20000", 1.0)):
            with self.subTest(now_ms=now_ms):
                result, _ = self._probe_manager_age(self._manager_age_output(
                    " 250 1 250 Ss 0 - 0:00 service service: role=manager started=19", now_ms=now_ms
                ))
                self.assertEqual(result.manager_started_seconds_ago, age)

    def test_probe_manager_startup_age_conn_returns_none_for_a_title_without_a_start(self) -> None:
        # A manager from an older release, or one whose clock read failed.
        for title in (
            "service: role=manager",
            "service: role=manager waiting=hostname",
            "service: role=manager started=",
            "service: role=manager started=-5",
            "service: role=manager started=1x",
            "service: role=manager started=5 started=6",
            "service: role=manager started=\u00b2",
        ):
            with self.subTest(title=title):
                result, _ = self._probe_manager_age(self._manager_age_output(f" 250 1 250 Ss 0 - 0:41 service {title}"))
                self.assertIsNone(result.manager_started_seconds_ago)
                self.assertEqual(result.detail, "manager title has no start time (an older release, or its clock read failed)")

    def test_probe_manager_startup_age_conn_returns_none_without_a_monotonic_reading(self) -> None:
        # An older service binary rejects --print-monotonic-ms and prints
        # nothing; a missing line is the same.
        row = " 250 1 250 Ss 0 - 0:41 service service: role=manager started=19"
        for output in (
            self._manager_age_output(row, now_ms=""),
            self._manager_age_output(row, now_ms="soon"),
            self._manager_age_output(row, now_ms="-1"),
            self._manager_age_output(row, now_ms="\u00b2"),
            f"ps={row}\n",
        ):
            with self.subTest(output=output):
                result, _ = self._probe_manager_age(output)
                self.assertIsNone(result.manager_started_seconds_ago)
                self.assertEqual(result.started_monotonic_s, 19)
                self.assertIn("--print-monotonic-ms failed", result.detail)

    def test_probe_manager_startup_age_conn_returns_none_for_a_start_after_the_clock_reading(self) -> None:
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Ss 0 - 0:41 service service: role=manager started=61", now_ms="60000"
        ))

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual((result.started_monotonic_s, result.now_monotonic_ms), (61, 60000))
        self.assertIn("after the device clock reading", result.detail)

    def test_probe_manager_startup_age_conn_reports_an_empty_process_listing(self) -> None:
        # ps's status is lost in the pipe, and a listing always has the probe's
        # own shell: no ps= line means ps failed, not that no manager runs. A
        # row without the ps= prefix is not a process.
        for output in ("now_ms=60000\n", " 250 1 250 Ss 0 - 0:41 service service: role=manager started=19\nnow_ms=60000\n"):
            with self.subTest(output=output):
                result, _ = self._probe_manager_age(output)
                self.assertIsNone(result.manager_started_seconds_ago)
                self.assertEqual(result.detail, "process listing failed")

    def test_probe_manager_startup_age_conn_ignores_a_manager_before_its_first_title(self) -> None:
        # Between exec and its first setproctitle, ps shows the manager's argv,
        # which has no start yet: like no manager, it gets no startup wait.
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Ss 0 - 0:00 service /mnt/Flash/service manager"
        ))

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, "manager is not running")

    def test_manager_startup_age_command_runs_ps_then_the_service_clock(self) -> None:
        # The probe's own shell, with a stand-in service binary: every ps row
        # comes back behind ps=, then one clock line from the binary.
        with tempfile.TemporaryDirectory() as directory:
            service = Path(directory) / "service"
            service.write_text('#!/bin/sh\n[ "$1" = --print-monotonic-ms ] && echo 4242000\n')
            service.chmod(0o755)
            run = subprocess.run(
                ["/bin/sh", "-c", probe.MANAGER_STARTUP_AGE_COMMAND],
                capture_output=True, text=True, timeout=30, env={"PATH": "/usr/bin:/bin", "RUNTIME_SERVICE_BIN": str(service)},
            )
        lines = run.stdout.splitlines()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(lines[-1], "now_ms=4242000")
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(line.startswith("ps=") for line in lines[:-1]))

    def test_probe_manager_startup_age_conn_returns_none_when_manager_is_not_running(self) -> None:
        result, _ = self._probe_manager_age(self._manager_age_output(*self._MANAGER_PEERS))

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, "manager is not running")

    def test_probe_manager_startup_age_conn_reports_a_manager_it_could_not_identify(self) -> None:
        # A service process whose command line was not read may be the
        # manager: no age, and not "not running" either.
        unreadable = f"  250 1 250 D 0 - 0:41 service       {UNREADABLE_COMMAND}"
        result, _ = self._probe_manager_age(self._manager_age_output(*self._MANAGER_PEERS, unreadable))
        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, probe.MANAGER_UNREADABLE)

        # Beside a manager that was read, it is some other service process.
        result, _ = self._probe_manager_age(self._manager_age_output(
            unreadable, "  251 1 251 Ss 0 - 0:41 service       service: role=manager started=19",
        ))
        self.assertEqual(result.manager_started_seconds_ago, 41.0)

    def test_probe_manager_startup_age_conn_ignores_zombie_and_lookalike_managers(self) -> None:
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Z 0 - 0:05 service service: role=manager started=1",
            " 251 1 251 S 0 - 0:05 service service: role=manager-helper started=1",
            " 252 1 252 S 0 - 0:05 sh sh -c echo service: role=manager started=1",
            " 253 1 253 S 0 - 0:05 service service: role=job manager started=1",
        ))

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, "manager is not running")

    def test_probe_manager_startup_age_conn_returns_none_when_several_managers_run(self) -> None:
        result, _ = self._probe_manager_age(self._manager_age_output(
            " 250 1 250 Ss 0 - 5:00 service service: role=manager started=1",
            " 900 1 900 Ss 0 - 0:03 service service: role=manager started=50",
        ))

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, "2 manager processes are running")

    def test_probe_manager_startup_age_conn_returns_none_on_probe_failure(self) -> None:
        result, _ = self._probe_manager_age("", returncode=1)

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertIn("rc=1", result.detail)

    def test_probe_manager_startup_age_conn_returns_none_on_ssh_timeout(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            side_effect=probe.SshCommandTimeout("Timed out waiting for ssh command to finish: probe"),
        ):
            result = probe_manager_startup_age_conn(connection)

        self.assertIsNone(result.manager_started_seconds_ago)
        self.assertEqual(result.detail, "manager startup age probe timed out")

    def read_every_log(self, smb_conf: str, smbd_log: str) -> dict[str, str]:
        """read_runtime_log_tails_conn against a device that has each log but
        the smbd one that is not smbd_log."""
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        ram, payload = "/mnt/Memory/samba4/var/", "/Volumes/dk2/.samba4/logs/"
        files = {ram + "rc.local.log": "rc log", ram + "runtime.log": "manager log", ram + "rsync.log": "rsync log",
                 ram + "telemetry.log": "telemetry log", ram + "discovery.log": "ram discovery log",
                 payload + "discovery.log": "discovery log", payload + "smbd-console.log": "smbd console",
                 smbd_log: "smbd log", probe.RUNTIME_SMB_CONF: smb_conf}
        self.asked: list[str] = []

        def fake_run_ssh(_connection: SshConnection, remote_cmd: str, **_kwargs: object):
            named = [path for path in (*files, ram + "log.smbd", payload + "log.smbd") if path in remote_cmd]
            self.asked.append(named[0])
            return subprocess.CompletedProcess(["ssh"], 0, files.get(named[0], f"(missing {named[0]})") + "\n", "")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=fake_run_ssh) as run_ssh_mock:
            logs = read_runtime_log_tails_conn(connection)
        for args, kwargs in run_ssh_mock.call_args_list:
            self.assertEqual(args[0], connection)
            self.assertFalse(kwargs["check"])
            self.assertEqual(kwargs["timeout"], probe.REMOTE_LOG_TAIL_TIMEOUT_SECONDS)
        self.assertEqual(logs["remote_rc_local_log_tail"], "rc log")
        self.assertEqual(logs["remote_payload_log_dir"], "/Volumes/dk2/.samba4")
        self.assertEqual(logs["remote_manager_log_tail"], "manager log")
        self.assertEqual(logs["remote_rsync_log_tail"], "rsync log")
        self.assertEqual(logs["remote_telemetry_log_tail"], "telemetry log")
        # Both discovery logs: the payload one, and the RAM one it writes
        # whenever smbd is not ready (the case a failure report cares about).
        self.assertEqual(logs["remote_discovery_log_tail"], "discovery log")
        self.assertEqual(logs["remote_diskless_discovery_log_tail"], "ram discovery log")
        self.assertEqual(logs["remote_smbd_console_log_tail"], "smbd console")
        return logs

    def test_read_runtime_log_tails_conn_does_not_call_the_debug_log_missing_when_it_is_off(self) -> None:
        logs = self.read_every_log(SMB_CONF, "/mnt/Memory/samba4/var/log.smbd")

        self.assertEqual(logs["remote_smbd_ram_log_tail"], "smbd log")
        self.assertEqual(logs["remote_smbd_log_tail"], "(not in use: smbd logs to /mnt/Memory/samba4/var/log.smbd)")
        self.assertNotIn("/Volumes/dk2/.samba4/logs/log.smbd", self.asked)
        self.assertEqual(len(self.asked), 9)

    def test_read_runtime_log_tails_conn_reads_a_log_smbd_keeps_on_the_payload(self) -> None:
        logs = self.read_every_log(PAYLOAD_LOG_SMB_CONF, "/Volumes/dk2/.samba4/logs/log.smbd")

        self.assertEqual(logs["remote_smbd_log_tail"], "smbd log")
        self.assertEqual(len(self.asked), 10)

    def test_read_runtime_log_tails_conn_skips_data_disk_logs_when_asked(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        commands: list[str] = []

        def fake_run_ssh(
            _connection: SshConnection,
            remote_cmd: str,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            commands.append(remote_cmd)
            if "/Volumes/" in remote_cmd or probe.RUNTIME_SMB_CONF in remote_cmd:
                self.fail(f"read from the data disk: {remote_cmd}")
            return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ram log\n", stderr="")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=fake_run_ssh):
            logs = read_runtime_log_tails_conn(connection, skip_data_disk="the device's process list timed out")

        self.assertEqual(len(commands), len(probe.REMOTE_RUNTIME_RAM_LOG_PATHS))
        for key in probe.REMOTE_RUNTIME_RAM_LOG_PATHS:
            self.assertEqual(logs[key], "ram log")
        skipped = "(skipped: the device's process list timed out)"
        self.assertEqual(logs["remote_payload_log_dir"], skipped)
        for key in probe.REMOTE_PAYLOAD_LOG_FILENAMES:
            self.assertEqual(logs[key], skipped)

    def test_the_first_data_disk_log_that_times_out_ends_their_reading(self) -> None:
        # Each read of a disk that does not answer costs its whole timeout and
        # leaves a process on the device.
        def tails(error: Exception) -> tuple[dict[str, str], list[str]]:
            asked: list[str] = []

            def fake_run_ssh(_connection: SshConnection, remote_cmd: str, **_kwargs: object):
                if "/Volumes/" in remote_cmd:
                    asked.append(remote_cmd.rsplit("(missing ", 1)[-1].split("/")[-1].split(")")[0])
                    raise error
                return subprocess.CompletedProcess(
                    ["ssh"], 0, PAYLOAD_LOG_SMB_CONF if probe.RUNTIME_SMB_CONF in remote_cmd else "ram log\n", "")

            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=fake_run_ssh):
                return read_runtime_log_tails_conn(SshConnection("root@10.0.0.2", "pw", "")), asked

        logs, asked = tails(SshCommandTimeout("Timed out waiting for ssh command to finish: tail"))
        first, *rest = probe.REMOTE_PAYLOAD_LOG_FILENAMES
        self.assertEqual(asked, [probe.REMOTE_PAYLOAD_LOG_FILENAMES[first]])
        self.assertIn("Timed out", logs[first])
        for key in rest:
            self.assertEqual(logs[key], f"(skipped: reading {asked[0]} timed out)")
        # Any other failure is that log's own.
        logs, asked = tails(SshError("tail: Input/output error"))
        self.assertEqual(asked, list(probe.REMOTE_PAYLOAD_LOG_FILENAMES.values()))
        for key in probe.REMOTE_PAYLOAD_LOG_FILENAMES:
            self.assertEqual(logs[key], "(unavailable: tail: Input/output error)")

    def test_read_process_snapshot_conn_runs_ps_with_short_timeout(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        listing = "  457   146   457 I       20 select   smbd     /mnt/Memory/samba4/sbin/smbd -F\n"

        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            return_value=subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=listing, stderr=""),
        ) as run_ssh_mock:
            snapshot = probe.read_process_snapshot_conn(connection)

        self.assertEqual(snapshot, listing)
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args, (connection, probe.PROCESS_SNAPSHOT_COMMAND))
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.PROCESS_SNAPSHOT_TIMEOUT_SECONDS)

    def test_read_process_snapshot_conn_returns_empty_text_without_output(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            return_value=subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout=None, stderr="ps: error"),
        ):
            self.assertEqual(probe.read_process_snapshot_conn(connection), "")

    def test_read_process_snapshot_conn_raises_when_ps_does_not_answer(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            side_effect=probe.SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
        ):
            with self.assertRaises(SshCommandTimeout):
                probe.read_process_snapshot_conn(connection)

    def test_read_runtime_log_tails_conn_reads_ram_logs_without_payload_state(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        def fake_run_ssh(
            _connection: SshConnection,
            remote_cmd: str,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if "rc.local.log" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="rc log\n", stderr="")
            if "runtime.log" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="manager log\n", stderr="")
            if "rsync.log" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="rsync log\n", stderr="")
            if "telemetry.log" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="telemetry log\n", stderr="")
            if probe.RUNTIME_SMB_CONF in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="[global]\n[Data]\n    path = /Volumes/dk2/ShareRoot\n", stderr="")
            if "/mnt/Memory/samba4/var/discovery.log" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ram discovery log\n", stderr="")
            if "/mnt/Memory/samba4/var/log.smbd" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ram smbd log\n", stderr="")
            self.fail(f"unexpected remote command: {remote_cmd}")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=fake_run_ssh) as run_ssh_mock:
            logs = read_runtime_log_tails_conn(connection)

        self.assertEqual(logs["remote_payload_log_dir"], f"(unavailable from active {probe.RUNTIME_SMB_CONF})")
        self.assertEqual(logs["remote_manager_log_tail"], "manager log")
        self.assertEqual(logs["remote_rsync_log_tail"], "rsync log")
        self.assertEqual(logs["remote_diskless_discovery_log_tail"], "ram discovery log")
        self.assertNotIn("remote_discovery_log_tail", logs)
        self.assertEqual(logs["remote_smbd_ram_log_tail"], "ram smbd log")
        self.assertNotIn("remote_smbd_log_tail", logs)
        self.assertEqual(run_ssh_mock.call_count, 7)

    def test_read_remote_service_socket_diagnostics_conn_scopes_fstat_to_service_processes(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        stdout = (
            "smbd:\nroot smbd 101 10 internet stream tcp 0x0 *:445\n"
            "wcifsnd:\n(no internet sockets reported)\n"
            "rsync:\nroot rsync 103 10 internet stream tcp 0x0 *:873\n"
        )
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=stdout)

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = probe.read_remote_service_socket_diagnostics_conn(connection)

        self.assertEqual(result, stdout.strip())
        args, kwargs = run_ssh_mock.call_args
        self.assertEqual(args[0], connection)
        self.assertIn('capture_fstat_for_ucomm "$ps_out" "$proc_name"', args[1])
        self.assertIn("for proc_name in smbd wcifsnd rsync", args[1])
        self.assertIn("/internet/p", args[1])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_read_runtime_ram_diagnostics_conn_lists_present_and_missing_staged_files(self) -> None:
        # Run the real script against a fake RAM tree: staged files are listed,
        # missing ones are named, and nothing aborts on a partial stage.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with tempfile.TemporaryDirectory() as tmp:
            ram = Path(tmp) / "samba4"
            for sub in ("sbin", "etc", "private", "var"):
                (ram / sub).mkdir(parents=True)
            (ram / "sbin" / "smbd").write_text("smbd")
            (ram / "etc" / "smb.conf").write_text("[global]\n")
            locks = Path(tmp) / "Locks"
            locks.mkdir()

            def run_locally(_connection, command, **kwargs):
                command = command.replace("/mnt/Memory/samba4", str(ram)).replace("/mnt/Memory", tmp).replace("/mnt/Locks", str(locks))
                return subprocess.run(command, shell=True, executable="/bin/sh", text=True, capture_output=True)

            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=run_locally) as run_ssh_mock:
                result = read_runtime_ram_diagnostics_conn(connection)

        lines = result.splitlines()
        # The lock directory's own filesystem is reported: a full one makes
        # smbd fail opens, and /mnt/Memory's numbers do not show it.
        df = lines[lines.index("df:") + 1:lines.index("runtime paths:")]
        self.assertTrue(df[0].startswith("Filesystem"))
        self.assertEqual(len(df), 3)
        self.assertTrue(any(line.endswith(f"{ram}/sbin/smbd") and not line.startswith("missing") for line in lines))
        self.assertTrue(any(line.endswith(f"{ram}/etc/smb.conf") and not line.startswith("missing") for line in lines))
        for missing in ("sbin/rsync", "private/smbpasswd", "private/username.map", "etc/rsyncd.conf", "var/rsync.log"):
            self.assertIn(f"missing {ram}/{missing}", lines)
        self.assertFalse(any(".tmp." in line for line in lines))
        _args, kwargs = run_ssh_mock.call_args
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.REMOTE_STATE_PROBE_TIMEOUT_SECONDS)

    def test_read_runtime_ram_diagnostics_conn_keeps_going_without_a_lock_directory(self) -> None:
        # Before boot.sh mounts it there is no /mnt/Locks: df's error is kept
        # and the runtime paths are still listed.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with tempfile.TemporaryDirectory() as tmp:
            ram = Path(tmp) / "samba4"
            ram.mkdir()
            locks = Path(tmp) / "Locks"

            def run_locally(_connection, command, **kwargs):
                command = command.replace("/mnt/Memory/samba4", str(ram)).replace("/mnt/Memory", tmp).replace("/mnt/Locks", str(locks))
                return subprocess.run(command, shell=True, executable="/bin/sh", text=True, capture_output=True)

            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=run_locally):
                result = read_runtime_ram_diagnostics_conn(connection)

        lines = result.splitlines()
        df = lines[lines.index("df:") + 1:lines.index("runtime paths:")]
        self.assertEqual(len(df), 3)
        # GNU df uses the invoked /bin/df path; BSD df prints its basename.
        self.assertEqual(
            [line.removeprefix("/bin/") for line in df if str(locks) in line],
            [f"df: {locks}: No such file or directory"],
        )
        self.assertIn(f"missing {ram}/sbin/smbd", lines)

    def test_read_kern_limits_conn_keeps_the_values_and_the_errors(self) -> None:
        # A kernel that refuses one name still reports the others, and the
        # refusal is kept: it is what the manager's raise would have hit.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with tempfile.TemporaryDirectory() as tmp:
            sysctl = Path(tmp) / "sysctl"
            sysctl.write_text('#!/bin/sh\nfor n; do case $n in kern.sbmax) echo "sysctl: $n: no such entry" >&2 ;; '
                              '*) echo "$n = 4096" ;; esac; done\n')
            sysctl.chmod(0o755)

            def run_locally(_connection, command, **kwargs):
                return subprocess.run(command.replace("/sbin/sysctl", str(sysctl)), shell=True,
                                      executable="/bin/sh", text=True, capture_output=True)

            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=run_locally) as run_ssh_mock:
                result = probe.read_kern_limits_conn(connection)

        self.assertEqual(result.splitlines(), ["sysctl: kern.sbmax: no such entry",
                                               "kern.maxfiles = 4096", "kern.maxproc = 4096"])
        _args, kwargs = run_ssh_mock.call_args
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], probe.PROCESS_SNAPSHOT_TIMEOUT_SECONDS)

    def test_probe_device_conn_uses_connection_wrapper_for_remote_probe_sequence(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        def fake_run_ssh(_connection: SshConnection, remote_cmd: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if "uname -s" in remote_cmd:
                return subprocess.CompletedProcess(
                    args=["ssh"], returncode=0, stdout="NetBSD\n6.0\nearmv4\nno-rc.local-autostart\n")
            if "bs=1 skip=5" in remote_cmd:
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="little\n")
            self.fail(f"unexpected remote command: {remote_cmd}")

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=fake_run_ssh) as run_ssh_mock, \
                    mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=device_acp(
                        syAP="0x00000077\n", syAM="TimeCapsule8,119\n", waMA="02-AA-BB-CC-DD-EE\n")) as acp_mock:
                result = probe.probe_device_conn(connection)

        self.assertTrue(result.ssh_authenticated)
        self.assertEqual(result.os_name, "NetBSD")
        self.assertEqual(result.elf_endianness, "little")
        self.assertEqual(result.airport_model, "TimeCapsule8,119")
        self.assertEqual(result.airport_mac, "02:aa:bb:cc:dd:ee")
        self.assertFalse(result.rc_local_autostart)
        self.assertEqual(run_ssh_mock.call_count, 2)
        for call in (*run_ssh_mock.call_args_list, *acp_mock.call_args_list):
            args, _kwargs = call
            self.assertEqual(args[0], connection)
            self.assertEqual(len(args), 2)

    def test_a_device_whose_acp_hangs_or_is_missing(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        cases = (
            (ended_at_deadline(), SshAccessStatus.TRANSPORT_FAILED),
            # Some other computer: the login works, and it is no AirPort.
            (acp_ran("sh: /usr/bin/acp: not found\n", 127), SshAccessStatus.OPEN_AUTHENTICATED),
        )
        for answer, status in cases:
            with self.subTest(status=status), \
                    mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None), \
                    mock.patch("timecapsulesmb.device.probe._probe_remote_os_info_conn",
                               return_value=("NetBSD", "6.0", "earmv4", False)), \
                    mock.patch("timecapsulesmb.device.probe._probe_remote_elf_endianness_result_conn",
                               return_value=probe.ElfEndiannessProbeResult("little")), \
                    mock.patch("timecapsulesmb.device.command.run_ssh", return_value=answer):
                result = probe.probe_device_conn(connection)
                self.assertEqual(result.ssh_status, status)
                self.assertIsNone(result.airport_model)
                self.assertEqual(result.failure is not None, status is SshAccessStatus.TRANSPORT_FAILED)

    def test_identity_probe_keeps_missing_or_invalid_mac_optional(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        for printed, expected in (("02-AA-BB-CC-DD-EE\n", "02:aa:bb:cc:dd:ee"), ("02:aa:bb:cc:dd:ee\n", "02:aa:bb:cc:dd:ee"),
                                  ("\n", None), (failed_get("waMA"), None), ("00:00:00:00:00:00\n", None)):
            with self.subTest(printed=printed), mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=device_acp(
                    syAP="0x00000077\n", syAM="TimeCapsule8,119\n", waMA=printed)):
                result = probe.probe_remote_airport_identity_conn(connection)
                self.assertEqual((result.model, result.syap, result.airport_mac), ("TimeCapsule8,119", "119", expected))

    def test_probe_device_conn_reports_closed_ssh_port_without_remote_probe(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value="timed out") as connect_mock:
            with mock.patch("timecapsulesmb.device.probe.run_ssh") as run_ssh_mock:
                result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.CLOSED)
        self.assertFalse(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertEqual(result.error, "SSH is not reachable yet.")
        # Why the port failed is kept: a refused connect is SSH off, a timeout
        # may be a slow device (services.configure looks again).
        self.assertEqual(result.ssh_port_error, "timed out")
        connect_mock.assert_called_once_with("10.0.0.2", 22)
        run_ssh_mock.assert_not_called()

    def test_probe_keeps_an_ssh_timeout_so_its_error_keeps_the_timeouts_guidance(self) -> None:
        # A probe command that does not answer is a timeout, not a dropped
        # connection: the result keeps the exception for the error raised later.
        connection = SshConnection("root@10.0.0.2", "pw", "")
        timeout = probe.SshCommandTimeout("Timed out waiting for ssh command to finish: uname")
        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None), \
                mock.patch("timecapsulesmb.device.probe._probe_remote_os_info_conn", side_effect=timeout):
            result = probe.probe_device_conn(connection)
        self.assertEqual(result.ssh_status, SshAccessStatus.TRANSPORT_FAILED)
        self.assertIs(result.failure, timeout)
        self.assertEqual(result.error, str(timeout))

    def test_probe_device_conn_reports_auth_rejection_separately(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=SshAuthenticationError("Permission denied")):
                result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.AUTH_REJECTED)
        self.assertTrue(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertEqual(result.error, "Permission denied")

    def test_probe_device_conn_reports_algorithm_negotiation_separately(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        error = SshAlgorithmNegotiationError(
            "Unable to negotiate: no matching MAC found. Their offer: hmac-md5,hmac-sha1",
            algorithm="mac",
            offered=("hmac-md5", "hmac-sha1"),
        )

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=error):
                result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED)
        self.assertTrue(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertIn("no matching MAC found", result.error or "")

    def test_probe_device_conn_reports_transport_failure_without_auth_rejection(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=SshNetworkError("Connection timed out")):
                result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.TRANSPORT_FAILED)
        self.assertTrue(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertEqual(result.error, "Connection timed out")
        self.assertIsNone(result.mac_network_filters)

    def test_local_client_failures_do_not_collect_network_filters(self) -> None:
        from timecapsulesmb.transport.errors import SshClientConfigError, ssh_signal_error
        import signal

        errors = [SshClientConfigError("Upgrade OpenSSH"), *(ssh_signal_error(n) for n in (signal.SIGKILL, signal.SIGTERM, signal.SIGINT, 99))]
        for error in errors:
            with self.subTest(error=error), \
                 mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None), \
                 mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=error), \
                 mock.patch("timecapsulesmb.device.probe.mac_network_filters") as collect:
                result = probe.probe_device_conn(SshConnection("root@10.0.0.2", "pw", ""))
            self.assertEqual(result.ssh_status, SshAccessStatus.CLIENT_FAILED)
            self.assertEqual(result.error, str(error))
            self.assertIsNone(result.mac_network_filters)
            collect.assert_not_called()

    def test_probe_device_conn_reports_a_connection_this_mac_dropped_with_its_filters(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        dropped = SshLocalNetworkFilteredError("This Mac dropped the connection ... (ssh: ...)")
        filters = {"mac_network_extensions": ["com.objective-see.lulu.extension [activated enabled]"]}

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=dropped):
                with mock.patch("timecapsulesmb.device.probe.mac_network_filters", return_value=filters) as collect:
                    result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.LOCAL_NETWORK_FILTERED)
        # The app's own connection to port 22 worked; only ssh's was dropped.
        self.assertTrue(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertEqual(result.error, str(dropped))
        self.assertEqual(result.mac_network_filters, filters)
        collect.assert_called_once_with()
        # Probe results stay hashable with the filter fields attached.
        hash(result)

    def test_probe_device_conn_reports_device_probe_failure_after_ssh_auth(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")

        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None):
            with mock.patch("timecapsulesmb.device.probe._probe_remote_os_info_conn", side_effect=DeviceError("bad uname")):
                result = probe.probe_device_conn(connection)

        self.assertEqual(result.ssh_status, SshAccessStatus.DEVICE_PROBE_FAILED)
        self.assertTrue(result.ssh_port_reachable)
        self.assertFalse(result.ssh_authenticated)
        self.assertEqual(result.error, "bad uname")

    def test_probe_remote_os_info_conn_ignores_ssh_client_preamble(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout=(
                "Warning: No xauth data; using fake authentication data for X11 forwarding.\n"
                "X11 forwarding request failed on channel 0.\n"
                "NetBSD\n"
                "4.0_STABLE\n"
                "earmv4\n"
                "rc.local-autostart\n"
            ),
        )

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
            result = probe._probe_remote_os_info_conn(connection)

        self.assertEqual(result, ("NetBSD", "4.0_STABLE", "earmv4", True))

    def test_probe_remote_os_info_conn_reads_the_boot_hook_from_login_in_the_same_command(self) -> None:
        # Run the probe's own shell command here, against a stand-in LOGIN:
        # deploy and fsck learn the NetBSD4 boot hook from it before rebooting.
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        captured: list[str] = []

        def capture(_connection, remote_cmd, **_kwargs):
            captured.append(remote_cmd)
            return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="NetBSD\n4.0\nevbarm\nno-rc.local-autostart\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=capture):
            probe._probe_remote_os_info_conn(connection)
        command = captured[0]
        # The device has no grep, awk, wc or head.
        for tool in ("grep", "awk", "wc ", "head", "tr "):
            self.assertNotIn(tool, command)

        cases = {
            "patched": ("#!/bin/sh\nif [ -x /mnt/Flash/rc.local ]; then\n    /mnt/Flash/rc.local\nfi\n", "rc.local-autostart"),
            "stock": ("#!/bin/sh\n# LOGIN\nexit 0\n", "no-rc.local-autostart"),
            "missing": (None, "no-rc.local-autostart"),
        }
        for name, (content, expected) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                login = Path(tmp) / "LOGIN"
                if content is not None:
                    login.write_text(content)
                local = command.replace(probe.NETBSD4_LOGIN_PATH, str(login))
                out = subprocess.run(local, shell=True, capture_output=True, text=True, check=True).stdout
                self.assertEqual(out.splitlines()[-1], expected)
                self.assertEqual(len(out.splitlines()), 4)

    def test_probe_remote_os_info_conn_rejects_output_without_the_boot_hook_line(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="NetBSD\n4.0\nevbarm\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
            with self.assertRaises(DeviceError):
                probe._probe_remote_os_info_conn(connection)

    def test_probe_remote_elf_endianness_uses_dd_and_sed_only(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="\\001$\nlittle\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc) as run_ssh_mock:
            result = probe._probe_remote_elf_endianness_result_conn(connection)

        self.assertEqual(result.endianness, "little")
        self.assertIsNone(result.detail)
        remote_cmd = run_ssh_mock.call_args.args[1]
        self.assertIn("/bin/dd", remote_cmd)
        self.assertIn("/usr/bin/sed -n l", remote_cmd)
        self.assertNotIn("/usr/bin/tr", remote_cmd)
        self.assertNotIn("/usr/bin/od", remote_cmd)

    def test_probe_remote_elf_endianness_retries_raw_compare_when_sed_unknown(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        sed_proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="sed_b5=\nunknown\n")
        raw_proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="little\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=[sed_proc, raw_proc]) as run_ssh_mock:
            result = probe._probe_remote_elf_endianness_result_conn(connection)

        self.assertEqual(result.endianness, "little")
        self.assertIsNotNone(result.detail)
        self.assertIn("sed=unknown", result.detail or "")
        self.assertIn("raw=little", result.detail or "")
        self.assertEqual(run_ssh_mock.call_count, 2)
        sed_cmd = run_ssh_mock.call_args_list[0].args[1]
        raw_cmd = run_ssh_mock.call_args_list[1].args[1]
        self.assertIn("/usr/bin/sed -n l", sed_cmd)
        self.assertIn("printf", raw_cmd)
        self.assertNotIn("/usr/bin/sed -n l", raw_cmd)

    def test_probe_remote_elf_endianness_keeps_detail_when_both_methods_unknown(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        sed_proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="sed_b5=unexpected\nunknown\n")
        raw_proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="raw_compare=nomatch\nunknown\n")

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=[sed_proc, raw_proc]):
            result = probe._probe_remote_elf_endianness_result_conn(connection)

        self.assertEqual(result.endianness, "unknown")
        self.assertIsNotNone(result.detail)
        self.assertIn("sed_b5=unexpected", result.detail or "")
        self.assertIn("raw_compare=nomatch", result.detail or "")

    def test_the_model_and_its_number_name_the_device(self) -> None:
        unreadable = "AirPort identity syAP was not parseable: later"
        cases = (
            # syAM, syAP, the device found, why
            ("TimeCapsule8,119", "0x00000077", ("TimeCapsule8,119", "119"), "found AirPort model TimeCapsule8,119"),
            ("AirPort7,120", "0x00000078", ("AirPort7,120", "120"), "found AirPort model AirPort7,120"),
            ("TimeCapsule6,106", None, ("TimeCapsule6,106", "106"), "found AirPort model TimeCapsule6,106"),
            (None, "0x00000071", ("TimeCapsule6,113", "113"), "found AirPort syAP 113"),
            ("NewCapsule9,1", "0x00000071", ("TimeCapsule6,113", "113"), "found AirPort syAP 113"),
            ("TimeCapsule8,119", "0x00000078", (None, None),
             "AirPort identity mismatch: syAM TimeCapsule8,119 expects syAP 119, got 120"),
            ("TimeCapsule8,119", "later", ("TimeCapsule8,119", "119"), f"found AirPort model TimeCapsule8,119; {unreadable}"),
            (None, "later", (None, None), unreadable),
            (None, "0x00000001", (None, None), "unsupported AirPort syAP 1"),
            (None, None, (None, None), "no supported AirPort identity found"),
        )
        for model, syap, found, detail in cases:
            with self.subTest(model=model, syap=syap):
                result = probe.airport_identity(model, syap)
                self.assertEqual(((result.model, result.syap), result.detail), (found, detail))


class AirportAcpReadingTests(unittest.TestCase):
    """The admin password and AirPort MAC, read over network ACP.

    SSH checks only the first 8 characters of the root password; ACPd checks
    all of syPW on every request, so a read that ACPd accepts proves the
    password every reboot needs.
    """

    def read(self, *answers: object) -> tuple[probe.AirportAcpReading, mock.Mock, mock.Mock]:
        get = mock.Mock(side_effect=list(answers))
        with mock.patch.object(probe.acp, "get_properties", get), mock.patch.object(probe.time, "sleep") as sleep:
            reading = REAL_READ_AIRPORT_ACP("root@10.0.0.2", "s3cret-pw")
        return reading, get, sleep

    def test_an_accepted_read_matches_the_password_and_gives_the_mac(self) -> None:
        reading, get, sleep = self.read({"waMA": bytes.fromhex("02000000000A")})

        self.assertEqual(reading, probe.AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:0a"))
        get.assert_called_once_with("10.0.0.2", "s3cret-pw", ("waMA", "syNm", "syDN"), timeout=probe.ACP_IDENTITY_READ_TIMEOUT_SECONDS)
        sleep.assert_not_called()

    def test_a_rejected_password_is_a_mismatch_without_a_retry(self) -> None:
        reading, get, sleep = self.read(acp.ACPAuthError("ACP command failed with error_code -0x10"))

        self.assertIs(reading.password_matches, False)
        self.assertIsNone(reading.airport_mac)
        get.assert_called_once()
        sleep.assert_not_called()

    def test_a_failed_read_is_retried_once_five_seconds_later(self) -> None:
        reading, get, sleep = self.read(
            acp.ACPConnectionError("Could not connect to ACP on 10.0.0.2:5009: timed out"),
            {"waMA": bytes.fromhex("020000000001")},
        )

        self.assertIs(reading.password_matches, True)
        self.assertEqual(reading.airport_mac, "02:00:00:00:00:01")
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(5.0)

    def test_a_single_attempt_read_is_not_retried(self) -> None:
        get = mock.Mock(side_effect=[acp.ACPConnectionError("ACP receive failed: timed out")])
        with mock.patch.object(probe.acp, "get_properties", get), mock.patch.object(probe.time, "sleep") as sleep:
            reading = REAL_READ_AIRPORT_ACP("root@10.0.0.2", "pw", attempts=1)

        self.assertIsNone(reading.password_matches)
        get.assert_called_once()
        sleep.assert_not_called()

    def test_two_failed_reads_are_unknown_not_a_wrong_password(self) -> None:
        reading, get, sleep = self.read(
            acp.ACPConnectionError("ACP receive failed: timed out"),
            acp.ACPProtocolError("ACP response had invalid magic"),
        )

        self.assertIsNone(reading.password_matches)
        self.assertEqual(reading.error, "ACP response had invalid magic")
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(5.0)

    def test_an_unreadable_or_invalid_mac_still_proves_the_password(self) -> None:
        for answer in (
            {"waMA": acp.ACPPropertyError("ACP property waMA failed with error_code -0x1a37")},
            {"waMA": b"\x00" * 6},
            {},
        ):
            with self.subTest(answer=answer):
                reading, _get, _sleep = self.read(answer)
                self.assertEqual(reading, probe.AirportAcpReading(password_matches=True, airport_mac=None))

    def test_the_admin_password_is_read_only_with_a_password(self) -> None:
        answer = mock.Mock(return_value=probe.AirportAcpReading(password_matches=False))
        with mock.patch.object(probe, "read_airport_acp", answer):
            self.assertEqual(
                probe.read_admin_password(SshConnection("root@10.0.0.2", "", "")),
                probe.AirportAcpReading(password_matches=None),
            )
            answer.assert_not_called()
            self.assertIs(probe.read_admin_password(SshConnection("root@10.0.0.2", "pw", "")).password_matches, False)
        answer.assert_called_once_with("root@10.0.0.2", "pw")

    def test_every_read_gives_the_names_in_the_same_request(self) -> None:
        get = mock.Mock(return_value={"waMA": bytes.fromhex("02000000000A"), "syNm": b" Office Capsule\x00",
                                      "syDN": b"Den\x00"})
        with mock.patch.object(probe.acp, "get_properties", get):
            reading = REAL_READ_AIRPORT_ACP("root@10.0.0.2", "pw")

        get.assert_called_once_with("10.0.0.2", "pw", ("waMA", "syNm", "syDN"), timeout=probe.ACP_IDENTITY_READ_TIMEOUT_SECONDS)
        # NUL padding goes; Apple advertises the rest of syNm byte for byte.
        self.assertEqual(reading, probe.AirportAcpReading(
            password_matches=True, airport_mac="02:00:00:00:00:0a", airport_name=" Office Capsule", airport_dns_name="Den",
        ))

    def test_an_unreadable_name_keeps_the_mac(self) -> None:
        # An unset syDN is an error element; the other names still answer.
        unset = acp.ACPPropertyError("ACP property syDN failed with error_code -0x1a37")
        for name in (acp.ACPPropertyError("ACP property syNm failed with error_code -0x1a37"), b"", None):
            with self.subTest(name=name):
                answer = {"waMA": bytes.fromhex("02000000000A"), "syDN": unset}
                if name is not None:
                    answer["syNm"] = name
                with mock.patch.object(probe.acp, "get_properties", return_value=answer):
                    reading = REAL_READ_AIRPORT_ACP("root@10.0.0.2", "pw")
                self.assertEqual(reading.airport_mac, "02:00:00:00:00:0a")
                self.assertIsNone(reading.airport_name)
                self.assertIsNone(reading.airport_dns_name)

    def test_an_unknown_password_check_says_why(self) -> None:
        cases = (
            (probe.AirportAcpReading(password_matches=True, airport_mac=DEVICE_MAC), {"sypw_check": "match"}),
            (probe.AirportAcpReading(password_matches=False), {"sypw_check": "mismatch"}),
            (probe.AirportAcpReading(password_matches=None), {"sypw_check": "unknown"}),
            (
                probe.AirportAcpReading(password_matches=None, error="Could not connect to ACP on 10.0.0.2:5009: timed out"),
                {"sypw_check": "unknown", "acp_read_error": "Could not connect to ACP on 10.0.0.2:5009: timed out"},
            ),
        )
        for reading, fields in cases:
            with self.subTest(reading=reading):
                self.assertEqual(probe.password_check_fields(reading), fields)


class FileLocksCommandTests(unittest.TestCase):
    """file_locks_command runs on the device's sh; here it runs on the host's,
    with a stand-in for the service that prints the files it was given."""

    def run_command(self, root: Path, patterns: tuple[str, ...]) -> subprocess.CompletedProcess:
        service = root / "service"
        service.write_text('#!/bin/sh\nshift\nfor f; do echo "locks $f"; done\n')
        service.chmod(0o755)
        return subprocess.run(["/bin/sh", "-c", probe.file_locks_command(patterns, str(service))],
                              capture_output=True, text=True, timeout=10)

    def test_only_files_the_patterns_match_are_listed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "locks").mkdir()
            for name in ("locking.tdb", "brlock.tdb", "msg.lock"):
                (root / "locks" / name).write_bytes(b"")
            (root / "locks" / "dir.tdb").mkdir()
            result = self.run_command(root, (f"{root}/locks/*.tdb", f"{root}/missing/*.tdb"))
        self.assertEqual(result.returncode, 0, result.stderr)
        # No literal unmatched pattern, no directory, nothing that is not a TDB.
        self.assertEqual(result.stdout.splitlines(),
                         [f"locks {root}/locks/brlock.tdb", f"locks {root}/locks/locking.tdb"])

    def test_nothing_matched_runs_no_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_command(Path(tmp), (f"{tmp}/none/*.tdb",))
        self.assertEqual((result.returncode, result.stdout), (0, ""))


class DiskEvidenceTests(unittest.TestCase):
    """read_disk_evidence_conn adds to a report; it never fails one."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")

    def read(self, answers, **kwargs):
        with mock.patch("timecapsulesmb.device.probe.read_remote_command_conn", side_effect=answers) as read:
            evidence = probe.read_disk_evidence_conn(self.CONNECTION, **kwargs)
        self.commands = [call.args[1] for call in read.call_args_list]
        return evidence

    def test_the_kernels_disks_are_read_first_and_an_empty_answer_is_said(self) -> None:
        evidence = self.read(["md0 dk0\n", "", "x" * 100_000])
        self.assertEqual(self.commands[0], "/sbin/sysctl -n hw.disknames")
        self.assertEqual(evidence["remote_kernel_disknames"], "md0 dk0")
        self.assertEqual(evidence["remote_kernel_disk_messages"], "(empty)")
        self.assertLess(len(evidence["remote_diskd_threads"]), 100_000)

    def test_a_failed_read_is_recorded_and_ends_the_reads_only_when_asked(self) -> None:
        timeout = SshCommandTimeout("Timed out")
        evidence = self.read(["wd0", timeout, "threads"])
        self.assertEqual(evidence, {"remote_kernel_disknames": "wd0", "remote_diskd_threads": "threads",
                                    "remote_kernel_disk_messages_error": "SshCommandTimeout: Timed out"})
        evidence = self.read([timeout, "unused", "unused"], stop_at_failure=True)
        self.assertEqual(evidence, {"remote_kernel_disknames_error": "SshCommandTimeout: Timed out"})
        self.assertEqual(len(self.commands), 1)

    def test_the_flash_evidence_is_the_flash_mount_line_its_space_and_the_last_kernel_messages(self) -> None:
        # The commands in a real sh, with the device's own `mount` output.
        def device(_connection, command, **_kwargs):
            with tempfile.TemporaryDirectory() as tmp:
                for tool, text in (
                    ("mount", "/dev/md0a on / type ffs (local)\n"
                              "/dev/flash2a on /mnt/Flash type ffs (synchronous, nocoredump, noatime, local)\n"
                              "/dev/dk2 on /Volumes/dk2 type hfs (local, journaled)\n"),
                    ("dmesg", "".join(f"line {number}\n" for number in range(100))),
                    ("df", "/dev/flash2a 1052 447 552 44% /mnt/Flash\n"),
                ):
                    fake = Path(tmp) / tool
                    fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{text}EOF\n")
                    fake.chmod(0o755)
                command = command.replace("/sbin/", f"{tmp}/").replace("/bin/df", f"{tmp}/df")
                return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=10)

        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=device):
            evidence = probe.read_flash_evidence_conn(self.CONNECTION)
        self.assertEqual(evidence["remote_flash_mount"],
                         "/dev/flash2a on /mnt/Flash type ffs (synchronous, nocoredump, noatime, local)")
        self.assertEqual(evidence["remote_flash_space"], "/dev/flash2a 1052 447 552 44% /mnt/Flash")
        self.assertEqual(evidence["remote_kernel_messages"].splitlines(), [f"line {number}" for number in range(60, 100)])


class LockWaitersCommandTests(unittest.TestCase):
    """lock_waiters_command runs on the device's sh; here it runs on the
    host's, with stand-ins for the service and fstat that echo their calls."""

    def run_command(self, root: Path, pids, *, service_status: int = 0, descriptors: bool = True) -> str:
        service = root / "service"
        service.write_text(f'#!/bin/sh\necho "registers $*"\necho "service error" >&2\nexit {service_status}\n')
        service.chmod(0o755)
        fstat = root / "fstat"
        fstat.write_text('#!/bin/sh\necho "fstat $*"\necho "fstat error" >&2\n')
        fstat.chmod(0o755)
        command = probe.lock_waiters_command(pids, str(service), str(fstat), descriptors=descriptors)

        def run_locally(_connection, command, **kwargs):
            return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=10)

        connection = SshConnection("root@10.0.0.2", "pw", "-o StrictHostKeyChecking=no")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=run_locally):
            return probe.read_remote_command_conn(connection, command)

    def test_reads_every_waiters_registers_then_each_ones_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_command(Path(tmp), [7652, 1894])
        self.assertEqual(result.splitlines(), [
            "registers --print-syscall-registers 7652 1894",
            "service error",
            "fstat -p 7652",
            "fstat error",
            "fstat -p 1894",
            "fstat error",
        ])

    def test_descriptors_are_still_listed_when_the_registers_cannot_be_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_command(Path(tmp), [7652], service_status=1)
        self.assertIn("fstat -p 7652", result.splitlines())

    def test_without_descriptors_only_the_registers_are_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_command(Path(tmp), [7652, 1894], descriptors=False)
        self.assertEqual(result.splitlines(), ["registers --print-syscall-registers 7652 1894", "service error"])

    def test_only_numbers_reach_the_shell(self) -> None:
        with self.assertRaises(ValueError):
            probe.lock_waiters_command(["7652; reboot"])
