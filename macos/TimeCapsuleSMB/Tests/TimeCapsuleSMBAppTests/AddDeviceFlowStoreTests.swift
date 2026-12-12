import Combine
import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class AddDeviceFlowStoreTests: XCTestCase {
    func testStateInventoryIsExplicit() {
        XCTAssertEqual(AddDeviceFlowState.allCases, [
            .idle,
            .discovering,
            .discoveryEmpty,
            .discoveryReady,
            .manualEntry,
            .passwordEntry,
            .checkingLocalNetwork,
            .configuring,
            .awaitingConfirmation,
            .savingProfile,
            .authFailed,
            .unsupported,
            .failed
        ])
    }

    func testEntryModeInventoryIsExplicit() {
        XCTAssertEqual(AddDeviceEntryMode.allCases, [.discover, .manual])
    }

    func testInvalidDiscoverTimeoutFailsWithoutRunningHelper() async throws {
        let fixture = try await makeStore(responses: [])
        fixture.store.bonjourTimeout = "bad"

        fixture.store.runDiscover()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.code, "validation_failed")
        XCTAssertEqual(fixture.runner.calls, [])
    }

    func testDiscoverEmptyReadyAndFailureStates() async throws {
        let empty = try await makeStore(responses: [
            testDiscoverResponse([])
        ])
        empty.store.runDiscover()
        try await waitUntilStoreState { empty.store.state == .discoveryEmpty }
        XCTAssertEqual(empty.store.devices, [])

        let ready = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: [
                    testDeviceRecord(name: "A", hostname: "a.local.", ipv4: ["10.0.0.2"], fullname: "A._airport._tcp.local."),
                    testDeviceRecord(name: "B", hostname: "b.local.", ipv4: ["10.0.0.3"], fullname: "B._airport._tcp.local.")
                ]))
            ])
        ])
        ready.store.runDiscover()
        try await waitUntilStoreState { ready.store.state == .discoveryReady }
        XCTAssertEqual(ready.store.devices.count, 2)
        XCTAssertNil(ready.store.selectedDeviceID)

        let failed = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "error", operation: "discover", code: "bonjour_failed", message: "mDNS failed")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        failed.store.runDiscover()
        try await waitUntilStoreState { failed.store.state == .failed }
        XCTAssertEqual(failed.store.error?.code, "bonjour_failed")
    }

    func testDiscoverUsesBackendDeviceContractInsteadOfRawBonjourRecords() async throws {
        let records = [
            testDeviceRecord(
                name: "Office Capsule",
                hostname: "office.local.",
                ipv4: ["169.254.44.9", "10.0.0.2"],
                fullname: "Office Capsule._airport._tcp.local."
            ),
            testDeviceRecord(
                name: "Office Capsule",
                hostname: "office.local.",
                ipv4: ["10.0.0.2"],
                fullname: "Office Capsule._smb._tcp.local.",
                serviceType: "_smb._tcp.local.",
                services: ["_smb._tcp.local."]
            ),
            testDeviceRecord(
                name: "Office Capsule",
                hostname: "office.local.",
                ipv4: ["10.0.0.2"],
                fullname: "Office Capsule._adisk._tcp.local.",
                serviceType: "_adisk._tcp.local.",
                services: ["_adisk._tcp.local."]
            ),
            testDeviceRecord(
                name: "Lab Capsule",
                hostname: "lab.local.",
                ipv4: ["10.0.0.3"],
                fullname: "Lab Capsule._airport._tcp.local."
            ),
            testDeviceRecord(
                name: "Lab Capsule",
                hostname: "lab.local.",
                ipv4: ["10.0.0.3"],
                fullname: "Lab Capsule._smb._tcp.local.",
                serviceType: "_smb._tcp.local.",
                services: ["_smb._tcp.local."]
            ),
            testDeviceRecord(
                name: "Printer",
                hostname: "printer.local.",
                ipv4: ["10.0.0.20"],
                syap: "",
                model: "",
                fullname: "Printer._ipp._tcp.local.",
                serviceType: "_ipp._tcp.local.",
                services: ["_ipp._tcp.local."]
            )
        ]
        let devices = [
            testDiscoveredDevice(
                id: "bonjour:lab-capsule._airport._tcp.local",
                name: "Lab Capsule",
                host: "10.0.0.3",
                hostname: "lab.local.",
                fullname: "Lab Capsule._airport._tcp.local.",
                selectedRecord: records[3]
            ),
            testDiscoveredDevice(
                id: "bonjour:office-capsule._airport._tcp.local",
                name: "Office Capsule",
                host: "10.0.0.2",
                hostname: "office.local.",
                addresses: ["169.254.44.9", "10.0.0.2"],
                ipv4: ["169.254.44.9", "10.0.0.2"],
                fullname: "Office Capsule._airport._tcp.local.",
                selectedRecord: records[0]
            )
        ]
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: records, devices: devices))
            ])
        ])

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertEqual(fixture.store.devices.map(\.name), ["Lab Capsule", "Office Capsule"])
        XCTAssertEqual(fixture.store.devices.map(\.host), ["10.0.0.3", "10.0.0.2"])
        XCTAssertEqual(fixture.store.devices[1].addresses, ["169.254.44.9", "10.0.0.2"])
    }

    func testDiscoverPreservesDualStackAddressesAndUsesRegularIPv4SetupTarget() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office.local.",
            ipv4: ["169.254.44.9", "10.0.0.2"],
            ipv6: ["fd00::2"],
            fullname: "Office Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record])
        ])

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let device = try XCTUnwrap(fixture.store.devices.first)
        XCTAssertEqual(device.addresses, ["169.254.44.9", "10.0.0.2", "fd00::2"])
        XCTAssertEqual(device.connectionTarget, "10.0.0.2")
        XCTAssertEqual(device.addressSummary, "IPv4 10.0.0.2  IPv6 fd00::2")
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
    }

    func testIPv6OnlyDiscoveryConfiguresAndSavesNetworkIdentity() async throws {
        let record = testDeviceRecord(
            name: "IPv6 Capsule",
            hostname: "ipv6-capsule.local.",
            ipv4: [],
            ipv6: ["fd00::2"],
            fullname: "IPv6 Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record]),
            testConfigureResponse(host: "root@fd00::2")
        ])

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let device = try XCTUnwrap(fixture.store.devices.first)
        XCTAssertEqual(device.connectionTarget, "fd00::2")
        XCTAssertEqual(fixture.store.hostFieldText, "fd00::2")

        fixture.store.select(device)
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        let profile = try XCTUnwrap(fixture.store.savedProfile)
        XCTAssertEqual(profile.connectionTarget, "fd00::2")
        XCTAssertEqual(profile.addresses, ["fd00::2"])
        XCTAssertEqual(profile.addressSummary, "IPv6 fd00::2")
        XCTAssertNotNil(fixture.runner.calls[1].params["selected_record"])
        XCTAssertNil(fixture.runner.calls[1].params["host"])
    }

    func testMalformedDiscoverPayloadFailsContract() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .failed }
        XCTAssertEqual(fixture.store.error?.code, "contract_decode_failed")
        XCTAssertEqual(fixture.store.devices, [])
    }

    func testDiscoveredDeviceModelTextUsesFullModelIdentifier() throws {
        let payload = try testDiscoveredDevice(
            syap: "116",
            model: "TimeCapsule6,116"
        ).decode(DiscoveredDevicePayload.self)

        let device = DiscoveredDevice(payload: payload, index: 0)

        XCTAssertEqual(device.model, "TimeCapsule6,116")
        XCTAssertEqual(device.discoveryModelText, "TimeCapsule6,116")
    }

    func testDiscoveredDeviceModelTextCanUseSelectedRecordModel() throws {
        let selectedRecord = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office-capsule.local.",
            ipv4: ["10.0.0.2"],
            syap: "116",
            model: "TimeCapsule6,116"
        )
        let payload = try testDiscoveredDevice(
            syap: "116",
            model: nil,
            selectedRecord: selectedRecord
        ).decode(DiscoveredDevicePayload.self)

        let device = DiscoveredDevice(payload: payload, index: 0)

        XCTAssertEqual(device.model, "TimeCapsule6,116")
        XCTAssertEqual(device.discoveryModelText, "TimeCapsule6,116")
    }

    func testDiscoveredDeviceModelTextDoesNotFallbackToSyAP() throws {
        let selectedRecord = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office-capsule.local.",
            ipv4: ["10.0.0.2"],
            syap: "116",
            model: ""
        )
        let payload = try testDiscoveredDevice(
            syap: "116",
            model: nil,
            selectedRecord: selectedRecord
        ).decode(DiscoveredDevicePayload.self)

        let device = DiscoveredDevice(payload: payload, index: 0)

        XCTAssertEqual(device.syap, "116")
        XCTAssertNil(device.model)
        XCTAssertEqual(device.discoveryModelText, "")
    }

    func testModeChoiceSeparatesDiscoverAndManualFlows() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office.local.",
            ipv4: ["10.0.0.2"],
            fullname: "Office Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record])
        ])

        XCTAssertEqual(fixture.store.entryMode, .discover)
        XCTAssertFalse(fixture.store.isHostFieldEditable)

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertEqual(fixture.store.selectedDevice?.host, "10.0.0.2")
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
        XCTAssertFalse(fixture.store.isHostFieldEditable)

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.entryMode, .manual)
        XCTAssertTrue(fixture.store.isHostFieldEditable)
        XCTAssertEqual(fixture.store.devices, [])
        XCTAssertNil(fixture.store.selectedDeviceID)
    }

    func testResetClearsPasswordAndSetupInputs() async throws {
        let fixture = try await makeStore(responses: [])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.reset()

        XCTAssertEqual(fixture.store.state, .idle)
        XCTAssertEqual(fixture.store.entryMode, .discover)
        XCTAssertEqual(fixture.store.manualHost, "")
        XCTAssertEqual(fixture.store.password, "")
        XCTAssertEqual(fixture.store.devices, [])
        XCTAssertNil(fixture.store.selectedDeviceID)
    }

    func testSavingHandsTheDeviceToTheAppAndStartsThePageOver() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office, den]),
            testConfigureResponse(host: "root@10.0.0.3")
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        await runQueuedStoreUpdates()

        // The app opens the saved device; nothing of the add stays on this page.
        XCTAssertEqual(fixture.store.savedProfile?.displayName, "Den Capsule")
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.selectedDeviceID)
        XCTAssertNil(fixture.store.error)
        XCTAssertNil(fixture.store.currentStage)
        XCTAssertEqual(fixture.store.password, "")
        XCTAssertEqual(fixture.store.devices.count, 2)
        XCTAssertEqual(fixture.registry.profiles.count, 1)

        // The app opens the device and takes it; the list stays.
        fixture.store.clearHandoffs()
        await runQueuedStoreUpdates()
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertEqual(fixture.store.devices.count, 2)
    }

    func testResetAfterConfigureFailureClearsTheFailedState() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true,
                    payload: testDiscoverPayload(records: [testDeviceRecord(ipv4: ["10.0.0.5"])]))
            ]),
            .init(events: [
                BackendEvent(type: "error", operation: "configure", code: "auth_failed", message: "bad password")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.password = "bad"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .authFailed && !fixture.store.isRunning }

        fixture.store.reset()
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.error)
        XCTAssertEqual(fixture.store.password, "")
    }

    func testResetAfterUnsupportedModelClearsTheExplanation() async throws {
        let express = testExpressDevice()
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [express])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        XCTAssertEqual(fixture.store.state, .unsupported)

        fixture.store.reset()
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.error)
        XCTAssertNil(fixture.store.selectedDeviceID)
        XCTAssertEqual(fixture.store.devices.count, 1)
    }

    func testChoosingDiscoverAfterManualConfigureFailureClearsTheFailedState() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "configure", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

        fixture.store.setEntryMode(.discover)
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.entryMode, .discover)
        XCTAssertEqual(fixture.store.state, .idle)
        XCTAssertNil(fixture.store.error)
    }

    func testFailedSearchClearsWhenDiscoveryRecovers() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverFailure(),
            Self.discoverSuccess()
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.coordinator.appLane.isBusy }
        XCTAssertEqual(fixture.store.error?.code, "bonjour_failed")

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.error)
        XCTAssertEqual(fixture.store.devices.count, 1)
    }

    func testFailedSearchClearsWhenDiscoveryFindsNothing() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverFailure(),
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: []))
            ])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.coordinator.appLane.isBusy }

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.store.discovery.state == .empty }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .discoveryEmpty)
        XCTAssertNil(fixture.store.error)
    }

    func testFailedAddStaysOnScreenWhenDiscoveryUpdates() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverSuccess(),
            Self.configureFailure(),
            Self.discoverSuccess()
        ])
        try await failAnAdd(in: fixture)

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.runner.calls.count == 3 && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.operation, "configure")
    }

    func testFailedAddKeepsItsErrorWhenDiscoveryFailsAndRecovers() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverSuccess(),
            Self.configureFailure(),
            Self.discoverFailure(),
            Self.discoverSuccess()
        ])
        try await failAnAdd(in: fixture)

        fixture.store.discovery.refresh()
        try await waitUntilStoreState {
            fixture.store.discovery.state == .failed && !fixture.store.coordinator.appLane.isBusy
        }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.operation, "configure")

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.runner.calls.count == 4 && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.operation, "configure")
    }

    /// The workflow still reports the earlier failed add here, so only the
    /// page's own error says which failure it is showing.
    func testFailedSearchAfterAFailedAddClearsWhenDiscoveryRecovers() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverSuccess(),
            Self.configureFailure(),
            Self.discoverFailure(),
            Self.discoverSuccess()
        ])
        try await failAnAdd(in: fixture)

        fixture.store.runDiscover()
        try await waitUntilStoreState {
            fixture.store.error?.operation == "discover" && !fixture.store.coordinator.appLane.isBusy
        }
        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.setupWorkflow.state, .failed)

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.runner.calls.count == 4 && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.error)
    }

    func testValidationFailureStaysOnScreenWhenDiscoveryUpdates() async throws {
        let fixture = try await makeStore(responses: [
            Self.discoverSuccess(),
            Self.discoverSuccess()
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState {
            fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy
        }
        fixture.store.runConfigure()
        XCTAssertEqual(fixture.store.state, .failed)

        fixture.store.discovery.refresh()
        try await waitUntilStoreState { fixture.runner.calls.count == 2 && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.code, "validation_failed")
    }

    func testManualHostConfigureSuccessSavesProfileAndPassword() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.2")
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        let profile = try XCTUnwrap(fixture.store.savedProfile)
        XCTAssertEqual(fixture.registry.profiles.count, 1)
        XCTAssertEqual(profile.host, "root@10.0.0.2")
        XCTAssertEqual(profile.passwordState, .available)
        XCTAssertEqual(try fixture.passwordStore.password(for: profile.keychainAccount), "secret")
        XCTAssertEqual(fixture.runner.calls.count, 1)
        XCTAssertEqual(fixture.runner.calls[0].operation, "configure")
        XCTAssertEqual(fixture.runner.calls[0].context?.profileID, profile.id)
        guard case .string(let stagedConfigPath)? = fixture.runner.calls[0].params["config"] else {
            return XCTFail("Expected staged config path.")
        }
        XCTAssertNotEqual(stagedConfigPath, profile.configPath)
        XCTAssertTrue(stagedConfigPath.contains("/.Staging/"))
        XCTAssertTrue(FileManager.default.fileExists(atPath: profile.configPath))
        XCTAssertEqual(fixture.runner.calls[0].params["host"], .string("root@10.0.0.2"))
        XCTAssertEqual(fixture.runner.calls[0].params["persist_password"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["password"], .string("secret"))
        XCTAssertEqual(fixture.runner.calls[0].params["debug_logging"], .bool(false))
    }

    func testConfigureRunsAfterAllowedLocalNetworkPreflightAndForwardsTelemetry() async throws {
        let checker = FixedLocalNetworkPreflightChecker(status: .allowed)
        let fixture = try await makeStore(
            responses: [
                testConfigureResponse(host: "root@10.0.0.2")
            ],
            localNetworkPreflightChecker: checker
        )

        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.runner.calls.count == 1 }
        XCTAssertEqual(checker.checkCount, 1)
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_result"], .string("allowed"))
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_duration_ms"], .number(7))
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_service"], .string("_airport._tcp"))
    }

    func testConfigureContinuesAfterUnknownLocalNetworkPreflight() async throws {
        let checker = FixedLocalNetworkPreflightChecker(status: .unknown, detail: "timeout")
        let fixture = try await makeStore(
            responses: [
                testConfigureResponse(host: "root@10.0.0.2")
            ],
            localNetworkPreflightChecker: checker
        )

        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.runner.calls.count == 1 }
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_result"], .string("unknown"))
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_error"], .string("timeout"))
    }

    func testConfigureDeniedLocalNetworkPreflightUsesBackendTelemetryFailure() async throws {
        let checker = FixedLocalNetworkPreflightChecker(status: .denied, detail: "policy denied")
        let opener = TestRecordingURLOpener()
        let fixture = try await makeStore(
            responses: [
                .init(events: [
                    BackendEvent(
                        type: "error",
                        operation: "configure",
                        code: "local_network_permission_denied",
                        message: "macOS is blocking TimeCapsuleSMB from accessing devices on your local network.",
                        recovery: .object([
                            "title": .string("Local Network access blocked"),
                            "message": .string("macOS is blocking TimeCapsuleSMB from accessing devices on your local network."),
                            "actions": .array([]),
                            "action_ids": .array([.string("open_system_settings"), .string("retry")]),
                            "retryable": .bool(true),
                            "suggested_operation": .string("configure")
                        ])
                    )
                ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
            ],
            localNetworkPreflightChecker: checker,
            urlOpener: opener
        )

        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.state == .failed }
        XCTAssertEqual(fixture.runner.calls.count, 1)
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_result"], .string("denied"))
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_error"], .string("policy denied"))
        XCTAssertEqual(fixture.store.error?.code, "local_network_permission_denied")

        fixture.store.handleRecoveryAction(RecoveryAction(title: "Open System Settings", kind: .openSystemSettings))

        XCTAssertEqual(opener.openedURLs, LocalNetworkRecovery.settingsURL.map { [$0] } ?? [])
    }

    func testPublishesWhenSetupBackendFinishesAfterConfigureResult() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.2")
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        let finishPublished = expectation(description: "AddDeviceFlowStore publishes after setup backend running state clears")
        var didFulfill = false
        var cancellables: Set<AnyCancellable> = []
        fixture.store.objectWillChange
            .sink { [weak store = fixture.store] _ in
                Task { @MainActor in
                    guard !didFulfill,
                          store?.savedProfile != nil,
                          store?.isRunning == false else {
                        return
                    }
                    didFulfill = true
                    finishPublished.fulfill()
                }
            }
            .store(in: &cancellables)

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        await fulfillment(of: [finishPublished], timeout: 2)
        XCTAssertFalse(fixture.store.isRunning)
        _ = cancellables
    }

    func testConfigureSSHEnableConfirmationCanBeConfirmedAndSavesProfile() async throws {
        let fixture = try await makeStore(responses: [
            Self.sshConfirmationRequired(),
            testConfigureResponse(host: "root@10.0.0.2")
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState {
            fixture.store.state == .awaitingConfirmation &&
            fixture.store.coordinator.readyConfirmation != nil
        }
        XCTAssertFalse(fixture.store.canConfigure)
        XCTAssertEqual(fixture.registry.profiles, [])

        fixture.store.coordinator.confirmPending()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.runner.calls.count, 2)
        XCTAssertEqual(fixture.runner.calls[1].params["confirmation_id"], .string("confirm-ssh"))
        XCTAssertEqual(fixture.store.savedProfile?.host, "root@10.0.0.2")
        XCTAssertEqual(fixture.registry.profiles.count, 1)
    }

    func testConfigureSSHEnableConfirmationCancellationReturnsToPasswordEntry() async throws {
        let fixture = try await makeStore(responses: [
            Self.sshConfirmationRequired()
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()
        try await waitUntilStoreState {
            fixture.store.state == .awaitingConfirmation &&
            fixture.store.coordinator.readyConfirmation != nil
        }

        fixture.store.coordinator.cancelPendingConfirmation()

        try await waitUntilStoreState { fixture.store.state == .passwordEntry }
        XCTAssertNil(fixture.store.error)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.store.manualHost, "10.0.0.2")
        XCTAssertEqual(fixture.store.password, "secret")
        XCTAssertTrue(fixture.store.canConfigure)
        XCTAssertEqual(fixture.registry.profiles, [])
    }

    func testAnSSHConfirmationTheAppCannotReadFailsTheAdd() async throws {
        // No confirmation_id: nothing to confirm, so the add fails instead of
        // waiting for a dialog that never opens.
        let fixture = try await makeStore(responses: [
            .init(events: [BackendEvent(type: "error", operation: "configure", code: "confirmation_required",
                                        message: "SSH is closed.")],
                  result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState {
            fixture.store.state == .failed && !fixture.store.isRunning && !fixture.store.coordinator.appLane.isBusy
        }
        XCTAssertEqual(fixture.store.error?.code, "contract_decode_failed")
        XCTAssertNil(fixture.store.coordinator.readyConfirmation)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.registry.profiles, [])
    }

    func testNewManualProfileUsesAppDefaultDeviceSettings() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.2")
        ])
        let defaultSettings = DeviceProfileSettings(
            internalShareUseDiskRoot: true,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            fruitMetadataNetatalk: true,
            vfsAIOForkEnabled: true,
            debugLogging: true,
            mountWaitSeconds: 45,
            ataIdleSeconds: 600,
            ataStandby: 900
        )
        var appSettings = AppSettings.default
        appSettings.defaultDeviceSettings = defaultSettings
        fixture.store.applyAppSettings(appSettings)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.store.savedProfile?.settings, defaultSettings)
        XCTAssertEqual(fixture.runner.calls[0].params["debug_logging"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["internal_share_use_disk_root"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["smb_browse_compatibility"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["mdns_advertise_afp"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["any_protocol"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["fruit_metadata_netatalk"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["vfs_aio_fork_enabled"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[0].params["ata_idle_seconds"], .number(600))
        XCTAssertEqual(fixture.runner.calls[0].params["ata_standby"], .number(900))
    }

    func testExistingProfileSettingsAreNotClobberedByAppDefaults() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "10.0.0.2")
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        var editedExisting = existing
        editedExisting.settings = DeviceProfileSettings(
            internalShareUseDiskRoot: false,
            smbBrowseCompatibility: false,
            mdnsAdvertiseAFP: false,
            anyProtocol: false,
            fruitMetadataNetatalk: false,
            vfsAIOForkEnabled: false,
            debugLogging: false,
            mountWaitSeconds: 99,
            ataIdleSeconds: 111,
            ataStandby: nil
        )
        _ = try await fixture.registry.updateProfile(editedExisting)
        var appSettings = AppSettings.default
        appSettings.defaultDeviceSettings = DeviceProfileSettings(
            internalShareUseDiskRoot: true,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            fruitMetadataNetatalk: true,
            vfsAIOForkEnabled: true,
            debugLogging: true,
            mountWaitSeconds: 1,
            ataIdleSeconds: 2,
            ataStandby: 3
        )
        fixture.store.applyAppSettings(appSettings)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.store.savedProfile?.settings, editedExisting.settings)
        XCTAssertEqual(fixture.runner.calls[0].params["debug_logging"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["internal_share_use_disk_root"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["smb_browse_compatibility"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["mdns_advertise_afp"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["any_protocol"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["fruit_metadata_netatalk"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["vfs_aio_fork_enabled"], .bool(false))
        XCTAssertEqual(fixture.runner.calls[0].params["ata_idle_seconds"], .number(111))
        XCTAssertEqual(fixture.runner.calls[0].params["ata_standby"], .string(""))
    }

    func testConfigureRejectedWhileAnotherOperationRunsSavesNothing() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: .object(["ok": .bool(true)]))
            ], pauseAfterEvents: true)
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        _ = fixture.store.coordinator.run(
            operation: "doctor",
            context: existing.runtimeContext,
            activeDeviceID: existing.id,
            laneKey: .device(existing.id)
        )
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }
        XCTAssertTrue(fixture.store.coordinator.lane(for: existing).backend.isRunning)
        fixture.store.runConfigure()

        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.code, "operation_rejected")
        XCTAssertEqual(fixture.registry.profiles, [existing])
        XCTAssertEqual(fixture.runner.calls.count, 1)
        fixture.runner.finishAll()
        try await waitUntilStoreState { !fixture.store.coordinator.lane(for: existing).backend.isRunning }
    }

    func testManualConfigureCanRunWhileAppDiscoveryLaneIsBusy() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: []))
            ], pauseAfterEvents: true),
            testConfigureResponse(host: "root@10.0.0.2")
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.coordinator.run(operation: "discover", laneKey: .app)
        // The lane is reserved before its async helper claims the runner's first response.
        try await waitUntilStoreState { fixture.runner.calls.map(\.operation) == ["discover"] }
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.runner.calls.count == 2 }
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["discover", "configure"])
        XCTAssertTrue(fixture.store.coordinator.appLane.backend.isRunning)
        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.registry.profiles.count, 1)
        fixture.runner.finishAll()
    }

    func testSelectedBonjourConfigureSuccessSavesProfileMetadata() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office.local.",
            ipv4: ["10.0.0.5"],
            fullname: "Office Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record]),
            testConfigureResponse(host: "10.0.0.5")
        ])

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let device = try XCTUnwrap(fixture.store.devices.first)
        fixture.store.select(device)
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        let profile = try XCTUnwrap(fixture.store.savedProfile)
        XCTAssertEqual(profile.bonjourFullname, "Office Capsule._airport._tcp.local.")
        XCTAssertEqual(profile.hostname, "office.local.")
        XCTAssertEqual(profile.addresses, ["10.0.0.5"])
        XCTAssertNotNil(fixture.runner.calls[1].params["selected_record"])
        XCTAssertNil(fixture.runner.calls[1].params["host"])
    }

    func testConfigureAuthFailurePreservesDiscoverySelection() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office.local.",
            ipv4: ["10.0.0.5"],
            fullname: "Office Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record]),
            .init(events: [
                BackendEvent(type: "error", operation: "configure", code: "auth_failed", message: "bad password")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let selectedID = fixture.store.selectedDeviceID
        fixture.store.password = "bad"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.state == .authFailed }
        XCTAssertEqual(fixture.store.selectedDeviceID, selectedID)
        XCTAssertEqual(fixture.store.devices.count, 1)
        XCTAssertEqual(fixture.registry.profiles, [])
    }

    func testMalformedConfigurePayloadFailsContractAndSavesNothing() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "configure", ok: true, payload: .object(["schema_version": .string("wrong")]))
            ])
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.state == .failed }
        XCTAssertEqual(fixture.store.error?.code, "contract_decode_failed")
        XCTAssertEqual(fixture.registry.profiles, [])
        XCTAssertNil(fixture.store.savedProfile)
    }

    func testAuthFailureAndUnsupportedDeviceSaveNothing() async throws {
        let auth = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "error", operation: "configure", code: "auth_failed", message: "bad password")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        auth.store.startManualEntry()
        auth.store.manualHost = "10.0.0.2"
        auth.store.password = "bad"
        auth.store.runConfigure()
        try await waitUntilStoreState { auth.store.state == .authFailed }
        XCTAssertEqual(auth.registry.profiles, [])
        XCTAssertNil(auth.store.savedProfile)

        let unsupported = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "error", operation: "configure", code: "unsupported_device", message: "unsupported")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        unsupported.store.startManualEntry()
        unsupported.store.manualHost = "10.0.0.3"
        unsupported.store.password = "pw"
        unsupported.store.runConfigure()
        try await waitUntilStoreState { unsupported.store.state == .unsupported }
        XCTAssertEqual(unsupported.registry.profiles, [])
        XCTAssertNil(unsupported.store.savedProfile)
    }

    func testDuplicateHostUpdatesExistingProfileAfterConfigureSucceeds() async throws {
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "configure", ok: true, payload: testConfigurePayload(
                    host: "10.0.0.2",
                    model: "Updated Capsule"
                ))
            ])
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", model: "Original Capsule"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "existing-device"
        )
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "new-secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.registry.profiles.count, 1)
        XCTAssertEqual(fixture.store.savedProfile?.id, existing.id)
        XCTAssertEqual(fixture.store.savedProfile?.model, "Updated Capsule")
        XCTAssertEqual(fixture.runner.calls[0].context?.profileID, existing.id)
    }

    func testKeychainSaveFailureDoesNotSaveProfile() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "10.0.0.2")
        ])
        fixture.passwordStore.saveFailure = .save
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"

        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.state == .failed }
        XCTAssertEqual(fixture.store.error?.code, "profile_save_failed")
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.registry.profiles, [])
    }

    func testSelectingAlreadySavedDiscoveryRoutesToExistingProfile() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            ipv4: ["10.0.0.2"],
            fullname: "Office Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record])
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: record.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))

        // Nothing was saved: the app is asked to open the device, and the page is left alone.
        XCTAssertEqual(fixture.store.profileToOpen?.id, existing.id)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertEqual(fixture.runner.calls.count, 1)
    }

    func testOpeningAlreadySavedDiscoveryLeavesThePageAndTheSameClickOpensItAgain() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office, den])
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: office.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertNil(fixture.store.selectedDeviceID)
        let device = try XCTUnwrap(fixture.store.devices.first)
        let unsaved = try XCTUnwrap(fixture.store.devices.last)
        fixture.store.select(unsaved)
        fixture.store.password = "secret"
        fixture.store.select(device)
        XCTAssertEqual(fixture.store.profileToOpen?.id, existing.id)

        // The app opens the saved profile's page and takes the hand-off.
        fixture.store.clearHandoffs()
        await runQueuedStoreUpdates()

        // The AirPort being added is still on the page, ready to save.
        XCTAssertNil(fixture.store.profileToOpen)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertEqual(fixture.store.selectedDeviceID, unsaved.id)
        XCTAssertEqual(fixture.store.password, "secret")
        XCTAssertTrue(fixture.store.canConfigure)
        XCTAssertEqual(fixture.store.devices.count, 2)

        // The profile changes from nil again, so a second click opens the page again.
        fixture.store.select(device)
        await runQueuedStoreUpdates()
        XCTAssertEqual(fixture.store.profileToOpen?.id, existing.id)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.runner.calls.count, 1)
    }

    func testADeviceClickedBeforeThePageCatchesUpWithDiscoveryKeepsItsPasswordEntry() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [testDiscoverResponse([office, den])])
        let clicked = selectOnDiscoveryResult(fixture) { $0.devices.last }
        fixture.store.runDiscover()
        try await waitUntilStoreState { clicked.device != nil && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        // The page's own catch-up with that result leaves the click alone.
        let device = try XCTUnwrap(clicked.device)
        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertEqual(fixture.store.selectedDeviceID, device.id)
        fixture.store.password = "secret"
        XCTAssertTrue(fixture.store.canConfigure)
    }

    func testADeviceClickedAsANewListDropsItGoesBackToTheList() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office, den]),
            testDiscoverResponse([office])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy }
        let gone = try XCTUnwrap(fixture.store.devices.first { $0.id.hasPrefix("bonjour:den capsule.") })
        // Den is clicked just as the next search's result, which no longer
        // has it, arrives.
        let clicked = selectOnDiscoveryResult(fixture) { _ in gone }
        fixture.store.runDiscover()
        try await waitUntilStoreState { clicked.device != nil && fixture.store.discovery.state == .ready }
        await runQueuedStoreUpdates()

        // The one AirPort left is preselected as usual, not opened for its password.
        let left = try XCTUnwrap(fixture.store.devices.first)
        XCTAssertEqual(fixture.store.devices.count, 1)
        XCTAssertNotEqual(left.id, gone.id)
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertEqual(fixture.store.selectedDeviceID, left.id)
    }

    func testALoneDeviceBesideAnUnsupportedModelIsPreselected() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [testExpressDevice(), officeCapsule()])
        ])

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady && fixture.store.selectedDeviceID != nil }
        XCTAssertEqual(fixture.store.selectedDeviceID, "bonjour:office")
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
        XCTAssertEqual(fixture.store.devices.count, 2)
    }

    func testTwoDevicesBesideAnUnsupportedModelWaitForAChoice() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [testExpressDevice(), officeCapsule(), denCapsule()])
        ])

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertNil(fixture.store.selectedDeviceID)
    }

    func testASavedAirPortBesideAnUnsupportedModelIsNotPreselected() async throws {
        let record = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let capsule = testDiscoveredDevice(
            id: "bonjour:office capsule._airport._tcp.local.",
            name: "Office Capsule",
            host: "10.0.0.2",
            supportedModel: true,
            selectedRecord: record
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record], devices: [testExpressDevice(), officeCapsule()])
        ])
        _ = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: record.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )

        fixture.store.runDiscover()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertNil(fixture.store.selectedDeviceID)
    }

    func testUnsupportedModelLeavesNoAddressForManualEntry() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [testExpressDevice(), officeCapsule()])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID == "bonjour:office" }

        fixture.store.select(try XCTUnwrap(fixture.store.devices.first { $0.isUnsupportedModel }))
        XCTAssertEqual(fixture.store.state, .unsupported)
        fixture.store.setEntryMode(.manual)
        fixture.store.password = "pw"

        // A typed host has no Bonjour record, so configure could not stop this
        // one before it enabled SSH and rebooted the Express.
        XCTAssertEqual(fixture.store.hostFieldText, "")
        XCTAssertFalse(fixture.store.canConfigure)
        fixture.store.runConfigure()
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["discover"])
    }

    func testManualEntryStartsFromTheClickedDevice() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            testConfigureResponse(host: "root@10.0.0.9")
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.3")
        XCTAssertNil(fixture.store.selectedDeviceID)
        // It is only where editing starts: Save uses what the field holds.
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.runner.calls.count == 2 }
        XCTAssertEqual(fixture.runner.calls[1].params["host"], .string("root@10.0.0.9"))
    }

    func testManualEntryStartsFromThePreselectedDevice() async throws {
        let fixture = try await makeStore(responses: [testDiscoverResponse(devices: [testExpressDevice(), officeCapsule()])])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID != nil }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
    }

    func testManualEntryStartsEmptyWithNothingChosen() async throws {
        let fixture = try await makeStore(responses: [testDiscoverResponse(devices: [officeCapsule(), denCapsule()])])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testTheDeviceChosenNextReplacesATypedAddress() async throws {
        let fixture = try await makeStore(responses: [testDiscoverResponse(devices: [officeCapsule(), denCapsule()])])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.setEntryMode(.manual)
        fixture.store.manualHost = "10.0.0.77"

        fixture.store.select(try XCTUnwrap(fixture.store.discovery.devices.last))
        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.3")
    }

    func testADeviceThatVanishesBesideAnUnsupportedModelLeavesNoAddress() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [testExpressDevice(), officeCapsule()]),
            testDiscoverResponse(devices: [testExpressDevice()])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID != nil }

        fixture.store.discovery.refresh()

        try await waitUntilStoreState { fixture.store.state == .discoveryReady && fixture.store.selectedDeviceID == nil }
        XCTAssertEqual(fixture.store.devices.count, 1)
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testAClickedDeviceThatVanishesBesideAnUnsupportedModelLeavesItsPasswordEntry() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [testExpressDevice(), officeCapsule(), denCapsule()]),
            testDiscoverResponse(devices: [testExpressDevice(), denCapsule()])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first { $0.id == "bonjour:office" }))
        XCTAssertEqual(fixture.store.state, .passwordEntry)

        fixture.store.discovery.refresh()

        // The one device left is ready to add, not the one the prompt was for.
        try await waitUntilStoreState { fixture.store.selectedDeviceID == "bonjour:den" }
        XCTAssertEqual(fixture.store.state, .discoveryReady)
    }

    func testAnEmptySearchLeavesNoAddress() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule()]),
            testDiscoverResponse()
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID != nil }

        fixture.store.discovery.refresh()

        try await waitUntilStoreState { fixture.store.state == .discoveryEmpty }
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testASelectedIdThatTurnsUnsupportedIsDropped() async throws {
        // Without a MAC an id describes a Bonjour record, not a device.
        let express = testDiscoveredDevice(id: "bonjour:office", name: "Office Capsule", host: "10.0.0.40", syap: "115", supportedModel: false)
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule()]),
            testDiscoverResponse(devices: [express])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID == "bonjour:office" }
        fixture.store.password = "pw"

        fixture.store.discovery.refresh()

        try await waitUntilStoreState { fixture.store.selectedDeviceID == nil }
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertEqual(fixture.store.devices.count, 1)
        XCTAssertFalse(fixture.store.canConfigure)
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testAFailedAddKeepsItsAddressForManualEntry() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            failedConfigureResponse()
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.3")
    }

    func testADeviceThatVanishesBehindAFailedAddLeavesNoAddress() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            failedConfigureResponse(),
            testDiscoverResponse(devices: [officeCapsule()])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

        fixture.store.discovery.refresh()

        // Discovery updates leave a failed add on screen, selection included.
        try await waitUntilStoreState { fixture.store.discovery.state == .ready && fixture.store.discovery.devices.count == 1 }
        await runQueuedStoreUpdates()
        XCTAssertEqual(fixture.store.state, .failed)
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testAnIdThatTurnsUnsupportedBehindAFailedAddLeavesNoAddress() async throws {
        let express = testDiscoveredDevice(id: "bonjour:den", name: "Den Capsule", host: "10.0.0.40", syap: "115", supportedModel: false)
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            failedConfigureResponse(),
            testDiscoverResponse(devices: [officeCapsule(), express])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

        fixture.store.discovery.refresh()

        try await waitUntilStoreState { fixture.store.discovery.state == .ready && fixture.store.discovery.nearbyDevices.count == 1 }
        await runQueuedStoreUpdates()
        XCTAssertEqual(fixture.store.selectedDeviceID, "bonjour:den")
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testAModelConfigureRejectsLeavesNoAddress() async throws {
        // No verdict from Bonjour, so only configure can find out.
        let unknown = testDiscoveredDevice(id: "bonjour:unknown", name: "Unknown AirPort", host: "10.0.0.5", syap: nil, supportedModel: nil)
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [unknown]),
            .init(events: [
                BackendEvent(type: "error", operation: "configure", code: "unsupported_device", message: "unsupported")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.selectedDeviceID == "bonjour:unknown" }
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .unsupported }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.hostFieldText, "")
    }

    func testDiscoveryLeavesTheManualPageAlone() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            testDiscoverResponse(devices: [denCapsule()])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.setEntryMode(.manual)
        fixture.store.manualHost = "10.0.0.77"

        // A lone device, which the discover page would preselect.
        fixture.store.discovery.refresh()

        try await waitUntilStoreState { fixture.store.discovery.state == .ready && fixture.store.discovery.devices.count == 1 }
        await runQueuedStoreUpdates()
        XCTAssertEqual(fixture.store.state, .manualEntry)
        XCTAssertNil(fixture.store.selectedDeviceID)
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.77")
    }

    func testAnAddOfADiscoveredDeviceKeepsTheEntryMode() async throws {
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            testConfigureResponse(host: "root@10.0.0.3", pauseBeforeEvents: true)
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.runner.calls.count == 2 && fixture.store.state == .configuring }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.entryMode, .discover)
        XCTAssertEqual(fixture.store.state, .configuring)
        XCTAssertEqual(fixture.store.selectedDeviceID, "bonjour:den")
        fixture.runner.finishAll()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        fixture.store.setEntryMode(.manual)
        XCTAssertEqual(fixture.store.entryMode, .manual)
    }

    func testAnAddOfATypedAddressKeepsTheEntryMode() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.9", pauseBeforeEvents: true)
        ])
        fixture.store.setEntryMode(.manual)
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.runner.calls.count == 1 && fixture.store.state == .configuring }

        fixture.store.setEntryMode(.discover)

        XCTAssertEqual(fixture.store.entryMode, .manual)
        XCTAssertEqual(fixture.store.state, .configuring)
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.9")
        fixture.runner.finishAll()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
    }

    func testAnAddWaitingForConfirmationKeepsTheEntryMode() async throws {
        // Unlike the progress states, this one has no overlay, and the alert
        // appears only once the helper has exited.
        let fixture = try await makeStore(responses: [Self.sshConfirmationRequired()])
        fixture.store.setEntryMode(.manual)
        fixture.store.manualHost = "10.0.0.2"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .awaitingConfirmation }

        fixture.store.setEntryMode(.discover)

        XCTAssertEqual(fixture.store.entryMode, .manual)
        XCTAssertEqual(fixture.store.state, .awaitingConfirmation)
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
    }

    func testAFailedAddLetsTheEntryModeChange() async throws {
        // The add is over, though its helper may still be exiting.
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [officeCapsule(), denCapsule()]),
            failedConfigureResponse()
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.last))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isAdding }

        fixture.store.setEntryMode(.manual)

        XCTAssertEqual(fixture.store.entryMode, .manual)
        XCTAssertEqual(fixture.store.state, .manualEntry)
    }

    func testALoneSavedAirPortIsNotPreselectedForAdding() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office])
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: office.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }

        // Its row opens its page, so nothing is set up to add it again.
        XCTAssertNil(fixture.store.selectedDeviceID)
        fixture.store.password = "secret"
        XCTAssertFalse(fixture.store.canConfigure)
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        XCTAssertEqual(fixture.store.profileToOpen?.id, existing.id)
    }

    func testSavingTheOnlyAirPortLeavesNothingSelected() async throws {
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([den]),
            testConfigureResponse(host: "root@10.0.0.3")
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        // A lone AirPort that is not saved yet is ready to add.
        XCTAssertEqual(fixture.store.selectedDevice?.host, "10.0.0.3")
        fixture.store.password = "secret"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.savedProfile?.displayName, "Den Capsule")
        XCTAssertEqual(fixture.store.state, .discoveryReady)
        XCTAssertNil(fixture.store.selectedDeviceID)
        fixture.store.password = "secret"
        XCTAssertFalse(fixture.store.canConfigure)
    }

    func testSelectingAnUnsavedDeviceDropsEarlierProfileHandoffs() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let attic = testDeviceRecord(name: "Attic Capsule", ipv4: ["10.0.0.4"], fullname: "Attic Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office, den, attic]),
            testConfigureResponse(host: "root@10.0.0.3")
        ])
        _ = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: office.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(fixture.store.devices[0])
        XCTAssertNotNil(fixture.store.profileToOpen)

        fixture.store.select(fixture.store.devices[1])

        XCTAssertNil(fixture.store.profileToOpen)
        XCTAssertEqual(fixture.store.state, .passwordEntry)

        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        XCTAssertNotNil(fixture.store.savedProfile)

        fixture.store.select(fixture.store.devices[2])

        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertEqual(fixture.store.selectedDeviceID, fixture.store.devices[2].id)
    }

    func testMovingOnFromTheListDropsTheSavedDeviceToOpen() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let discover = StoreTestRunner.Response(events: [
            BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: [office, den]))
        ])
        let fixture = try await makeStore(responses: [
            discover,
            discover,
            testConfigureResponse(host: "root@10.0.0.3")
        ])
        _ = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: office.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy }
        let saved = fixture.store.devices[0]
        let unsaved = fixture.store.devices[1]

        // Manual Address, and back to Discover.
        fixture.store.select(saved)
        XCTAssertNotNil(fixture.store.profileToOpen)
        fixture.store.startManualEntry()
        XCTAssertNil(fixture.store.profileToOpen)
        fixture.store.select(saved)
        XCTAssertNotNil(fixture.store.profileToOpen)
        fixture.store.setEntryMode(.discover)
        XCTAssertNil(fixture.store.profileToOpen)

        // Discover again.
        fixture.store.select(saved)
        XCTAssertNotNil(fixture.store.profileToOpen)
        fixture.store.runDiscover()
        XCTAssertNil(fixture.store.profileToOpen)
        try await waitUntilStoreState { fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy }

        // The page still has Den selected, as the app leaves it after opening
        // the saved Office, so Save Device adds Den.
        fixture.store.select(unsaved)
        fixture.store.password = "secret"
        fixture.store.select(saved)
        XCTAssertNotNil(fixture.store.profileToOpen)
        fixture.store.runConfigure()
        XCTAssertNil(fixture.store.profileToOpen)
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        XCTAssertEqual(fixture.store.savedProfile?.displayName, "Den Capsule")
        XCTAssertNil(fixture.store.profileToOpen)
    }

    func testSelectionWaitsWhileAnAddRunsSoOpeningASavedDeviceCannotDropIt() async throws {
        let office = testDeviceRecord(name: "Office Capsule", ipv4: ["10.0.0.2"], fullname: "Office Capsule._airport._tcp.local.")
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.3"], fullname: "Den Capsule._airport._tcp.local.")
        let attic = testDeviceRecord(name: "Attic Capsule", ipv4: ["10.0.0.4"], fullname: "Attic Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([office, den, attic]),
            testConfigureResponse(host: "root@10.0.0.3", pauseBeforeEvents: true)
        ])
        _ = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: office.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertEqual(fixture.store.devices.count, 3)
        let denID = fixture.store.devices[1].id
        fixture.store.select(fixture.store.devices[1])
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .configuring && fixture.runner.calls.count == 2 }
        // A click comes after the run's own start-up updates have landed.
        await runQueuedStoreUpdates()

        // The overview's Add for another AirPort, then a click on the saved one.
        fixture.store.select(fixture.store.devices[2])
        fixture.store.select(fixture.store.devices[0])
        await runQueuedStoreUpdates()

        XCTAssertEqual(fixture.store.state, .configuring)
        XCTAssertEqual(fixture.store.selectedDeviceID, denID)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertNil(fixture.store.profileToOpen)

        fixture.runner.finishAll()
        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.store.savedProfile?.displayName, "Den Capsule")
        XCTAssertEqual(fixture.registry.profiles.count, 2)
    }

    func testSelectingUnsupportedModelExplainsAndNeverRunsConfigure() async throws {
        let express = testExpressDevice()
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [express])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        // A lone unsupported device is listed but not preselected.
        XCTAssertNil(fixture.store.selectedDeviceID)
        let device = try XCTUnwrap(fixture.store.devices.first)
        XCTAssertTrue(device.isUnsupportedModel)

        fixture.store.password = "typed-before-click"
        fixture.store.select(device)

        XCTAssertEqual(fixture.store.state, .unsupported)
        XCTAssertEqual(fixture.store.selectedDeviceID, device.id)
        XCTAssertEqual(fixture.store.password, "")
        XCTAssertEqual(fixture.store.error?.code, "unsupported_device")
        XCTAssertEqual(fixture.store.error?.message, L10n.string("workflow.error.unsupported_device"))
        XCTAssertNotEqual(fixture.store.error?.message, "workflow.error.unsupported_device")

        fixture.store.password = "pw"
        XCTAssertFalse(fixture.store.canConfigure)
        fixture.store.runConfigure()
        XCTAssertEqual(fixture.store.state, .unsupported)
        XCTAssertEqual(fixture.runner.calls.count, 1)
        XCTAssertEqual(fixture.registry.profiles, [])
    }

    func testUnsupportedModelWinsOverMatchingSavedProfile() async throws {
        let record = testDeviceRecord(
            name: "Office Capsule",
            ipv4: ["10.0.0.2"],
            syap: "115",
            fullname: "Office Capsule._airport._tcp.local."
        )
        let unsupported = testDiscoveredDevice(
            id: "bonjour:office capsule._airport._tcp.local.",
            name: "Office Capsule",
            host: "10.0.0.2",
            syap: "115",
            supportedModel: false,
            fullname: "Office Capsule._airport._tcp.local.",
            selectedRecord: record
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record], devices: [unsupported])
        ])
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: try DiscoveredDevice(record: record.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )

        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let device = try XCTUnwrap(fixture.store.devices.first)
        // Without the model check this selection would route to the saved profile.
        XCTAssertEqual(fixture.registry.matchingProfile(for: device)?.id, existing.id)
        fixture.store.select(device)

        XCTAssertEqual(fixture.store.state, .unsupported)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertNil(fixture.store.profileToOpen)
    }

    func testSelectingSupportedDeviceAfterUnsupportedClearsTheExplanation() async throws {
        let express = testExpressDevice()
        let capsule = testDiscoveredDevice(
            id: "bonjour:capsule",
            name: "Office Capsule",
            host: "10.0.0.2",
            supportedModel: true
        )
        let unknown = testDiscoveredDevice(
            id: "bonjour:unknown",
            name: "Unknown AirPort",
            host: "10.0.0.5",
            hostname: "unknown.local.",
            syap: nil,
            fullname: "Unknown AirPort._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [express, capsule, unknown])
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let devices = fixture.store.devices
        let expressDevice = try XCTUnwrap(devices.first { $0.id == "bonjour:express" })
        let capsuleDevice = try XCTUnwrap(devices.first { $0.id == "bonjour:capsule" })
        let unknownDevice = try XCTUnwrap(devices.first { $0.id == "bonjour:unknown" })

        fixture.store.select(expressDevice)
        XCTAssertEqual(fixture.store.state, .unsupported)

        fixture.store.select(capsuleDevice)
        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertNil(fixture.store.error)
        fixture.store.password = "pw"
        XCTAssertTrue(fixture.store.canConfigure)

        // No model verdict (nil) stays selectable; configure decides after SSH.
        fixture.store.select(unknownDevice)
        XCTAssertFalse(unknownDevice.isUnsupportedModel)
        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertTrue(fixture.store.canConfigure)
    }

    func testSavedDiscoveryConfigureUsesCurrentRecordAfterIpChanges() async throws {
        let oldRecord = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office-capsule.local.",
            ipv4: ["10.0.0.2"],
            fullname: "Office Capsule._airport._tcp.local.", airportMAC: "02:aa:bb:cc:dd:ee"
        )
        let currentRecord = testDeviceRecord(
            name: "Office Capsule",
            hostname: "office-capsule.local.",
            ipv4: ["10.0.0.80"],
            fullname: "Office Capsule._airport._tcp.local.", airportMAC: "02:aa:bb:cc:dd:ee"
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([currentRecord]),
            testConfigureResponse(host: "root@10.0.0.80", airportMAC: "02:aa:bb:cc:dd:ee")
        ])
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        // The saved profile turns out to be this AirPort after it was chosen, as
        // when a profile learns an AirPort's identity while the page is open.
        let existing = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", airportMAC: "02:aa:bb:cc:dd:ee"),
            discoveredDevice: try DiscoveredDevice(record: oldRecord.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "existing-device"
        )
        XCTAssertEqual(fixture.store.selectedDevice?.host, "10.0.0.80")
        fixture.store.password = "secret"
        fixture.store.runConfigure()

        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.store.savedProfile?.id, existing.id)
        XCTAssertEqual(fixture.runner.calls[1].params["selected_record"], currentRecord)
        XCTAssertNil(fixture.runner.calls[1].params["host"])
        XCTAssertEqual(fixture.runner.calls[1].context?.profileID, existing.id)
    }

    func testManualAddressOfAMovedSavedAirPortUpdatesThatSavedDevice() async throws {
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            testSavedAirportStopResponse(airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        var states: [AddDeviceFlowState] = []
        let subscription = fixture.store.$state.sink { states.append($0) }
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        // Configure stopped at the saved AirPort, then ran again as that saved device.
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["configure", "configure"])
        let stopped = fixture.runner.calls[0], rerun = fixture.runner.calls[1]
        XCTAssertEqual(stopped.params["saved_airport_macs"], .array([.string(mac)]))
        XCTAssertNotEqual(stopped.context?.profileID, saved.id)
        XCTAssertEqual(stopped.params["debug_logging"], .bool(false))
        XCTAssertNil(rerun.params["saved_airport_macs"])
        XCTAssertEqual(rerun.params["host"], .string("root@10.0.0.9"))
        XCTAssertEqual(rerun.context?.profileID, saved.id)
        XCTAssertEqual(rerun.context?.airportMAC, mac)
        XCTAssertEqual(rerun.params["debug_logging"], .bool(true))
        // Telemetry tells how the new address was found, as Settings does: typed in.
        XCTAssertNil(stopped.params["address_source"])
        XCTAssertEqual(rerun.params["address_source"], .string("manual"))
        // The saved device has the new address and password, and keeps the rest.
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [saved.id])
        let updated = try XCTUnwrap(fixture.registry.profile(id: saved.id))
        XCTAssertEqual(updated.host, "root@10.0.0.9")
        XCTAssertEqual(updated.displayName, "Office Capsule")
        XCTAssertTrue(updated.settings.debugLogging)
        XCTAssertEqual(try fixture.passwordStore.password(for: saved.keychainAccount), "new password")
        XCTAssertEqual(fixture.store.savedProfile?.id, saved.id)
        // The add stayed in progress throughout: the stop is not a failure.
        XCTAssertFalse(states.contains(.failed))
        XCTAssertNil(fixture.store.error)
        withExtendedLifetime(subscription) {}
    }

    func testADeviceNameThatLedToASavedAirPortRunsAgainAtTheAddressFound() async throws {
        // The helper found the typed name at 10.0.0.9: the saved device's run
        // goes there instead of searching for the name a second time.
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            testSavedAirportStopResponse(airportMAC: mac, foundHost: "root@10.0.0.9"),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "Office Capsule"
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        let stopped = fixture.runner.calls[0], rerun = fixture.runner.calls[1]
        XCTAssertEqual(fixture.runner.calls.count, 2)
        XCTAssertEqual(stopped.params["host"], .string("Office Capsule"))
        XCTAssertEqual(rerun.params["host"], .string("root@10.0.0.9"))
        // The saved device's MAC still checks the device at that address.
        XCTAssertEqual(rerun.context?.profileID, saved.id)
        XCTAssertEqual(rerun.context?.airportMAC, mac)
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, "root@10.0.0.9")
    }

    func testAnAddressFoundForADiscoveredDeviceDoesNotReplaceIt() async throws {
        // Only a typed name is replaced: a device chosen in discovery runs
        // again with its own record.
        let mac = "02:aa:bb:cc:dd:ee"
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.9"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([den]),
            testSavedAirportStopResponse(airportMAC: mac, foundHost: "root@10.0.0.77"),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        _ = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        XCTAssertEqual(fixture.runner.calls.count, 3)
        let rerun = fixture.runner.calls[2]
        XCTAssertEqual(rerun.params["selected_record"], fixture.runner.calls[1].params["selected_record"])
        XCTAssertNil(rerun.params["host"])
    }

    func testRetryingADiscoveredDeviceWithOnlyLinkLocalAddressesSearchesAgain() async throws {
        // Adding it again would send the same record: the address its router
        // gives it arrives only with a new search.
        let fixture = try await makeStore(responses: [
            Self.discoverSuccess(),
            Self.linkLocalOnlyFailure(),
            Self.discoverSuccess()
        ])
        try await failAnAdd(in: fixture)
        XCTAssertEqual(fixture.store.error?.code, "device_link_local_only")

        try XCTUnwrap(fixture.store.recoveryAction(.retry))()
        try await waitUntilStoreState {
            fixture.runner.calls.count == 3 && fixture.store.state == .discoveryReady
                && !fixture.store.coordinator.appLane.isBusy
        }

        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["discover", "configure", "discover"])
        XCTAssertNil(fixture.store.error)
        // The lone device is chosen again, with the password kept: Save Device adds it.
        XCTAssertNotNil(fixture.store.selectedDevice)
        XCTAssertEqual(fixture.store.password, "secret")
        XCTAssertTrue(fixture.store.canConfigure)
    }

    func testRetryingADeviceNameWithOnlyLinkLocalAddressesAddsAgain() async throws {
        // The add searches for a typed name itself, so Retry runs it again.
        let fixture = try await makeStore(responses: [Self.linkLocalOnlyFailure(), Self.linkLocalOnlyFailure()])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "Office Capsule"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

        try XCTUnwrap(fixture.store.recoveryAction(.retry))()
        try await waitUntilStoreState {
            fixture.runner.calls.count == 2 && fixture.store.state == .failed && !fixture.store.isRunning
        }

        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["configure", "configure"])
        XCTAssertEqual(fixture.runner.calls[1].params["host"], .string("Office Capsule"))
        XCTAssertEqual(fixture.store.entryMode, .manual)
    }

    func testASavedAirPortThatIsBusyFailsTheAddNamingItAndSaveTriesAgain() async throws {
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            // The saved device's own run, as a Settings save or a background check starts it.
            testConfigureResponse(host: "root@10.0.0.2", airportMAC: mac, pauseBeforeEvents: true),
            testSavedAirportStopResponse(airportMAC: mac),
            testSavedAirportStopResponse(airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        defer { fixture.runner.finishAll() }
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        guard case .started = fixture.store.coordinator.run(operation: "configure", params: ["password": .string("pw")],
                                                            profile: saved) else {
            return XCTFail("The saved device's own run did not start.")
        }
        let stoppedLane = fixture.store.coordinator.lane(
            for: AddDeviceTarget.manual(ManualDeviceTarget(host: "10.0.0.9")).setupLaneKey(existingProfileID: nil))
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

        XCTAssertEqual(fixture.store.error?.message, L10n.format("add_device.error.saved_device_busy", "Office Capsule"))
        XCTAssertEqual(fixture.runner.calls.count, 2)
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, saved.host)
        XCTAssertTrue(stoppedLane.backend.events.isEmpty)
        // The page keeps what was typed, so Save Device tries again.
        XCTAssertEqual(fixture.store.entryMode, .manual)
        XCTAssertEqual(fixture.store.manualHost, "10.0.0.9")
        XCTAssertEqual(fixture.store.password, "new password")
        XCTAssertTrue(fixture.store.canConfigure)

        fixture.runner.finishAll()
        try await waitUntilStoreState { !fixture.store.coordinator.isDeviceBusy(saved) }
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        XCTAssertEqual(fixture.runner.calls.count, 4)
        XCTAssertEqual(fixture.runner.calls[3].context?.profileID, saved.id)
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, "root@10.0.0.9")
        XCTAssertEqual(try fixture.passwordStore.password(for: saved.keychainAccount), "new password")
    }

    func testADiscoveredAirPortThatIsASavedDeviceUnderAnotherNameUpdatesIt() async throws {
        // Its record has no MAC and another name, so only configure's ACP read ties it to the saved device.
        let mac = "02:aa:bb:cc:dd:ee"
        let den = testDeviceRecord(name: "Den Capsule", ipv4: ["10.0.0.9"], fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([den]),
            testSavedAirportStopResponse(airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        XCTAssertEqual(fixture.store.selectedDevice?.host, "10.0.0.9")
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        let stopped = fixture.runner.calls[1], rerun = fixture.runner.calls[2]
        XCTAssertEqual(stopped.params["saved_airport_macs"], .array([.string(mac)]))
        XCTAssertNotNil(rerun.params["selected_record"])
        XCTAssertEqual(rerun.context?.profileID, saved.id)
        // Discovery found the address; its MAC tied it to the saved device.
        XCTAssertEqual(rerun.params["address_source"], .string("mac"))
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [saved.id])
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.displayName, "Office Capsule")
    }

    func testTheRerunReusesTheFirstRunsLocalNetworkCheck() async throws {
        let mac = "02:aa:bb:cc:dd:ee"
        let checker = FixedLocalNetworkPreflightChecker(status: .allowed)
        let fixture = try await makeStore(responses: [
            testSavedAirportStopResponse(airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ], localNetworkPreflightChecker: checker)
        _ = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        XCTAssertEqual(checker.checkCount, 1)
        XCTAssertEqual(fixture.runner.calls.map { $0.params["macos_local_network_preflight_result"] },
                       [.string("allowed"), .string("allowed")])
    }

    func testAStopAtADeviceForgottenBeforeItsHelperExitsAddsTheAirPortAsNew() async throws {
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            testSavedAirportStopResponse(airportMAC: mac, pauseAfterEvents: true),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        defer { fixture.runner.finishAll() }
        let forgotten = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        let stoppedLane = fixture.store.coordinator.lane(
            for: AddDeviceTarget.manual(ManualDeviceTarget(host: "10.0.0.9")).setupLaneKey(existingProfileID: nil))
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { stoppedLane.backend.events.contains { $0.code == "device_already_saved" } }
        await runQueuedStoreUpdates()

        try await fixture.registry.delete(forgotten)
        fixture.runner.finishAll()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        // Run again once only, as a new device: it cannot stop there a second time.
        let stopped = fixture.runner.calls[0], rerun = fixture.runner.calls[1]
        XCTAssertEqual(fixture.runner.calls.count, 2)
        XCTAssertEqual(stopped.params["saved_airport_macs"], .array([.string(mac)]))
        XCTAssertNil(rerun.params["saved_airport_macs"])
        XCTAssertNil(rerun.params["address_source"])
        XCTAssertEqual(rerun.context?.profileID, stopped.context?.profileID)
        XCTAssertNil(rerun.context?.airportMAC)
        XCTAssertEqual(rerun.params["debug_logging"], .bool(false))
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [try XCTUnwrap(stopped.context?.profileID)])
        XCTAssertNotEqual(fixture.store.savedProfile?.id, forgotten.id)
        XCTAssertEqual(fixture.store.savedProfile?.network.airportMAC, mac)
    }

    func testAStopAfterTurningSSHOnRunsTheAddAgainAsTheSavedDevice() async throws {
        // ACP did not name the AirPort before SSH was off; the confirmed run's SSH probe did.
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            Self.sshConfirmationRequired(),
            testSavedAirportStopResponse(airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "new password"
        fixture.store.runConfigure()
        try await waitUntilStoreState {
            fixture.store.state == .awaitingConfirmation &&
            fixture.store.coordinator.readyConfirmation != nil
        }

        fixture.store.coordinator.confirmPending()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        XCTAssertEqual(fixture.runner.calls.count, 3)
        let confirmed = fixture.runner.calls[1], rerun = fixture.runner.calls[2]
        XCTAssertEqual(confirmed.params["confirmation_id"], .string("confirm-ssh"))
        XCTAssertEqual(confirmed.params["saved_airport_macs"], .array([.string(mac)]))
        // SSH is on now: the saved device's run asks nothing again.
        XCTAssertNil(rerun.params["confirmation_id"])
        XCTAssertNil(rerun.params["saved_airport_macs"])
        XCTAssertEqual(rerun.context?.profileID, saved.id)
        XCTAssertEqual(fixture.store.savedProfile?.id, saved.id)
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [saved.id])
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, "root@10.0.0.9")
        XCTAssertNil(fixture.store.error)
    }

    func testAnAddOfASavedDeviceSendsNoSavedMACsOrAddressSource() async throws {
        // Configure runs as the saved device, its MAC check included, so it has
        // no saved AirPort to stop at, and no address of it to report.
        let mac = "02:aa:bb:cc:dd:ee"
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([moved]),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac),
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", airportMAC: mac),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        // The suggested reconnect of the AirPort found at a new address.
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        fixture.store.reconnectSuggestedProfile()
        XCTAssertEqual(fixture.store.reconnectProfileID, saved.id)
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        fixture.store.clearHandoffs()
        // Manual Address of the address it is saved at now.
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }

        let adds = Array(fixture.runner.calls.dropFirst())
        XCTAssertEqual(adds.map(\.operation), ["configure", "configure"])
        for add in adds {
            XCTAssertEqual(add.context?.profileID, saved.id)
            XCTAssertEqual(add.context?.airportMAC, mac)
            XCTAssertNil(add.params["saved_airport_macs"])
            XCTAssertNil(add.params["address_source"])
        }
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [saved.id])
    }

    func testAStopWithoutAUsableMACFailsTheAdd() async throws {
        // Configure always names the AirPort; without its MAC the add has no
        // saved device to run as, so it ends with configure's own message.
        for details: JSONValue? in [nil, .object(["airport_mac": .string("not a MAC")])] {
            let fixture = try await makeStore(responses: [
                .init(events: [
                    BackendEvent(type: "error", operation: "configure", code: "device_already_saved",
                                 message: "This AirPort is already saved.", details: details)
                ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
            ])
            let saved = try await saveOfficeCapsule(in: fixture, airportMAC: "02:aa:bb:cc:dd:ee")
            fixture.store.startManualEntry()
            fixture.store.manualHost = "10.0.0.9"
            fixture.store.password = "new password"

            fixture.store.runConfigure()
            try await waitUntilStoreState { fixture.store.state == .failed && !fixture.store.isRunning }

            XCTAssertEqual(fixture.runner.calls.count, 1, "\(String(describing: details))")
            XCTAssertEqual(fixture.store.error?.code, "device_already_saved")
            XCTAssertEqual(fixture.store.error?.message, "This AirPort is already saved.")
            XCTAssertFalse(fixture.store.isAdding)
            XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, saved.host)
        }
    }

    func testAnAddSendsNoSavedMACsWhenNoDeviceIsSaved() async throws {
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.9")
        ])
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "secret"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil }

        XCTAssertNil(fixture.runner.calls.first?.params["saved_airport_macs"])
    }

    func testASaveRefusedBecauseTheAirPortIsAnotherSavedDeviceNamesIt() async throws {
        // Configure did not stop at it, as when it was saved while this add ran.
        let mac = "02:aa:bb:cc:dd:ee"
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: mac)
        ])
        let saved = try await saveOfficeCapsule(in: fixture, airportMAC: mac)
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "new password"

        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.state == .failed }

        XCTAssertEqual(fixture.store.error?.message, L10n.format("add_device.error.already_saved", "Office Capsule"))
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [saved.id])
        XCTAssertEqual(fixture.registry.profile(id: saved.id)?.host, saved.host)
    }

    func testAnAddressClashAtSaveTimeKeepsTheRegistrysMessage() async throws {
        // A saved device got this address while the add ran; it may be another AirPort.
        let fixture = try await makeStore(responses: [
            testConfigureResponse(host: "root@10.0.0.9", airportMAC: "02:aa:bb:cc:dd:ff", pauseBeforeEvents: true)
        ])
        defer { fixture.runner.finishAll() }
        fixture.store.startManualEntry()
        fixture.store.manualHost = "10.0.0.9"
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }
        let other = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.9", airportMAC: "02:aa:bb:cc:dd:ee"),
            discoveredDevice: nil, passwordState: .available, preferredID: "other")

        fixture.runner.finishAll()
        try await waitUntilStoreState { fixture.store.state == .failed }

        let message = try XCTUnwrap(fixture.store.error?.message)
        XCTAssertNotEqual(message, L10n.format("add_device.error.already_saved", other.title))
        XCTAssertTrue(message.contains("host"), message)
        XCTAssertEqual(fixture.registry.profiles.map(\.id), [other.id])
    }

    /// Configure's answer while SSH is off: it asks to turn SSH on, which restarts the AirPort.
    private static func discoverFailure() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(type: "error", operation: "discover", code: "bonjour_failed", message: "mDNS failed")
        ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
    }

    private static func discoverSuccess() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(type: "result", operation: "discover", ok: true,
                payload: testDiscoverPayload(records: [testDeviceRecord(ipv4: ["10.0.0.5"])]))
        ])
    }

    private static func linkLocalOnlyFailure() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(type: "error", operation: "configure", code: "device_link_local_only",
                         message: "Selected device only advertised link-local addresses, and none answered from this computer.")
        ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
    }

    private static func configureFailure() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(type: "error", operation: "configure", code: "ssh_failed", message: "SSH failed")
        ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
    }

    /// Finds the lone device and fails adding it, leaving the page on `.failed`.
    private func failAnAdd(in fixture: StoreFixture) async throws {
        fixture.store.runDiscover()
        try await waitUntilStoreState {
            fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy
        }
        fixture.store.password = "secret"
        fixture.store.runConfigure()
        try await waitUntilStoreState {
            fixture.store.state == .failed && !fixture.store.isRunning && !fixture.store.coordinator.appLane.isBusy
        }
        XCTAssertEqual(fixture.store.error?.operation, "configure")
    }

    private static func sshConfirmationRequired() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(
                type: "error",
                operation: "configure",
                code: "confirmation_required",
                message: "SSH is closed.",
                details: .object([
                    "confirmation_id": .string("confirm-ssh"),
                    "presentation_id": .string("configure.enable_ssh_reboot"),
                    "presentation_values": .object(["device_name": .string("Office Capsule")])
                ])
            )
        ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
    }

    /// A saved "Office Capsule" at 10.0.0.2 with debug logging on, unlike new devices.
    private func saveOfficeCapsule(
        in fixture: StoreFixture,
        airportMAC: String
    ) async throws -> DeviceProfile {
        var profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", airportMAC: airportMAC),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "office"
        )
        profile.displayName = "Office Capsule"
        profile.settings.debugLogging = true
        profile = try await fixture.registry.updateProfile(profile)
        try fixture.passwordStore.save("old password", for: profile.keychainAccount)
        return profile
    }

    func testSelectingSharedDiscoveryDeviceFromOverviewPromptsForPasswordWithoutRediscovering() async throws {
        let discovered = testDiscoveredDevice(
            name: "Office Capsule",
            host: "10.0.0.2",
            model: "TimeCapsule6,116"
        )
        let fixture = try await makeStore(responses: [
            testDiscoverResponse(devices: [discovered])
        ])
        fixture.store.discovery.refresh(timeout: 6)
        try await waitUntilStoreState { fixture.store.discovery.state == .ready }
        let device = try XCTUnwrap(fixture.store.discovery.devices.first)

        fixture.store.select(device)

        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertEqual(fixture.store.devices, [device])
        XCTAssertEqual(fixture.store.selectedDeviceID, device.id)
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.2")
        XCTAssertEqual(fixture.runner.calls.count, 1)
    }

    func testSharedDiscoverySelectionKeepsListOrderAndPreselectsClickedDevice() async throws {
        let firstPayload = testDiscoveredDevice(
            id: "bonjour:first",
            name: "First Capsule",
            host: "10.0.0.2",
            hostname: "first.local.",
            fullname: "First Capsule._airport._tcp.local."
        )
        let secondPayload = testDiscoveredDevice(
            id: "bonjour:second",
            name: "Second Capsule",
            host: "10.0.0.3",
            hostname: "second.local.",
            fullname: "Second Capsule._airport._tcp.local."
        )
        let fixture = try await makeStore(responses: [
            .init(events: [
                BackendEvent(
                    type: "result",
                    operation: "discover",
                    ok: true,
                    payload: testDiscoverPayload(records: [], devices: [firstPayload, secondPayload])
                )
            ])
        ])
        fixture.store.discovery.refresh(timeout: 6)
        try await waitUntilStoreState { fixture.store.discovery.state == .ready }
        let first = fixture.store.discovery.devices[0]
        let second = fixture.store.discovery.devices[1]

        fixture.store.select(second)

        XCTAssertEqual(fixture.store.state, .passwordEntry)
        XCTAssertEqual(fixture.store.devices, [first, second])
        XCTAssertEqual(fixture.store.selectedDeviceID, second.id)
        XCTAssertEqual(fixture.store.hostFieldText, "10.0.0.3")
        XCTAssertEqual(fixture.runner.calls.count, 1)
    }

    func testConflictingSavedHardwareStopsBeforeConfigureAndPreservesProfiles() async throws {
        let record = testDeviceRecord(ipv4: ["10.0.0.9"], airportMAC: "02:aa:bb:cc:dd:ee")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([record])
        ])
        // Legacy/imported registries can already contain conflicting identities.
        // Ordinary checkups now reject introducing this state.
        var imported: [DeviceProfile] = []
        for (id, host) in [("first", "10.0.0.2"), ("second", "10.0.0.3")] {
            var profile = try await fixture.registry.storeTestProfile(configuredDevice: testConfiguredDevice(host: host),
                discoveredDevice: nil, passwordState: .available, preferredID: id)
            profile.network.airportMAC = "02:aa:bb:cc:dd:ee"
            imported.append(profile)
        }
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode(imported).write(to: fixture.registry.registryURL)
        await fixture.registry.load()
        let originals = fixture.registry.profiles
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        fixture.store.password = "pw"
        fixture.store.runConfigure()
        XCTAssertEqual(fixture.store.state, .failed)
        XCTAssertEqual(fixture.store.error?.message, L10n.string("discovery.identity_conflict"))
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["discover"])
        XCTAssertEqual(fixture.registry.profiles, originals)
    }

    func testClickingASavedDeviceKeepsTheReconnectChoice() async throws {
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let den = testDeviceRecord(name: "Den Capsule", hostname: "den-capsule.local.", ipv4: ["10.0.0.3"],
                                   fullname: "Den Capsule._airport._tcp.local.")
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([moved, den]),
            testConfigureResponse(host: "10.0.0.9")
        ])
        let original = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        let savedDen = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.3"),
            discoveredDevice: DiscoveredDevice(record: try den.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "den")
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let movedDevice = try XCTUnwrap(fixture.store.devices.first { $0.host == "10.0.0.9" })
        let denDevice = try XCTUnwrap(fixture.store.devices.first { $0.host == "10.0.0.3" })
        fixture.store.select(movedDevice)
        fixture.store.reconnectSuggestedProfile()
        XCTAssertEqual(fixture.store.reconnectProfileID, original.id)
        fixture.store.password = "new password"

        fixture.store.select(denDevice)
        XCTAssertEqual(fixture.store.profileToOpen?.id, savedDen.id)
        fixture.store.clearHandoffs()

        // Back from Den's page, Save Device still reconnects the moved AirPort.
        XCTAssertEqual(fixture.store.reconnectProfileID, original.id)
        XCTAssertEqual(fixture.store.selectedDeviceID, movedDevice.id)
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil && !fixture.store.isRunning }
        XCTAssertEqual(fixture.store.savedProfile?.id, original.id)
        XCTAssertEqual(fixture.runner.calls[1].context?.profileID, original.id)
        XCTAssertEqual(fixture.registry.profiles.count, 2)
    }

    func testAnUnsupportedModelSharingASavedNameIsNeverSuggested() async throws {
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let express = testDiscoveredDevice(id: "bonjour:express", host: "10.0.0.9", syap: "115", supportedModel: false, selectedRecord: moved)
        let fixture = try await makeStore(responses: [testDiscoverResponse([moved], devices: [express])])
        let original = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        XCTAssertNil(original.network.airportMAC)
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }

        fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
        XCTAssertEqual(fixture.store.state, .unsupported)

        XCTAssertNil(fixture.store.suggestedProfile)
        fixture.store.reconnectSuggestedProfile()
        XCTAssertNil(fixture.store.reconnectProfileID)
        // The saved device's page must not offer to move it onto the Express.
        XCTAssertNil(fixture.store.discovery.staleEndpointNotice(for: original))
    }

    func testAnUnsupportedModelSharingTheNameLeavesAMovedDeviceUnsuggested() async throws {
        // Two devices answering to the name means the name proves neither.
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let twin = testDeviceRecord(ipv4: ["10.0.0.40"])
        let express = testDiscoveredDevice(id: "bonjour:express", host: "10.0.0.40", syap: "115", supportedModel: false, selectedRecord: twin)
        let capsule = testDiscoveredDevice(id: "bonjour:office", host: "10.0.0.9", supportedModel: true, selectedRecord: moved)
        let fixture = try await makeStore(responses: [testDiscoverResponse([moved, twin], devices: [capsule, express])])
        let original = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }

        fixture.store.select(try XCTUnwrap(fixture.store.devices.first { !$0.isUnsupportedModel }))

        XCTAssertNil(fixture.store.suggestedProfile)
        XCTAssertNil(fixture.store.discovery.staleEndpointNotice(for: original))
    }

    func testNameOnlyReconnectRequiresChoiceAndPreservesProfileArtifacts() async throws {
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let fixture = try await makeStore(responses: [
            testDiscoverResponse([moved]),
            testConfigureResponse(host: "10.0.0.9")
        ])
        let original = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        try fixture.passwordStore.save("old password", for: original.keychainAccount)
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
        let device = try XCTUnwrap(fixture.store.devices.first)
        fixture.store.select(device)
        XCTAssertNil(fixture.store.savedProfile)
        XCTAssertNil(fixture.store.reconnectProfileID)
        XCTAssertEqual(fixture.store.suggestedProfile?.id, original.id)
        var reconnectChanges: [DeviceProfile.ID?] = []
        let subscription = fixture.store.$reconnectProfileID.sink { reconnectChanges.append($0) }
        fixture.store.reconnectSuggestedProfile()
        XCTAssertEqual(reconnectChanges, [nil, original.id])
        XCTAssertEqual(fixture.store.reconnectProfileID, original.id)
        XCTAssertEqual(fixture.store.reconnectMessage, L10n.format("discovery.reconnect_selected", original.title))
        fixture.store.password = "new password"
        fixture.store.runConfigure()
        try await waitUntilStoreState { fixture.store.savedProfile != nil }
        XCTAssertEqual(fixture.store.savedProfile?.id, original.id)
        // The page starts over once the device is saved, which ends the reconnect choice.
        XCTAssertNil(fixture.store.reconnectProfileID)
        XCTAssertEqual(reconnectChanges, [nil, original.id, nil])
        XCTAssertNil(fixture.store.reconnectMessage)
        XCTAssertEqual(fixture.store.savedProfile?.configPath, original.configPath)
        XCTAssertEqual(fixture.store.savedProfile?.keychainAccount, original.keychainAccount)
        XCTAssertEqual(fixture.registry.profiles.count, 1)
        XCTAssertEqual(try fixture.passwordStore.password(for: original.keychainAccount), "new password")
        fixture.store.select(device)
        XCTAssertNil(fixture.store.reconnectProfileID)
        withExtendedLifetime(subscription) {}
    }

    func testSameNameHardwarePeersCannotSuggestOneLegacyProfileUntilRefreshRemovesPeer() async throws {
        for sharedField in ["hostname", "fullname"] {
            for reverse in [false, true] {
                let first = testDeviceRecord(hostname: "shared.local.", ipv4: ["10.0.0.9"],
                    fullname: "Shared._airport._tcp.local.", airportMAC: "02:aa:bb:cc:dd:ee")
                let second = testDeviceRecord(hostname: sharedField == "hostname" ? "shared.local." : "other.local.",
                    ipv4: ["10.0.0.10"], fullname: sharedField == "fullname" ? "Shared._airport._tcp.local." : "Other._airport._tcp.local.",
                    airportMAC: "02:aa:bb:cc:dd:ff")
                let records = reverse ? [second, first] : [first, second]
                let fixture = try await makeStore(responses: [
                    .init(events: [BackendEvent(type: "result", operation: "discover", ok: true,
                        payload: testDiscoverPayload(records: records))]),
                    testDiscoverResponse([first])
                ])
                let legacy = try await fixture.registry.storeTestProfile(
                    configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
                    discoveredDevice: DiscoveredDevice(record: try testDeviceRecord(hostname: "shared.local.",
                        fullname: "Shared._airport._tcp.local.").decode(BonjourResolvedServicePayload.self), index: 0),
                    passwordState: .available, preferredID: "legacy")
                fixture.store.runDiscover()
                try await waitUntilStoreState { fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy }
                XCTAssertEqual(fixture.store.devices.count, 2)
                for device in fixture.store.devices {
                    fixture.store.select(device)
                    XCTAssertNil(fixture.store.suggestedProfile, "\(sharedField), reversed: \(reverse)")
                    fixture.store.reconnectSuggestedProfile()
                    XCTAssertNil(fixture.store.reconnectProfileID)
                }
                XCTAssertEqual(fixture.registry.profiles, [legacy])
                fixture.store.runDiscover()
                try await waitUntilStoreState { fixture.store.state == .discoveryReady && fixture.store.devices.count == 1 }
                fixture.store.select(try XCTUnwrap(fixture.store.devices.first))
                XCTAssertEqual(fixture.store.suggestedProfile?.id, legacy.id)
                fixture.store.reconnectSuggestedProfile()
                XCTAssertEqual(fixture.store.reconnectProfileID, legacy.id)
            }
        }
    }

    func testReconnectFeedbackClearsWhenTheSelectionIsChangedOrReset() async throws {
        let moved = testDeviceRecord(ipv4: ["10.0.0.9"])
        let response = StoreTestRunner.Response(events: [BackendEvent(type: "result", operation: "discover", ok: true,
            payload: testDiscoverPayload(records: [moved]))])
        let fixture = try await makeStore(responses: [response, response])
        _ = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: DiscoveredDevice(record: try testDeviceRecord().decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available, preferredID: "existing")
        fixture.store.runDiscover()
        try await waitUntilStoreState { fixture.store.state == .discoveryReady && !fixture.store.coordinator.appLane.isBusy }
        let device = try XCTUnwrap(fixture.store.devices.first)
        for clear in [ { fixture.store.select(device) }, { fixture.store.startManualEntry() }, { fixture.store.reset() } ] {
            fixture.store.select(device)
            fixture.store.reconnectSuggestedProfile()
            XCTAssertNotNil(fixture.store.reconnectMessage)
            clear()
            XCTAssertNil(fixture.store.reconnectMessage)
            XCTAssertNil(fixture.store.reconnectProfileID)
        }
        fixture.store.select(device)
        fixture.store.reconnectSuggestedProfile()
        XCTAssertNotNil(fixture.store.reconnectMessage)
        fixture.store.runDiscover()
        XCTAssertNil(fixture.store.reconnectMessage)
        try await waitUntilStoreState { fixture.store.state == .discoveryReady }
    }

    func testAddDeviceErrorBoxShowsOnlyActionsTheFlowCarriesOut() async throws {
        let fixture = try await makeStore(responses: [])
        let recovery = try recoveryValue(
            title: "The device reported an error",
            actions: [],
            actionIDs: ["open_system_settings", "replace_password"],
            localizationKey: "remote_error"
        ).decode(BackendRecoveryPayload.self)
        let error = BackendErrorViewModel(operation: "configure", code: "remote_error", message: "failed", recovery: recovery)

        // The helper suggests Checkup (recoveryValue's default), which Add Device cannot run.
        let shown = RecoveryActionMapper.actions(for: error) { fixture.store.recoveryAction($0) != nil }.map(\.kind)

        XCTAssertFalse(shown.contains(.runCheckup))
        XCTAssertEqual(shown, [.openSystemSettings, .replacePassword, .retry, .copyDiagnostics])
        fixture.store.recoveryAction(.replacePassword)?()
        XCTAssertEqual(fixture.store.state, .passwordEntry)
    }

    private typealias StoreFixture = (
        store: AddDeviceFlowStore,
        runner: PausingStoreTestRunner,
        registry: DeviceRegistryStore,
        passwordStore: InMemoryPasswordStore
    )

    @MainActor
    private final class ClickedDevice {
        var device: DiscoveredDevice?
        var subscription: AnyCancellable?
    }

    /// Clicks a device the moment discovery publishes its next result, before
    /// the page's own observers have run: the earliest a click can land.
    private func selectOnDiscoveryResult(
        _ fixture: StoreFixture,
        _ pick: @escaping @MainActor (DeviceDiscoveryStore) -> DiscoveredDevice?
    ) -> ClickedDevice {
        let clicked = ClickedDevice()
        let discovery = fixture.store.discovery
        clicked.subscription = discovery.$state.dropFirst().sink { state in
            MainActor.assumeIsolated {
                guard state == .ready, clicked.device == nil, let device = pick(discovery) else {
                    return
                }
                clicked.device = device
                fixture.store.select(device)
            }
        }
        return clicked
    }

    private func failedConfigureResponse() -> StoreTestRunner.Response {
        .init(events: [
            BackendEvent(type: "error", operation: "configure", code: "remote_error", message: "not reachable")
        ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
    }

    private func officeCapsule() -> JSONValue {
        testDiscoveredDevice(id: "bonjour:office", name: "Office Capsule", host: "10.0.0.2", supportedModel: true)
    }

    private func denCapsule() -> JSONValue {
        testDiscoveredDevice(id: "bonjour:den", name: "Den Capsule", host: "10.0.0.3", supportedModel: true)
    }

    private func makeStore(
        responses: [StoreTestRunner.Response],
        localNetworkPreflightChecker: LocalNetworkPreflightChecking? = nil,
        urlOpener: URLOpening = WorkspaceURLOpener()
    ) async throws -> StoreFixture {
        let temp = try TemporaryDirectory()
        let registry = DeviceRegistryStore(applicationSupportURL: temp.url)
        await registry.load()
        let runner = PausingStoreTestRunner(responses: responses)
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let passwordStore = InMemoryPasswordStore()
        let store = AddDeviceFlowStore(
            coordinator: coordinator,
            registry: registry,
            passwordStore: passwordStore,
            localNetworkPreflightChecker: localNetworkPreflightChecker,
            urlOpener: urlOpener
        )
        return (store, runner, registry, passwordStore)
    }
}
