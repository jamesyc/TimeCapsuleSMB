import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class BackendClientTests: XCTestCase {
    func testRunPublishesEventsAndResetsState() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "stage", operation: "capabilities", stage: "start"),
                BackendEvent(type: "result", operation: "capabilities", ok: true, payload: .object(["ok": .bool(true)]))
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: ""),
            delayNanoseconds: 50_000_000
        )
        let client = BackendClient(runner: runner, helperPath: "  /tmp/tcapsule  ")

        client.run(operation: "capabilities", params: ["dry_run": .bool(true)], requestID: "request-1")

        XCTAssertTrue(client.isRunning)
        try await waitUntil {
            !client.isRunning && client.events.count == 2
        }
        XCTAssertEqual(client.lastExitCode, 0)
        XCTAssertEqual(client.events.map(\.type), ["stage", "result"])
        XCTAssertEqual(
            runner.calls,
            [RecordingHelperRunner.Call(
                helperPath: "/tmp/tcapsule",
                operation: "capabilities",
                params: ["dry_run": .bool(true)],
                requestID: "request-1",
                context: nil
            )]
        )
        XCTAssertEqual(Set(client.events.compactMap(\.requestId)), Set(["request-1"]))
    }

    func testCancelCancelsDetachedRunAndResetsState() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: ""),
            delayNanoseconds: 1_000_000_000
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "doctor")
        try await waitUntil {
            runner.calls.count == 1
        }

        client.cancel()

        try await waitUntil {
            !client.isRunning && client.lastExitCode == 130 && client.events.last?.code == "cancelled"
        }
        XCTAssertEqual(client.events.last?.type, "error")
    }

    func testDeinitCancelsActiveRun() async throws {
        let recorder = CancellationRecorder()
        let runner = CancellationObservingRunner(recorder: recorder)
        var client: BackendClient? = BackendClient(runner: runner)

        client?.run(operation: "doctor")
        try await waitUntilAsync {
            await recorder.started
        }

        client = nil

        try await waitUntilAsync {
            await recorder.cancelled
        }
    }

    func testStagePolicyControlsCancellation() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "upload_payload", risk: "remote_write", cancellable: false),
                BackendEvent(type: "result", operation: "deploy", ok: true)
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: ""),
            delayNanoseconds: 50_000_000
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "deploy")
        try await waitUntil {
            client.currentStage == "upload_payload"
        }

        XCTAssertFalse(client.canCancel)
        client.cancel()

        try await waitUntil {
            !client.isRunning
        }
        XCTAssertEqual(client.lastExitCode, 0)
    }

    func testRepeatedProgressKeepsOnlyTheLatestOfARun() async throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let progress = (1...100).map {
            BackendEvent(type: "progress", operation: "deploy", stage: "migrate_xattrs_copy", entries: Int64($0 * 1000))
        }
        let runner = RecordingHelperRunner(
            events: [BackendEvent(type: "stage", operation: "deploy", stage: "migrate_xattrs_copy")]
                + progress
                + [
                    BackendEvent(type: "stage", operation: "deploy", stage: "migrate_xattrs_cleanup"),
                    BackendEvent(type: "progress", operation: "deploy", stage: "migrate_xattrs_cleanup", entries: 5),
                    BackendEvent(type: "progress", operation: "deploy", stage: "migrate_xattrs_cleanup", entries: 9),
                    BackendEvent(type: "result", operation: "deploy", ok: true)
                ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "deploy")
        try await waitUntil {
            !client.isRunning
        }

        XCTAssertEqual(client.events.map(\.type), ["stage", "progress", "stage", "progress", "result"])
        XCTAssertEqual(client.events.compactMap(\.entries), [100_000, 9])
        L10n.apply(language: .english)
        XCTAssertEqual(client.events[1].summary, "Files checked: 100,000")
    }

    func testConfirmationRequiredEventPublishesPendingConfirmation() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(
                    type: "error",
                    operation: "deploy",
                    code: "confirmation_required",
                    message: "Confirm deploy.",
                    details: .object([
                        "title": .string("Confirm deployment"),
                        "message": .string("Deploy and reboot."),
                        "action_title": .string("Deploy"),
                        "confirmation_id": .string("confirm-1")
                    ])
                )
            ],
            result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "deploy", params: ["dry_run": .bool(false)])

        try await waitUntil {
            client.pendingConfirmation != nil && !client.isRunning
        }
        XCTAssertEqual(client.pendingConfirmation?.operation, "deploy")
        XCTAssertEqual(client.pendingConfirmation?.params["confirmation_id"], .string("confirm-1"))
        XCTAssertEqual(client.pendingConfirmation?.params["dry_run"], .bool(false))
    }

    func testAConfirmationWithoutAnIDIsKeptAsTheContractErrorItIs() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "check_compatibility"),
                BackendEvent(type: "error", operation: "deploy", code: "confirmation_required", message: "Confirm deploy.",
                             details: .object(["title": .string("Confirm deployment")]))
            ],
            result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "deploy", requestID: "request-1")

        try await waitUntil { !client.isRunning }
        // Nothing to confirm: no dialog opens, and every reader of the
        // events (each workflow store, the timeline, the diagnostics export)
        // sees the failure.
        XCTAssertNil(client.pendingConfirmation)
        XCTAssertEqual(client.events.map(\.type), ["stage", "error"])
        let error = try XCTUnwrap(client.events.last)
        XCTAssertEqual(error.operation, "deploy")
        XCTAssertEqual(error.code, "contract_decode_failed")
        XCTAssertEqual(error.requestId, "request-1")
        XCTAssertEqual(error.message, BackendContractError.payloadDecodeFailed(
            operation: "deploy", payloadType: "PendingConfirmation", message: "no confirmation_id"
        ).localizedDescription)
        XCTAssertEqual(OperationTimelineBuilder.timeline(from: client.events).last?.state, .failed)
    }

    func testCancelAfterTheConfirmationArrivesAnswersItInsteadOfOpeningIt() async throws {
        // The helper asks for confirmation, then reports telemetry before it
        // exits; Cancel pressed in between must not leave the dialog to open.
        let runner = ConfirmThenLingerRunner(confirmation: BackendEvent(
            type: "error", operation: "flash", code: "confirmation_required", message: "Confirm the write.",
            details: .object(["title": .string("Confirm"), "message": .string("Write."),
                              "action_title": .string("Write Firmware"), "confirmation_id": .string("confirm-1")])
        ))
        let client = BackendClient(runner: runner)
        client.run(operation: "flash")
        try await waitUntil { client.pendingConfirmation != nil }
        XCTAssertTrue(client.isRunning)
        XCTAssertTrue(client.canCancel)

        client.cancel()

        try await waitUntil { !client.isRunning }
        XCTAssertNil(client.pendingConfirmation)
        XCTAssertEqual(client.events.last?.code, "confirmation_cancelled")
        // A later run starts clean: its own confirmation opens as usual.
        client.run(operation: "flash")
        try await waitUntil { client.pendingConfirmation != nil }
        runner.release()
        try await waitUntil { !client.isRunning }
        XCTAssertNotNil(client.pendingConfirmation)
    }

    func testAFailingDiskWarningIsLocalizedAndMakesCancelTheDefault() throws {
        // The helper's English quotes a kernel line; the app shows its own
        // text, and Cancel answers Return because going on cannot help.
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        L10n.apply(language: .german)
        // From the kernel's errors or from files the disk could not read:
        // each its own text, both with Cancel the default.
        for (presentationID, prefersCancel) in [("deploy.disk_failing", true), ("uninstall.disk_failing", true),
                                                ("fsck.disk_failing", true), ("deploy.disk_failing_wipe", true),
                                                ("uninstall.disk_failing_wipe", true), ("fsck.disk_failing_wipe", true),
                                                ("deploy.disk_failing_usb", true), ("uninstall.disk_failing_usb", true),
                                                ("fsck.disk_failing_usb", true),
                                                ("deploy.disk_unreadable", true),
                                                ("uninstall.disk_unreadable", true), ("fsck.disk_unreadable", true),
                                                ("deploy.disk_failing_smart", true),
                                                ("wipe-disk.disk_failing", true), ("wipe-disk.disk_unreadable", true),
                                                ("uninstall.no_reboot", false)] {
            let event = BackendEvent(
                type: "error", operation: "deploy", code: "confirmation_required", message: "English",
                details: .object([
                    "title": .string("English title"), "message": .string("English message?"),
                    "action_title": .string("English action"), "confirmation_id": .string("confirm-1"),
                    "presentation_id": .string(presentationID), "presentation_values": .object([:]),
                ])
            )
            let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))
            XCTAssertEqual(confirmation.prefersCancel, prefersCancel, presentationID)
            XCTAssertEqual(confirmation.message, L10n.string("confirm.\(presentationID).message"))
            XCTAssertEqual(confirmation.actionTitle, L10n.string("confirm.\(presentationID).action"))
            XCTAssertNotEqual(confirmation.title, "English title")
            XCTAssertNotEqual(confirmation.message, "English message?")
        }
        XCTAssertNotEqual(L10n.string("confirm.deploy.disk_unreadable.message"),
                          L10n.string("confirm.deploy.disk_failing.message"))
        // The bad-sector sentence names Wipe Internal Disk by its label.
        XCTAssertTrue(L10n.string("confirm.deploy.disk_failing_wipe.message")
            .contains(L10n.string("maintenance.action.wipe_disk")))
        XCTAssertFalse(L10n.string("confirm.deploy.disk_failing.message")
            .contains(L10n.string("maintenance.action.wipe_disk")))
    }

    func testWipeDiskConfirmationNamesTheDiskAndMakesCancelTheDefault() throws {
        // It deletes everything on the disk, so Cancel answers Return; the
        // message names the disk and what is on it, worded and sized in the
        // app's language from the helper's data.
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        L10n.apply(language: .english)
        func confirmation(
            _ presentationID: String = "wipe-disk.confirm",
            volumes: [JSONValue] = [],
            verdict: String = "apple_hfs",
            formats: [String] = []
        ) throws -> PendingConfirmation {
            let event = BackendEvent(
                type: "error", operation: "wipe-disk", code: "confirmation_required", message: "English",
                details: .object([
                    "title": .string("Wipe Internal Disk?"), "message": .string("English message"),
                    "action_title": .string("Wipe Internal Disk"), "confirmation_id": .string("confirm-1"),
                    "presentation_id": .string(presentationID),
                    "presentation_values": .object([
                        "disk": .string("Disk 2"), "size_mib": .number(3815415), "volumes": .array(volumes),
                        "gpt_verdict": .string(verdict), "formats": .array(formats.map { .string($0) }),
                        "volume_name": .string("4TB"), "device": .string("sd0"), "builtin": .bool(false),
                    ]),
                ])
            )
            return try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))
        }
        let size = DiskSize.decimalSize(3815415)
        let used = DiskSize.decimalSize(73984)
        let wipe = "“Wipe Internal Disk” deletes everything on Disk 2 (\(size)) and formats it for the device, then restarts the "
            + "device. Any backup in progress will be interrupted."
        let withVolumes = try confirmation(volumes: [.object(["name": .string("4TB"), "used_mib": .number(73984)])])
        XCTAssertTrue(withVolumes.prefersCancel)
        XCTAssertEqual(withVolumes.title, "Wipe Internal Disk?")
        XCTAssertEqual(withVolumes.actionTitle, "Wipe Internal Disk")
        XCTAssertEqual(withVolumes.message, wipe + " On it now: 4TB (\(used) used).")

        // No named volume: the partition table in words, never format codes.
        XCTAssertEqual(try confirmation(verdict: "foreign", formats: ["efi", "basic_data", "basic_data"]).message,
                       wipe + " It is formatted as exFAT or NTFS.")
        XCTAssertEqual(try confirmation(verdict: "bogus_map").message,
                       wipe + " AirPort Utility cannot replace its partition table.")
        XCTAssertEqual(try confirmation(verdict: "blank").message, wipe + " It has no partitions.")
        XCTAssertEqual(try confirmation(verdict: "foreign", formats: ["other", "efi"]).message, wipe)
        XCTAssertEqual(try confirmation(verdict: "unreadable").message, wipe)

        // The failing-disk warning follows what the wipe deletes.
        for cause in ["disk_failing", "disk_unreadable"] {
            let failing = try confirmation("wipe-disk.\(cause)", verdict: "blank")
            XCTAssertTrue(failing.prefersCancel)
            XCTAssertEqual(failing.actionTitle, "Wipe Anyway")
            XCTAssertEqual(failing.message,
                           wipe + " It has no partitions.\n\n" + L10n.string("confirm.wipe-disk.\(cause).message"))
            XCTAssertTrue(failing.message.contains("This disk"))
        }

        L10n.apply(language: .french)
        XCTAssertTrue(try confirmation(verdict: "foreign", formats: ["basic_data"]).message
            .hasSuffix(" Il est formaté en exFAT ou NTFS."))
    }

    func testLegacyEventsWithoutRequestIDStillUpdatePolicyAndConfirmation() async throws {
        let runner = OperationKeyedStoreTestRunner(responses: [
            .init("deploy"): [.init(events: [BackendEvent(type: "stage", operation: "deploy", stage: "start")],
                pauseAfterEvents: true)]
        ])
        defer { runner.finishAll() }
        let client = BackendClient(runner: runner)
        let requestID = "legacy-request"
        client.run(operation: "deploy", requestID: requestID)
        try await waitUntil { client.currentStage == "start" }

        await runner.send(BackendEvent(requestId: nil, type: "stage", operation: "deploy", stage: "upload_payload", cancellable: false),
                          to: requestID)
        XCTAssertEqual(client.currentStage, "upload_payload")
        XCTAssertFalse(client.canCancel)
        await runner.send(BackendEvent(requestId: nil, type: "error", operation: "deploy", code: "confirmation_required",
            details: .object(["confirmation_id": .string("legacy-confirm")])), to: requestID)
        XCTAssertEqual(client.pendingConfirmation?.requestID, requestID)
        XCTAssertEqual(client.pendingConfirmation?.params["confirmation_id"], .string("legacy-confirm"))

        runner.finish(.init("deploy"))
        try await waitUntil { !client.isRunning }
        client.cancelPendingConfirmation()
        XCTAssertNil(client.pendingConfirmation)
        XCTAssertEqual(client.events.last?.code, "confirmation_cancelled")
        XCTAssertEqual(client.events.last?.requestId, requestID)
    }

    func testCancelPendingConfirmationClearsPendingStateAndPublishesCancellationEvent() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(
                    type: "error",
                    operation: "deploy",
                    code: "confirmation_required",
                    message: "Confirm deploy.",
                    details: .object(["confirmation_id": .string("confirm-1")])
                )
            ],
            result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)

        client.run(operation: "deploy", params: ["dry_run": .bool(false)])
        try await waitUntil {
            client.pendingConfirmation != nil && !client.isRunning
        }

        client.cancelPendingConfirmation()

        XCTAssertNil(client.pendingConfirmation)
        XCTAssertEqual(client.events.last?.type, "error")
        XCTAssertEqual(client.events.last?.operation, "deploy")
        XCTAssertEqual(client.events.last?.code, "confirmation_cancelled")
        XCTAssertEqual(client.events.last?.message, "Operation cancelled.")
    }

    func testProfileContextInjectsConfigAndPreservesExplicitConfig() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)
        let context = DeviceRuntimeContext(profileID: "device-one", configURL: URL(fileURLWithPath: "/tmp/device-one/.env"))

        client.run(operation: "doctor", params: [:], context: context)

        try await waitUntil { !client.isRunning && runner.calls.count == 1 }
        XCTAssertEqual(runner.calls[0].context, context)
        XCTAssertEqual(runner.calls[0].params["config"], .string("/tmp/device-one/.env"))

        client.run(
            operation: "doctor",
            params: ["config": .string("/tmp/manual.env")],
            context: context
        )

        try await waitUntil { !client.isRunning && runner.calls.count == 2 }
        XCTAssertEqual(runner.calls[1].params["config"], .string("/tmp/manual.env"))
    }

    func testProfileContextSendsTheSavedAirportMAC() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: "")
        )
        let client = BackendClient(runner: runner)
        let withMAC = DeviceRuntimeContext(
            profileID: "device-one", configURL: URL(fileURLWithPath: "/tmp/device-one/.env"), airportMAC: "02:00:00:00:00:01"
        )

        client.run(operation: "doctor", params: [:], context: withMAC)
        try await waitUntil { !client.isRunning && runner.calls.count == 1 }
        XCTAssertEqual(runner.calls[0].params["airport_mac"], .string("02:00:00:00:00:01"))

        client.run(operation: "doctor", params: [:], context: DeviceRuntimeContext(profileID: "device-one", configURL: withMAC.configURL))
        try await waitUntil { !client.isRunning && runner.calls.count == 2 }
        XCTAssertNil(runner.calls[1].params["airport_mac"])
        XCTAssertNil(runner.calls[1].params["lan_router_mac"])

        // The router toward the device the last time an operation reached it.
        let withRouter = DeviceRuntimeContext(profileID: "device-one", configURL: withMAC.configURL,
                                              lanRouterMAC: "84:78:48:9e:04:51")
        client.run(operation: "doctor", params: [:], context: withRouter)
        try await waitUntil { !client.isRunning && runner.calls.count == 3 }
        XCTAssertEqual(runner.calls[2].params["lan_router_mac"], .string("84:78:48:9e:04:51"))
    }

    func testConfirmationReplayPreservesDeviceContext() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(
                    type: "error",
                    operation: "deploy",
                    code: "confirmation_required",
                    message: "Confirm deploy.",
                    details: .object([
                        "confirmation_id": .string("confirm-1")
                    ])
                )
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload())
            ])
        ])
        let client = BackendClient(runner: runner)
        let context = DeviceRuntimeContext(profileID: "device-one", configURL: URL(fileURLWithPath: "/tmp/device-one/.env"))

        client.run(
            operation: "deploy",
            params: OperationCredentialInjector.injectingPassword("pw", into: ["dry_run": .bool(false)]),
            context: context
        )
        try await waitUntil { client.pendingConfirmation != nil && !client.isRunning }
        XCTAssertEqual(client.pendingConfirmation?.context, context)

        client.confirmPending()

        try await waitUntil { !client.isRunning && runner.calls.count == 2 }
        XCTAssertEqual(runner.calls[0].context, context)
        XCTAssertEqual(runner.calls[1].context, context)
        XCTAssertEqual(runner.calls[1].params["confirmation_id"], .string("confirm-1"))
        XCTAssertEqual(runner.calls[1].params["config"], .string("/tmp/device-one/.env"))
        XCTAssertEqual(runner.calls[1].params["credentials"], .object(["password": .string("pw")]))
    }

    func testOperationCoordinatorRejectsSecondOperationWhileActive() async throws {
        let runner = RecordingHelperRunner(
            events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ],
            result: HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: ""),
            delayNanoseconds: 200_000_000
        )
        let client = BackendClient(runner: runner)
        let coordinator = OperationCoordinator(backend: client)
        let context = DeviceRuntimeContext(profileID: "device-one", configURL: URL(fileURLWithPath: "/tmp/device-one/.env"))
        let laneKey = OperationLaneKey.device("device-one")
        let deviceLane = coordinator.lane(for: laneKey)

        guard case .started(let activeOperation) = coordinator.run(
            operation: "doctor",
            context: context,
            activeDeviceID: "device-one",
            laneKey: laneKey
        ) else {
            XCTFail("Expected first operation to start.")
            return
        }
        guard case .rejected(let rejectionMessage) = coordinator.run(
            operation: "deploy",
            context: context,
            activeDeviceID: "device-one",
            laneKey: laneKey
        ) else {
            XCTFail("Expected second operation to be rejected.")
            return
        }
        XCTAssertEqual(activeOperation.operation, "doctor")
        XCTAssertEqual(activeOperation.profileID, "device-one")
        XCTAssertEqual(rejectionMessage, "Another operation is already running.")
        XCTAssertEqual(coordinator.activeOperation(for: laneKey), activeOperation)
        XCTAssertTrue(coordinator.isDeviceBusy("device-one"))

        try await waitUntil { !deviceLane.backend.isRunning }
        XCTAssertNil(coordinator.activeOperation(for: laneKey))
        XCTAssertFalse(coordinator.isDeviceBusy("device-one"))
    }

    private func waitUntil(
        timeoutNanoseconds: UInt64 = 2_000_000_000,
        _ condition: @escaping @MainActor () -> Bool
    ) async throws {
        let start = DispatchTime.now().uptimeNanoseconds
        while !condition() {
            if DispatchTime.now().uptimeNanoseconds - start > timeoutNanoseconds {
                XCTFail("Timed out waiting for BackendClient state change.")
                return
            }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }

    private func waitUntilAsync(
        timeoutNanoseconds: UInt64 = 2_000_000_000,
        _ condition: @escaping () async -> Bool
    ) async throws {
        let start = DispatchTime.now().uptimeNanoseconds
        while !(await condition()) {
            if DispatchTime.now().uptimeNanoseconds - start > timeoutNanoseconds {
                XCTFail("Timed out waiting for async BackendClient state change.")
                return
            }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }
}

private actor CancellationRecorder {
    private var didStart = false
    private var didCancel = false

    var started: Bool {
        didStart
    }

    var cancelled: Bool {
        didCancel
    }

    func markStarted() {
        didStart = true
    }

    func markCancelled() {
        didCancel = true
    }
}

/// Sends a confirmation request, then lingers until cancelled or released,
/// as the helper does while it reports telemetry before exiting.
private final class ConfirmThenLingerRunner: HelperRunning, @unchecked Sendable {
    private let confirmation: BackendEvent
    private let lock = NSLock()
    private var released = false

    init(confirmation: BackendEvent) {
        self.confirmation = confirmation
    }

    func release() {
        lock.lock()
        released = true
        lock.unlock()
    }

    private var isReleased: Bool {
        lock.lock()
        defer { lock.unlock() }
        return released
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        await onEvent(confirmation.withRequestId(requestID))
        while !Task.isCancelled && !isReleased {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        return HelperRunResult(exitCode: Task.isCancelled ? 130 : 1, sawTerminalEvent: true, stderr: "")
    }
}

private final class CancellationObservingRunner: HelperRunning, @unchecked Sendable {
    private let recorder: CancellationRecorder

    init(recorder: CancellationRecorder) {
        self.recorder = recorder
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        await recorder.markStarted()
        while !Task.isCancelled {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        await recorder.markCancelled()
        return HelperRunResult(exitCode: 130, sawTerminalEvent: false, stderr: "")
    }
}

private final class RecordingHelperRunner: HelperRunning, @unchecked Sendable {
    struct Call: Equatable, Sendable {
        let helperPath: String?
        let operation: String
        let params: [String: JSONValue]
        let requestID: String
        let context: DeviceRuntimeContext?
    }

    private let queue = DispatchQueue(label: "TimeCapsuleSMBAppTests.RecordingHelperRunner")
    private let events: [BackendEvent]
    private let result: HelperRunResult
    private let delayNanoseconds: UInt64
    private var storedCalls: [Call] = []

    init(events: [BackendEvent], result: HelperRunResult, delayNanoseconds: UInt64 = 0) {
        self.events = events
        self.result = result
        self.delayNanoseconds = delayNanoseconds
    }

    var calls: [Call] {
        queue.sync { storedCalls }
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        queue.sync {
            storedCalls.append(Call(
                helperPath: helperPath,
                operation: operation,
                params: params,
                requestID: requestID,
                context: context
            ))
        }

        if delayNanoseconds > 0 {
            try? await Task.sleep(nanoseconds: delayNanoseconds)
        }
        if Task.isCancelled {
            await onEvent(BackendEvent.error(
                operation: operation,
                code: "cancelled",
                message: L10n.string("helper.error.cancelled"),
                requestId: requestID
            ))
            return HelperRunResult(exitCode: 130, sawTerminalEvent: true, stderr: "")
        }
        for event in events {
            await onEvent(event.withRequestId(requestID))
        }
        return result
    }
}
