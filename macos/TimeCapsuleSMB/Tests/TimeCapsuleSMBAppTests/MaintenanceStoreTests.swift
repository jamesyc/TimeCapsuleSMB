import Combine
import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class MaintenanceStoreTests: XCTestCase {
    func testStateInventoryIsExplicit() {
        XCTAssertEqual(MaintenanceOperationState.allCases, [
            .idle,
            .loading,
            .listReady,
            .planning,
            .planReady,
            .planStale,
            .awaitingConfirmation,
            .running,
            .succeeded,
            .failed
        ])
        XCTAssertEqual(MaintenanceWorkflow.allCases, [.sshAccess, .bootHook, .activate, .uninstall, .fsck, .wipeDisk])
    }

    func testNoRebootAndNoWaitAreMutuallyExclusiveAndRequestsAreNormalized() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: false, verified: false))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.noReboot = true
        store.noWait = true
        XCTAssertFalse(store.noReboot)
        XCTAssertTrue(store.noWait)

        store.runUninstall(password: "pw")
        try await waitUntilStoreState { store.uninstallState == .succeeded && !store.isRunning }

        XCTAssertEqual(runner.calls[0].params["no_reboot"], .bool(false))
        XCTAssertEqual(runner.calls[0].params["no_wait"], .bool(true))

        store.noReboot = true
        XCTAssertTrue(store.noReboot)
        XCTAssertFalse(store.noWait)
    }

    func testActivationAlreadyActiveResult() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "activate", stage: "probe_runtime", risk: "remote_read", cancellable: true),
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.runActivation(password: "pw2")

        try await waitUntilStoreState { store.activateState == .succeeded && !store.isRunning }
        XCTAssertEqual(store.currentStage?.stage, "probe_runtime")
        XCTAssertEqual(store.activationResult?.alreadyActive, true)
        XCTAssertNil(runner.calls[0].params["dry_run"])
        XCTAssertEqual(runner.calls[0].params["credentials"], .object(["password": .string("pw2")]))
    }

    func testPublishesWhenBackendFinishesAfterActivationResult() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: false))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        let finishPublished = expectation(description: "MaintenanceStore publishes after backend running state clears")
        var didFulfill = false
        var cancellables: Set<AnyCancellable> = []
        store.objectWillChange
            .sink { [weak store] _ in
                Task { @MainActor in
                    guard !didFulfill,
                          store?.activateState == .succeeded,
                          store?.isBusy == false else {
                        return
                    }
                    didFulfill = true
                    finishPublished.fulfill()
                }
            }
            .store(in: &cancellables)

        store.runActivation(password: "pw")

        try await waitUntilStoreState { store.activateState == .succeeded }
        await fulfillment(of: [finishPublished], timeout: 2)
        XCTAssertFalse(store.isBusy)
        _ = cancellables
    }

    func testSameDeviceRejectedActivationDoesNotStartRunning() async throws {
        let runner = PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ], pauseBeforeEvents: true)
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let profile = DeviceProfile.make(
            id: "device-one",
            configuredDevice: try testConfiguredDevice(),
            discoveredDevice: nil,
            applicationSupportURL: URL(fileURLWithPath: "/tmp/timecapsulesmb-tests", isDirectory: true)
        )
        let store = MaintenanceStore(
            coordinator: coordinator,
            laneKey: .deviceWorkflow(profile.id, .maintenance)
        )

        _ = coordinator.run(operation: "doctor", profile: profile)
        try await waitUntilStoreState { runner.calls.count == 1 && coordinator.isDeviceBusy(profile) }
        let result = store.runActivation(password: "pw", profile: profile)

        XCTAssertEqual(result.rejectionMessage, "Another operation is already running.")
        XCTAssertEqual(store.activateState, .failed)
        XCTAssertEqual(store.error(for: .activate)?.code, "operation_already_running")
        XCTAssertEqual(runner.calls.count, 1)
        runner.finishAll()
        try await waitUntilStoreState { !store.isRunning }
    }

    func testRejectedRunStillLeavesTheBootHookCardForItsWorkflow() async throws {
        let runner = PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "flash", ok: true, payload: .object(["ok": .bool(true)]))
            ], pauseBeforeEvents: true)
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let profile = try testNetBSD4Profile()
        let store = MaintenanceStore(
            coordinator: coordinator,
            laneKey: .deviceWorkflow(profile.id, .maintenance)
        )
        store.selectedWorkflow = .bootHook

        // A flash run holds the device while the user starts Activation elsewhere.
        _ = coordinator.run(operation: "flash", profile: profile)
        try await waitUntilStoreState { runner.calls.count == 1 && coordinator.isDeviceBusy(profile) }
        let result = store.runActivation(password: "pw", profile: profile)

        XCTAssertEqual(result.rejectionMessage, "Another operation is already running.")
        XCTAssertEqual(store.selectedWorkflow, .activate)
        XCTAssertEqual(store.error(for: .activate)?.code, "operation_already_running")
        runner.finishAll()
        try await waitUntilStoreState { !coordinator.isDeviceBusy(profile) }
    }

    func testActivationRunsDirectlyAndHandlesConfirmationReplay() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                testConfirmationRequired(operation: "activate", id: "activate-confirm")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "stage", operation: "activate", stage: "run_activation", risk: "remote_write", cancellable: false),
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: false))
            ])
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let store = MaintenanceStore(coordinator: coordinator)

        store.runActivation(password: "pw")
        try await waitUntilStoreState { store.activateState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "activate" }

        coordinator.confirm(try XCTUnwrap(coordinator.readyConfirmation))

        try await waitUntilStoreState { store.activateState == .succeeded && !store.isRunning }
        XCTAssertEqual(store.currentStage?.stage, "run_activation")
        XCTAssertNil(runner.calls[0].params["dry_run"])
        XCTAssertEqual(runner.calls[1].params["confirmation_id"], .string("activate-confirm"))
    }

    func testConfirmationCancellationRestoresMaintenanceWorkflowState() async throws {
        do {
            let runner = StoreTestRunner(responses: [
                .init(events: [
                    testConfirmationRequired(operation: "activate", id: "activate-confirm")
                ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
            ])
            let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
            let store = MaintenanceStore(coordinator: coordinator)

            store.runActivation(password: "pw")
            try await waitUntilStoreState { store.activateState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "activate" }
            coordinator.cancel(try XCTUnwrap(coordinator.readyConfirmation))

            try await waitUntilStoreState { store.activateState == .idle && coordinator.readyConfirmation == nil }
            XCTAssertNil(store.error)
        }

        do {
            let runner = StoreTestRunner(responses: [
                .init(events: [
                    testConfirmationRequired(operation: "uninstall", id: "uninstall-confirm")
                ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
            ])
            let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
            let store = MaintenanceStore(coordinator: coordinator)

            store.runUninstall(password: "pw")
            try await waitUntilStoreState { store.uninstallState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "uninstall" }
            store.noWait = true
            coordinator.cancel(try XCTUnwrap(coordinator.readyConfirmation))

            try await waitUntilStoreState { store.uninstallState == .idle && coordinator.readyConfirmation == nil }
            XCTAssertNil(store.error)
        }

        do {
            let runner = StoreTestRunner(responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [testFsckTargetPayload(name: "Data")]))
                ]),
                .init(events: [
                    BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckPlanPayload())
                ]),
                .init(events: [
                    testConfirmationRequired(operation: "fsck", id: "fsck-confirm")
                ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
            ])
            let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
            let store = MaintenanceStore(coordinator: coordinator)

            store.refreshFsckTargets(password: "pw")
            try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
            store.planFsck(password: "pw")
            try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
            store.runFsck(password: "pw")
            try await waitUntilStoreState { store.fsckState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "fsck" }
            store.noWait = true
            coordinator.cancel(try XCTUnwrap(coordinator.readyConfirmation))

            try await waitUntilStoreState { store.fsckState == .planStale && coordinator.readyConfirmation == nil }
            XCTAssertNil(store.error)
        }
    }

    func testActivationBackendErrorAndMalformedPayloadFail() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(
                    type: "error",
                    operation: "activate",
                    code: "unsupported_device",
                    message: "NetBSD 4 activation is not available.",
                    recovery: recoveryValue(title: "Activation unavailable", actions: ["Use deploy instead."], suggestedOperation: "deploy")
                )
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.runActivation(password: "")
        try await waitUntilStoreState { store.activateState == .failed && !store.isRunning }
        XCTAssertEqual(store.error?.code, "unsupported_device")
        XCTAssertEqual(store.error?.recovery?.title, "Activation unavailable")

        store.runActivation(password: "")
        try await waitUntilStoreState { store.activateState == .failed && store.error?.code == "contract_decode_failed" && !store.isRunning }
    }

    func testUninstallDirectRunAndBackendError() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: false, verified: false))
            ]),
            .init(events: [
                BackendEvent(
                    type: "error",
                    operation: "uninstall",
                    code: "remote_error",
                    message: "uninstall failed",
                    recovery: recoveryValue(title: "Uninstall failed", actions: ["Retry."], suggestedOperation: "uninstall")
                )
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        store.mountWait = "15"
        store.noWait = true

        store.runUninstall(password: "pw")
        try await waitUntilStoreState { store.uninstallState == .succeeded && !store.isRunning }
        XCTAssertEqual(store.uninstallResult?.waited, false)
        XCTAssertEqual(store.uninstallResult?.verified, false)
        XCTAssertNil(runner.calls[0].params["dry_run"])
        XCTAssertEqual(runner.calls[0].params["mount_wait"], .number(15))
        XCTAssertEqual(runner.calls[0].params["no_wait"], .bool(true))

        store.runUninstall(password: "pw")
        try await waitUntilStoreState { store.uninstallState == .failed }
        XCTAssertEqual(store.error?.code, "remote_error")
        XCTAssertEqual(store.error?.recovery?.title, "Uninstall failed")
        XCTAssertNil(runner.calls[1].params["dry_run"])
    }

    func testUninstallInvalidMountWaitAndMalformedResultFail() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        store.mountWait = "bad"

        store.runUninstall(password: "")

        XCTAssertEqual(store.uninstallState, .failed)
        XCTAssertEqual(store.error?.code, "mount_wait_invalid")
        XCTAssertEqual(runner.calls, [])

        store.mountWait = "30"
        store.runUninstall(password: "")

        try await waitUntilStoreState { store.uninstallState == .failed && store.error?.code == "contract_decode_failed" && !store.isRunning }
    }

    func testUninstallConfirmationReplayCompletes() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                testConfirmationRequired(operation: "uninstall", id: "uninstall-confirm")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "stage", operation: "uninstall", stage: "remove_payload", risk: "remote_write", cancellable: false),
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: true, verified: true))
            ])
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let store = MaintenanceStore(coordinator: coordinator)

        store.runUninstall(password: "pw")
        try await waitUntilStoreState { store.uninstallState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "uninstall" }

        coordinator.confirm(try XCTUnwrap(coordinator.readyConfirmation))

        try await waitUntilStoreState { store.uninstallState == .succeeded && !store.isRunning }
        XCTAssertEqual(store.currentStage?.stage, "remove_payload")
        XCTAssertEqual(store.uninstallResult?.verified, true)
        XCTAssertNil(runner.calls[0].params["dry_run"])
        XCTAssertEqual(runner.calls[1].params["confirmation_id"], .string("uninstall-confirm"))
    }

    func testFsckListPlanStaleAndRunConfirmation() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [testFsckTargetPayload(name: "Data")]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckPlanPayload())
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckPlanPayload())
            ]),
            .init(events: [
                testConfirmationRequired(operation: "fsck", id: "fsck-confirm")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckResultPayload(returncode: 0))
            ])
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let store = MaintenanceStore(coordinator: coordinator)

        store.refreshFsckTargets(password: "pw")

        try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
        XCTAssertEqual(store.fsckTargets.count, 1)
        XCTAssertEqual(store.selectedFsckTarget?.name, "Data")
        XCTAssertEqual(runner.calls[0].params["list_volumes"], .bool(true))

        store.planFsck(password: "pw")
        try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
        XCTAssertEqual(store.fsckPlan?.device, "/dev/dk2")
        XCTAssertEqual(runner.calls[1].params["dry_run"], .bool(true))
        XCTAssertEqual(runner.calls[1].params["volume"], .string("/dev/dk2"))

        store.noWait = true
        XCTAssertEqual(store.fsckState, .planStale)
        store.planFsck(password: "pw")
        try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
        store.runFsck(password: "pw")
        try await waitUntilStoreState { store.fsckState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "fsck" }

        coordinator.confirm(try XCTUnwrap(coordinator.readyConfirmation))

        try await waitUntilStoreState { store.fsckState == .succeeded }
        XCTAssertEqual(store.fsckResult?.returncode, 0)
        XCTAssertEqual(runner.calls[4].params["confirmation_id"], .string("fsck-confirm"))
    }

    func testDiskRepairShowsAVolumeThatDidNotMountAsNotMounted() async throws {
        let unmounted = testFsckTargetPayload(name: "Data", mounted: false)
        let mounted = testFsckTargetPayload(name: "Backups", device: "/dev/dk5", mountpoint: "/Volumes/dk5", builtin: false)
        let store = MaintenanceStore(backend: BackendClient(runner: StoreTestRunner(responses: [
            .init(events: [BackendEvent(type: "result", operation: "fsck", ok: true,
                                        payload: testFsckListPayload(targets: [unmounted, mounted]))]),
            .init(events: [BackendEvent(type: "result", operation: "fsck", ok: true,
                                        payload: testFsckPlanPayload(target: unmounted))]),
        ])))

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
        XCTAssertEqual(store.fsckTargets.map(\.place), ["Not mounted", "/Volumes/dk5"])

        // The plan names the same volume, with the path it would mount at.
        store.selectedFsckTargetID = store.fsckTargets[0].id
        store.planFsck(password: "")
        try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
        XCTAssertEqual(store.fsckPlan?.mountpoint, "/Volumes/dk2")
        let plan = MaintenanceDashboardPresentation(store: store, profile: try testNetBSD4Profile())
            .detail.plan
        XCTAssertEqual(plan?.rows.first { $0.label == "Mountpoint" }?.value, "Not mounted")
    }

    func testDiskRepairLeavesTheChoiceToTheUserWhenTheInternalDiskIsOut() async throws {
        let usb = testFsckTargetPayload(name: "Backups", builtin: false)
        // One that did not mount is out, and the one to repair.
        let builtIn = testFsckTargetPayload(name: "Data", mounted: false)
        func list(_ target: JSONValue, out: String?) -> StoreTestRunner.Response {
            guard case .object(var payload) = testFsckListPayload(targets: [target]) else { fatalError("not an object") }
            payload["internal_disk_out"] = out.map(JSONValue.string) ?? .null
            return .init(events: [BackendEvent(type: "result", operation: "fsck", ok: true, payload: .object(payload))])
        }
        let store = MaintenanceStore(backend: BackendClient(runner: StoreTestRunner(responses: [
            list(usb, out: "format"), list(usb, out: nil), list(builtIn, out: "restart")
        ])))

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
        XCTAssertEqual(store.fsckInternalDiskOut, "format")
        XCTAssertNil(store.selectedFsckTarget)
        // Choosing the USB volume is still possible.
        store.selectedFsckTargetID = store.fsckTargets[0].id
        XCTAssertEqual(store.selectedFsckTarget?.name, "Backups")

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { !store.isRunning && store.fsckState == .listReady }
        XCTAssertNil(store.fsckInternalDiskOut)
        XCTAssertEqual(store.selectedFsckTarget?.name, "Backups")

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { !store.isRunning && store.fsckInternalDiskOut == "restart" }
        XCTAssertEqual(store.selectedFsckTarget?.name, "Data")
    }

    func testFsckEmptyListPlanValidationAndFalseResult() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: []))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [testFsckTargetPayload(name: "Data")]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckPlanPayload())
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: false, payload: testFsckFailedResultPayload(returncode: 8))
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
        XCTAssertEqual(store.fsckTargets, [])

        store.planFsck(password: "")
        XCTAssertEqual(store.fsckState, .failed)
        XCTAssertEqual(store.error?.code, "fsck_target_required")

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .listReady && store.fsckTargets.count == 1 && !store.isRunning }
        store.planFsck(password: "")
        try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
        store.runFsck(password: "")
        try await waitUntilStoreState { store.fsckState == .failed && !store.isBusy }
        XCTAssertEqual(store.error?.code, "operation_failed")
        // The failed repair keeps its device fields; it must not read as completed.
        XCTAssertEqual(store.error?.message, "fsck_hfs exited with status 8; the disk may still need repair.")
        XCTAssertNil(store.fsckResult)
    }

    func testFsckFallbackVolumeParamTargetChangeBackendErrorAndMalformedPayloads() async throws {
        let targetWithoutName = testFsckTargetPayload(name: nil, device: "/dev/dk3", mountpoint: "/Volumes/External")
        let runner = PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [
                    targetWithoutName,
                    testFsckTargetPayload(name: "Data")
                ]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckPlanPayload(target: targetWithoutName, device: "/dev/dk3", mountpoint: "/Volumes/External"))
            ]),
            .init(events: [
                BackendEvent(
                    type: "error",
                    operation: "fsck",
                    code: "validation_failed",
                    message: "No HFS volume selected.",
                    recovery: recoveryValue(title: "Select a volume", actions: ["List volumes again."], suggestedOperation: "fsck")
                )
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""), pauseAfterEvents: true),
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])
        defer { runner.finishAll() }
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .listReady && !store.isRunning }
        XCTAssertNil(store.selectedFsckTargetID)
        store.selectedFsckTargetID = store.fsckTargets[0].id

        store.planFsck(password: "")
        try await waitUntilStoreState { store.fsckState == .planReady && !store.isRunning }
        XCTAssertEqual(runner.calls[1].params["volume"], .string("/dev/dk3"))

        store.selectedFsckTargetID = store.fsckTargets[1].id
        XCTAssertEqual(store.fsckState, .planStale)
        store.runFsck(password: "")
        XCTAssertEqual(store.error?.code, "fsck_plan_stale")

        store.planFsck(password: "")
        try await waitUntilStoreState { store.error?.code == "validation_failed" }
        XCTAssertTrue(store.isBusy)
        runner.finishAll()
        try await waitUntilStoreState { store.fsckState == .failed && !store.isBusy }
        XCTAssertEqual(store.error?.code, "validation_failed")
        XCTAssertEqual(store.error?.recovery?.title, "Select a volume")

        store.refreshFsckTargets(password: "")
        try await waitUntilStoreState { store.fsckState == .failed && store.error?.code == "contract_decode_failed" }
    }

    func testCoordinatorMaintenanceWorkflowsUseSeparateLanes() async throws {
        // Whatever key the store gets, each workflow runs on a lane of its own:
        // a device's own lanes for a device key, the app's otherwise.
        let cases: [(laneKey: OperationLaneKey, activate: OperationLaneKey, uninstall: OperationLaneKey)] = [
            (.deviceWorkflow("device-one", .maintenance), .deviceWorkflow("device-one", .activate), .deviceWorkflow("device-one", .uninstall)),
            (.device("device-one"), .deviceWorkflow("device-one", .activate), .deviceWorkflow("device-one", .uninstall)),
            (.candidateHost("10.0.0.2"), .appWorkflow(.activate), .appWorkflow(.uninstall)),
        ]
        for (laneKey, activateLane, uninstallLane) in cases {
            let runner = StoreTestRunner(responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true))
                ]),
                .init(events: [
                    BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: true, verified: true))
                ])
            ])
            let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
            let store = MaintenanceStore(coordinator: coordinator, laneKey: laneKey)

            store.runActivation(password: "pw")
            try await waitUntilStoreState { store.activateState == .succeeded && !store.isRunning }
            store.runUninstall(password: "pw")
            try await waitUntilStoreState { store.uninstallState == .succeeded && !store.isRunning }

            XCTAssertEqual(coordinator.lane(for: activateLane).backend.events.map(\.operation), ["activate"], "\(laneKey)")
            XCTAssertEqual(coordinator.lane(for: uninstallLane).backend.events.map(\.operation), ["uninstall"], "\(laneKey)")
            XCTAssertTrue(coordinator.lane(for: laneKey).backend.events.isEmpty, "\(laneKey)")
            XCTAssertEqual(store.timelineEvents(for: .activate).last?.operation, "activate")
            XCTAssertEqual(store.timelineEvents(for: .uninstall).last?.operation, "uninstall")
        }
    }

    func testMaintenanceWorkflowErrorsDoNotBleedBetweenPages() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(
                    type: "error",
                    operation: "activate",
                    code: "remote_error",
                    message: "activation failed"
                )
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: true, verified: true))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))

        store.runActivation(password: "pw")
        try await waitUntilStoreState { store.activateState == .failed && !store.isRunning }
        store.runUninstall(password: "pw")
        try await waitUntilStoreState { store.uninstallState == .succeeded && !store.isRunning }

        XCTAssertEqual(store.error(for: .activate)?.code, "remote_error")
        XCTAssertNil(store.error(for: .uninstall))
    }

    private func wipeDiskResultPayload(offerInstall: Bool, diskLabel: String? = "Disk 1") -> JSONValue {
        .object([
            "schema_version": .number(1),
            "disk": .string("sd0"),
            "disk_label": diskLabel.map { .string($0) } ?? .null,
            "volume_name": .string("Data"),
            "new_volume_uuid": .string("0b000000-0000-0000-0000-000000000003"),
            "offer_install": .bool(offerInstall),
            "reboot_requested": .bool(true),
            "waited": .bool(true),
            "verified": .bool(true),
            "summary": .string("The disk was wiped and formatted."),
            "summary_key": .string("wipe_disk_completed"),
            "summary_args": .array([]),
        ])
    }

    func testWipeInternalDiskRunsOnlyAfterConfirmationAndOffersInstall() async throws {
        // One action: nothing to find or choose, since the helper finds the
        // internal disk itself.
        let runner = StoreTestRunner(responses: [
            .init(events: [
                testConfirmationRequired(operation: "wipe-disk", id: "wipe-confirm")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "stage", operation: "wipe-disk", stage: "wipe_disk", risk: "destructive", cancellable: false),
                BackendEvent(type: "result", operation: "wipe-disk", ok: true, payload: wipeDiskResultPayload(offerInstall: true))
            ])
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let store = MaintenanceStore(coordinator: coordinator)
        var detail = MaintenanceWorkflowDetailPresentation(store: store, workflow: .wipeDisk)
        XCTAssertEqual(detail.actionRows, [[.runWipeDisk]])
        XCTAssertTrue(detail.isEnabled(.runWipeDisk))

        store.runWipeDisk(password: "pw")
        try await waitUntilStoreState {
            store.wipeDiskState == .awaitingConfirmation && coordinator.readyConfirmation?.operation == "wipe-disk"
        }
        // Nothing to name and no Plan step: no disk and no dry-run flag.
        XCTAssertNil(runner.calls[0].params["disk"])
        XCTAssertNil(runner.calls[0].params["dry_run"])

        coordinator.confirm(try XCTUnwrap(coordinator.readyConfirmation))
        try await waitUntilStoreState { store.wipeDiskState == .succeeded && !store.isRunning }
        XCTAssertEqual(runner.calls[1].params["confirmation_id"], .string("wipe-confirm"))
        XCTAssertEqual(store.wipeDiskResult?.volumeName, "Data")

        // The Samba files were on the wiped disk: Install comes next.
        detail = MaintenanceWorkflowDetailPresentation(store: store, workflow: .wipeDisk)
        XCTAssertEqual(detail.actionRows, [[.runWipeDisk, .installSMB]])
        XCTAssertTrue(detail.isEnabled(.installSMB))
        XCTAssertTrue(detail.completion?.rows.contains { $0.value == L10n.string("maintenance.wipe_disk.install_next") } == true)
        // The disk by Apple's name ("Device" is the Time Capsule), and the
        // button by the one spelling the row beside it uses.
        XCTAssertEqual(detail.completion?.rows.first?.label, L10n.string("maintenance.result.disk"))
        XCTAssertEqual(detail.completion?.rows.first?.value, "Disk 1")
        XCTAssertEqual(MaintenanceUserAction.installSMB.title, L10n.string("dashboard.action.install_update_smb"))
    }

    func testWipeResultWithoutALabelNamesTheDiskByItsDevice() async throws {
        // MaSt does not always report Apple's name for the disk.
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "wipe-disk", ok: true,
                             payload: wipeDiskResultPayload(offerInstall: false, diskLabel: nil))
            ])
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        store.runWipeDisk(password: "pw")
        try await waitUntilStoreState { store.wipeDiskState == .succeeded && !store.isRunning }
        let rows = MaintenanceWorkflowDetailPresentation(store: store, workflow: .wipeDisk).completion?.rows
        XCTAssertEqual(rows?.first?.label, L10n.string("maintenance.result.disk"))
        XCTAssertEqual(rows?.first?.value, "sd0")
    }

    func testWipeInternalDiskRefusalIsAnErrorWithItsCode() async throws {
        // A disk that cannot be wiped (another disk with Apple's labels, the
        // wrong size, a lost disk) comes back as the helper's error.
        let runner = StoreTestRunner(responses: [
            .init(events: [
                BackendEvent.error(operation: "wipe-disk", code: "wipe_disk_other_disk", message: "Disconnect the other disk.")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        store.runWipeDisk(password: "pw")
        try await waitUntilStoreState { store.wipeDiskState == .failed && !store.isBusy }
        XCTAssertEqual(store.error(for: .wipeDisk)?.code, "wipe_disk_other_disk")
        XCTAssertTrue(MaintenanceWorkflowDetailPresentation(store: store, workflow: .wipeDisk).isEnabled(.runWipeDisk))
    }

    func testASecondStartLeavesTheRunningJobAlone() async throws {
        let cases: [(workflow: MaintenanceWorkflow, result: BackendEvent, finalState: MaintenanceOperationState,
                     start: (MaintenanceStore) -> OperationStartResult)] = [
            (.activate, BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true)),
             .succeeded, { $0.runActivation(password: "pw") }),
            (.uninstall, BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: true, verified: true)),
             .succeeded, { $0.runUninstall(password: "pw") }),
            (.fsck, BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [testFsckTargetPayload(name: "Data")])),
             .listReady, { $0.refreshFsckTargets(password: "pw") }),
            (.wipeDisk, BackendEvent(type: "result", operation: "wipe-disk", ok: true, payload: wipeDiskResultPayload(offerInstall: false)),
             .succeeded, { $0.runWipeDisk(password: "pw") }),
            (.sshAccess, BackendEvent(type: "result", operation: "set-ssh", ok: true, payload: testSSHAccessPayload()),
             .succeeded, { $0.checkSSHAccess() }),
        ]
        for (workflow, result, finalState, start) in cases {
            let runner = PausingStoreTestRunner(responses: [.init(events: [result], pauseBeforeEvents: true)])
            defer { runner.finishAll() }
            let store = MaintenanceStore(backend: BackendClient(runner: runner))
            XCTAssertNotNil(start(store).operation, "\(workflow)")
            try await waitUntilStoreState { runner.calls.count == 1 }
            let running = store.state(for: workflow)

            XCTAssertEqual(start(store).rejectionMessage, WorkflowLocalError.operationAlreadyRunning.message, "\(workflow)")
            XCTAssertEqual(store.state(for: workflow), running, "\(workflow)")
            XCTAssertNil(store.error(for: workflow), "\(workflow)")

            // The store still follows its own job to the end.
            runner.finishAll()
            try await waitUntilStoreState { store.state(for: workflow) == .operation(finalState) && !store.isRunning }
            XCTAssertNil(store.error(for: workflow), "\(workflow)")
            XCTAssertEqual(runner.calls.count, 1, "\(workflow)")
        }
    }

    func testAConfirmationTheAppCannotReadFailsEveryWorkflow() async throws {
        // No confirmation_id: nothing to confirm. Each store shows the
        // contract error rather than waiting for a dialog that never opens.
        let cases: [(MaintenanceWorkflow, String, (MaintenanceStore) -> OperationStartResult)] = [
            (.activate, "activate", { $0.runActivation(password: "pw") }),
            (.uninstall, "uninstall", { $0.runUninstall(password: "pw") }),
            (.wipeDisk, "wipe-disk", { $0.runWipeDisk(password: "pw") }),
            (.sshAccess, "set-ssh", { $0.checkSSHAccess() }),
            (.fsck, "fsck", { $0.refreshFsckTargets(password: "pw") }),
        ]
        for (workflow, operation, start) in cases {
            let runner = StoreTestRunner(responses: [.init(events: [
                BackendEvent(type: "error", operation: operation, code: "confirmation_required", message: "Confirm?")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))])
            let store = MaintenanceStore(backend: BackendClient(runner: runner))
            XCTAssertNotNil(start(store).operation, "\(workflow)")
            try await waitUntilStoreState { store.error(for: workflow) != nil && !store.isRunning }
            XCTAssertEqual(store.error(for: workflow)?.code, "contract_decode_failed", "\(workflow)")
            XCTAssertNotEqual(store.state(for: workflow), .operation(.awaitingConfirmation), "\(workflow)")
        }
    }

    func testAResultTheStoreCannotReadEndsTheRunTheDashboardReadsAsFailed() async throws {
        // ok true, but nothing the store can decode: the run took it as a
        // success before the store read it, and ends failed as the store does.
        let cases: [(MaintenanceWorkflow, String, (MaintenanceStore) -> OperationStartResult, (MaintenanceStore) -> WorkflowRun)] = [
            (.uninstall, "uninstall", { $0.runUninstall(password: "pw") }, { $0.uninstallStore.run }),
            (.wipeDisk, "wipe-disk", { $0.runWipeDisk(password: "pw") }, { $0.wipeDiskStore.run }),
        ]
        for (workflow, operation, start, run) in cases {
            let runner = StoreTestRunner(responses: [.init(events: [
                BackendEvent(type: "result", operation: operation, ok: true, payload: .string("unreadable"))
            ])])
            let store = MaintenanceStore(backend: BackendClient(runner: runner))
            let started = try XCTUnwrap(start(store).operation, "\(workflow)")
            try await waitUntilStoreState { store.error(for: workflow) != nil && !store.isRunning }
            XCTAssertEqual(store.error(for: workflow)?.code, "contract_decode_failed", "\(workflow)")
            XCTAssertEqual(store.state(for: workflow), .operation(.failed), "\(workflow)")
            XCTAssertEqual(run(store).phase, .finished(started, .failed), "\(workflow)")
        }
    }

    func testAStartRefusedWhileTheHelperFinishesKeepsTheResult() async throws {
        // The outcome is in, but the helper still runs (it sends telemetry
        // after it): the lane is busy with the workflow's own finished job,
        // and its error and recovery stay on screen.
        let failure = { (operation: String) in
            BackendEvent(type: "error", operation: operation, code: "remote_error", message: "\(operation) failed")
        }
        let cases: [(MaintenanceWorkflow, String, (MaintenanceStore) -> OperationStartResult)] = [
            (.uninstall, "uninstall", { $0.runUninstall(password: "pw") }),
            (.sshAccess, "set-ssh", { $0.checkSSHAccess() }),
        ]
        for (workflow, operation, start) in cases {
            let runner = PausingStoreTestRunner(responses: [.init(events: [failure(operation)], pauseAfterEvents: true)])
            defer { runner.finishAll() }
            let store = MaintenanceStore(backend: BackendClient(runner: runner))
            XCTAssertNotNil(start(store).operation, "\(workflow)")
            try await waitUntilStoreState { store.error(for: workflow)?.code == "remote_error" && store.isRunning }

            XCTAssertEqual(start(store).rejectionMessage, WorkflowLocalError.operationAlreadyRunning.message, "\(workflow)")
            XCTAssertEqual(store.error(for: workflow)?.code, "remote_error", "\(workflow)")
        }
    }

    func testAnIdleWorkflowSaysWhyItDidNotStartWhileAnotherRuns() async throws {
        let runner = PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: true))
            ], pauseBeforeEvents: true)
        ])
        defer { runner.finishAll() }
        let store = MaintenanceStore(backend: BackendClient(runner: runner))
        store.runActivation(password: "pw")
        try await waitUntilStoreState { runner.calls.count == 1 }

        XCTAssertEqual(store.runUninstall(password: "pw").rejectionMessage, WorkflowLocalError.operationAlreadyRunning.message)
        XCTAssertEqual(store.uninstallState, .failed)
        XCTAssertEqual(store.error(for: .uninstall)?.code, WorkflowLocalError.operationAlreadyRunning.code)
        XCTAssertNil(store.error(for: .activate))

        runner.finishAll()
        try await waitUntilStoreState { store.activateState == .succeeded && !store.isRunning }
    }

    func testWipeDiskIsRejectedWhileAnotherOperationRunsOnTheDevice() async throws {
        let runner = PausingStoreTestRunner(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: .object(["ok": .bool(true)]))
            ], pauseBeforeEvents: true)
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let profile = DeviceProfile.make(
            id: "device-one",
            configuredDevice: try testConfiguredDevice(),
            discoveredDevice: nil,
            applicationSupportURL: URL(fileURLWithPath: "/tmp/timecapsulesmb-tests", isDirectory: true)
        )
        let store = MaintenanceStore(coordinator: coordinator, laneKey: .deviceWorkflow(profile.id, .maintenance))

        _ = coordinator.run(operation: "deploy", profile: profile)
        try await waitUntilStoreState { runner.calls.count == 1 && coordinator.isDeviceBusy(profile) }
        let result = store.runWipeDisk(password: "pw", profile: profile)

        XCTAssertEqual(result.rejectionMessage, "Another operation is already running.")
        XCTAssertEqual(store.wipeDiskState, .failed)
        XCTAssertEqual(runner.calls.map(\.operation), ["deploy"])
        runner.finishAll()
        try await waitUntilStoreState { !store.isRunning }
    }

    func testWipeDiskWithoutInstallNextAndCancelledConfirmation() async throws {
        let runner = StoreTestRunner(responses: [
            .init(events: [
                testConfirmationRequired(operation: "wipe-disk", id: "wipe-confirm")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")),
            .init(events: [
                BackendEvent(type: "result", operation: "wipe-disk", ok: true, payload: wipeDiskResultPayload(offerInstall: false))
            ])
        ])
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let store = MaintenanceStore(coordinator: coordinator)
        store.runWipeDisk(password: "pw")
        try await waitUntilStoreState { store.wipeDiskState == .awaitingConfirmation && coordinator.readyConfirmation != nil }
        coordinator.cancel(try XCTUnwrap(coordinator.readyConfirmation))
        try await waitUntilStoreState { store.wipeDiskState == .idle && !store.isRunning }
        XCTAssertNil(store.error(for: .wipeDisk))

        store.runWipeDisk(password: "pw")
        try await waitUntilStoreState { store.wipeDiskState == .succeeded && !store.isRunning }
        let detail = MaintenanceWorkflowDetailPresentation(store: store, workflow: .wipeDisk)
        // Samba lives on another disk: no Install button.
        XCTAssertEqual(detail.actionRows, [[.runWipeDisk]])
    }

}
