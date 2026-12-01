import AppKit
import Combine
import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class BootHookStoreTests: XCTestCase {
    func testStateInventoryIsExplicit() {
        XCTAssertEqual(BootHookState.allCases, [
            .readingBanks,
            .savingBackup,
            .analyzingBanks,
            .planAvailable,
            .appleCheckComplete,
            .appleCheckIncomplete,
            .appleFirmwareMismatch,
            .appleFirmwareReady,
            .ready,
            .awaitingStrongConfirmation,
            .writing,
            .readbackValidating,
            .writeNotNeeded,
            .writeValidatedSnapshotStale,
            .restoreRebooting,
            .failed
        ])
    }

    func testOnlyBackUpIsOfferedUntilABackupExists() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses())
        func enabled() -> Set<MaintenanceUserAction> {
            MaintenanceWorkflowDetailPresentation(store: fixture.maintenanceStore, workflow: .bootHook).enabledActions
        }
        XCTAssertEqual(fixture.store.state, .ready)
        XCTAssertEqual(enabled(), [.backUpAndInspectFirmware])
        XCTAssertEqual(
            fixture.maintenanceStore.planFirmware(mode: .checkApple, profile: fixture.profile).rejectionMessage,
            WorkflowLocalError.flashBackupRequired.message
        )
        XCTAssertTrue(fixture.runner.calls.isEmpty)

        try await fixture.run(.backup)

        // Writes come only after a plan.
        XCTAssertEqual(enabled(), [
            .backUpAndInspectFirmware, .planPatch, .planRestore, .checkAppleFirmware, .validateAppleFirmware
        ])
    }

    func testOnlyBackupsAndWritesCountAsRunsOnTheDevice() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.patchNeedsPowerCycle)
        ))
        let store = fixture.store
        XCTAssertFalse(store.lastRunConnectsToDevice)

        try await fixture.run(.backup)
        XCTAssertTrue(store.lastRunConnectsToDevice)
        try await fixture.run(.plan(.patch))
        XCTAssertFalse(store.lastRunConnectsToDevice)
        try await fixture.run(.write(.patch))
        XCTAssertTrue(store.lastRunConnectsToDevice)
    }

    func testARefusalWhileABackupRunsLeavesTheBackupAlone() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(testBootHookResponses(), before: { _ in true }))
        defer { fixture.runner.finishAll() }
        let store = fixture.store
        store.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }

        for start in [
            { store.backUpAndInspectFirmware(password: "pw", profile: fixture.profile) },
            { store.planFirmware(mode: .patch, profile: fixture.profile) },
            { store.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile) },
        ] {
            XCTAssertEqual(start().rejectionMessage, WorkflowLocalError.operationAlreadyRunning.message)
        }
        XCTAssertEqual(store.state, .readingBanks)
        XCTAssertNil(store.error)

        fixture.runner.finishAll()
        try await waitUntilStoreState { store.backup != nil && !store.isBusy }
        XCTAssertEqual(store.state, .planAvailable)
        XCTAssertEqual(fixture.runner.calls.count, 1)
    }

    func testPanelSubtitleSaysWhatTheBootHookChanges() throws {
        let presentation = try BootHookTestFixture().presentation

        XCTAssertEqual(
            presentation.subtitle,
            "Modify the firmware of NetBSD 4 devices to automatically start the installed Samba services after a restart."
        )
        // The card keeps its own, shorter line.
        XCTAssertNotEqual(presentation.subtitle, MaintenanceWorkflow.bootHook.presentationSubtitle)
    }

    func testStatusLineFollowsEachStepAndNeverRepeatsTheBadge() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.patchNeedsPowerCycle)
        ))
        var lines: [String] = []
        func record(file: StaticString = #filePath, line: UInt = #line) {
            let presentation = fixture.presentation
            XCTAssertNotEqual(presentation.statusMessage, presentation.stateTitle, file: file, line: line)
            lines.append(presentation.statusMessage)
        }

        record()
        try await fixture.run(.backup)
        record()
        try await fixture.run(.plan(.patch))
        record()
        try await fixture.run(.write(.patch))
        record()

        XCTAssertEqual(lines, [
            "Back up and inspect firmware before planning a patch or a restore.",
            try XCTUnwrap(fixture.store.backup?.localizedSummary),
            "Patch plan ready. Choose “Write Patch” to install the boot hook.",
            "Flash patch write validated; manual power cycle required."
        ])
    }

    func testStatusLineShowsAPatchPlansOwnSummaryWhenItSaysMore() async throws {
        // An update names the build it writes; a device that still runs the
        // hook needs no power cycle. Only a plain patch plan gets the prompt.
        let cases: [(String, String)] = [
            ("flash_patch_update_plan", "Patch will replace the firmware in the primary bank with Apple firmware 7.8.1 and add the boot hook. After the write, unplug the device, wait 10 seconds and plug it back in to start the new firmware."),
            ("flash_patch_write_plan_running", "Patch will put the boot hook back in the primary bank. The device still runs it, so no power cycle is needed after the write."),
            ("flash_patch_write_plan", "Patch plan ready. Choose “Write Patch” to install the boot hook."),
        ]
        for (name, status) in cases {
            let fixture = try await BootHookTestFixture.afterPlan(testBootHookNamedPlanPayload(name))
            XCTAssertTrue(fixture.store.canWritePatch, name)
            XCTAssertEqual(fixture.presentation.statusMessage, status, name)
        }
    }

    func testStatusLineWhileAStepRunsSaysWhatIsStillTrue() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: [
            .init(events: [testBootHookResult(testBootHookBackupPayload())], pauseBeforeEvents: true)
        ]))
        defer { fixture.runner.finishAll() }

        // A backup has nothing earlier to show, so the line says it is running.
        fixture.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }
        XCTAssertEqual(fixture.presentation.statusMessage, "Maintenance is running.")
        XCTAssertTrue(fixture.presentation.isRunning)
        fixture.runner.finishAll()
        try await waitUntilStoreState { !fixture.store.isBusy }
        let backupSummary = try XCTUnwrap(fixture.store.backup?.localizedSummary)
        XCTAssertEqual(fixture.presentation.statusMessage, backupSummary)

        // A plan keeps the backup it reads, which stays true while it runs.
        let planning = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: testBootHookResponses() + [
            .init(events: [testBootHookResult(testBootHookPlanPayload(mode: .patch))], pauseBeforeEvents: true)
        ]))
        defer { planning.runner.finishAll() }
        try await planning.run(.backup)
        planning.maintenanceStore.planFirmware(mode: .patch, profile: planning.profile)
        try await waitUntilStoreState { planning.runner.calls.count == 2 }
        XCTAssertEqual(planning.presentation.statusMessage, try XCTUnwrap(planning.store.backup?.localizedSummary))
    }

    func testButtonsComeInTwoRows() throws {
        XCTAssertEqual(try BootHookTestFixture().presentation.actionRows, [
            [.backUpAndInspectFirmware, .planPatch, .planRestore, .writePatch, .writeRestore],
            [.checkAppleFirmware, .validateAppleFirmware]
        ])
    }

    func testOnlyTheBootHooksOwnRunAnimatesItsStatusLine() async throws {
        // A runner's gate stays open once released, so each run gets its own.
        func detail(_ workflow: MaintenanceWorkflow, _ fixture: BootHookTestFixture<PausingStoreTestRunner>) -> MaintenanceWorkflowDetailPresentation {
            MaintenanceWorkflowDetailPresentation(store: fixture.maintenanceStore, workflow: workflow)
        }

        // Another workflow's run holds the device but is not the boot hook's.
        let activation = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true))
            ], pauseBeforeEvents: true)
        ]), onDeviceLane: true)
        defer { activation.runner.finishAll() }
        XCTAssertFalse(detail(.bootHook, activation).isRunning)
        activation.maintenanceStore.runActivation(password: "pw", profile: activation.profile)
        try await waitUntilStoreState { activation.runner.calls.count == 1 }
        XCTAssertTrue(detail(.activate, activation).isRunning)
        XCTAssertFalse(detail(.bootHook, activation).isRunning)

        let backup = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(testBootHookResponses(), before: { _ in true }), onDeviceLane: true)
        defer { backup.runner.finishAll() }
        backup.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: backup.profile)
        try await waitUntilStoreState { backup.runner.calls.count == 1 }
        XCTAssertTrue(detail(.bootHook, backup).isRunning)
        XCTAssertFalse(detail(.activate, backup).isRunning)
        backup.runner.finishAll()
        try await waitUntilStoreState { !backup.maintenanceStore.isBusy }
        XCTAssertFalse(detail(.bootHook, backup).isRunning)
    }

    func testBootHookActionSymbolsResolveToSFSymbols() {
        for action in MaintenanceActionPolicy.actionRows(for: .bootHook).joined() {
            XCTAssertNotNil(NSImage(systemSymbolName: action.systemImage, accessibilityDescription: nil), action.systemImage)
        }
    }

    func testFlashWriteParamsWaitForTheRebootOnlyOnARestore() {
        let restore = OperationParams.Flash.write(
            backupDir: "/tmp/flash-backup",
            mode: .restore
        )
        let patch = OperationParams.Flash.write(
            backupDir: "/tmp/flash-backup",
            mode: .patch
        )

        XCTAssertEqual(restore["wait_after_reboot"], .bool(true))
        XCTAssertNil(patch["wait_after_reboot"])
    }

    func testBackupAndPlanFlowTracksStructuredPayloads() async throws {
        let fixture = try BootHookTestFixture(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "flash", stage: "read_flash", risk: "remote_read", cancellable: true),
                testBootHookResult(testBootHookBackupPayload())
            ]),
            .init(events: [
                BackendEvent(type: "stage", operation: "flash", stage: "plan_flash", risk: "local_write", cancellable: true),
                testBootHookResult(testBootHookPlanPayload(mode: .patch))
            ])
        ])
        let store = fixture.store
        let runner = fixture.runner

        fixture.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
        XCTAssertEqual(store.state, .readingBanks)
        try await waitUntilStoreState { store.backup != nil && store.state == .planAvailable && !store.isBusy }

        fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
        try await waitUntilStoreState { store.plan != nil && store.canWritePatch }

        XCTAssertEqual(runner.calls.count, 2)
        XCTAssertEqual(runner.calls[0].operation, "flash")
        XCTAssertEqual(runner.calls[0].params["action"], .string("backup"))
        XCTAssertEqual(runner.calls[0].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(runner.calls[1].params["action"], .string("plan"))
        XCTAssertEqual(runner.calls[1].params["backup_dir"], .string("/tmp/flash-backup"))
        XCTAssertEqual(runner.calls[1].params["mode"], .string("patch"))
    }

    func testEachFlashTransitionWaitsForHelperCompletion() async throws {
        // Each case has a fresh gate: releasing backup must not unpause plan/write.
        for pausedStep in 0...2 {
            let responses = testBootHookResponses(
                plan: testBootHookPlanPayload(mode: .patch),
                write: testBootHookWritePayload(.patchNeedsPowerCycle)
            )
            let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(responses, after: { $0 == pausedStep }))
            let runner = fixture.runner
            defer { runner.finishAll() }
            let store = fixture.store
            let profile = fixture.profile
            for step in 0...2 {
                switch step {
                case 0: fixture.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: profile)
                case 1: fixture.maintenanceStore.planFirmware(mode: .patch, profile: profile)
                default: fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: profile)
                }
                try await waitUntilStoreState {
                    switch step {
                    case 0: return store.backup != nil
                    case 1: return store.plan != nil
                    default: return store.writeResult != nil
                    }
                }
                if step == pausedStep {
                    XCTAssertTrue(store.isBusy)
                    XCTAssertFalse(fixture.maintenanceStore.canBackUpFirmware)
                    if step < 2 {
                        // After the write the stale backup refuses these anyway.
                        XCTAssertFalse(store.canPlan)
                        XCTAssertFalse(store.canWritePatch)
                    }
                    XCTAssertEqual(runner.calls.count, step + 1)
                    runner.finishAll()
                }
                try await waitUntilStoreState { !store.isBusy }
            }
            XCTAssertEqual(runner.calls.map { $0.params["action"] }, [.string("backup"), .string("plan"), .string("write")])
            XCTAssertTrue(store.backupSnapshotStale)
            XCTAssertTrue(fixture.maintenanceStore.canBackUpFirmware)
        }
    }

    func testPublishesWhenBackendFinishesAfterBackupResult() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses())
        let store = fixture.store
        let finishPublished = expectation(description: "BootHookStore publishes after backend running state clears")
        var didFulfill = false
        var cancellables: Set<AnyCancellable> = []
        store.objectWillChange
            .sink { [weak store] _ in
                Task { @MainActor in
                    guard !didFulfill,
                          store?.state == .planAvailable,
                          store?.isBusy == false else {
                        return
                    }
                    didFulfill = true
                    finishPublished.fulfill()
                }
            }
            .store(in: &cancellables)

        fixture.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)

        try await waitUntilStoreState { store.state == .planAvailable }
        await fulfillment(of: [finishPublished], timeout: 2)
        XCTAssertFalse(store.isBusy)
        _ = cancellables
    }

    func testPlanFlashCarriesTheFirmwareVersionOrTheTemplateFile() async throws {
        let plan = testAppleRestoreFirmwarePayload()
        let fixture = try BootHookTestFixture(
            responses: testBootHookResponses(plan: plan) + [StoreTestRunner.Response(events: [testBootHookResult(plan)])]
        )
        let store = fixture.store

        try await fixture.run(.backup)
        store.firmwareVersion = " 7.8.1 "
        XCTAssertTrue(store.firmwareVersionApplies)
        try await fixture.run(.plan(.downloadOnly))
        // A template file is the build it holds: the version typed before it
        // stays in its field but is not sent.
        store.firmwareTemplatePath = " /tmp/firmware.basebinary "
        XCTAssertFalse(store.firmwareVersionApplies)
        try await fixture.run(.plan(.downloadOnly))

        XCTAssertEqual(fixture.runner.calls.count, 3)
        XCTAssertEqual(fixture.runner.calls[1].params["firmware_version"], .string("7.8.1"))
        XCTAssertNil(fixture.runner.calls[1].params["firmware_template"])
        XCTAssertNil(fixture.runner.calls[2].params["firmware_version"])
        XCTAssertEqual(fixture.runner.calls[2].params["firmware_template"], .string("/tmp/firmware.basebinary"))
    }

    func testFirmwareSelectionEditsInvalidateExistingWritePlan() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch)
        ))
        let store = fixture.store

        try await fixture.run(.backup)
        store.firmwareVersion = "7.8.1"
        try await fixture.run(.plan(.patch))
        XCTAssertTrue(store.canWritePatch)

        store.firmwareVersion = "7.8.2"

        XCTAssertNil(store.plan)
        XCTAssertFalse(store.canWritePatch)
        XCTAssertEqual(store.state, .planAvailable)
    }

    func testABackupWarnsWhatTheDeviceNeedsBeforeAnything() async throws {
        let cases: [(String?, String?)] = [
            ("in_sync", nil),
            ("unknown", nil),
            // The helper's own backup payload, as it reports a device in sync.
            (nil, nil),
            ("hook_waits_for_power_cycle", "The primary bank has the boot hook, but the device still runs the firmware it started with. Unplug the device, wait 10 seconds and plug it back in to start the boot hook."),
            ("unhook_waits_for_restart", "The primary bank holds Apple's firmware again, but the device still runs the boot hook. To finish removing the boot hook, restart the device in AirPort Utility, or unplug it for 10 seconds and plug it back in."),
            ("primary_damaged", "The primary bank fails its checksum, so the device starts from the secondary (backup) bank. Restart the device in AirPort Utility, or unplug it for 10 seconds and plug it back in: Apple's firmware then copies the backup bank over the primary. If the primary bank still fails its checksum after the restart, install the firmware again with AirPort Utility: select the device, hold Option and click its version number, then choose the newest version."),
            ("nothing_bootable", "Neither firmware bank passes its checksum, so the device may not start again. Do not restart or unplug the device. Install the firmware again with AirPort Utility now: select the device, hold Option and click its version number, then choose the newest version."),
            ("reads_disagree", "Two reads of a firmware bank disagree, so it is not clear which bank the device starts from. Back up and inspect again. If the reads keep disagreeing, leave the firmware as it is: this device's flash may be failing."),
        ]
        for (state, warning) in cases {
            let fixture = try await BootHookTestFixture.afterBackup(testBootHookBackupPayload(bootState: state))

            if let state {
                XCTAssertEqual(fixture.store.backup?.bootState, state)
            }
            XCTAssertEqual(bootWarnings(fixture.presentation), warning.map { [$0] } ?? [], state ?? "none")
        }
    }

    func testABackupWarnsOnlyWhenTheHelperSaysTheBootStateNeedsAttention() async throws {
        // The helper decides which states have a next step; the app shows its sentence for those only.
        let quiet = try await BootHookTestFixture.afterBackup(
            testBootHookBackupPayload(bootState: "hook_waits_for_power_cycle", needsAttention: false)
        )
        XCTAssertEqual(bootWarnings(quiet.presentation), [])
    }

    func testARefusalOverTheBootStateIsNotRepeatedAsAWarning() async throws {
        // The refusal's card says what the device needs, so the boot warning would say it twice.
        // (backup boot state, the code the plan is refused with, whether the state's warning shows)
        let cases: [(String, String, Bool)] = [
            ("nothing_bootable", "flash_no_bootable_bank", false),
            ("primary_damaged", "flash_primary_damaged", false),
            ("reads_disagree", "flash_reads_disagree", false),
            ("nothing_bootable", "flash_firmware_unchecked", true),
            ("primary_damaged", "flash_no_bootable_bank", true),
        ]
        for (state, code, warned) in cases {
            let refused = BackendEvent(type: "error", operation: "flash", code: code, message: "Refusing to plan")
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(
                backup: testBootHookBackupPayload(bootState: state), failure: [refused]
            ))
            try await fixture.run(.backup)
            XCTAssertEqual(bootWarnings(fixture.presentation).count, 1, state)
            fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
            try await waitUntilStoreState { fixture.store.error != nil && !fixture.store.isBusy }

            XCTAssertEqual(fixture.store.error?.code, code, state)
            XCTAssertEqual(bootWarnings(fixture.presentation).count, warned ? 1 : 0, "\(state) \(code)")
        }
    }

    func testTheBootStateRefusalCodesAreTheHelpers() throws {
        // flash_workflow's _UNSAFE_BOOT_STATES names the code each unsafe state refuses with.
        let repo = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let source = try String(
            contentsOf: repo.appendingPathComponent("src/timecapsulesmb/flash_workflow.py"), encoding: .utf8
        )
        let pattern = try NSRegularExpression(pattern: #"BootState\.([A-Z_]+): \(\s*ErrorCode\.([A-Z_]+),"#)
        var helper: [String: String] = [:]
        for match in pattern.matches(in: source, range: NSRange(source.startIndex..., in: source)) {
            let state = String(source[Range(match.range(at: 1), in: source)!]).lowercased()
            helper[state] = String(source[Range(match.range(at: 2), in: source)!]).lowercased()
        }
        XCTAssertEqual(helper, BootHookPresentation.bootStateRefusalCodes)
    }

    func testPlanWarningsShowInTheAppLanguage() async throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let cases: [(language: AppLanguage, warnings: [String])] = [
            (.english, [
                "Patching is forced even though a firmware bank is not a valid copy.",
                "The primary bank's boot script is neither Apple's nor the boot hook. Patching replaces it.",
            ]),
            (.german, [
                "Der Patch wird erzwungen, obwohl eine Firmware-Bank keine gültige Kopie ist.",
                "Das Startskript der primären Bank ist weder das von Apple noch der Starthook. Der Patch ersetzt es.",
            ]),
        ]
        for testCase in cases {
            L10n.apply(language: testCase.language)
            let fixture = try await BootHookTestFixture.afterPlan(testBootHookNamedPlanPayload("flash_patch_plan_warnings"))
            // The plan's own warnings come last, after what the boot state needs.
            XCTAssertEqual(Array(fixture.presentation.warnings.suffix(2)), testCase.warnings, testCase.language.rawValue)
        }
    }

    private func bootWarnings(_ presentation: MaintenanceWorkflowDetailPresentation) -> [String] {
        presentation.warnings.filter { $0.hasPrefix("The primary bank") || $0.hasPrefix("Neither") || $0.hasPrefix("Two reads") }
    }

    func testRestorePlanSaysWhatTheBankHoldsInsteadOfNoMatch() async throws {
        // Restore puts back the bank's own build, so its bank is that build with the boot hook.
        let fixture = try await BootHookTestFixture.afterPlan(testBootHookPlanPayload(mode: .restore))

        XCTAssertEqual(fixture.store.state, .planAvailable)
        let rows = fixture.presentation.bootHookRows
        XCTAssertTrue(rows.contains(PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1 with the boot hook")))
        XCTAssertFalse(rows.contains(PresentationRow(label: "Apple Match (Primary)", value: "No")))
        XCTAssertTrue(rows.contains(PresentationRow(label: "Apple Source", value: "catalog")))
        // Restore compares only its target bank; the other is not "not compared".
        XCTAssertFalse(rows.contains { $0.label == "Apple Match (Secondary)" })
    }

    func testASecondaryRewritePlanComparesNoBankSoHasNoAppleMatchRow() async throws {
        // It writes Apple's newest build into the secondary; no bank was compared with it.
        let fixture = try await BootHookTestFixture.afterPlan(testBootHookNamedPlanPayload("flash_restore_secondary_write_plan"))

        let rows = fixture.presentation.bootHookRows
        XCTAssertFalse(rows.contains { $0.label == "Apple Match" })
        XCTAssertTrue(rows.contains { $0.label == "Firmware Version" })
    }

    func testAppleCheckNamesWhatEachBankHolds() async throws {
        // (outcome, the row for each bank, the state)
        let cases: [(AppleCheckOutcome, [PresentationRow], BootHookState)] = [
            // A lone result names its bank too: it may be either one. The
            // bank that could not be read says so.
            (.oneBankMatches, [
                PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Not compared; its firmware could not be read"),
                PresentationRow(label: "Apple Payload SHA-256", value: "inner-sha"),
            ], .appleCheckComplete),
            (.allMatch, [
                PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Yes, 7.8.1"),
            ], .appleCheckComplete),
            (.bootHook, [
                PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1 with the boot hook"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Yes, 7.8.1"),
            ], .appleCheckComplete),
            (.secondaryUnpublished, [
                PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1 with the boot hook"),
                PresentationRow(label: "Apple Match (Secondary)", value: "No, not in Apple's catalog"),
                PresentationRow(label: "Apple Firmware Compared", value: "7.8.1"),
            ], .appleCheckComplete),
            (.primaryUnpublished, [
                PresentationRow(label: "Apple Match (Primary)", value: "No, not in Apple's catalog"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Yes, 7.8.1"),
                PresentationRow(label: "Apple Firmware Compared", value: "7.8.1"),
            ], .appleCheckComplete),
            (.incomplete, [
                PresentationRow(label: "Apple Match (Primary)", value: "Yes, 7.8.1"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Not checked"),
            ], .appleCheckIncomplete),
            (.bootHookUnpublished, [
                PresentationRow(label: "Apple Match (Primary)", value: "Boot hook, original not in Apple's catalog"),
                PresentationRow(label: "Apple Match (Secondary)", value: "Yes, 7.8.1"),
            ], .appleCheckComplete),
            // Not the version named: a mismatch, whatever the version.
            (.noMatchSelected, [
                PresentationRow(label: "Apple Match (Primary)", value: "No, not 7.8.1"),
                PresentationRow(label: "Apple Firmware Compared", value: "7.8.1"),
            ], .appleFirmwareMismatch),
            (.incompleteKey, [PresentationRow(label: "Apple Match (Secondary)", value: "Not checked")], .appleCheckIncomplete),
            (.incompleteUnusable, [PresentationRow(label: "Apple Match (Secondary)", value: "Not checked")], .appleCheckIncomplete),
            (.oneBankMatchesNoVersion, [PresentationRow(label: "Apple Match (Primary)", value: "Yes")], .appleCheckComplete),
            (.secondaryUnpublishedRange, [
                PresentationRow(label: "Apple Match (Secondary)", value: "No, not in Apple's catalog"),
                PresentationRow(label: "Apple Firmware Compared", value: "7.5.2 to 7.8.1"),
            ], .appleCheckComplete),
            (.unrecognized, [PresentationRow(label: "Apple Match (Primary)", value: "No, boot script not recognized")], .appleFirmwareMismatch),
        ]
        let statusMessages: [AppleCheckOutcome: String] = [
            .oneBankMatches: "The firmware bank checked matches Apple stock firmware 7.8.1.",
            .allMatch: "Both firmware banks match Apple stock firmware 7.8.1.",
        ]
        for (outcome, rows, state) in cases {
            let fixture = try await BootHookTestFixture.afterPlan(testAppleCheckPayload(outcome))
            let shown = fixture.presentation.bootHookRows
            if outcome == .allMatch {
                // Both banks were compared: neither is listed as unread.
                XCTAssertFalse(shown.contains { $0.value == "Not compared; its firmware could not be read" })
            }

            XCTAssertEqual(fixture.store.state, state, outcome.rawValue)
            for row in rows {
                XCTAssertTrue(shown.contains(row), "\(outcome.rawValue): \(row)")
            }
            // The builds compared show only beside a bank none of them
            // matched, so a check where every bank matched has no such row.
            let compared = "Apple Firmware Compared"
            XCTAssertEqual(shown.contains { $0.label == compared }, rows.contains { $0.label == compared }, outcome.rawValue)
            if let status = statusMessages[outcome] {
                XCTAssertEqual(fixture.presentation.statusMessage, status, outcome.rawValue)
            }
        }
    }

    func testValidateAppleRestoreFirmwarePresentationShowsPayloadDetails() async throws {
        let fixture = try await BootHookTestFixture.afterPlan(testAppleRestoreFirmwarePayload())
        let store = fixture.store

        XCTAssertEqual(store.state, .appleFirmwareReady)
        let presentation = fixture.presentation
        XCTAssertEqual(presentation.statusMessage, "Apple restore firmware validated (version 7.8.1, product 119).")
        XCTAssertEqual(presentation.title(for: .validateAppleFirmware), "Validate Apple Restore Firmware")
        XCTAssertTrue(presentation.bootHookRows.contains(PresentationRow(label: "Firmware Payload", value: "/tmp/flash-backup/primary.download_only.basebinary")))
        XCTAssertTrue(presentation.bootHookRows.contains(PresentationRow(label: "Firmware Payload SHA-256", value: "payload-sha")))
    }

    func testWriteConfirmationCancellationRestoresPlanAvailable() async throws {
        for mode in [FlashPlanMode.patch, .restore] {
            let responses = testBootHookResponses(plan: testBootHookPlanPayload(mode: mode)) + [
                .init(events: [testConfirmationRequired(operation: "flash", id: "confirm-1", presentationID: "flash.\(mode.rawValue)_write")])
            ]
            let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(responses, after: { $0 == 2 }), onDeviceLane: true)
            let runner = fixture.runner
            defer { runner.finishAll() }
            let coordinator = fixture.coordinator
            let store = fixture.store
            let profile = fixture.profile

            try await fixture.run(.backup, .plan(mode))

            fixture.maintenanceStore.writeFirmware(mode: mode, password: "pw", profile: profile)
            try await waitUntilStoreState { store.state == .awaitingStrongConfirmation }
            if mode == .patch {
                // Write Patch was just pressed; the plan's own summary stays true.
                XCTAssertEqual(fixture.presentation.statusMessage, "Flash patch write plan generated.")
            }
            XCTAssertTrue(coordinator.isDeviceBusy(profile))
            XCTAssertNil(coordinator.readyConfirmation)
            runner.finishAll()
            try await waitUntilStoreState { coordinator.readyConfirmation != nil }
            let pending = try XCTUnwrap(coordinator.readyConfirmation)
            coordinator.cancel(pending)
            coordinator.cancel(pending)
            XCTAssertEqual(store.state, .planAvailable)
            if mode == .patch {
                XCTAssertEqual(fixture.presentation.statusMessage, "Patch plan ready. Choose “Write Patch” to install the boot hook.")
            }
            XCTAssertFalse(coordinator.isDeviceBusy(profile))
            XCTAssertFalse(store.isBusy)
            XCTAssertNil(store.currentStage)
            XCTAssertNil(coordinator.readyConfirmation)
            XCTAssertEqual(runner.calls.count, 3)
        }
    }

    func testATemplateChosenDuringARunDropsThePlanWhenTheRunEnds() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch)) + [
            .init(events: [testConfirmationRequired(operation: "flash", id: "confirm-1", presentationID: "flash.patch_write")])
        ]), onDeviceLane: true)
        defer { fixture.runner.finishAll() }
        let store = fixture.store
        let coordinator = fixture.coordinator
        try await fixture.run(.backup, .plan(.patch))

        fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { coordinator.readyConfirmation != nil }
        // As a Choose panel opened before Write Patch would set it.
        store.firmwareTemplatePath = "/tmp/other.basebinary"
        XCTAssertNotNil(store.plan)

        coordinator.cancel(try XCTUnwrap(coordinator.readyConfirmation))
        try await waitUntilStoreState { !store.isBusy }
        XCTAssertNil(store.plan)
        XCTAssertEqual(store.state, .planAvailable)
        XCTAssertTrue(fixture.maintenanceStore.canPlanFirmware)
        XCTAssertFalse(fixture.maintenanceStore.canWritePatch)
        XCTAssertNotEqual(fixture.presentation.statusMessage, "Flash patch write plan generated.")
    }

    func testATemplateChosenAfterTheLastEventButBeforeTheHelperExitsDropsThePlan() async throws {
        let responses = testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            failure: [
                testFlashStageEvent("pre_write_validation"),
                testBootHookError("write failed")
            ]
        )
        // The write's helper sends its failure, then waits before it exits.
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(responses, after: { $0 == responses.count - 1 }))
        defer { fixture.runner.finishAll() }
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch))

        fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { store.error != nil }
        XCTAssertTrue(store.isBusy)
        store.firmwareTemplatePath = "/tmp/other.basebinary"

        XCTAssertNil(store.plan)
        XCTAssertEqual(store.state, .failed)
        XCTAssertFalse(store.backupSnapshotStale)
    }

    func testBootHookButtonsWaitWhileAnotherJobUsesTheDevice() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true))
            ], pauseBeforeEvents: true)
        ] + testBootHookResponses()), onDeviceLane: true)
        defer { fixture.runner.finishAll() }
        let maintenance = fixture.maintenanceStore

        maintenance.runActivation(password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }

        // The boot hook's own lane is free; the device is not.
        XCTAssertFalse(fixture.store.isBusy)
        XCTAssertFalse(maintenance.canBackUpFirmware)
        XCTAssertFalse(MaintenanceWorkflowDetailPresentation(store: maintenance, workflow: .bootHook).isEnabled(.backUpAndInspectFirmware))
        let refused = maintenance.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
        XCTAssertEqual(refused.rejectionMessage, "Another operation is already running.")
        XCTAssertEqual(fixture.runner.calls.count, 1)
        // The idle boot hook says why it did not start, and keeps nothing else.
        XCTAssertEqual(fixture.store.error?.code, WorkflowLocalError.operationAlreadyRunning.code)
        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertNil(fixture.store.backup)

        fixture.runner.finishAll()
        try await waitUntilStoreState { !maintenance.isBusy }
        XCTAssertTrue(maintenance.canBackUpFirmware)
        try await fixture.run(.backup)
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["activate", "flash"])
    }

    func testOtherWorkflowsWaitWhileTheBootHookUsesTheDevice() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(testBootHookResponses(), before: { _ in true }), onDeviceLane: true)
        defer { fixture.runner.finishAll() }
        let maintenance = fixture.maintenanceStore

        maintenance.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }

        XCTAssertFalse(maintenance.canRunActivation)
        XCTAssertFalse(maintenance.canCheckSSHAccess)
        XCTAssertTrue(maintenance.isRunning(for: .bootHook))

        fixture.runner.finishAll()
        try await waitUntilStoreState { !maintenance.isBusy }
        XCTAssertTrue(maintenance.canRunActivation)
        XCTAssertNotNil(fixture.store.backup)
    }

    func testValidatedPatchWriteShowsManualPowerCycleNotice() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.patch)
        let store = fixture.store

        XCTAssertEqual(store.state, .writeValidatedSnapshotStale)
        XCTAssertTrue(store.showsManualPowerCycleNotice)

        store.dismissManualPowerCycleNotice()

        XCTAssertFalse(store.showsManualPowerCycleNotice)
    }

    func testAPatchOverAnUnrestartedRestoreShowsNoPowerCycleNotice() async throws {
        // The device still runs the boot hook the restore took off the flash.
        let fixture = try await BootHookTestFixture.afterWrite(.patch, .patchAlreadyRunning)
        let store = fixture.store

        XCTAssertEqual(store.state, .writeValidatedSnapshotStale)
        XCTAssertFalse(store.showsManualPowerCycleNotice)
        XCTAssertFalse(fixture.presentation.warnings.contains(
            "Unplug the device, wait 10 seconds, then plug it back in."
        ))
    }

    func testARestoreBeforeThePatchPowerCycleShowsNoPowerCycleNotice() async throws {
        // The device never started the boot hook: it already runs what the restore put back.
        let fixture = try await BootHookTestFixture.afterWrite(.restore, .restoreAlreadyRunning)

        XCTAssertEqual(fixture.store.state, .writeValidatedSnapshotStale)
        XCTAssertFalse(fixture.store.showsManualPowerCycleNotice)
        XCTAssertEqual(fixture.presentation.statusMessage, "Flash restore write validated; the device already runs Apple's boot script.")
    }

    func testValidatedRestoreWriteWithDefaultRebootDoesNotShowManualPowerCycleNotice() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.restore)
        let store = fixture.store

        XCTAssertEqual(store.state, .writeValidatedSnapshotStale)
        XCTAssertFalse(store.showsManualPowerCycleNotice)
        XCTAssertFalse(fixture.presentation.warnings.contains(
            "Unplug the device, wait 10 seconds, then plug it back in."
        ))
    }

    func testValidatedRestoreWriteWithoutRebootShowsManualPowerCycleNotice() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.restore, .restoreNeedsManualReboot)
        let store = fixture.store

        XCTAssertEqual(store.state, .writeValidatedSnapshotStale)
        XCTAssertTrue(store.showsManualPowerCycleNotice)
    }

    func testValidatedSecondaryBankRestoreShowsNoPowerCycleNoticeAndAsksForAFreshBackup() async throws {
        // The device keeps running its primary bank, so nothing needs restarting,
        // but the backup no longer describes the rewritten secondary bank.
        let fixture = try await BootHookTestFixture.afterWrite(.restore, .restoredSecondaryBank)
        let store = fixture.store

        XCTAssertEqual(store.state, .writeValidatedSnapshotStale)
        XCTAssertFalse(store.showsManualPowerCycleNotice)
        XCTAssertTrue(store.backupSnapshotStale)
        XCTAssertFalse(store.canPlan)
        XCTAssertTrue(fixture.maintenanceStore.canBackUpFirmware)
    }

    func testASecondaryRewriteBesideAPendingPowerCycleOrRestartStillAsksForIt() async throws {
        // The primary still waits for the power cycle its patch needs, or the restart
        // its restore needs; rewriting the secondary leaves that as it was, and asks
        // for no restart itself, so the notice says to unplug the device.
        for action in ["manual_power_cycle", "manual_reboot"] {
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(
                plan: testBootHookNamedPlanPayload("flash_restore_secondary_write_plan"),
                write: testBootHookWritePayload(.restoredSecondaryBank, ["post_write_action": .string(action)])
            ))
            try await fixture.run(.backup, .plan(.restore), .write(.restore))

            XCTAssertEqual(fixture.store.state, .writeValidatedSnapshotStale, action)
            XCTAssertTrue(fixture.store.showsManualPowerCycleNotice, action)
            XCTAssertEqual(fixture.presentation.statusMessage, "Secondary (backup) firmware bank restored and verified.", action)
        }
    }

    func testValidatedWriteMarksSnapshotStaleAndDisablesPlanning() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.patch)
        let store = fixture.store
        let presentation = fixture.presentation

        XCTAssertTrue(store.backupSnapshotStale)
        XCTAssertNil(store.plan)
        XCTAssertTrue(fixture.maintenanceStore.canBackUpFirmware)
        XCTAssertFalse(store.canPlan)
        XCTAssertFalse(store.canWritePatch)
        let calls = fixture.runner.calls.count
        XCTAssertEqual(store.planFirmware(mode: .patch, profile: fixture.profile).rejectionMessage, WorkflowLocalError.flashBackupRequired.message)
        XCTAssertEqual(fixture.runner.calls.count, calls)
        XCTAssertEqual(presentation.title(for: .backUpAndInspectFirmware), "Back Up and Inspect Again")
        XCTAssertTrue(presentation.warnings.contains("The firmware has changed since this backup. Back up and inspect again before planning another flash action."))
        XCTAssertTrue(presentation.bootHookRows.contains(PresentationRow(label: "Write Status", value: "Verified")))
    }

    func testAWriteTheHelperFindsUnneededSaysSoAndDropsThePlan() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.notNeeded)
        ))
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch), .write(.patch))

        let presentation = fixture.presentation
        XCTAssertEqual(store.state, .writeNotNeeded)
        XCTAssertEqual(presentation.stateTitle, "No Write Needed")
        XCTAssertEqual(presentation.statusMessage, "Flash write was not needed.")
        XCTAssertTrue(presentation.bootHookRows.contains(PresentationRow(label: "Write Status", value: "Not needed")))
        // Nothing was written: the backup still holds, and only its plan goes.
        XCTAssertNil(store.plan)
        XCTAssertFalse(store.backupSnapshotStale)
        XCTAssertFalse(store.showsManualPowerCycleNotice)
        XCTAssertFalse(presentation.isEnabled(.writePatch))
        XCTAssertTrue(presentation.isEnabled(.planPatch))
        XCTAssertTrue(presentation.isEnabled(.planRestore))
    }

    func testAnOkWriteThatSaysNeitherKeepsThePlan() async throws {
        // Ok, firmware untouched, and not the helper's "not_needed": nothing
        // says the plan was wrong.
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.notNeeded, [
                "write_status": .string("skipped"),
                "summary_key": .string("flash_write_completed"),
            ])
        ))
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch), .write(.patch))

        XCTAssertEqual(store.state, .planAvailable)
        XCTAssertNotNil(store.plan)
        XCTAssertFalse(store.backupSnapshotStale)
        XCTAssertEqual(fixture.presentation.statusMessage, "Flash write completed.")
        // A status the app has no words for shows as the helper sent it.
        XCTAssertTrue(fixture.presentation.bootHookRows.contains(PresentationRow(label: "Write Status", value: "skipped")))
    }

    func testWriteFirmwareRefusesWithoutAPlanItCanWrite() async throws {
        let cases: [(name: String, plan: JSONValue?, mode: FlashPlanMode)] = [
            ("no plan", nil, .patch),
            ("a patch plan asked to restore", testBootHookPlanPayload(mode: .patch), .restore),
            ("a plan that writes nothing", testBootHookNamedPlanPayload("flash_plan_satisfied"), .patch),
        ]
        for (name, plan, mode) in cases {
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(plan: plan ?? testBootHookPlanPayload(mode: .patch)))
            let store = fixture.store
            if plan == nil {
                try await fixture.run(.backup)
            } else {
                try await fixture.run(.backup, .plan(.patch))
            }
            let calls = fixture.runner.calls.count
            let keptPlan = store.plan

            XCTAssertEqual(
                store.writeFirmware(mode: mode, password: "pw", profile: fixture.profile).rejectionMessage,
                WorkflowLocalError.flashPlanRequired.message, name
            )
            XCTAssertEqual(store.error?.code, WorkflowLocalError.flashPlanRequired.code, name)
            XCTAssertEqual(store.plan, keptPlan, name)
            XCTAssertEqual(fixture.runner.calls.count, calls, name)
        }
    }

    func testFreshBackupClearsStaleSnapshotAfterWrite() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.patchNeedsPowerCycle)
        ) + testBootHookResponses(backup: testBootHookBackupPayload(banks: [
            testBootHookBank(name: "primary", backupValid: true, login: "already_patched"),
            testBootHookBank(name: "secondary", backupValid: true, login: "stock")
        ])))
        let store = fixture.store

        try await fixture.run(.backup, .plan(.patch), .write(.patch))
        XCTAssertTrue(store.backupSnapshotStale)

        try await fixture.run(.backup)
        XCTAssertFalse(store.backupSnapshotStale)
        XCTAssertEqual(store.state, .planAvailable)

        XCTAssertTrue(store.canPlan)
        XCTAssertEqual(fixture.presentation.title(for: .backUpAndInspectFirmware), "Back Up and Inspect")
        XCTAssertEqual(row("Boot Hook", in: fixture.presentation), "Installed")
    }

    func testStatusLineUsesWriteResultSummaryAfterWrite() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.patch)

        let presentation = fixture.presentation

        XCTAssertEqual(presentation.statusMessage, "Flash patch write validated; manual power cycle required.")
    }

    func testBackupRowsReportBankHealth() async throws {
        let cases: [(primary: Bool, secondary: Bool, expected: String)] = [
            (true, true, "Both valid"),
            (true, false, "Primary valid, secondary failed checks"),
            (false, true, "Primary failed checks, secondary valid"),
            (false, false, "Both failed checks")
        ]
        for testCase in cases {
            let fixture = try await BootHookTestFixture.afterBackup(testBootHookBackupPayload(activeBank: nil, banks: [
                testBootHookBank(name: "primary", backupValid: testCase.primary, login: "stock"),
                testBootHookBank(name: "secondary", backupValid: testCase.secondary, login: "stock")
            ]))

            let presentation = fixture.presentation

            XCTAssertEqual(row("Firmware Banks", in: presentation), testCase.expected, "\(testCase)")
        }
    }

    func testStartsFromRowNamesTheBankTheBootloaderStarts() async throws {
        let cases: [(activeBank: String?, bootState: String, expected: String?)] = [
            ("primary", "in_sync", "Primary"),
            ("secondary", "primary_damaged", "Secondary"),
            // Nothing is claimed when no bank passes its checksum or the reads
            // disagree: the warning says so instead.
            (nil, "nothing_bootable", nil),
            (nil, "reads_disagree", nil),
        ]
        for testCase in cases {
            let fixture = try await BootHookTestFixture.afterBackup(
                testBootHookBackupPayload(activeBank: testCase.activeBank, bootState: testCase.bootState)
            )

            XCTAssertEqual(row("Starts From", in: fixture.presentation), testCase.expected, "\(testCase)")
            XCTAssertNil(row("Active Bank", in: fixture.presentation), "\(testCase)")
        }
    }

    func testAPatchOrRestorePlanSpeaksForTheBootStateInsteadOfTheWarning() async throws {
        let waiting = testBootHookBackupPayload(bootState: "hook_waits_for_power_cycle")
        let warning = "The primary bank has the boot hook, but the device still runs the firmware it started with. Unplug the device, wait 10 seconds and plug it back in to start the boot hook."

        let patch = try await BootHookTestFixture.afterPlan(
            testBootHookNamedPlanPayload("flash_patch_satisfied_power_cycle_pending"), backup: waiting
        )
        XCTAssertFalse(patch.presentation.warnings.contains(warning))
        XCTAssertEqual(
            patch.presentation.statusMessage,
            "The primary bank already has the boot hook. Unplug the device, wait 10 seconds and plug it back in to start the boot hook."
        )

        let restore = try await BootHookTestFixture.afterPlan(
            testBootHookNamedPlanPayload("flash_restore_write_plan_running"), backup: waiting
        )
        XCTAssertFalse(restore.presentation.warnings.contains(warning))

        // Check Apple Firmware says nothing about restarting: the warning stays.
        let check = try await BootHookTestFixture.afterPlan(testAppleCheckPayload(.bootHook), backup: waiting)
        XCTAssertTrue(check.presentation.warnings.contains(warning))

        // Nor does a secondary rewrite, which leaves the primary waiting.
        let secondary = try await BootHookTestFixture.afterPlan(
            testBootHookNamedPlanPayload("flash_restore_secondary_write_plan"), backup: waiting
        )
        XCTAssertTrue(secondary.presentation.warnings.contains(warning))
    }

    func testBootHookRowFollowsThePrimaryBankLoginScript() async throws {
        let cases: [(primary: String?, secondary: String?, expected: String)] = [
            ("stock", "stock", "Not installed"),
            ("already_patched", "stock", "Installed"),
            // Only the primary bank is patched, so a patched secondary does not count.
            ("stock", "already_patched", "Not installed"),
            ("unknown", "stock", "Not recognized"),
            (nil, "stock", "Not recognized")
        ]
        for testCase in cases {
            let fixture = try await BootHookTestFixture.afterBackup(testBootHookBackupPayload(banks: [
                testBootHookBank(name: "primary", backupValid: testCase.primary != nil, login: testCase.primary),
                testBootHookBank(name: "secondary", backupValid: true, login: testCase.secondary)
            ]))

            XCTAssertEqual(row("Boot Hook", in: fixture.presentation), testCase.expected, "\(testCase)")
        }
    }

    func testBankRowsLeaveWithTheStaleBackupAfterAWrite() async throws {
        let fixture = try await BootHookTestFixture.afterWrite(.patch)

        let presentation = fixture.presentation

        // The backup still says the hook is not installed; the write just changed that.
        XCTAssertNil(row("Boot Hook", in: presentation))
        XCTAssertNil(row("Firmware Banks", in: presentation))
        XCTAssertNil(row("Active Bank", in: presentation))
        XCTAssertEqual(row("Backup", in: presentation), "/tmp/flash-backup")
        XCTAssertTrue(presentation.warnings.contains("The firmware has changed since this backup. Back up and inspect again before planning another flash action."))
    }

    func testWriteInProgressDoesNotAskForWritePatch() async throws {
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch)
        ) + [
            .init(events: [testFlashStageEvent("write_primary_bank")], pauseAfterEvents: true)
        ]))
        defer { fixture.runner.finishAll() }
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch))

        fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
        // The store says writing as soon as it starts; wait for the helper's
        // own write stage, which comes only once the helper runs.
        try await waitUntilStoreState { store.currentStage?.stage == "write_primary_bank" }

        let presentation = fixture.presentation
        XCTAssertEqual(store.state, .writing)
        XCTAssertNotNil(store.plan)
        XCTAssertFalse(presentation.isEnabled(.writePatch))
        XCTAssertEqual(presentation.statusMessage, "Flash patch write plan generated.")
        // The backup is there; the store is busy, and says so.
        XCTAssertEqual(
            store.planFirmware(mode: .restore, profile: fixture.profile).rejectionMessage,
            WorkflowLocalError.operationAlreadyRunning.message
        )
        XCTAssertEqual(fixture.runner.calls.count, 3)
    }

    func testFailedWriteAsksForWritePatchOnlyWhenFirmwareWasUntouched() async throws {
        let cases: [(stage: String, asksForWritePatch: Bool)] = [
            // Refused before anything was written: the plan still holds.
            ("pre_write_validation", true),
            // Failed while writing: the backup no longer describes the banks.
            ("write_primary_bank", false)
        ]
        for testCase in cases {
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(
                plan: testBootHookPlanPayload(mode: .patch),
                failure: [
                    testFlashStageEvent(testCase.stage),
                    testBootHookError("write failed")
                ]
            ))
            let store = fixture.store
            try await fixture.run(.backup, .plan(.patch))
            fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
            try await waitUntilStoreState { store.state == .failed && !store.isBusy }

            let presentation = fixture.presentation

            XCTAssertEqual(presentation.isEnabled(.writePatch), testCase.asksForWritePatch, testCase.stage)
            XCTAssertEqual(
                presentation.statusMessage == "Patch plan ready. Choose “Write Patch” to install the boot hook.",
                testCase.asksForWritePatch,
                testCase.stage
            )
        }
    }

    func testAWriteResultTheAppCannotUseStillMarksTheBackupStaleOnceTheWriteBegan() async throws {
        let unreadable = BackendEvent(type: "result", operation: "flash", ok: true, payload: .object(["schema_version": .number(1)]))
        let failed = BackendEvent(type: "result", operation: "flash", ok: false, payload: testSummaryPayload("Flash write failed.", key: "flash_write_failed"))
        let cases: [(name: String, result: BackendEvent, stage: String, backupStale: Bool)] = [
            ("unreadable result after writing", unreadable, "write_primary_bank", true),
            ("false result after writing", failed, "write_primary_bank", true),
            // Refused before anything was written: the backup still holds.
            ("unreadable result before writing", unreadable, "pre_write_validation", false),
            ("false result before writing", failed, "pre_write_validation", false),
        ]
        for testCase in cases {
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(
                plan: testBootHookPlanPayload(mode: .patch),
                failure: [
                    testFlashStageEvent(testCase.stage),
                    testCase.result
                ]
            ))
            let store = fixture.store
            try await fixture.run(.backup, .plan(.patch))
            fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
            try await waitUntilStoreState { store.error != nil && !store.isBusy }

            XCTAssertEqual(store.state, .failed, testCase.name)
            XCTAssertEqual(store.backupSnapshotStale, testCase.backupStale, testCase.name)
            XCTAssertEqual(store.plan == nil, testCase.backupStale, testCase.name)
            XCTAssertEqual(fixture.maintenanceStore.canWritePatch, !testCase.backupStale, testCase.name)
        }
    }

    func testEachHelperStageShowsItsBadge() async throws {
        let cases: [(stage: String, state: BootHookState)] = [
            ("read_flash", .readingBanks),
            ("save_raw_backup", .savingBackup),
            ("inspect_backup", .analyzingBanks),
            ("analyze_flash", .analyzingBanks),
            ("plan_flash", .analyzingBanks),
            ("confirm_write", .awaitingStrongConfirmation),
            ("pre_write_validation", .readbackValidating),
            ("post_write_validation", .readbackValidating),
            ("write_primary_bank", .writing),
            ("write_secondary_bank", .writing),
            ("reboot", .restoreRebooting),
            ("wait_for_reboot_down", .restoreRebooting),
            ("wait_for_reboot_up", .restoreRebooting),
            // A stage the app does not know keeps the badge it had.
            ("some_new_stage", .savingBackup),
        ]
        for testCase in cases {
            // A first stage that shows another badge, so a stage the app maps
            // wrongly cannot pass by leaving the badge as it was.
            let before = testCase.state == .savingBackup && testCase.stage != "some_new_stage" ? "read_flash" : "save_raw_backup"
            let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner(responses: [
                .init(events: [
                    BackendEvent(type: "stage", operation: "flash", stage: before, risk: "read_only", cancellable: false),
                    BackendEvent(type: "stage", operation: "flash", stage: testCase.stage, risk: "read_only", cancellable: false),
                ], pauseAfterEvents: true)
            ]))
            defer { fixture.runner.finishAll() }
            fixture.store.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
            try await waitUntilStoreState { fixture.store.currentStage?.stage == testCase.stage }
            XCTAssertEqual(fixture.store.state, testCase.state, testCase.stage)
        }
    }

    func testTheStageEventsComeFromTheHelpersOwnPolicy() {
        // testFlashStageEvent reads app/stage_policy.py: every flash stage, the
        // reboot ones its loop adds included, with the file's own risk values.
        XCTAssertEqual(flashStagePolicies["write_primary_bank"]?.risk, "destructive")
        XCTAssertEqual(flashStagePolicies["write_primary_bank"]?.cancellable, false)
        XCTAssertEqual(flashStagePolicies["write_secondary_bank"]?.cancellable, false)
        XCTAssertEqual(flashStagePolicies["pre_write_validation"]?.risk, "remote_read")
        XCTAssertEqual(flashStagePolicies["reboot"]?.risk, "reboot")
        XCTAssertEqual(flashStagePolicies["wait_for_reboot_up"]?.cancellable, true)
    }

    func testAWriteThatFailsMarksTheBackupStaleOnlyOnceItMayHaveWritten() async throws {
        // A write run's stages in order; the run fails after the last one.
        let primary = ["inspect_backup", "plan_flash", "confirm_write", "pre_write_validation", "write_primary_bank",
                       "post_write_validation", "reboot", "wait_for_reboot_down", "wait_for_reboot_up"]
        let secondary = ["inspect_backup", "plan_flash", "confirm_write", "pre_write_validation", "write_secondary_bank",
                         "post_write_validation"]
        for sequence in [primary, secondary] {
            for count in 1...sequence.count {
                let stages = Array(sequence.prefix(count))
                let backupStale = stages.contains("write_primary_bank") || stages.contains("write_secondary_bank")
                let events = stages.map(testFlashStageEvent)
                let fixture = try BootHookTestFixture(responses: testBootHookResponses(
                    plan: testBootHookPlanPayload(mode: .restore),
                    failure: events + [testBootHookError("write failed")]
                ))
                let store = fixture.store
                try await fixture.run(.backup, .plan(.restore))
                fixture.maintenanceStore.writeFirmware(mode: .restore, password: "pw", profile: fixture.profile)
                try await waitUntilStoreState { store.error != nil && !store.isBusy }

                let failedAt = stages.last!
                XCTAssertEqual(store.backupSnapshotStale, backupStale, failedAt)
                XCTAssertEqual(store.plan == nil, backupStale, failedAt)
                XCTAssertEqual(fixture.maintenanceStore.canWriteRestore, !backupStale, failedAt)
            }
        }
    }

    func testAWriteRefusedForAChangedLiveBankAsksForANewBackup() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            failure: [
                testFlashStageEvent("pre_write_validation"),
                .error(operation: "flash", code: "flash_backup_outdated", message: "Refusing to write because the live firmware bank changed since the saved backup")
            ]
        ))
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch))
        fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { store.error != nil && !store.isBusy }

        // Nothing was written, but the backup no longer describes the bank.
        let presentation = fixture.presentation
        XCTAssertEqual(store.state, .failed)
        XCTAssertTrue(store.backupSnapshotStale)
        XCTAssertNil(store.plan)
        XCTAssertFalse(fixture.maintenanceStore.canWritePatch)
        XCTAssertFalse(fixture.maintenanceStore.canPlanFirmware)
        XCTAssertEqual(presentation.title(for: .backUpAndInspectFirmware), "Back Up and Inspect Again")
        XCTAssertTrue(presentation.warnings.contains("The firmware has changed since this backup. Back up and inspect again before planning another flash action."))
    }

    func testOnlyAFieldChangeThatChangesTheSelectionDropsThePlan() async throws {
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch)))
        let store = fixture.store
        store.firmwareVersion = "7.8.1"
        try await fixture.run(.backup, .plan(.patch))

        // Spaces around the same value are no change.
        store.firmwareVersion = " 7.8.1 "
        XCTAssertNotNil(store.plan)
        XCTAssertTrue(fixture.maintenanceStore.canWritePatch)

        // Any real change drops the plan, and setting the value back does not
        // bring it back: the plan is gone, not hidden.
        store.firmwareVersion = "7.9"
        XCTAssertNil(store.plan)
        store.firmwareVersion = "7.8.1"
        XCTAssertNil(store.plan)
        XCTAssertEqual(store.state, .planAvailable)
        XCTAssertFalse(fixture.maintenanceStore.canWritePatch)
    }

    func testAFieldChangeAfterAWriteDropsItsResultWithThePlan() async throws {
        // The one state with both a plan and a write result: an ok write that
        // neither changed the firmware nor found nothing to do.
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.notNeeded, [
                "write_status": .string("skipped"),
                "summary_key": .string("flash_write_completed"),
            ])
        ))
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch), .write(.patch))
        XCTAssertNotNil(store.plan)
        XCTAssertNotNil(store.writeResult)

        store.firmwareTemplatePath = "/tmp/other.basebinary"
        XCTAssertNil(store.plan)
        XCTAssertNil(store.writeResult)
    }

    func testASelectionChangedWhileAPlanRunsDiscardsThatPlan() async throws {
        let responses = testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch))
        // Only the plan waits, so the test can change a field during it.
        let fixture = try BootHookTestFixture(runner: PausingStoreTestRunner.pausing(responses, before: { $0 == responses.count - 1 }))
        defer { fixture.runner.finishAll() }
        let store = fixture.store
        try await fixture.run(.backup)
        fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 2 }
        store.firmwareVersion = "7.9"

        fixture.runner.finishAll()
        try await waitUntilStoreState { !store.isBusy }
        XCTAssertNil(store.plan)
        XCTAssertNil(store.error)
        XCTAssertEqual(store.state, .planAvailable)
        XCTAssertFalse(fixture.maintenanceStore.canWritePatch)
        XCTAssertTrue(fixture.maintenanceStore.canPlanFirmware)
    }

    func testACancelledRunEndsAsAFailureAndKeepsWhatCameBefore() async throws {
        // A cancel ends a backup, or a plan made from one, as a failure; the
        // other maintenance workflows treat a cancel the same way.
        for cancelPlan in [false, true] {
            let stage = BackendEvent(
                type: "stage", operation: "flash", stage: cancelPlan ? "plan_flash" : "read_flash", risk: "read_only", cancellable: true
            )
            let responses = cancelPlan ? testBootHookResponses() + [.init(events: [stage])] : [.init(events: [stage])]
            let fixture = try BootHookTestFixture(
                runner: PausingStoreTestRunner.pausing(responses, after: { $0 == responses.count - 1 }), onDeviceLane: true
            )
            defer { fixture.runner.finishAll() }
            let store = fixture.store
            if cancelPlan {
                try await fixture.run(.backup)
                fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
            } else {
                fixture.maintenanceStore.backUpAndInspectFirmware(password: "pw", profile: fixture.profile)
            }
            try await waitUntilStoreState { fixture.coordinator.canCancel(profileID: fixture.profile.id) }

            fixture.coordinator.cancel(profileID: fixture.profile.id)
            try await waitUntilStoreState { store.error != nil && !fixture.maintenanceStore.isBusy }
            XCTAssertEqual(store.state, .failed, "plan: \(cancelPlan)")
            XCTAssertEqual(store.error?.code, "cancelled", "plan: \(cancelPlan)")
            XCTAssertNil(store.plan, "plan: \(cancelPlan)")
            XCTAssertEqual(store.backup != nil, cancelPlan, "plan: \(cancelPlan)")
            XCTAssertTrue(fixture.maintenanceStore.canBackUpFirmware, "plan: \(cancelPlan)")
            XCTAssertEqual(fixture.maintenanceStore.canPlanFirmware, cancelPlan, "plan: \(cancelPlan)")
        }
    }

    func testEitherSignOfAWriteMarksTheBackupStale() async throws {
        // A write that may have changed the device without being validated,
        // and a validated write whose record says nothing about the device.
        let cases: [(name: String, write: JSONValue)] = [
            ("may have changed the device", testBootHookWritePayload(.unvalidated)),
            ("validated", testBootHookWritePayload(.patchNeedsPowerCycle, [
                "write_outcome": .object([
                    "status": .string("validated"), "mode": .string("patch"), "write_validated": .bool(true),
                    "write_may_have_modified_device": .bool(false),
                ])
            ])),
        ]
        for (name, write) in cases {
            let fixture = try BootHookTestFixture(responses: testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch), write: write))
            try await fixture.run(.backup, .plan(.patch), .write(.patch))
            XCTAssertTrue(fixture.store.backupSnapshotStale, name)
            XCTAssertNil(fixture.store.plan, name)
        }
    }

    func testAFalseResultKeepsTheHelpersOwnCode() async throws {
        let failed = BackendEvent(type: "result", operation: "flash", code: "secondary_bank_invalid", ok: false,
                                  payload: testSummaryPayload("Patching was refused.", key: "flash_patch_refused"))
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(failure: [failed]))
        try await fixture.run(.backup)
        fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
        try await waitUntilStoreState { fixture.store.error != nil && !fixture.store.isBusy }

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.code, "secondary_bank_invalid")
    }

    func testAConfirmationTheAppCannotReadFailsTheWrite() async throws {
        // No confirmation details: nothing to confirm, and the helper exits.
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            failure: [BackendEvent(type: "error", operation: "flash", code: "confirmation_required", message: "Confirm?")]
        ))
        let store = fixture.store
        try await fixture.run(.backup, .plan(.patch))
        fixture.maintenanceStore.writeFirmware(mode: .patch, password: "pw", profile: fixture.profile)
        try await waitUntilStoreState { store.error != nil && !store.isBusy }

        XCTAssertEqual(store.state, .failed)
        XCTAssertEqual(store.error?.code, "contract_decode_failed")
        XCTAssertNil(fixture.coordinator.pendingConfirmation(for: "flash"))
        // Nothing was written, so the plan still holds.
        XCTAssertNotNil(store.plan)
        XCTAssertTrue(fixture.maintenanceStore.canWritePatch)
        // The run is over: a field change drops the plan at once.
        store.firmwareVersion = "7.9.1"
        XCTAssertNil(store.plan)
    }

    func testPlansThatCannotWriteAPatchKeepTheirOwnSummary() async throws {
        let cases: [(plan: JSONValue, expected: String)] = [
            (testBootHookPlanPayload(mode: .restore), "Flash restore write plan generated."),
            (testBootHookNamedPlanPayload("flash_plan_satisfied"), "Flash plan is already satisfied; no write is needed.")
        ]
        for testCase in cases {
            let fixture = try await BootHookTestFixture.afterPlan(testCase.plan)

            let presentation = fixture.presentation

            XCTAssertFalse(presentation.isEnabled(.writePatch), testCase.expected)
            XCTAssertEqual(presentation.statusMessage, testCase.expected)
        }
    }

    func testFlashFailureShowsInAnErrorBoxNotInTheStatusLine() async throws {
        let failure = "refusing to patch primary because the secondary (backup) firmware bank is not a valid backup"
        let fixture = try BootHookTestFixture(responses: testBootHookResponses(failure: [testBootHookError(failure)]))
        let store = fixture.store
        try await fixture.run(.backup)
        fixture.maintenanceStore.planFirmware(mode: .patch, profile: fixture.profile)
        try await waitUntilStoreState { store.error != nil && !store.isBusy }

        let error = try XCTUnwrap(store.error)
        XCTAssertEqual(fixture.presentation.error, error)
        XCTAssertNotEqual(fixture.presentation.statusMessage, error.message)
        XCTAssertEqual(error.diagnosticMessage, failure)
        // The flash section's own buttons rerun each step, so the dashboard
        // gives its box no retry (DashboardStoreTests).
        XCTAssertEqual(error.operation, "flash")
    }

    private func row(_ label: String, in presentation: MaintenanceWorkflowDetailPresentation) -> String? {
        presentation.bootHookRows.first { $0.label == label }?.value
    }
}
