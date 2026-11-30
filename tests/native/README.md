# Native appliance runtime regressions

These tests compile production C modules or run the actual combined manager
against controlled appliance interfaces. Process groups, pipes, signals, file
staging, and publication are real. Apple-specific observations are documented
beside the cases; physical cable tests remain device integration gates.

The shell runtime tests moved with their behavior:

| Former shell responsibility | Native coverage |
| --- | --- |
| MaSt formats, UUIDs, malformed input and volatile fields | `test_mast.py`, `test_storage_settle.py` |
| Share names, collisions, ADisk limits and Samba tuning | `test_samba_config.py`, exact-argv manager case |
| Kernel limits and TCP autosizing, including native MIB lookup/read/write failures | `test_samba_kernel.py` (syscall boundary), `test_manager.py` (startup/restart) |
| Diskd claims, failed mounts, markers and payload choice | `test_storage_runtime.py` |
| RAM copies, auth/config failures, retries and desired-state reversion | `test_worker.py`, `test_staging.py`, `test_manager.py` |
| Bind retention and cold startup | `test_plan.py` |
| Manager, discovery, rsync and telemetry ownership | `test_process.py`, `test_manager.py`, `test_inspect.py` |
| Apple diskd recovery and CIFS/NBNS conflicts | Manager recovery cases; Apple AFP/mDNS exclusion in inspection cases |
| Local hostname resolution and bounded logs | `test_hosts.py`, `test_log_trim.py`, existing timestamp cases |
| No boot/hotplug migration or dependence on TDB/checkpoint presence | Manager legacy-metadata case |
| Buffer-cache stall recovery (kern/60584) | `test_bufstall.py` (decisions, fixture), `test_manager.py` buffer-stall cases |
| One-time boot preparation | `tests/test_native_boot.py` (retained shell, executed directly) |
| Legacy release shutdown and telemetry workspace cleanup | `tests/test_appliance_process_shutdown.py`, `tests/test_telemetry_cleanup.py` |

Tests of shell cadence arithmetic and copying a second full smbd image were
retired deliberately. Absolute deadlines and event-driven recovery replace
those cadences; replacement occurs after the old process group exits so the
15 MiB RAM filesystem does not need two executable images. Small configuration
files are prepared before publication, and interrupted work remains retryable.

Python deployment/storage tests and Doctor checks remain in their existing
suites. The actual patched Samba descriptor/reload/AIO tests live in
`tests/samba/tc_storage_reload_test.c`.

The recovery regressions also cover partial storage outcomes with bounded
retries, unchanged MaSt after a failed preparation, and payload-candidate caches
that follow volume identity across inventory reordering. Retrying a failed disk
must not inspect or claim healthy disks. Retry-only state changes must not
restart Samba or discovery.

`test_nested_owner.py` kills real setup workers while their commands and
children remain alive. The manager's inventory collection test exercises parent
death (the MaSt `acp` job is killed with its group). Standalone ACP cancellation
keeps its separate-group coverage, while managed reads share their job or role's
cleanup boundary. Telemetry retains its protected diagnostic drain policy.

Payload discovery and console logs are trimmed only at launch/restart, using the
actual selected destination. Tests preserve debug output and file identity,
reject symlinks, and verify that healthy audits touch only the bounded RAM logs.
This deliberately provides launch-time retention, not a continuous HDD log cap.

Native NBNS failures stop and reap only discovery's wcifsnd child, then retry
with bounded backoff while preserving Bonjour's original IPC connections.
Apple's reference-counted adds are never retransmitted after an uncertain reply.
`test_wcifsnd.py` covers this recovery: partial registration before a drop
(`test_failed_child_retries_without_withdrawing_bonjour`), deadline/reset
arithmetic (`test_retry_deadlines_cleanup_and_eligibility`), a reply wait that
lengthens after a timeout and goes back to the short one once a child registers
quickly (`test_reply_wait_lengthens_after_a_timeout_for_slow_name_servers`,
`test_a_quick_registration_after_a_lost_reply_brings_back_the_short_wait`), validated-plan
startup gating (`test_ineligible_cold_start_does_not_spawn`,
`test_retry_waits_for_valid_facts_without_dropping_bonjour`), cancelling a
recovery in its registering or backoff phase by IPv4 loss, SIGTERM or parent
EOF (`test_recovery_can_be_cancelled_without_respawning`), and escalation when
the old child ignores SIGTERM (`test_term_ignoring_child_is_killed_and_reaped_within_bound`,
`test_failed_term_ignoring_child_is_reaped_before_retry`). A validated plan
whose NBNS addresses differ from the child's restarts it at once, with no
backoff and never a SIGHUP (`test_a_changed_lease_restarts_the_child_on_the_new_address`,
`test_an_alias_added_then_removed_restarts_the_child_each_time`), on a WAN
link without SMB too, because Apple's child reads every interface
(`test_a_wan_lease_change_restarts_the_child_although_the_wan_has_no_smb`;
a public WAN address stays out of the log,
`test_a_public_wan_lease_change_restarts_the_child_without_logging_the_address`),
while the same addresses in another order or incomplete facts keep it
(`test_the_same_addresses_in_another_order_keep_the_child`,
`test_incomplete_facts_never_restart_the_child_until_they_validate`). Device supervision
verifies that repeated native child deaths preserve discovery, Bonjour, and an
SMB handle. An ACPd-owned wcifsnd appearing after boot is removed by the manager
while discovery and Bonjour remain running. A returning wcifsfs is stopped
without resetting discovery. `test_manager.py` audit tests distinguish those
foreign processes from the healthy child owned by discovery, stop them without
waiting for the next audit
(`test_apple_netbios_daemon_is_stopped_without_waiting_for_the_next_audit`),
and still clean an orphan after discovery dies
(`test_controller_death_cleans_orphaned_native_nbns_before_replacement`).
