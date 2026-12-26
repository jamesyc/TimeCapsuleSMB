import XCTest
@testable import TimeCapsuleSMBApp

final class DeviceDashboardSnapshotMapperTests: XCTestCase {
    func testPassedCheckupMapsRuntimeToInstalledVerified() throws {
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile,
            skipSSH: false,
            state: .passed,
            summary: summary
        )

        XCTAssertEqual(runtimeState?.state, .installedVerified)
        XCTAssertEqual(runtimeState?.source, .doctor)
        XCTAssertEqual(runtimeState?.payloadFamily, "netbsd6_samba4")
        XCTAssertEqual(runtimeState?.verified, true)
    }

    func testSkippedSSHCheckupDoesNotInventRuntimeState() throws {
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "local checks passed", domain: "computer")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile,
            skipSSH: true,
            state: .passed,
            summary: summary
        )

        XCTAssertNil(runtimeState)
    }

    func testThisMacFailuresLeaveTheDeviceHealthy() throws {
        // #372: this Mac's nsmb.conf turned off SMB 3 while the device passed
        // every check of its own.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
            testDoctorCheck(status: "PASS", message: "SMB file create works", domain: "device"),
            testDoctorCheck(status: "FAIL", message: "/etc/nsmb.conf turns off SMB 3", domain: "computer"),
            testDoctorCheck(status: "WARN", message: "Bonjour IPv6 not seen", domain: "computer")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: summary)
        let snapshot = DeviceDashboardSnapshotMapper.checkupSnapshot(
            state: .failed, summary: summary, observedAt: Date(timeIntervalSince1970: 1))

        XCTAssertEqual(runtimeState?.state, .installedVerified)
        // The Checkup itself failed; each section keeps its own result.
        XCTAssertEqual(snapshot.state, .failed)
        XCTAssertEqual([snapshot.passCount, snapshot.warnCount, snapshot.failCount], [2, 1, 1])
        XCTAssertEqual(snapshot.device?.status, .pass)
        XCTAssertEqual(snapshot.device.map { [$0.passCount, $0.warnCount, $0.failCount] }, [2, 0, 0])
        XCTAssertEqual(snapshot.thisMac?.status, .fail)
        XCTAssertEqual(snapshot.thisMac.map { [$0.passCount, $0.warnCount, $0.failCount] }, [0, 1, 1])
    }

    func testDeviceFailuresStillMarkTheDeviceUnhealthy() throws {
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "managed smbd parent process is not running", domain: "device"),
            testDoctorCheck(status: "FAIL", message: "SMB IPv4 is not reachable", domain: "computer")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: summary)
        let snapshot = DeviceDashboardSnapshotMapper.checkupSnapshot(
            state: .failed, summary: summary, observedAt: Date(timeIntervalSince1970: 1))

        XCTAssertEqual(runtimeState?.state, .unhealthy)
        XCTAssertEqual(runtimeState?.summary, "PASS 0, WARN 0, FAIL 1")
        XCTAssertEqual([snapshot.passCount, snapshot.warnCount, snapshot.failCount], [0, 0, 2])
        XCTAssertEqual(snapshot.device?.status, .fail)
    }

    func testCheckupThatReachedNothingOnTheDeviceKeepsTheDevicesLastKnownHealth() throws {
        // SSH refused (a VPN on this Mac, or the device off): nothing says the
        // device is broken, so its saved health stays; the Connection row and
        // the Checkup's own result show the failure.
        var profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        profile.runtimeState = testRuntimeState(state: .installedVerified, payloadFamily: "netbsd6_samba4", verified: true)
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "ssh down", domain: "computer"),
            testDoctorCheck(status: "SKIP", message: "device checks skipped", domain: "device", code: "device_not_checked")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: summary)
        let snapshot = DeviceDashboardSnapshotMapper.checkupSnapshot(
            state: .failed, summary: summary, observedAt: Date(timeIntervalSince1970: 1))

        XCTAssertNil(runtimeState)
        XCTAssertEqual(snapshot.state, .failed)
        XCTAssertEqual(snapshot.device?.status, .notChecked)
        XCTAssertEqual(snapshot.thisMac?.status, .fail)
    }

    func testPayloadMissingOrDamagedOnDiskNeedsInstallEvenOnNetBSD4() throws {
        // Erased disk, or a damaged copy on it: Activate cannot help, only
        // Install / Update can. The same Checkup on NetBSD 4 must not ask for
        // Activate, and the state keeps which of the two it was.
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        for code in [DoctorSummary.payloadMissingFromDiskResultCode, DoctorSummary.payloadDamagedOnDiskResultCode] {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "FAIL", message: "the Samba files on the disk cannot be used",
                                domain: "device", code: code)
            ])

            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)

            XCTAssertEqual(summary.payloadProblemCode, code)
            XCTAssertEqual(runtimeState?.state, .notInstalled)
            XCTAssertEqual(runtimeState?.errorCode, code)
        }
    }

    func testAnInternalDiskThatIsOutBesideAServingUsbDiskKeepsTheRuntimeVerified() throws {
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        for code in DoctorSummary.internalDiskResultCodes {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "PASS", message: "managed smbd is ready", domain: "device"),
                testDoctorCheck(status: "WARN", message: "the internal disk is out", domain: "device", code: code)
            ])

            XCTAssertNil(summary.internalDiskProblemCode, code)
            XCTAssertEqual(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .passed, summary: summary)?.state, .installedVerified, code)
        }
    }

    func testAnInternalDiskThatIsOutWithNothingServingNeverAsksForInstallOrActivate() throws {
        for family in ["netbsd6_samba4", "netbsd4le_samba4"] {
            let profile = try makeProfile(payloadFamily: family)
            let disks = DoctorSummary.replaceDiskResultCodes.union(DoctorSummary.internalDiskResultCodes)
            for code in disks {
                for samba in [DoctorSummary.runtimeNotStartedResultCode, DoctorSummary.runtimeNotInstalledResultCode] {
                    let summary = try makeDoctorSummary(checks: [
                        testDoctorCheck(status: "FAIL", message: "the internal disk is out", domain: "device", code: code),
                        testDoctorCheck(status: "FAIL", message: "Samba is off", domain: "device", code: samba)
                    ])

                    let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                        profile: profile, skipSSH: false, state: .failed, summary: summary)
                    XCTAssertEqual(state?.state, .unhealthy, "\(family) \(code) \(samba)")
                    XCTAssertEqual(state?.errorCode, code, "\(family) \(samba)")
                }
            }
        }
    }

    func testMissingFilesOfferInstallOnUsbOnlyWhenTheInternalDiskIsGoneForGood() throws {
        // A failed Seagate is a warning then; a disk that may come back is
        // the failure, and its own fix comes before a reinstall.
        let missing = testDoctorCheck(status: "FAIL", message: "no mounted disk holds the files", domain: "device",
                                      code: DoctorSummary.payloadMissingFromDiskResultCode,
                                      extraDetails: ["payload_missing": .string("usb_disk"),
                                                     "disks": .array([.string("Backups")])])
        for family in ["netbsd6_samba4", "netbsd4le_samba4"] {
            let profile = try makeProfile(payloadFamily: family)
            let failed = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "WARN", message: "the internal disk has failed", domain: "device",
                                code: DoctorSummary.diskSeagateFailedResultCode),
                missing
            ])
            let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: failed)
            XCTAssertEqual(state?.state, .notInstalled, family)
            XCTAssertEqual(state?.errorCode, DoctorSummary.payloadNotFoundResultCode, family)

            // Kernel errors on the internal disk: with a USB disk Install can
            // use they are the warning. As the failure, no install helps.
            for (status, expected, code) in [
                ("WARN", DeviceRuntimeState.notInstalled, DoctorSummary.payloadNotFoundResultCode),
                ("FAIL", .unhealthy, DoctorSummary.diskFailingResultCode)
            ] {
                let failing = try makeDoctorSummary(checks: [
                    testDoctorCheck(status: status, message: "the kernel logged disk errors", domain: "device",
                                    code: DoctorSummary.diskFailingResultCode),
                    missing
                ])
                let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                    profile: profile, skipSSH: false, state: .failed, summary: failing)
                XCTAssertEqual(state?.state, expected, status)
                XCTAssertEqual(state?.errorCode, code, status)
            }

            for code in DoctorSummary.internalDiskResultCodes {
                let out = try makeDoctorSummary(checks: [
                    testDoctorCheck(status: "FAIL", message: "the internal disk is out", domain: "device", code: code),
                    missing
                ])
                let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                    profile: profile, skipSSH: false, state: .failed, summary: out)
                XCTAssertEqual(state?.state, .unhealthy, code)
                XCTAssertEqual(state?.errorCode, code)
            }
        }
    }

    func testADeviceNotActivatedYetKeepsActivateWhileSomethingMayStillServe() throws {
        // A USB disk Samba may start from (a warning), or a device that has
        // only just started (information).
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        for (status, code) in [("WARN", "internal_disk_not_detected"), ("INFO", "internal_disk_not_in_use_yet")] {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: status, message: "the internal disk is out", domain: "device", code: code),
                testDoctorCheck(status: "FAIL", message: "Samba is not running", domain: "device",
                                code: DoctorSummary.runtimeNotStartedResultCode)
            ])

            XCTAssertEqual(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)?.state, .activationNeeded, code)
        }
    }

    func testABlankUsbDiskIsNoInternalDiskProblem() throws {
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "a USB disk has no HFS volume", domain: "device",
                            code: "disk_no_hfs_partition", extraDetails: ["builtin": .bool(false)]),
            testDoctorCheck(status: "FAIL", message: "Samba is not running", domain: "device",
                            code: DoctorSummary.runtimeNotStartedResultCode)
        ])

        XCTAssertNil(summary.internalDiskProblemCode)
        XCTAssertEqual(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: summary)?.state, .activationNeeded)
    }

    func testSambaFilesTheDisksDoNotShowErasedStillNeedInstallUnderTheirOwnCode() throws {
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        for (why, code) in [("not_connected", DoctorSummary.payloadNotConnectedResultCode),
                            ("unknown", DoctorSummary.payloadNotFoundResultCode)] {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "FAIL", message: "no mounted disk holds the files", domain: "device",
                                code: DoctorSummary.payloadMissingFromDiskResultCode,
                                extraDetails: ["payload_missing": .string(why)])
            ])

            let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)
            XCTAssertEqual(state?.state, .notInstalled, why)
            XCTAssertEqual(state?.errorCode, code, why)
        }
    }

    func testSambaFilesMissingWhileADiskIsBusyOfferNoInstall() throws {
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "INFO", message: "the device is formatting a disk", domain: "device",
                            code: "disk_format_running"),
            testDoctorCheck(status: "FAIL", message: "no mounted disk holds the files", domain: "device",
                            code: DoctorSummary.payloadMissingFromDiskResultCode,
                            extraDetails: ["payload_missing": .string("busy")])
        ])

        XCTAssertNil(summary.payloadProblemCode)
        let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: summary)
        XCTAssertEqual(state?.state, .unhealthy)
        XCTAssertEqual(state?.errorCode, "doctor_failed")
    }

    func testWorkOnADiskHoldsBackInstallAndActivate() throws {
        // Each of these alone offers Install, or Activate on NetBSD 4; both
        // would cut off a disk check or a format, so the row then sends the
        // user to the Checkup, which says to wait.
        let offers: [(code: String, family: String, state: DeviceRuntimeState)] = [
            (DoctorSummary.runtimeNotInstalledResultCode, "netbsd6_samba4", .notInstalled),
            (DoctorSummary.payloadDamagedOnDiskResultCode, "netbsd6_samba4", .notInstalled),
            (DoctorSummary.rsyncDamagedOnDiskResultCode, "netbsd6_samba4", .unhealthy),
            (DoctorSummary.runtimeNotStartedResultCode, "netbsd4_samba4", .activationNeeded),
        ]
        for offer in offers {
            let failure = testDoctorCheck(status: "FAIL", message: "the helper's line", domain: "device", code: offer.code)
            for work in [nil, "disk_check_running", "disk_format_running"] {
                var profile = try makeProfile(payloadFamily: offer.family)
                let busy = work.map { testDoctorCheck(status: "INFO", message: "a disk is busy", domain: "device", code: $0) }
                let summary = try makeDoctorSummary(checks: [busy, failure].compactMap { $0 })
                XCTAssertEqual(summary.diskBusy, work != nil)
                let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                    profile: profile, skipSSH: false, state: .failed, summary: summary)
                XCTAssertEqual(state?.state, work == nil ? offer.state : .unhealthy, offer.code)

                profile.runtimeState = state
                let row = try XCTUnwrap(DeviceDashboardOverviewPresentation(summary: DeviceDashboardSummary(
                    profile: profile, passwordState: .available, displayStatus: .readyToInstall,
                    primaryAction: .viewCheckup, hostWarning: nil
                )).healthSections.first { $0.domain == .runtime }?.rows.first)
                XCTAssertEqual([.installUpdate, .startSMB].contains(row.action), work == nil, "\(offer.code) \(work ?? "idle")")
            }
        }
    }

    func testWorkOnADiskHoldsBackRestartingOrUnpluggingTheDevice() throws {
        // Each of these alone tells the user to restart or unplug the device,
        // which would cut off the work; a disk's own verdict still leads.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let failures: [(code: String, details: [String: JSONValue])] = [
            (DoctorSummary.kernelMemoryLowResultCode, [:]),
            (DoctorSummary.deviceCannotStartProgramsResultCode, [:]),
            (DoctorSummary.acpdBrokenResultCode, ["acpd_problem": .string("quit"), "acpd_gone": .bool(true)]),
        ]
        let failing = testDoctorCheck(status: "FAIL", message: "the disk is failing", domain: "device",
                                      code: DoctorSummary.diskFailingResultCode)
        for failure in failures {
            let line = testDoctorCheck(status: "FAIL", message: "the helper's line", domain: "device",
                                       code: failure.code, extraDetails: failure.details)
            for work in [nil, "disk_check_running", "disk_format_running"] {
                let busy = work.map { testDoctorCheck(status: "INFO", message: "a disk is busy", domain: "device", code: $0) }
                for (others, code) in [([], work == nil ? failure.code : "doctor_failed"),
                                       ([failing], DoctorSummary.diskFailingResultCode)] {
                    let summary = try makeDoctorSummary(checks: [busy, line].compactMap { $0 } + others)
                    let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                        profile: profile, skipSSH: false, state: .failed, summary: summary)
                    XCTAssertEqual(state?.state, .unhealthy)
                    XCTAssertEqual(state?.errorCode, code, "\(failure.code) \(work ?? "idle")")
                }
            }
        }
    }

    func testTheUsbDiskSambaIsOnNamesItselfAndNeverOffersInstall() throws {
        let missing = DoctorSummary.payloadMissingFromDiskResultCode
        let usb: [String: JSONValue] = ["samba_disk": .string("usb")]
        let cases: [(code: String, details: [String: JSONValue], shown: String, text: String)] = [
            (missing, ["payload_missing": .string("usb_not_connected")],
             DoctorSummary.payloadUsbNotConnectedResultCode, "payload_missing_from_disk.usb_not_connected"),
            (DoctorSummary.payloadUnreadableOnDiskResultCode, usb,
             DoctorSummary.payloadUnreadableOnUsbResultCode, "payload_unreadable_on_disk.usb"),
            (DoctorSummary.diskFailingResultCode, usb, DoctorSummary.diskFailingUsbResultCode, "disk_failing.usb"),
            ("usb_disk_read_only", usb, "usb_disk_read_only", "usb_disk_read_only"),
            // The optional rsync has no line of its own for a USB disk.
            (DoctorSummary.rsyncUnreadableOnDiskResultCode, usb,
             DoctorSummary.rsyncUnreadableOnDiskResultCode, "rsync_unreadable_on_disk"),
        ]
        for item in cases {
            var profile = try makeProfile(payloadFamily: "netbsd6_samba4")
            let summary = try makeDoctorSummary(checks: [
                // The internal disk's own line beside it is a warning.
                testDoctorCheck(status: "WARN", message: "no internal disk", domain: "device",
                                code: "internal_disk_not_detected"),
                testDoctorCheck(status: "FAIL", message: "the helper's line", domain: "device",
                                code: item.code, extraDetails: item.details)
            ])
            profile.runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)
            XCTAssertEqual(profile.runtimeState?.state, .unhealthy, item.code)
            XCTAssertEqual(profile.runtimeState?.errorCode, item.shown)

            let row = try XCTUnwrap(DeviceDashboardOverviewPresentation(summary: DeviceDashboardSummary(
                profile: profile, passwordState: .available, displayStatus: .readyToInstall,
                primaryAction: .viewCheckup, hostWarning: nil
            )).healthSections.first { $0.domain == .runtime }?.rows.first)
            XCTAssertNotEqual(L10n.string("doctor.check.\(item.text)"), "doctor.check.\(item.text)")
            XCTAssertEqual(row.detail, L10n.string("doctor.check.\(item.text)"))
            XCTAssertEqual(row.action, .viewCheckup)
        }
    }

    func testAFailedCheckupWithoutAPayloadCodeHasNoPayloadProblem() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "managed smbd parent process is not running", domain: "device")
        ])
        XCTAssertNil(summary.payloadProblemCode)
    }

    func testDiskNotMountingIsUnhealthyWithItsOwnCode() throws {
        // Installed and running, but no disk mounts: the dashboard names the
        // restart; any other failure keeps the generic code.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let stuck = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "a disk on the device will not mount",
                            domain: "device", code: "disk_not_mounting")
        ])
        let other = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "FAIL", message: "managed smbd parent process is not running", domain: "device")
        ])

        let stuckState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: stuck)
        let otherState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: other)

        XCTAssertTrue(stuck.diskNotMounting)
        XCTAssertFalse(other.diskNotMounting)
        XCTAssertEqual(stuckState?.state, .unhealthy)
        XCTAssertEqual(stuckState?.errorCode, DoctorSummary.diskNotMountingResultCode)
        XCTAssertEqual(otherState?.state, .unhealthy)
        XCTAssertEqual(otherState?.errorCode, "doctor_failed")
    }

    func testTheInternalDisksOwnLineOutranksADiskThatDoesNotMount() throws {
        // The one that does not mount may be a USB disk Samba does not need. An
        // internal disk that is only warned of leaves the failure to the other.
        let mounting = testDoctorCheck(status: "FAIL", message: "a disk on the device will not mount",
                                       domain: "device", code: DoctorSummary.diskNotMountingResultCode)
        func internalDisk(_ status: String) -> JSONValue {
            testDoctorCheck(status: status, message: "the internal disk is not detected", domain: "device",
                            code: "internal_disk_not_detected")
        }
        // Install would not help while the disk stays unmounted.
        let missing = testDoctorCheck(status: "FAIL", message: "Samba is not on any disk that works", domain: "device",
                                      code: DoctorSummary.payloadNotFoundResultCode,
                                      extraDetails: ["payload_missing": .string("usb_disk")])
        let cases: [([JSONValue], String)] = [
            ([internalDisk("FAIL"), mounting], "internal_disk_not_detected"),
            ([mounting, internalDisk("FAIL")], "internal_disk_not_detected"),
            ([internalDisk("WARN"), mounting], DoctorSummary.diskNotMountingResultCode),
            ([mounting, missing], DoctorSummary.diskNotMountingResultCode),
        ]
        for family in ["netbsd6_samba4", "netbsd4le_samba4"] {
            for (checks, code) in cases {
                let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                    profile: try makeProfile(payloadFamily: family), skipSSH: false, state: .failed,
                    summary: try makeDoctorSummary(checks: checks))
                XCTAssertEqual(state?.state, .unhealthy, code)
                XCTAssertEqual(state?.errorCode, code)
            }
        }
    }

    func testADiskThatStoppedRespondingOutranksTheACPdAndMountFailuresItCauses() throws {
        // A process stuck on the disk holds up diskd, and ACPd behind it, so
        // the disk is what the dashboard names, ahead of an ACPd that is gone
        // and a disk that will not mount; a failing disk still comes first.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let stalled = testDoctorCheck(status: "FAIL", message: "The device's disk has stopped responding",
                                      domain: "device", code: DoctorSummary.diskNotRespondingResultCode)
        let acpd = testDoctorCheck(status: "FAIL", message: "Apple ACPd is broken", domain: "device",
                                   code: DoctorSummary.acpdBrokenResultCode,
                                   extraDetails: ["acpd_problem": .string("quit"), "acpd_gone": .bool(true)])
        let mounting = testDoctorCheck(status: "FAIL", message: "a disk on the device will not mount",
                                       domain: "device", code: DoctorSummary.diskNotMountingResultCode)
        let failing = testDoctorCheck(status: "FAIL", message: "the disk is failing",
                                      domain: "device", code: DoctorSummary.diskFailingResultCode)
        // A stuck disk check is the same verdict with the repair's way out.
        let stalledCheck = testDoctorCheck(status: "FAIL", message: "The device's disk has stopped responding",
                                           domain: "device", code: DoctorSummary.diskNotRespondingResultCode,
                                           extraDetails: ["disk_check": .bool(true)])
        // Processes waiting for kernel memory: Checkup's own code, which a
        // disk's verdict beside it outranks, as the helper ranks them.
        let memory = testDoctorCheck(status: "FAIL", message: "The device has run short of memory",
                                     domain: "device", code: DoctorSummary.kernelMemoryLowResultCode)
        // The device refused a command it was sent: the Checkup ends there.
        let refused = testDoctorCheck(status: "FAIL", message: "The device could not start a new program",
                                      domain: "device", code: DoctorSummary.deviceCannotStartProgramsResultCode)
        let cases: [([JSONValue], String)] = [
            ([refused], DoctorSummary.deviceCannotStartProgramsResultCode),
            ([refused, failing], DoctorSummary.diskFailingResultCode),
            ([stalled], DoctorSummary.diskNotRespondingResultCode),
            ([stalled, acpd, mounting], DoctorSummary.diskNotRespondingResultCode),
            ([stalledCheck], DoctorSummary.diskCheckNotRespondingResultCode),
            ([stalledCheck, acpd, mounting], DoctorSummary.diskCheckNotRespondingResultCode),
            ([stalledCheck, failing], DoctorSummary.diskFailingResultCode),
            ([stalled, failing], DoctorSummary.diskFailingResultCode),
            ([mounting], DoctorSummary.diskNotMountingResultCode),
            ([memory], DoctorSummary.kernelMemoryLowResultCode),
            ([memory, acpd, mounting], DoctorSummary.kernelMemoryLowResultCode),
            ([memory, failing], DoctorSummary.diskFailingResultCode),
            ([memory, stalled], DoctorSummary.diskNotRespondingResultCode),
            ([memory, stalledCheck], DoctorSummary.diskCheckNotRespondingResultCode),
        ]
        for (checks, code) in cases {
            let summary = try makeDoctorSummary(checks: checks)
            let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)
            XCTAssertEqual(summary.diskNotResponding, checks.contains(stalled) || checks.contains(stalledCheck))
            XCTAssertEqual(summary.diskCheckNotResponding, checks.contains(stalledCheck))
            XCTAssertEqual(summary.deviceShortageCode, checks.contains(memory) ? DoctorSummary.kernelMemoryLowResultCode
                : checks.contains(refused) ? DoctorSummary.deviceCannotStartProgramsResultCode : nil)
            XCTAssertEqual(state?.state, .unhealthy)
            XCTAssertEqual(state?.errorCode, code)
        }
    }

    func testVolumesInMemoryAreUnhealthyWithTheirOwnCodeBehindAFailingDisk() throws {
        // An erase left a volume only in memory: the dashboard says so, even
        // beside the payload's own FAIL; a failing disk still comes first.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let inMemory = testDoctorCheck(status: "FAIL", message: "“Data” exists only until the next restart",
                                       domain: "device", code: "disk_volumes_in_memory")
        let alone = try makeDoctorSummary(checks: [
            inMemory,
            testDoctorCheck(status: "FAIL", message: "managed smbd parent process is not running", domain: "device")
        ])
        let failing = try makeDoctorSummary(checks: [
            inMemory,
            testDoctorCheck(status: "FAIL", message: "the disk is failing", domain: "device", code: "disk_failing")
        ])

        let aloneState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: alone)
        let failingState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: failing)

        XCTAssertTrue(alone.diskVolumesInMemory)
        XCTAssertEqual(aloneState?.state, .unhealthy)
        XCTAssertEqual(aloneState?.errorCode, DoctorSummary.diskVolumesInMemoryResultCode)
        XCTAssertEqual(failingState?.errorCode, DoctorSummary.diskFailingResultCode)
    }

    func testAnACPdThatIsGoneIsUnhealthyWithItsOwnCode() throws {
        // ACPd quit, or a restart tore it down: unplugging is the one fix. It
        // takes diskd with it, so it explains a disk that will not mount; a
        // failing disk still comes first. A stuck fork of a running ACPd keeps
        // the generic code.
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        func acpd(_ problem: String, gone: Bool = true) -> JSONValue {
            testDoctorCheck(status: "FAIL", message: "Apple ACPd is broken", domain: "device",
                            code: DoctorSummary.acpdBrokenResultCode,
                            extraDetails: ["acpd_problem": .string(problem), "acpd_gone": .bool(gone)])
        }
        let mounting = testDoctorCheck(status: "FAIL", message: "a disk on the device will not mount",
                                       domain: "device", code: DoctorSummary.diskNotMountingResultCode)
        let failing = testDoctorCheck(status: "FAIL", message: "the disk is failing",
                                      domain: "device", code: DoctorSummary.diskFailingResultCode)
        let cases: [(String, [JSONValue], Bool, String)] = [
            ("quit", [acpd("quit")], true, DoctorSummary.acpdBrokenResultCode),
            ("restart never happened", [acpd("restart_never_happened")], true, DoctorSummary.acpdBrokenResultCode),
            ("quit beside a disk that will not mount", [acpd("quit"), mounting], true,
             DoctorSummary.acpdBrokenResultCode),
            ("quit beside a failing disk", [acpd("quit"), failing], true, DoctorSummary.diskFailingResultCode),
            ("stuck fork", [acpd("stuck_child", gone: false)], false, "doctor_failed"),
        ]
        for (name, checks, gone, code) in cases {
            let summary = try makeDoctorSummary(checks: checks)
            let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed, summary: summary)

            XCTAssertEqual(summary.acpdGone, gone, name)
            XCTAssertEqual(state?.state, .unhealthy, name)
            XCTAssertEqual(state?.errorCode, code, name)
        }

        // Samba not started on NetBSD 4 asks for Activate, unless ACPd is
        // gone: Activate would refuse until the device is unplugged.
        let notStarted = testDoctorCheck(status: "FAIL", message: "the runtime is installed but not running",
                                         domain: "device", code: DoctorSummary.runtimeNotStartedResultCode)
        let startable = try makeDoctorSummary(checks: [notStarted])
        let blocked = try makeDoctorSummary(checks: [acpd("restart_never_happened"), notStarted])
        XCTAssertEqual(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: startable)?.state, .activationNeeded)
        let blockedState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .failed, summary: blocked)
        XCTAssertEqual(blockedState?.state, .unhealthy)
        XCTAssertEqual(blockedState?.errorCode, DoctorSummary.acpdBrokenResultCode)
    }

    func testWhatRefusesAnInstallIsShownInsteadOfInstall() throws {
        // The device refuses Install until these are gone, so the button only
        // led to an error. Each beside a device with nothing installed, one
        // whose Samba files are gone, and one with a damaged copy.
        let causes: [(String, [String: JSONValue], String)] = [
            (DoctorSummary.diskNotRespondingResultCode, [:], DoctorSummary.diskNotRespondingResultCode),
            (DoctorSummary.diskNotRespondingResultCode, ["disk_check": .bool(true)],
             DoctorSummary.diskCheckNotRespondingResultCode),
            (DoctorSummary.kernelMemoryLowResultCode, [:], DoctorSummary.kernelMemoryLowResultCode),
            (DoctorSummary.deviceCannotStartProgramsResultCode, [:], DoctorSummary.deviceCannotStartProgramsResultCode),
            (DoctorSummary.diskVolumesInMemoryResultCode, [:], DoctorSummary.diskVolumesInMemoryResultCode),
        ]
        for family in ["netbsd4le_samba4", "netbsd6_samba4"] {
            let profile = try makeProfile(payloadFamily: family)
            func state(_ checks: [JSONValue]) throws -> DeviceRuntimeStateSnapshot? {
                DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                    profile: profile, skipSSH: false, state: .failed, summary: try makeDoctorSummary(checks: checks))
            }
            for missing in [DoctorSummary.runtimeNotInstalledResultCode, DoctorSummary.payloadMissingFromDiskResultCode,
                            DoctorSummary.payloadDamagedOnDiskResultCode] {
                let notInstalled = testDoctorCheck(status: "FAIL", message: "no files", domain: "device", code: missing)
                XCTAssertEqual(try state([notInstalled])?.state, .notInstalled, missing)
                for (code, details, shown) in causes {
                    let cause = testDoctorCheck(status: "FAIL", message: "the cause", domain: "device", code: code,
                                                extraDetails: details)
                    for checks in [[cause], [cause, notInstalled]] {
                        let result = try state(checks)
                        XCTAssertEqual(result?.state, .unhealthy, "\(missing) \(shown)")
                        XCTAssertEqual(result?.errorCode, shown, "\(missing) \(shown)")
                    }
                }
            }
        }
    }

    func testANetBSD4DiskThatIsFailingOrStoppedRespondingIsShownInsteadOfActivate() throws {
        // Samba never started because the disk is failing or stuck, or a
        // process waits for kernel memory, or the device starts no program:
        // Activate cannot start it, or refuses to, so the dashboard names the
        // cause. The same for volumes that are gone after the next restart.
        let profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        let notStarted = testDoctorCheck(status: "FAIL", message: "the runtime is installed but not running",
                                         domain: "device", code: DoctorSummary.runtimeNotStartedResultCode)
        for code in [DoctorSummary.diskNotRespondingResultCode, DoctorSummary.diskFailingResultCode,
                     DoctorSummary.kernelMemoryLowResultCode, DoctorSummary.deviceCannotStartProgramsResultCode,
                     DoctorSummary.diskVolumesInMemoryResultCode] {
            let disk = testDoctorCheck(status: "FAIL", message: "the disk", domain: "device", code: code)
            let state = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: profile, skipSSH: false, state: .failed,
                summary: try makeDoctorSummary(checks: [notStarted, disk]))
            XCTAssertEqual(state?.state, .unhealthy, code)
            XCTAssertEqual(state?.errorCode, code, code)
        }
    }

    func testASectionDecodesWithoutItsTelemetryCodeLists() throws {
        // fail_codes and warn_codes are for telemetry; the app reads only the
        // status and counts.
        let data = Data(#"{"status": "warn", "counts": {"WARN": 1}, "fail_codes": [], "warn_codes": ["x"]}"#.utf8)
        let section = try JSONDecoder().decode(DoctorSection.self, from: data)
        XCTAssertEqual(section, DoctorSection(status: .warn, counts: ["WARN": 1]))
    }

    func testTheHelpersSectionStatusesWinOverTheChecks() throws {
        // The payload's sections decide; a device "not checked" from the helper
        // keeps the saved health even with device rows present.
        var payload = try testDoctorPayload(checks: [
            testDoctorCheck(status: "PASS", message: "local tools", domain: "computer")
        ]).decode(DoctorPayload.self)
        payload.status = .warn
        payload.sections = [
            "computer": DoctorSection(status: .warn, counts: ["PASS": 1, "WARN": 1]),
            "device": DoctorSection(status: .notChecked, counts: [:])
        ]
        let summary = DoctorSummary(payload: payload)

        XCTAssertEqual(summary.overallStatus, .warn)
        XCTAssertEqual(summary.sections[.thisMac]?.status, .warn)
        XCTAssertNil(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary))
    }
    func testWarningCheckupOnNetBSD4IsInstalledUnverified() throws {
        // Doctor warnings come from a running runtime; a stopped one fails.
        var profile = try makeProfile(payloadFamily: "netbsd4le_samba4")
        profile.runtimeState = testRuntimeState(state: .installedVerified, payloadFamily: "netbsd4le_samba4", verified: true)
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "WARN", message: "NBNS check skipped: timed out", domain: "device")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile, skipSSH: false, state: .warning, summary: summary)

        XCTAssertEqual(runtimeState?.state, .installedUnverified)
    }

    // A disk whose SMART check says it is failing: Samba still serves.
    private func smartFailing() -> JSONValue {
        testDoctorCheck(status: "WARN", message: "Disk 1 (internal) reports that it is failing (SMART)",
                        domain: "device", code: DoctorSummary.diskSmartFailingResultCode)
    }

    func testASmartWarningAloneKeepsTheRuntimeVerified() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
            smartFailing()
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary)
        let snapshot = DeviceDashboardSnapshotMapper.checkupSnapshot(
            state: .warning, summary: summary, observedAt: Date(timeIntervalSince1970: 1))

        XCTAssertEqual(runtimeState?.state, .installedVerified)
        XCTAssertEqual(runtimeState?.verified, true)
        // The Checkup still shows the warning.
        XCTAssertEqual(snapshot.warnCount, 1)
        XCTAssertEqual(snapshot.device?.status, .warn)
    }

    func testAFailedSeagateBesideAServingUsbDiskKeepsTheRuntimeVerified() throws {
        // Samba serves from the USB disk: the Checkup names the dead
        // internal disk, but the device is not unhealthy.
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
            testDoctorCheck(status: "WARN", message: "Disk 1 (internal) is a Seagate disk that has failed",
                            domain: "device", code: DoctorSummary.diskSeagateFailedResultCode),
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary)

        // Only its FAIL, with no disk serving, makes it the device's problem.
        XCTAssertFalse(summary.diskSeagateFailed)
        XCTAssertEqual(runtimeState?.state, .installedVerified)
    }

    func testAFailedSeagatesWarningLeavesInstallAndActivateTheFixesForTheUsbDisk() throws {
        // A USB disk serves, so the Seagate's line is a WARN: Samba's own
        // problems there keep their fixes.
        let seagate = testDoctorCheck(status: "WARN", message: "Disk 1 (internal) is a Seagate disk that has failed",
                                      domain: "device", code: DoctorSummary.diskSeagateFailedResultCode)
        let missing = try makeDoctorSummary(checks: [
            seagate,
            testDoctorCheck(status: "FAIL", message: "the helper's English", domain: "device",
                            code: DoctorSummary.payloadMissingFromDiskResultCode),
        ])
        XCTAssertFalse(missing.diskSeagateFailed)
        let reinstall = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .failed, summary: missing)
        XCTAssertEqual(reinstall?.state, .notInstalled)
        XCTAssertEqual(reinstall?.errorCode, DoctorSummary.payloadMissingFromDiskResultCode)

        let stopped = try makeDoctorSummary(checks: [
            seagate,
            testDoctorCheck(status: "FAIL", message: "not started", domain: "device",
                            code: DoctorSummary.runtimeNotStartedResultCode),
        ])
        let activate = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd4_samba4"), skipSSH: false, state: .failed, summary: stopped)
        XCTAssertEqual(activate?.state, .activationNeeded)
    }

    func testAFailedSeagateWithNothingInstalledNeverAsksForInstallOrActivate() throws {
        // No disk serves: Samba is not installed and not running, but only a
        // new disk helps, on either system.
        for family in ["netbsd6_samba4", "netbsd4_samba4"] {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "FAIL", message: "Disk 1 (internal) is a Seagate disk that has failed",
                                domain: "device", code: DoctorSummary.diskSeagateFailedResultCode),
                testDoctorCheck(status: "FAIL", message: "not installed", domain: "device",
                                code: DoctorSummary.runtimeNotInstalledResultCode),
                testDoctorCheck(status: "FAIL", message: "not started", domain: "device",
                                code: DoctorSummary.runtimeNotStartedResultCode),
            ])

            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: family), skipSSH: false, state: .failed, summary: summary)

            XCTAssertEqual(runtimeState?.state, .unhealthy, family)
            XCTAssertEqual(runtimeState?.errorCode, DoctorSummary.diskSeagateFailedResultCode, family)
        }
    }

    func testThisMacsWarningsDoNotStopASmartWarningKeepingTheRuntimeVerified() throws {
        let summary = try makeDoctorSummary(checks: [
            smartFailing(),
            testDoctorCheck(status: "WARN", message: "Bonjour IPv6 not seen", domain: "computer")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary)

        XCTAssertEqual(runtimeState?.state, .installedVerified)
    }

    func testASmartWarningBesideAnotherDeviceWarningIsInstalledUnverified() throws {
        let others = [
            testDoctorCheck(status: "WARN", message: "NBNS check skipped: timed out", domain: "device"),
            // A disk row that only informs, sent as a warning, is not the SMART one.
            testDoctorCheck(status: "WARN", message: "Disk 2 (USB): SMART not reported", domain: "device", code: "disk_info")
        ]
        for other in others {
            let summary = try makeDoctorSummary(checks: [smartFailing(), other])

            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary)

            XCTAssertEqual(runtimeState?.state, .installedUnverified)
        }
    }

    func testASmartWarningDoesNotHideADeviceFailure() throws {
        let summary = try makeDoctorSummary(checks: [
            smartFailing(),
            testDoctorCheck(status: "FAIL", message: "managed smbd is not running", domain: "device")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .failed, summary: summary)

        XCTAssertEqual(runtimeState?.state, .unhealthy)
    }

    func testDebugLoggingWarningAloneKeepsTheRuntimeVerified() throws {
        let debugLogging = testDoctorCheck(status: "WARN", message: "debug logging is on", domain: "device",
                                           code: DoctorSummary.debugLoggingOnResultCode)

        for checks in [[debugLogging], [debugLogging, smartFailing()]] {
            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning,
                summary: try makeDoctorSummary(checks: checks))
            XCTAssertEqual(runtimeState?.state, .installedVerified)
        }
    }

    func testSettingsChangedSinceTheLastInstallKeepTheRuntimeVerified() throws {
        // The device runs what was installed, and Samba serves: only the next
        // install applies the change, so nothing is wrong with the device.
        let changed = testDoctorCheck(status: "WARN", message: "this Mac's settings differ from the device's installed ones", domain: "device",
                                      code: DoctorSummary.settingsNotAppliedResultCode,
                                      extraDetails: ["settings": .array([.string("mdns_advertise_afp")])])
        let other = testDoctorCheck(status: "WARN", message: "something else", domain: "device")

        for (name, checks, expected) in [("alone", [changed], DeviceRuntimeState.installedVerified),
                                         ("beside SMART", [changed, smartFailing()], .installedVerified),
                                         ("beside another warning", [changed, other], .installedUnverified)] {
            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning,
                summary: try makeDoctorSummary(checks: checks))
            XCTAssertEqual(runtimeState?.state, expected, name)
        }
    }

    func testEachCodeWithACatalogLineShowsItAndAnyOtherTheHelpersOwn() throws {
        func shown(_ code: String) throws -> String? {
            try makeDoctorSummary(checks: [
                testDoctorCheck(status: "WARN", message: "the helper's line", domain: "device", code: code)
            ]).checks.first?.localizedMessage()
        }
        // The helper's plain codes: the catalog's line leaves out what its own quotes.
        for code in [
            "metadata_migration_in_progress", "legacy_metadata_pending", "disk_not_mounting", "diskd_handoff_pending",
            "diskd_restart_needed", "diskd_stuck", "acpd_release_held", "disk_seagate_failed", "disk_size_misreported",
            "internal_disk_not_detected", "internal_disk_not_in_use_yet", "internal_disk_not_in_use",
            "internal_disk_read_only", "usb_disk_read_only", "internal_disk_failing", "no_disk_detected", "samba_on_usb_disk",
            "disk_volumes_in_memory", "disk_failing", "disk_errors_logged", "disk_errors_logged_internal",
            "disk_errors_logged_usb", "debug_logging_on", "wifi_client", "kernel_memory_low", "process_list_unreadable",
            "device_cannot_start_programs", "disk_format_running", "client_on_unshared_network", "ssh_disabled",
            "ssh_not_answering", "device_unreachable", "device_silent", "device_off_network", "device_restarting",
            "acp_unreachable", "link_local_interface_gone",
        ] {
            let key = "doctor.check.\(code)"
            XCTAssertNotEqual(L10n.string(key), key)
            XCTAssertEqual(try shown(code), L10n.string(key), code)
        }
        // A line with something to fill in is never shown unfilled.
        let codes = L10n.strings(language: .english).keys.filter { $0.hasPrefix("doctor.check.") }
            .map { String($0.dropFirst("doctor.check.".count)) }.filter { !$0.contains(".") }
        XCTAssertGreaterThan(codes.count, 35)
        for code in codes {
            XCTAssertEqual(try shown(code)?.contains("%"), false, code)
        }
        for code in ["runtime_not_started", "a_newer_helpers_code"] {
            XCTAssertEqual(try shown(code), "the helper's line")
        }
    }

    func testDebugLoggingWarningShowsItsCatalogText() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "WARN", message: "debug logging is on", domain: "device",
                            code: DoctorSummary.debugLoggingOnResultCode)
        ])

        XCTAssertNotEqual(L10n.string("doctor.check.debug_logging_on"), "doctor.check.debug_logging_on")
        XCTAssertEqual(summary.checks.first?.localizedMessage(), L10n.string("doctor.check.debug_logging_on"))
    }

    func testDiskErrorsWarningAloneKeepsTheRuntimeVerified() throws {
        // Samba still serves beside this boot's disk errors: the warning says
        // to copy the files off, but the runtime is what was installed.
        for code in DoctorSummary.diskErrorsLoggedResultCodes.sorted() {
            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning,
                summary: try makeDoctorSummary(checks: [
                    testDoctorCheck(status: "WARN", message: "the disk may be failing", domain: "device", code: code)
                ]))
            XCTAssertEqual(runtimeState?.state, .installedVerified, code)
        }
    }

    func testDiskErrorsWarningsShowTheirCatalogTextForEachDisk() throws {
        // The helper's line quotes the kernel; the catalog's names the disk
        // the code says, one sentence each.
        let keys = ["disk_errors_logged", "disk_errors_logged_internal", "disk_errors_logged_usb"]
        XCTAssertEqual(Set(keys), DoctorSummary.diskErrorsLoggedResultCodes)
        var texts = Set<String>()
        for code in keys {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "WARN", message: "wd0a: error reading fsbn 8", domain: "device", code: code)
            ])
            let key = "doctor.check.\(code)"
            XCTAssertNotEqual(L10n.string(key), key)
            XCTAssertEqual(summary.checks.first?.localizedMessage(), L10n.string(key))
            texts.insert(L10n.string(key))
        }
        XCTAssertEqual(texts.count, keys.count)
    }

    func testDiskErrorsWarningBesideAFailureLeavesTheRuntimeUnhealthy() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "WARN", message: "the disk may be failing", domain: "device",
                            code: "disk_errors_logged_internal"),
            testDoctorCheck(status: "FAIL", message: "diskd RPC names are missing", domain: "device")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .failed, summary: summary)

        XCTAssertEqual(runtimeState?.state, .unhealthy)
    }

    func testWifiClientNoteShowsItsCatalogText() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "INFO", message: "the device reaches its network over Wi-Fi", domain: "device",
                            code: "wifi_client")
        ])

        XCTAssertNotEqual(L10n.string("doctor.check.wifi_client"), "doctor.check.wifi_client")
        XCTAssertEqual(summary.checks.first?.localizedMessage(), L10n.string("doctor.check.wifi_client"))
    }

    func testTimedOutProcessListingNamesTheLinkOnlyOnAWifiDevice() throws {
        // The helper's wifi_client detail picks the line: the link as a
        // possible cause on Wi-Fi, the device's own causes otherwise.
        for (onWifi, key) in [(true, "doctor.check.process_listing_timed_out_wifi"),
                              (false, "doctor.check.process_listing_timed_out")] {
            let summary = try makeDoctorSummary(checks: [
                testDoctorCheck(status: "WARN", message: "listing the device's processes timed out", domain: "device",
                                code: "process_listing_timed_out", extraDetails: ["wifi_client": .bool(onWifi)])
            ])
            XCTAssertNotEqual(L10n.string(key), key)
            XCTAssertEqual(summary.checks.first?.localizedMessage(), L10n.string(key))
        }
        XCTAssertNotEqual(L10n.string("doctor.check.process_listing_timed_out_wifi"),
                          L10n.string("doctor.check.process_listing_timed_out"))
    }

    func testDebugLoggingWarningBesideAnotherWarningLeavesTheRuntimeUnverified() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "WARN", message: "debug logging is on", domain: "device",
                            code: DoctorSummary.debugLoggingOnResultCode),
            testDoctorCheck(status: "WARN", message: "something else", domain: "device")
        ])

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning, summary: summary)

        XCTAssertEqual(runtimeState?.state, .installedUnverified)
    }

    func testASmartWarningsStatusIsReadAsTheHelperMeansIt() throws {
        var payload = try testDoctorPayload(checks: [
            testDoctorCheck(status: " warn ", message: "Disk 1 (internal) reports that it is failing (SMART)",
                            domain: "device", code: DoctorSummary.diskSmartFailingResultCode)
        ]).decode(DoctorPayload.self)
        payload.sections = [
            "computer": DoctorSection(status: .pass, counts: [:]),
            "device": DoctorSection(status: .warn, counts: ["WARN": 1])
        ]

        let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: try makeProfile(payloadFamily: "netbsd6_samba4"), skipSSH: false, state: .warning,
            summary: DoctorSummary(payload: payload))

        XCTAssertEqual(runtimeState?.state, .installedVerified)
    }

    func testRuntimeNotStartedNeedsActivationOnlyOnNetBSD4() throws {
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(
                status: "FAIL",
                message: "managed runtime directory /mnt/Memory/samba4 is missing; run deploy or activate to start the managed runtime",
                domain: "device",
                code: "runtime_not_started"
            )
        ])
        for (family, expected) in [("netbsd4le_samba4", DeviceRuntimeState.activationNeeded), ("netbsd6_samba4", .unhealthy)] {
            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: try makeProfile(payloadFamily: family), skipSSH: false, state: .failed, summary: summary)
            XCTAssertEqual(runtimeState?.state, expected, family)
        }
    }

    func testDeployResultUsesCurrentOperationIdentityWhenPriorDeployExists() throws {
        var profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        var prior = testDeployState(startedAt: Date(timeIntervalSince1970: 100))
        prior.operationID = "prior-operation"
        profile.lastDeployState = prior
        let operation = ActiveOperation(operation: "deploy", profileID: profile.id, context: nil)
        let finishedAt = Date(timeIntervalSince1970: 200)
        let result = try testDeployResultPayload().decode(DeployResultPayload.self)

        let succeeded = DeviceDashboardSnapshotMapper.succeededDeploySnapshots(
            operation: operation,
            profile: profile,
            result: result,
            payloadFamily: "netbsd6_samba4",
            stage: nil,
            finishedAt: finishedAt
        )
        let failed = DeviceDashboardSnapshotMapper.failedDeploySnapshots(
            operation: operation,
            profile: profile,
            stage: nil,
            payloadFamily: "netbsd6_samba4",
            error: nil,
            failedAt: finishedAt
        )
        XCTAssertEqual(succeeded.deployState.operationID, operation.id.uuidString)
        XCTAssertEqual(succeeded.deployState.startedAt, finishedAt)
        XCTAssertEqual(failed.deployState.operationID, operation.id.uuidString)
        XCTAssertEqual(failed.deployState.startedAt, finishedAt)

        profile.lastDeployState?.operationID = operation.id.uuidString
        let sameOperation = DeviceDashboardSnapshotMapper.succeededDeploySnapshots(
            operation: operation,
            profile: profile,
            result: result,
            payloadFamily: "netbsd6_samba4",
            stage: nil,
            finishedAt: finishedAt
        )
        XCTAssertEqual(sameOperation.deployState.startedAt, prior.startedAt)
    }

    func testADeployRefusedDuringARestartLeavesTheInstallUnchecked() throws {
        // Preflight refused before changing anything: the deploy failed, the
        // install did not.
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let operation = ActiveOperation(operation: "deploy", profileID: profile.id, context: nil)
        let error = BackendErrorViewModel(
            operation: "deploy", code: DoctorSummary.deviceRestartingResultCode, message: "The device is restarting."
        )

        let failed = DeviceDashboardSnapshotMapper.failedDeploySnapshots(
            operation: operation, profile: profile, stage: "preflight", payloadFamily: "netbsd6_samba4",
            error: error, failedAt: Date(timeIntervalSince1970: 200)
        )

        XCTAssertEqual(failed.deployState.status, .failed)
        XCTAssertEqual(failed.deployState.errorCode, DoctorSummary.deviceRestartingResultCode)
        XCTAssertEqual(failed.runtimeState.state, .unknown)
        XCTAssertFalse(failed.runtimeState.state.isFailure)
    }

    func testProgressKeepsAttemptDetailsWhileUpdatingItsStage() {
        let startedAt = Date(timeIntervalSince1970: 100)
        let observedAt = Date(timeIntervalSince1970: 200)
        var current = testDeployState(status: .deploying, startedAt: startedAt,
            finishedAt: nil, summary: "Waiting for confirmation", diagnosticText: "old diagnostic")
        current.operationID = "current-attempt"
        current.summaryRef = BackendSummary(key: "deploy.result.default_message", text: current.summary)
        let runtime = testRuntimeState(state: .installing, summary: "Preparing install")

        for previousRuntime in [nil, runtime] {
            let next = DeviceDashboardSnapshotMapper.inProgressDeploySnapshots(
                current: current, runtimeState: previousRuntime, status: .awaitingConfirmation,
                stage: "confirm_reboot", observedAt: observedAt)

            XCTAssertEqual(next.deployState.operationID, current.operationID)
            XCTAssertEqual(next.deployState.startedAt, startedAt)
            XCTAssertEqual(next.deployState.updatedAt, observedAt)
            XCTAssertEqual(next.deployState.status, .awaitingConfirmation)
            XCTAssertEqual(next.deployState.stage, "confirm_reboot")
            XCTAssertEqual(next.deployState.payloadFamily, current.payloadFamily)
            XCTAssertEqual(next.deployState.summaryRef, current.summaryRef)
            XCTAssertEqual(next.deployState.summary, current.summary)
            XCTAssertNil(next.deployState.finishedAt)
            XCTAssertNil(next.deployState.diagnosticText)
            XCTAssertEqual(next.runtimeState.state, .installing)
            XCTAssertEqual(next.runtimeState.stage, "confirm_reboot")
            XCTAssertEqual(next.runtimeState.summary, previousRuntime?.summary ?? "")
            XCTAssertEqual(next.runtimeState.payloadFamily, previousRuntime?.payloadFamily ?? current.payloadFamily)
        }
    }

    func testSucceededDeploySnapshotsKeepTheResultSummaryKey() throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let result = try testDeployResultPayload().decode(DeployResultPayload.self)

        let snapshots = DeviceDashboardSnapshotMapper.succeededDeploySnapshots(
            operation: ActiveOperation(operation: "deploy", profileID: profile.id, context: nil),
            profile: profile,
            result: result,
            payloadFamily: "netbsd6_samba4",
            stage: nil,
            finishedAt: Date(timeIntervalSince1970: 10)
        )

        XCTAssertEqual(snapshots.deployState.summaryRef?.key, "backend.summary.deploy_completed")
        XCTAssertEqual(snapshots.runtimeState.summaryRef?.key, "backend.summary.deploy_completed")
        L10n.apply(language: .german)
        XCTAssertEqual(snapshots.deployState.localizedSummary, L10n.string("backend.summary.deploy_completed"))
        let reloaded = try JSONDecoder().decode(
            DeviceDeployStateSnapshot.self,
            from: JSONEncoder().encode(snapshots.deployState)
        )
        XCTAssertEqual(reloaded.summaryRef, snapshots.deployState.summaryRef)
    }

    func testCheckupCountsFollowTheLanguageInUseWhenShown() throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
            testDoctorCheck(status: "WARN", message: "slow disk", domain: "Disk")
        ])
        L10n.apply(language: .english)

        let runtimeState = try XCTUnwrap(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile,
            skipSSH: false,
            state: .warning,
            summary: summary
        ))

        XCTAssertEqual(runtimeState.summaryRef?.key, "summary.checkup_counts")
        XCTAssertEqual(runtimeState.summaryRef?.arguments, [BackendSummaryArgument.int(1), .int(1), .int(0)])
        XCTAssertEqual(runtimeState.localizedSummary, "PASS 1, WARN 1, FAIL 0")
        L10n.apply(language: .russian)
        XCTAssertEqual(
            runtimeState.localizedSummary,
            String(format: L10n.string("summary.checkup_counts"), locale: AppLanguage.russian.locale, 1, 1, 0)
        )
        XCTAssertNotEqual(runtimeState.localizedSummary, "PASS 1, WARN 1, FAIL 0")
    }

    func testFailedCheckupCountsFollowTheLanguageInUseWhenShown() throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let profile = try makeProfile(payloadFamily: "netbsd6_samba4")
        let summary = try makeDoctorSummary(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
            testDoctorCheck(status: "FAIL", message: "share missing", domain: "SMB")
        ])
        L10n.apply(language: .english)

        let runtimeState = try XCTUnwrap(DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
            profile: profile,
            skipSSH: false,
            state: .failed,
            summary: summary
        ))

        XCTAssertEqual(runtimeState.state, .unhealthy)
        XCTAssertNil(runtimeState.errorMessage)
        XCTAssertEqual(runtimeState.localizedSummary, "PASS 1, WARN 0, FAIL 1")
        L10n.apply(language: .german)
        XCTAssertEqual(
            runtimeState.localizedSummary,
            String(format: L10n.string("summary.checkup_counts"), locale: AppLanguage.german.locale, 1, 0, 1)
        )
        XCTAssertNotEqual(runtimeState.localizedSummary, "PASS 1, WARN 0, FAIL 1")
    }

    func testUnhealthyRuntimePrefersItsErrorMessageOverSavedCounts() {
        var runtimeState = testRuntimeState(state: .unhealthy, summary: "PASS 1, WARN 0, FAIL 1")
        runtimeState.summaryRef = BackendSummary(
            key: "summary.checkup_counts",
            arguments: [.int(1), .int(0), .int(1)],
            text: "PASS 1, WARN 0, FAIL 1"
        )
        runtimeState.errorMessage = "  smbd crashed  "
        XCTAssertEqual(runtimeState.localizedSummary, "smbd crashed")

        runtimeState.errorMessage = "  "
        runtimeState.summaryRef = nil
        runtimeState.summary = ""
        XCTAssertEqual(runtimeState.localizedSummary, L10n.string("runtime.state.unhealthy"))
    }

    private func makeDoctorSummary(checks: [JSONValue]) throws -> DoctorSummary {
        DoctorSummary(payload: try testDoctorPayload(checks: checks).decode(DoctorPayload.self))
    }

    private func makeProfile(
        id: String = "device-one",
        host: String = "10.0.0.2",
        payloadFamily: String
    ) throws -> DeviceProfile {
        DeviceProfile.make(
            id: id,
            configuredDevice: try testConfiguredDevice(host: host, payloadFamily: payloadFamily),
            discoveredDevice: nil,
            applicationSupportURL: URL(fileURLWithPath: "/tmp/timecapsulesmb-tests", isDirectory: true)
        )
    }
}
