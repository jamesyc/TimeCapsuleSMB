import SwiftUI
import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class DeviceDashboardViewSmokeTests: XCTestCase {
    func testRendersEveryDashboardTabInIdleState() async throws {
        let fixture = try await AppViewFixture()
        let profile = try await fixture.saveProfile(id: "device-one")
        let session = fixture.dashboardSession(for: profile)

        for tab in DeviceDashboardTab.allCases {
            session.selectedTab = tab
            try assertRendersNonBlank(dashboardView(fixture: fixture, profile: profile, session: session))
        }
    }

    func testSavedNoticeNamesTheDeviceOnlyWhenJustSaved() async throws {
        let fixture = try await AppViewFixture()
        let profile = try await fixture.saveProfile(id: "device-one")
        let session = fixture.dashboardSession(for: profile)
        let notice = L10n.format("add_device.saved", profile.title)

        for tab in DeviceDashboardTab.allCases {
            session.selectedTab = tab
            let saved = devicePageTexts(dashboardView(fixture: fixture, profile: profile, session: session, justSaved: true))
            XCTAssertEqual(saved.filter { $0 == notice }.count, 1, "\(tab)")
            let plain = devicePageTexts(dashboardView(fixture: fixture, profile: profile, session: session))
            XCTAssertFalse(plain.contains(notice), "\(tab)")
        }
    }

    func testRendersStaleEndpointNoticeAcrossEveryDashboardTab() async throws {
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
        let fixture = try await AppViewFixture(responses: [
            testDiscoverResponse([currentRecord])
        ], discoveryWaitsForReadiness: false)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", airportMAC: "02:aa:bb:cc:dd:ee"),
            discoveredDevice: try DiscoveredDevice(record: oldRecord.decode(BonjourResolvedServicePayload.self), index: 0),
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.appStore.deviceDiscovery.startMonitoring()
        try await waitUntilStoreState { fixture.appStore.deviceDiscovery.state == .ready }
        let session = fixture.dashboardSession(for: profile)

        for tab in DeviceDashboardTab.allCases {
            session.selectedTab = tab
            XCTAssertNotNil(session.staleEndpointNotice(for: profile))
            try assertRendersNonBlank(dashboardView(fixture: fixture, profile: profile, session: session))
        }
    }

    func testRendersInstallDeployingConfirmationFailedAndCompletedStates() async throws {
        try await renderInstallState(
            responses: [
                .init(
                    events: [BackendEvent(type: "stage", operation: "deploy", stage: "upload_smbd")],
                    pauseAfterEvents: true
                )
            ],
            expectedState: .deploying
        )
        try await renderInstallState(
            responses: [
                .init(events: [
                    BackendEvent(
                        type: "error",
                        operation: "deploy",
                        code: "confirmation_required",
                        message: "Deployment needs confirmation.",
                        details: .object(["confirmation_id": .string("confirm-1")])
                    )
                ])
            ],
            expectedState: .awaitingConfirmation
        )
        try await renderInstallState(
            responses: [
                .init(events: [
                    BackendEvent(type: "error", operation: "deploy", code: "remote_error", message: "Upload failed.")
                ])
            ],
            expectedState: .deployFailed
        )
        try await renderInstallState(
            responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload())
                ])
            ],
            expectedState: .deployed
        )
        // A NetBSD 4 install adds the boot hook warning and its button.
        try await renderInstallState(
            responses: [
                .init(events: [
                    BackendEvent(
                        type: "result",
                        operation: "deploy",
                        ok: true,
                        payload: testDeployResultPayload(payloadFamily: "netbsd4_samba4", netbsd4: true)
                    )
                ])
            ],
            expectedState: .deployed,
            payloadFamily: "netbsd4_samba4"
        )
    }

    func testRendersCheckupRunningPassedWarningFailedAndRunFailedStates() async throws {
        try await renderCheckupState(
            responses: [
                .init(
                    events: [BackendEvent(type: "stage", operation: "doctor", stage: "run_checks")],
                    pauseAfterEvents: true
                )
            ],
            expectedState: .running
        )
        try await renderCheckupState(
            responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                        testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                    ]))
                ])
            ],
            expectedState: .passed
        )
        try await renderCheckupState(
            responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                        testDoctorCheck(status: "WARN", message: "SMB needs attention", domain: "device")
                    ]))
                ])
            ],
            expectedState: .warning
        )
        try await renderCheckupState(
            responses: [
                .init(events: [
                    BackendEvent(type: "result", operation: "doctor", ok: false, payload: testDoctorPayload(fatal: true, checks: [
                        testDoctorCheck(status: "FAIL", message: "smbd is not running", domain: "device")
                    ]))
                ])
            ],
            expectedState: .failed
        )
        try await renderCheckupState(
            responses: [
                .init(events: [
                    BackendEvent(type: "error", operation: "doctor", code: "auth_failed", message: "Password rejected.")
                ])
            ],
            expectedState: .runFailed
        )
    }

    func testRendersMaintenanceWorkflowIdleAndResultStates() async throws {
        let idleFixture = try await AppViewFixture()
        let idleProfile = try await idleFixture.saveProfile(id: "device-one")
        let idleSession = idleFixture.dashboardSession(for: idleProfile)
        idleSession.selectedTab = .maintenance
        for workflow in MaintenanceWorkflowAvailability.workflows(for: idleProfile) {
            idleSession.maintenanceStore.selectedWorkflow = workflow
            try assertRendersNonBlank(dashboardView(fixture: idleFixture, profile: idleProfile, session: idleSession))
        }

        let netbsd4 = try await AppViewFixture()
        let netbsd4Profile = try await netbsd4.saveProfile(id: "netbsd4-device", payloadFamily: "netbsd4_samba4")
        let netbsd4Session = netbsd4.dashboardSession(for: netbsd4Profile)
        netbsd4Session.selectedTab = .maintenance
        for workflow in MaintenanceWorkflowAvailability.workflows(for: netbsd4Profile) {
            netbsd4Session.maintenanceStore.selectedWorkflow = workflow
            try assertRendersNonBlank(dashboardView(fixture: netbsd4, profile: netbsd4Profile, session: netbsd4Session))
        }

        let activation = try await AppViewFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: false))
            ])
        ])
        let activationProfile = try await activation.saveProfile(id: "activation-device")
        let activationSession = activation.dashboardSession(for: activationProfile)
        activationSession.maintenanceStore.runActivation(password: "pw", profile: activationProfile)
        try await waitUntilStoreState { activationSession.maintenanceStore.activateState == .succeeded }
        activationSession.selectedTab = .maintenance
        try assertRendersNonBlank(dashboardView(fixture: activation, profile: activationProfile, session: activationSession))

        let fsck = try await AppViewFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "fsck", ok: true, payload: testFsckListPayload(targets: [
                    testFsckTargetPayload(name: "Data")
                ]))
            ])
        ])
        let fsckProfile = try await fsck.saveProfile(id: "fsck-device")
        let fsckSession = fsck.dashboardSession(for: fsckProfile)
        fsckSession.maintenanceStore.refreshFsckTargets(password: "pw", profile: fsckProfile)
        try await waitUntilStoreState { fsckSession.maintenanceStore.fsckState == .listReady }
        fsckSession.selectedTab = .maintenance
        try assertRendersNonBlank(dashboardView(fixture: fsck, profile: fsckProfile, session: fsckSession))
    }

    func testRendersSettingsPasswordReplacementAttention() async throws {
        let fixture = try await AppViewFixture()
        let profile = try await fixture.saveProfile(id: "device-one", passwordState: .missing, password: nil)
        let session = fixture.dashboardSession(for: profile)

        session.runCheckup(profile: profile)
        session.profileEditorStore.replacementPassword = "new-password"

        XCTAssertEqual(session.selectedTab, .settings)
        try assertRendersNonBlank(dashboardView(fixture: fixture, profile: profile, session: session))
    }

    private func renderInstallState(
        responses: [StoreTestRunner.Response],
        expectedState: DeployWorkflowState,
        payloadFamily: String = "netbsd6_samba4"
    ) async throws {
        let runner = PausingStoreTestRunner(responses: responses)
        let fixture = try await AppViewFixture(runner: runner)
        let profile = try await fixture.saveProfile(id: "device-one", payloadFamily: payloadFamily)
        let session = fixture.dashboardSession(for: profile)

        session.runInstall(profile: profile)
        if expectedState != .deploying {
            try await waitUntilStoreState { session.deployStore.state == expectedState }
        }

        XCTAssertEqual(session.deployStore.state, expectedState)
        try assertRendersNonBlank(dashboardView(fixture: fixture, profile: profile, session: session))
        runner.finishAll()
    }

    private func renderCheckupState(
        responses: [StoreTestRunner.Response],
        expectedState: DoctorWorkflowState
    ) async throws {
        let runner = PausingStoreTestRunner(responses: responses)
        let fixture = try await AppViewFixture(runner: runner)
        let profile = try await fixture.saveProfile(id: "device-one")
        let session = fixture.dashboardSession(for: profile)

        session.runCheckup(profile: profile)
        if expectedState != .running {
            try await waitUntilStoreState { session.doctorStore.state == expectedState }
        }

        XCTAssertEqual(session.doctorStore.state, expectedState)
        try assertRendersNonBlank(dashboardView(fixture: fixture, profile: profile, session: session))
        runner.finishAll()
    }

    func testBootHookPanelOffersWritePatchOnlyAfterAPlanAndItsButtonsRunTheSteps() async throws {
        let runner = StoreTestRunner(responses: testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch)))
        let fixture = try await AppViewFixture(runner: runner)
        let profile = try await fixture.saveProfile(id: "netbsd4-device", payloadFamily: "netbsd4_samba4")
        let session = fixture.dashboardSession(for: profile)
        let maintenance = session.maintenanceStore
        maintenance.selectedWorkflow = .bootHook
        // The tab alone: the dashboard around it starts device checks of its own.
        let host = LiveHostedView(MaintenanceTab(profile: profile, session: session, showDiagnostics: {}, diagnosticsText: { "" }))
        defer { host.close() }
        func isEnabled(_ label: String) -> Bool? {
            accessibleElements(in: host.contentView).first { $0.text == label }?.isEnabled
        }

        // The boot hook's own options replace the other panels' Advanced Options.
        let texts = accessibleElements(in: host.contentView).map(\.text)
        XCTAssertTrue(texts.contains("Apple Firmware Options"), "\(texts)")
        XCTAssertFalse(texts.contains("Advanced Options"), "\(texts)")
        XCTAssertEqual(isEnabled("Back Up and Inspect"), true)
        XCTAssertEqual(isEnabled("Plan Patch"), false)
        XCTAssertEqual(isEnabled("Write Patch"), false)

        XCTAssertTrue(pressAccessibleControl(in: host.contentView, labeled: "Back Up and Inspect"))
        try await waitUntilStoreState { maintenance.bootHookStore.backup != nil && !maintenance.isBusy }
        try await waitUntilStoreState { isEnabled("Plan Patch") == true }
        XCTAssertEqual(isEnabled("Write Patch"), false)

        XCTAssertTrue(pressAccessibleControl(in: host.contentView, labeled: "Plan Patch"))
        try await waitUntilStoreState { maintenance.bootHookStore.plan != nil && !maintenance.isBusy }
        try await waitUntilStoreState { isEnabled("Write Patch") == true }
        XCTAssertEqual(runner.calls.map { $0.params["action"] }, [.string("backup"), .string("plan")])
        XCTAssertEqual(runner.calls.last?.params["mode"], .string("patch"))
    }

    func testBootHookFirmwareOptionsLockWhileTheBootHookRuns() async throws {
        let runner = PausingStoreTestRunner.pausing(testBootHookResponses(), before: { _ in true })
        defer { runner.finishAll() }
        let fixture = try await AppViewFixture(runner: runner)
        let profile = try await fixture.saveProfile(id: "netbsd4-device", payloadFamily: "netbsd4_samba4")
        let session = fixture.dashboardSession(for: profile)
        let maintenance = session.maintenanceStore
        maintenance.selectedWorkflow = .bootHook
        // An empty field has no text to find it by.
        maintenance.bootHookStore.firmwareVersion = "7.8.1"
        maintenance.bootHookStore.firmwareTemplatePath = "/tmp/firmware.basebinary"
        let host = LiveHostedView(MaintenanceTab(profile: profile, session: session, showDiagnostics: {}, diagnosticsText: { "" }))
        defer { host.close() }
        func enabledStates() -> [Bool] {
            let fields = ["7.8.1", "/tmp/firmware.basebinary", "Choose"]
            return accessibleElements(in: host.contentView).filter { fields.contains($0.text) }.map(\.isEnabled)
        }

        XCTAssertTrue(pressAccessibleControl(in: host.contentView, labeled: "Apple Firmware Options"))
        try await waitUntilStoreState { enabledStates().count == 3 }
        // The template file is the build, so the version field is greyed out beside it.
        XCTAssertEqual(enabledStates(), [false, true, true], "\(accessibleElements(in: host.contentView).map(\.text))")

        XCTAssertTrue(pressAccessibleControl(in: host.contentView, labeled: "Back Up and Inspect"))
        try await waitUntilStoreState { runner.calls.count == 1 && enabledStates() == [false, false, false] }

        runner.finishAll()
        try await waitUntilStoreState { maintenance.bootHookStore.backup != nil && !maintenance.isBusy }
        try await waitUntilStoreState { enabledStates() == [false, true, true] }

        maintenance.bootHookStore.firmwareTemplatePath = ""
        try await waitUntilStoreState { enabledStates() == [true, true] }
    }

    private func dashboardView(
        fixture: AppViewFixture,
        profile: DeviceProfile,
        session: DeviceDashboardSession,
        justSaved: Bool = false
    ) -> some View {
        DeviceDashboardView(
            profile: profile,
            session: session,
            appStore: fixture.appStore,
            justSaved: justSaved,
            appSettingsStore: fixture.appStore.appSettingsStore,
            reachabilityStore: fixture.appStore.reachabilityStore,
            sshAccessStore: fixture.appStore.sshAccessStore,
            operationCoordinator: fixture.appStore.operationCoordinator,
            backend: fixture.appStore.backend,
            showDiagnostics: {}
        )
    }

}
