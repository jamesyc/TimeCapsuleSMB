import XCTest
@testable import TimeCapsuleSMBApp

@MainActor
final class DashboardStoreTests: XCTestCase {
    func testNoDeviceRegistryLeavesNoSelectedProfile() async throws {
        let fixture = try await makeFixture(responses: [])

        XCTAssertEqual(fixture.registry.state, .empty)
        XCTAssertNil(fixture.appStore.selectedProfile)
    }

    func testPrimaryActionDerivesFromPasswordAndRuntimeState() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .missing,
            preferredID: "device-one"
        )

        XCTAssertEqual(fixture.appStore.dashboardSummary(for: profile).primaryAction, .replacePassword)

        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: profile).primaryAction, .runCheckup)

        await fixture.registry.updateRuntimeState(testRuntimeState(source: .doctor, summary: ""), for: profile.id)
        let checked = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: checked).primaryAction, .openSMB)

        await fixture.registry.updateRuntimeState(testRuntimeState(summary: "Install completed."), for: profile.id)
        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: installed).primaryAction, .openSMB)

        await fixture.registry.updateRuntimeState(testRuntimeState(state: .installedUnverified, source: .doctor, verified: false, summary: "warning"), for: profile.id)
        let warning = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: warning).primaryAction, .viewCheckup)
    }

    func testDashboardSummaryChecksAvailabilityWithoutReadingPasswordSecret() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.passwordStore.resetTracking()

        let summary = fixture.appStore.dashboardSummary(for: profile)

        XCTAssertEqual(summary.passwordState, .available)
        XCTAssertEqual(summary.primaryAction, .runCheckup)
        XCTAssertEqual(fixture.passwordStore.passwordReadCount, 0)
        XCTAssertEqual(fixture.passwordStore.availabilityReadCount, 1)
    }

    func testLaunchPasswordStateRefreshDoesNotReadPasswordSecrets() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.passwordStore.resetTracking()

        await fixture.appStore.refreshPasswordStates()

        XCTAssertEqual(fixture.registry.profile(id: profile.id)?.passwordState, .available)
        XCTAssertEqual(fixture.passwordStore.passwordReadCount, 0)
        XCTAssertEqual(fixture.passwordStore.availabilityReadCount, 1)
    }

    func testPrimaryActionsRouteThroughDashboardSession() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload())
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let opener = RecordingURLOpener()
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore, urlOpener: opener)

        session.performPrimaryAction(.runCheckup, profile: profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[0].operation, "doctor")
        XCTAssertEqual(session.selectedTab, .checkup)

        session.performPrimaryAction(.installSMB, profile: profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 2 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[1].operation, "deploy")
        XCTAssertNil(fixture.runner.calls[1].params["dry_run"])
        XCTAssertEqual(session.selectedTab, .install)

        session.performPrimaryAction(.viewCheckup, profile: profile)
        XCTAssertEqual(session.selectedTab, .checkup)

        session.profileEditorStore.replacementPassword = "draft"
        session.performPrimaryAction(.replacePassword, profile: profile)
        XCTAssertEqual(session.selectedTab, .settings)
        XCTAssertEqual(session.profileEditorStore.replacementPassword, "draft")
        XCTAssertNil(session.profileEditorStore.passwordError)

        session.performPrimaryAction(.openSMB, profile: profile)
        XCTAssertEqual(opener.openedURLs.map(\.absoluteString), ["smb://10.0.0.2"])
    }

    func testOpenSMBPrimaryActionUsesBonjourHostnameWhenAvailable() async throws {
        let fixture = try await makeFixture(responses: [])
        let discovered = DiscoveredDevice(
            payload: try testDiscoveredDevice(
                host: "10.0.0.2",
                hostname: "office-capsule.local.",
                fullname: "Office Capsule._airport._tcp.local."
            ).decode(DiscoveredDevicePayload.self),
            index: 0
        )
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: discovered,
            passwordState: .available,
            preferredID: "device-one"
        )
        let opener = RecordingURLOpener()
        let session = DeviceDashboardSession(
            profile: profile,
            appStore: fixture.appStore,
            urlOpener: opener,
            smbAccountResolver: StaticSMBAccountResolver(accounts: [profile.id: "jameschang"])
        )

        session.performPrimaryAction(.openSMB, profile: profile)

        XCTAssertEqual(opener.openedURLs.map(\.absoluteString), ["smb://jameschang@Office%20Capsule._smb._tcp.local"])
    }

    func testRefreshStatusSecondaryActionRunsReachability() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "reachability", ok: true, payload: testReachabilityPayload())
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)

        session.performSecondaryAction(.refreshStatus, profile: profile)
        try await waitUntilStoreState { fixture.appStore.reachabilityStore.snapshot(for: profile) != nil }

        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["reachability"])
        XCTAssertEqual(fixture.runner.calls[0].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(fixture.appStore.reachabilityStore.snapshot(for: profile)?.payload.status, "reachable")
    }

    func testRefreshStatusDoesNotClearSuccessfulDeployTimeline() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "upload_smbd"),
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload(payloadFamily: "netbsd6_samba4"))
            ], pauseAfterEvents: true),
            .init(events: [
                BackendEvent(type: "result", operation: "reachability", ok: true, payload: testReachabilityPayload())
            ])
        ])
        defer { fixture.runner.finishAll() }
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)

        session.runInstall(profile: profile)
        try await waitUntilStoreState { session.deployStore.state == .deployed }
        XCTAssertTrue(fixture.appStore.operationCoordinator.isDeviceBusy(profile))
        fixture.runner.finishAll()
        try await waitUntilStoreState { !fixture.appStore.operationCoordinator.isDeviceBusy(profile) }

        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        let beforeRefresh = InstallWorkflowPresentation(
            state: session.deployStore.state,
            result: session.deployStore.result,
            error: session.deployStore.error,
            events: session.deployStore.events,
            currentStage: session.deployStore.currentStage,
            profile: installed
        )
        XCTAssertEqual(beforeRefresh.timeline?.items.map(\.title), ["Upload smbd", "Done"])

        session.performSecondaryAction(.refreshStatus, profile: installed)
        try await waitUntilStoreState { fixture.appStore.reachabilityStore.snapshot(for: installed) != nil }

        let afterRefresh = InstallWorkflowPresentation(
            state: session.deployStore.state,
            result: session.deployStore.result,
            error: session.deployStore.error,
            events: session.deployStore.events,
            currentStage: session.deployStore.currentStage,
            profile: installed
        )
        XCTAssertEqual(afterRefresh.timeline?.items.map(\.title), ["Upload smbd", "Done"])
        XCTAssertEqual(afterRefresh.timeline?.items.last?.detail, "Samba installation or update completed.")
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["deploy", "reachability"])
    }

    func testDeployFailureRefreshesSSHAccessStatusWithoutSSHSpecificErrorText() async throws {
        let fixture = try await makeFixture(responses: [
            .init(
                events: [
                    BackendEvent.error(
                        operation: "deploy",
                        code: "remote_error",
                        message: "Compatibility check failed."
                    )
                ],
                result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
            ),
            .init(events: [
                BackendEvent(type: "result", operation: "set-ssh", ok: true, payload: testSSHAccessPayload())
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)

        session.runInstall(profile: profile)
        try await waitUntilStoreState {
            fixture.runner.calls.map(\.operation) == ["deploy", "set-ssh"] &&
                fixture.appStore.sshAccessStore.snapshot(for: profile) != nil
        }

        XCTAssertEqual(fixture.runner.calls[1].params["action"], .string("status"))
        XCTAssertEqual(session.sshAccessNotice(for: profile)?.host, "10.0.0.2")
    }

    func testCheckupDoesNotClearSuccessfulDeployTimeline() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "upload_smbd"),
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload(payloadFamily: "netbsd6_samba4"))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)

        session.runInstall(profile: profile)
        // The deploy store reports success before the coordinator releases the
        // device lane; a checkup started in between is rejected as busy.
        try await waitUntilStoreState {
            session.deployStore.state == .deployed && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore)
        }
        session.runCheckup(profile: profile)
        try await waitUntilStoreState { session.doctorStore.state == .passed }

        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        let presentation = InstallWorkflowPresentation(
            state: session.deployStore.state,
            result: session.deployStore.result,
            error: session.deployStore.error,
            events: session.deployStore.events,
            currentStage: session.deployStore.currentStage,
            profile: installed
        )
        XCTAssertEqual(presentation.timeline?.items.map(\.title), ["Upload smbd", "Done"])
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["deploy", "doctor"])
    }

    func testProfileEditorPasswordSaveUpdatesPasswordStateAndClearsDraft() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .missing,
            preferredID: "device-one"
        )
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)
        session.performPrimaryAction(.replacePassword, profile: profile)
        session.profileEditorStore.replacementPassword = "new-password"

        await session.profileEditorStore.save(profile: profile)
        try await waitUntilStoreState { session.profileEditorStore.state == .saved }

        XCTAssertEqual(session.profileEditorStore.replacementPassword, "")
        XCTAssertNil(session.profileEditorStore.passwordError)
        XCTAssertEqual(try fixture.passwordStore.password(for: profile.keychainAccount), "new-password")
        XCTAssertEqual(fixture.registry.profile(id: profile.id)?.passwordState, .available)
    }

    func testProfileEditorPasswordSaveFailureKeepsDraft() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .missing,
            preferredID: "device-one"
        )
        fixture.passwordStore.saveFailure = .save
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)
        session.profileEditorStore.replacementPassword = "new-password"

        await session.profileEditorStore.save(profile: profile)
        try await waitUntilStoreState { session.profileEditorStore.state == .failed }

        XCTAssertEqual(session.profileEditorStore.replacementPassword, "new-password")
        XCTAssertEqual(session.profileEditorStore.passwordError, "In-memory password store save failed.")
        XCTAssertEqual(fixture.registry.profile(id: profile.id)?.passwordState, .missing)
    }

    func testDashboardSessionsAreIsolatedByProfile() async throws {
        let fixture = try await makeFixture(responses: [])
        let first = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let second = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.3"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-two"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)

        let firstSession = dashboard.session(for: first)
        firstSession.selectedTab = .maintenance
        firstSession.profileEditorStore.replacementPassword = "draft"
        firstSession.deployStore.mountWait = "77"
        firstSession.maintenanceStore.selectedWorkflow = .fsck

        let secondSession = dashboard.session(for: second)

        XCTAssertFalse(firstSession === secondSession)
        XCTAssertEqual(secondSession.selectedTab, .overview)
        XCTAssertEqual(secondSession.profileEditorStore.replacementPassword, "")
        XCTAssertEqual(secondSession.deployStore.mountWait, "30")
        XCTAssertEqual(secondSession.maintenanceStore.selectedWorkflow, .activate)
    }

    func testSessionDefaultsComeFromProfileSettingsAndDoNotResetOnSnapshotUpdates() async throws {
        let fixture = try await makeFixture(responses: [])
        var profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        profile.settings = DeviceProfileSettings(
            rsyncEnabled: true,
            internalShareUseDiskRoot: true,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            fruitMetadataNetatalk: true,
            vfsAIOForkEnabled: true,
            debugLogging: true,
            mountWaitSeconds: 45,
            ataIdleSeconds: 0,
            ataStandby: 0
        )
        profile = try await fixture.registry.updateProfile(profile)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        XCTAssertEqual(session.deployStore.rsyncEnabled, true)
        XCTAssertEqual(session.deployStore.internalShareUseDiskRoot, true)
        XCTAssertEqual(session.deployStore.smbBrowseCompatibility, true)
        XCTAssertEqual(session.deployStore.mdnsAdvertiseAFP, true)
        XCTAssertEqual(session.deployStore.anyProtocol, true)
        XCTAssertEqual(session.deployStore.fruitMetadataNetatalk, true)
        XCTAssertEqual(session.deployStore.vfsAIOForkEnabled, true)
        XCTAssertEqual(session.deployStore.debugLogging, true)
        XCTAssertEqual(session.deployStore.ataIdleSeconds, "0")
        XCTAssertEqual(session.deployStore.ataStandby, "0")
        XCTAssertEqual(session.deployStore.mountWait, "45")
        XCTAssertEqual(session.maintenanceStore.mountWait, "45")

        session.deployStore.mountWait = "12"
        await fixture.registry.updateCheckup(DeviceCheckupSnapshot(
            checkedAt: Date(timeIntervalSince1970: 100),
            state: .passed,
            passCount: 1,
            warnCount: 0,
            failCount: 0,
            summary: "healthy"
        ), for: profile.id)

        XCTAssertEqual(session.deployStore.mountWait, "12")
    }

    func testProfileEditorSaveAppliesSettingsBackToSessionDefaults() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        session.profileEditorStore.draft.rsyncEnabled = true
        session.profileEditorStore.draft.internalShareUseDiskRoot = true
        session.profileEditorStore.draft.smbBrowseCompatibility = true
        session.profileEditorStore.draft.mdnsAdvertiseAFP = true
        session.profileEditorStore.draft.anyProtocol = true
        session.profileEditorStore.draft.fruitMetadataNetatalk = true
        session.profileEditorStore.draft.vfsAIOForkEnabled = true
        session.profileEditorStore.draft.debugLogging = true
        session.profileEditorStore.draft.mountWaitSeconds = "64"
        session.profileEditorStore.draft.ataIdleSeconds = "0"
        session.profileEditorStore.draft.ataStandby = "0"

        await session.profileEditorStore.save(profile: profile)
        try await waitUntilStoreState { session.profileEditorStore.state == .saved }

        XCTAssertEqual(session.profileEditorStore.state, .saved)
        XCTAssertEqual(session.deployStore.rsyncEnabled, true)
        XCTAssertEqual(session.deployStore.internalShareUseDiskRoot, true)
        XCTAssertEqual(session.deployStore.smbBrowseCompatibility, true)
        XCTAssertEqual(session.deployStore.mdnsAdvertiseAFP, true)
        XCTAssertEqual(session.deployStore.anyProtocol, true)
        XCTAssertEqual(session.deployStore.fruitMetadataNetatalk, true)
        XCTAssertEqual(session.deployStore.vfsAIOForkEnabled, true)
        XCTAssertEqual(session.deployStore.debugLogging, true)
        XCTAssertEqual(session.deployStore.ataIdleSeconds, "0")
        XCTAssertEqual(session.deployStore.ataStandby, "0")
        XCTAssertEqual(session.deployStore.mountWait, "64")
        XCTAssertEqual(session.maintenanceStore.mountWait, "64")
    }

    func testDeletingProfilePrunesInactiveSession() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        var session: DeviceDashboardSession? = dashboard.session(for: profile)
        weak var weakSession = session
        XCTAssertNotNil(weakSession)
        session = nil

        try await fixture.registry.delete(profile)

        try await waitUntilStoreState { weakSession == nil }
    }

    func testDeletedProfileSessionStaysUntilStartedOperationFinishes() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ], pauseBeforeEvents: true)
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        var session: DeviceDashboardSession? = dashboard.session(for: profile)
        weak var weakSession = session

        session?.runCheckup(profile: profile)
        try await waitUntilStoreState { self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        try await fixture.registry.delete(profile)
        session = nil

        XCTAssertNotNil(weakSession)
        fixture.runner.finishAll()
        try await waitUntilStoreState { !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        try await waitUntilStoreState { weakSession == nil }
    }

    func testOperationRunningOnAnotherDeviceAllowsNewSessionOperation() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ], pauseBeforeEvents: true),
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ])
        ])
        let first = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let second = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.3"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-two"
        )
        try fixture.passwordStore.save("pw1", for: first.keychainAccount)
        try fixture.passwordStore.save("pw2", for: second.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let firstSession = dashboard.session(for: first)
        let secondSession = dashboard.session(for: second)

        firstSession.runCheckup(profile: first)
        try await waitUntilStoreState { self.deviceLaneIsRunning(first, appStore: fixture.appStore) }
        secondSession.runCheckup(profile: second)

        try await waitUntilStoreState { fixture.runner.calls.count == 2 }
        // The second response is not paused, so it may already be done here; the first one stays
        // paused until finishAll(), so passing now proves the second did not wait for the first.
        try await waitUntilStoreState { secondSession.doctorStore.state == .passed }
        XCTAssertTrue(deviceLaneIsRunning(first, appStore: fixture.appStore))
        XCTAssertEqual(Set(fixture.runner.calls.map { $0.context?.profileID }), ["device-one", "device-two"])
        fixture.runner.finishAll()
        try await waitUntilStoreState { !self.deviceLaneIsRunning(first, appStore: fixture.appStore) }
    }

    func testASettingsSaveClearsTheCheckupTabAndTheNextCheckupSendsTheNewSettings() async throws {
        let doctorResult = BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
        ]))
        let fixture = try await makeFixture(responses: [
            .init(events: [doctorResult]),
            .init(events: [BackendEvent(type: "result", operation: "update-config-settings", ok: true)]),
            .init(events: [doctorResult]),
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.appStore.select(profile)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.runCheckup(profile: profile)
        try await waitUntilStoreState {
            session.doctorStore.state == .passed && fixture.registry.profile(id: profile.id)?.lastCheckup != nil
                && !fixture.appStore.operationCoordinator.isDeviceBusy(profile)
        }

        session.profileEditorStore.draft.mdnsAdvertiseAFP = true
        await session.profileEditorStore.save(profile: try XCTUnwrap(fixture.registry.profile(id: profile.id)))
        try await waitUntilStoreState {
            session.profileEditorStore.state == .saved && session.doctorStore.summary == nil
                && fixture.registry.profile(id: profile.id)?.lastCheckup == nil
        }
        XCTAssertEqual(session.doctorStore.state, .idle)

        // A button made before the save still holds the old profile.
        session.runCheckup(profile: profile)
        try await waitUntilStoreState { session.doctorStore.state == .passed }
        let doctorCalls = fixture.runner.calls.filter { $0.operation == "doctor" }
        XCTAssertEqual(doctorCalls.first?.params["mdns_advertise_afp"], .bool(false))
        XCTAssertEqual(doctorCalls.last?.params["mdns_advertise_afp"], .bool(true))
    }

    func testSettingsSavedWhileACheckupRunsDropItsResultWhenItFinishes() async throws {
        let doctorResult = BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
            testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
        ]))
        let fixture = try await makeFixture(responses: [
            .init(events: [doctorResult], pauseBeforeEvents: true),
            .init(events: [doctorResult]),
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.appStore.select(profile)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.runCheckup(profile: profile)
        try await waitUntilStoreState { session.doctorStore.isRunning }
        // The editor's profile write lands after the Checkup started.
        var edited = profile.settings
        edited.mdnsAdvertiseAFP.toggle()
        try await fixture.registry.updateEditableFields(
            DeviceProfileEditableFields(displayName: profile.displayName, settings: edited),
            passwordState: nil, for: profile.id
        )
        XCTAssertTrue(session.doctorStore.isRunning, "a running Checkup is not interrupted")
        fixture.runner.finishAll()

        try await waitUntilStoreState {
            !fixture.appStore.operationCoordinator.isDeviceBusy(profile)
                && fixture.registry.profile(id: profile.id)?.runtimeState?.source == .doctor
                && session.doctorStore.state == .idle
        }
        XCTAssertNil(fixture.registry.profile(id: profile.id)?.lastCheckup)
        XCTAssertNil(session.doctorStore.summary)

        // The next Checkup sends the new settings and keeps its result.
        session.runCheckup(profile: profile)
        try await waitUntilStoreState {
            session.doctorStore.state == .passed && fixture.registry.profile(id: profile.id)?.lastCheckup != nil
        }
        XCTAssertEqual(fixture.runner.calls.last?.params["mdns_advertise_afp"], .bool(edited.mdnsAdvertiseAFP))
    }

    func testSettingsSavedWhileACheckupWaitsForLocalNetworkAreTheOnesItSends() async throws {
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [
            // The editor's save writes the profile's .env first.
            .init(events: [BackendEvent(type: "result", operation: "update-config-settings", ok: true)]),
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ])
        ], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.runCheckup(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        let afp = !profile.settings.mdnsAdvertiseAFP
        session.profileEditorStore.draft.mdnsAdvertiseAFP = afp
        await session.profileEditorStore.save(profile: profile)
        try await waitUntilStoreState { session.profileEditorStore.state == .saved }
        XCTAssertEqual(session.doctorStore.state, .running, "the waiting Checkup stays in view")

        checker.finish(.allowed)
        try await waitUntilStoreState {
            session.doctorStore.state == .passed && fixture.registry.profile(id: profile.id)?.lastCheckup != nil
        }
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["update-config-settings", "doctor"])
        XCTAssertEqual(fixture.runner.calls[1].params["mdns_advertise_afp"], .bool(afp))
        XCTAssertNotNil(session.doctorStore.summary, "its result is kept")
    }

    func testDashboardOperationsUpdateCheckupDeployAndRuntimeSnapshots() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device"),
                    testDoctorCheck(status: "WARN", message: "bonjour missing", domain: "Bonjour")
                ]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload(payloadFamily: "netbsd6_samba4"))
            ], pauseBeforeEvents: true)
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        fixture.appStore.select(profile)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        session.deployStore.rsyncEnabled = true

        session.runCheckup(profile: profile)

        try await waitUntilStoreState {
            session.doctorStore.state == .warning
                && fixture.registry.profile(id: profile.id)?.lastCheckup?.state == .warning
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .installedUnverified
                && !fixture.appStore.operationCoordinator.isDeviceBusy(profile)
        }
        let checked = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(checked.lastCheckup?.state, .warning)
        XCTAssertEqual(checked.lastCheckup?.warnCount, 1)
        XCTAssertEqual(checked.runtimeState?.source, .doctor)
        XCTAssertEqual(checked.runtimeState?.verified, false)
        XCTAssertEqual(fixture.runner.calls[0].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(fixture.runner.calls[0].context?.profileID, profile.id)

        session.runInstall(profile: checked)

        try await waitUntilStoreState {
            session.deployStore.state == .deploying
                && fixture.registry.profile(id: profile.id)?.lastCheckup == nil
                && session.doctorStore.summary == nil
        }
        fixture.runner.finishAll()
        try await waitUntilStoreState {
            session.deployStore.state == .deployed
                && fixture.registry.profile(id: profile.id)?.lastDeployState?.status == .succeeded
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .installedVerified
        }
        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertNil(installed.lastCheckup)
        XCTAssertEqual(installed.lastDeployState?.status, .succeeded)
        XCTAssertEqual(installed.lastDeployState?.payloadFamily, "netbsd6_samba4")
        XCTAssertEqual(installed.lastDeployState?.verified, true)
        XCTAssertEqual(installed.runtimeState?.state, .installedVerified)
        XCTAssertEqual(installed.runtimeState?.payloadFamily, "netbsd6_samba4")
        XCTAssertEqual(installed.runtimeState?.verified, true)
        XCTAssertEqual(installed.settings.rsyncEnabled, true)
        let reopenedSession = DeviceDashboardSession(profile: installed, appStore: fixture.appStore)
        XCTAssertEqual(reopenedSession.deployStore.rsyncEnabled, true)
        XCTAssertNil(fixture.runner.calls[1].params["dry_run"])
        XCTAssertEqual(fixture.runner.calls[1].params["rsync_enabled"], .bool(true))
        XCTAssertEqual(fixture.runner.calls[1].context?.profileID, profile.id)
    }

    func testFailedInstallPersistsUnifiedDeployState() async throws {
        let recovery: JSONValue = .object([
            "title": .string("No HFS volumes found"),
            "message": .string("The device did not report a deployable HFS disk through MaSt."),
            "actions": .array([]),
            "action_ids": .array([]),
            "retryable": .bool(true),
            "suggested_operation": .string("deploy")
        ])
        let failure = "No deployable HFS disk was found after 10 MaSt queries spaced 3 seconds apart."
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "read_mast"),
                BackendEvent(
                    type: "error",
                    operation: "deploy",
                    code: "remote_error",
                    message: failure,
                    debug: .object(["remote_manager_log_tail": .string("manager failed\nno disk")]),
                    recovery: recovery
                )
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        await fixture.registry.updateDeployState(testDeployState(), for: profile.id)
        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        try fixture.passwordStore.save("pw", for: installed.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: installed)

        session.runInstall(profile: installed)

        try await waitUntilStoreState {
            session.deployStore.state == .deployFailed
                && fixture.registry.profile(id: profile.id)?.lastDeployState?.status == .failed
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .installFailed
        }
        let failed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(failed.lastDeployState?.status, .failed)
        XCTAssertEqual(failed.lastDeployState?.stage, "read_mast")
        XCTAssertEqual(failed.lastDeployState?.errorMessage, failure)
        XCTAssertTrue(failed.lastDeployState?.diagnosticText?.contains("remote_manager_log_tail:") == true)
        XCTAssertTrue(failed.lastDeployState?.diagnosticText?.contains("manager failed\n    no disk") == true)
        XCTAssertEqual(failed.lastDeployState?.recovery?.title, "No HFS volumes found")
        XCTAssertEqual(failed.runtimeState?.state, .installFailed)
        XCTAssertEqual(failed.runtimeState?.stage, "read_mast")
        XCTAssertEqual(failed.runtimeState?.errorMessage, failure)
        XCTAssertEqual(failed.runtimeState?.recovery?.title, "No HFS volumes found")
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: failed).displayStatus, .failed)
    }

    func testSuccessfulCheckupAfterFailedInstallUpdatesDeviceRuntimeStateWithoutClearingDeployHistory() async throws {
        let failure = "No deployable HFS disk was found after 10 MaSt queries spaced 3 seconds apart."
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "stage", operation: "deploy", stage: "read_mast"),
                BackendEvent(type: "error", operation: "deploy", code: "remote_error", message: failure)
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "set-ssh", ok: true, payload: testSSHAccessPayload(sshPortReachable: true))
            ], pauseAfterEvents: true),
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        defer { fixture.runner.finishAll() }
        session.runInstall(profile: profile)
        // A failed install also refreshes SSH access status in the background;
        // its result is observable before its lane stops. The device stays
        // free for you meanwhile.
        let recheck = fixture.appStore.operationCoordinator.lane(for: .deviceWorkflow(profile.id, .sshStatus))
        try await waitUntilStoreState {
            session.deployStore.state == .deployFailed
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .installFailed
                && fixture.runner.calls.map(\.operation) == ["deploy", "set-ssh"]
                && fixture.appStore.sshAccessStore.snapshot(for: profile) != nil
        }
        XCTAssertTrue(recheck.isBusy)
        XCTAssertFalse(fixture.appStore.operationCoordinator.isDeviceBusy(profile))
        fixture.runner.finishAll()
        try await waitUntilStoreState { !recheck.isBusy }
        let failed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: failed).displayStatus, .failed)

        session.runCheckup(profile: failed)

        try await waitUntilStoreState {
            session.doctorStore.state == .passed
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .installedVerified
        }
        let recovered = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["deploy", "set-ssh", "doctor"])
        XCTAssertEqual(fixture.runner.calls.last?.context?.profileID, profile.id)
        XCTAssertEqual(recovered.lastDeployState?.status, .failed)
        XCTAssertEqual(recovered.lastDeployState?.errorMessage, failure)
        XCTAssertEqual(recovered.runtimeState?.source, .doctor)
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: recovered).displayStatus, .healthy)
    }

    func testFactoryDeviceCheckupStoresNotInstalledRuntimeStateWithoutFailedSidebarStatus() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(fatal: true, checks: [
                    testDoctorCheck(
                        status: "FAIL",
                        message: "deployed payload config not found; please run deploy to install on your device",
                        domain: "device",
                        code: DoctorSummary.runtimeNotInstalledResultCode
                    )
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        session.runCheckup(profile: profile)

        try await waitUntilStoreState {
            session.doctorStore.state == .failed
                && fixture.registry.profile(id: profile.id)?.runtimeState?.state == .notInstalled
        }
        let checked = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(checked.lastCheckup?.state, .failed)
        XCTAssertEqual(checked.runtimeState?.source, .doctor)
        XCTAssertEqual(checked.runtimeState?.errorCode, DoctorSummary.runtimeNotInstalledResultCode)
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: checked).displayStatus, .readyToInstall)
    }

    func testCheckupDuringARestartKeepsWhatTheDashboardKnew() async throws {
        // Another operation's restart was under way: the device was not checked.
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(fatal: true, checks: [
                    testDoctorCheck(
                        status: "FAIL",
                        message: "The device is restarting: TimeCapsuleSMB asked it to restart 6 seconds ago. Check again in a few minutes.",
                        domain: "device",
                        code: DoctorSummary.deviceRestartingResultCode
                    )
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        session.runCheckup(profile: profile)

        try await waitUntilStoreState { session.doctorStore.state == .failed }
        XCTAssertEqual(session.doctorStore.summary?.deviceRestarting, true)
        // The Checkup tab shows the catalog's line, in the app's language.
        XCTAssertEqual(session.doctorStore.summary?.checks.first?.localizedMessage(),
                       L10n.string("doctor.check.device_restarting"))
        var drained = false
        fixture.registry.enqueueOperationUpdate { drained = true }
        try await waitUntilStoreState { drained }
        let checked = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertNil(checked.lastCheckup)
        XCTAssertNil(checked.runtimeState)
    }

    func testSuccessfulUninstallClearsInstalledSnapshot() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true, payload: testUninstallResultPayload(waited: true, verified: true))
            ], pauseBeforeEvents: true)
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        await fixture.registry.updateDeployState(testDeployState(), for: profile.id)
        await fixture.registry.updateRuntimeState(testRuntimeState(), for: profile.id)
        await fixture.registry.updateCheckup(DeviceCheckupSnapshot(
            checkedAt: Date(timeIntervalSince1970: 130),
            state: .failed,
            passCount: 1,
            warnCount: 0,
            failCount: 1,
            summary: "failed"
        ), for: profile.id)
        let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        try fixture.passwordStore.save("pw", for: installed.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: installed)

        session.performMaintenanceAction(.runUninstall, profile: installed) {}

        try await waitUntilStoreState {
            session.maintenanceStore.uninstallState == .running
                && fixture.registry.profile(id: installed.id)?.lastCheckup == nil
        }
        fixture.runner.finishAll()
        try await waitUntilStoreState {
            session.maintenanceStore.uninstallState == .succeeded
                && fixture.registry.profile(id: installed.id)?.lastDeployState == nil
                && fixture.registry.profile(id: installed.id)?.runtimeState == nil
        }
        XCTAssertNil(fixture.registry.profile(id: installed.id)?.lastDeployState)
        XCTAssertNil(fixture.registry.profile(id: installed.id)?.runtimeState)
        XCTAssertNil(fixture.registry.profile(id: installed.id)?.lastCheckup)
        XCTAssertNil(fixture.runner.calls[0].params["dry_run"])
    }

    func testWipingTheSambaDiskClearsTheInstalledSnapshotAndAnotherDiskKeepsIt() async throws {
        // offer_install: the Samba files were on the wiped disk, so the
        // install is gone, as after Uninstall. Samba files on a USB disk keep it.
        for offerInstall in [true, false] {
            let fixture = try await makeFixture(responses: [
                .init(events: [BackendEvent(type: "result", operation: "wipe-disk", ok: true, payload: .object([
                    "schema_version": .number(1), "disk": .string("sd0"), "volume_name": .string("Data"),
                    "new_volume_uuid": .string("0b000000-0000-0000-0000-000000000003"),
                    "offer_install": .bool(offerInstall),
                    "reboot_requested": .bool(true), "waited": .bool(true), "verified": .bool(true),
                    "summary": .string("The disk was wiped and formatted."), "summary_key": .string("wipe_disk_completed"),
                    "summary_args": .array([]),
                ]))], pauseBeforeEvents: true),
            ])
            let profile = try await fixture.registry.storeTestProfile(
                configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
                discoveredDevice: nil,
                passwordState: .available,
                preferredID: "device-one"
            )
            await fixture.registry.updateDeployState(testDeployState(), for: profile.id)
            await fixture.registry.updateRuntimeState(testRuntimeState(), for: profile.id)
            let installed = try XCTUnwrap(fixture.registry.profile(id: profile.id))
            try fixture.passwordStore.save("pw", for: installed.keychainAccount)
            let dashboard = DashboardStore(appStore: fixture.appStore)
            let session = dashboard.session(for: installed)

            session.performMaintenanceAction(.runWipeDisk, profile: installed) {}
            try await waitUntilStoreState { session.maintenanceStore.wipeDiskState == .running }
            fixture.runner.finishAll()
            try await waitUntilStoreState { session.maintenanceStore.wipeDiskState == .succeeded }
            if offerInstall {
                try await waitUntilStoreState {
                    fixture.registry.profile(id: installed.id)?.lastDeployState == nil
                        && fixture.registry.profile(id: installed.id)?.runtimeState == nil
                }
            } else {
                // A wrong clear would be queued before this: wait for the queue.
                let drained = expectation(description: "queued registry updates ran")
                fixture.registry.enqueueOperationUpdate { drained.fulfill() }
                await fulfillment(of: [drained], timeout: 5)
                XCTAssertNotNil(fixture.registry.profile(id: installed.id)?.lastDeployState)
                XCTAssertNotNil(fixture.registry.profile(id: installed.id)?.runtimeState)
            }
        }
    }

    func testActivationInvalidatesCheckupWhenRunStarts() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "activate", ok: true, payload: testActivationResultPayload(alreadyActive: false))
            ], pauseBeforeEvents: true)
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        await fixture.registry.updateCheckup(DeviceCheckupSnapshot(
            checkedAt: Date(timeIntervalSince1970: 130),
            state: .failed,
            passCount: 1,
            warnCount: 0,
            failCount: 1,
            summary: "failed"
        ), for: profile.id)
        let checked = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        try fixture.passwordStore.save("pw", for: checked.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: checked)

        session.performMaintenanceAction(.runActivation, profile: checked) {}

        try await waitUntilStoreState {
            session.maintenanceStore.activateState == .running
                && fixture.registry.profile(id: checked.id)?.lastCheckup == nil
        }
        fixture.runner.finishAll()
        try await waitUntilStoreState { session.maintenanceStore.activateState == .succeeded }
        XCTAssertNil(fixture.runner.calls[0].params["dry_run"])
    }

    func testCheckupSnapshotUsesStartedProfileWhenSelectionChanges() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ], pauseBeforeEvents: true)
        ])
        let first = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let second = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.3"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-two"
        )
        try fixture.passwordStore.save("pw", for: first.keychainAccount)
        fixture.appStore.select(first)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: first)

        session.runCheckup(profile: first)
        fixture.appStore.select(second)
        fixture.runner.finishAll()

        try await waitUntilStoreState {
            session.doctorStore.state == .passed
                && fixture.registry.profile(id: first.id)?.lastCheckup?.state == .passed
                && fixture.registry.profile(id: first.id)?.runtimeState?.state == .installedVerified
        }
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.lastCheckup?.state, .passed)
        XCTAssertNil(fixture.registry.profile(id: first.id)?.lastDeployState)
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.runtimeState?.source, .doctor)
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.runtimeState?.verified, true)
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.runtimeState?.summary, "")
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.runtimeState?.localizedSummary, "Installed and verified by checkup.")
        XCTAssertNil(fixture.registry.profile(id: second.id)?.lastCheckup)
        XCTAssertNil(fixture.registry.profile(id: second.id)?.lastDeployState)
        XCTAssertNil(fixture.registry.profile(id: second.id)?.runtimeState)
    }

    func testCheckupAsksForLocalNetworkPermissionFirstAndSendsTheAnswer() async throws {
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "ok", domain: "device")
                ]))
            ])
        ], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.runCheckup(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        // Running while macOS answers, and a second click starts nothing.
        XCTAssertEqual(session.doctorStore.state, .running)
        XCTAssertTrue(CheckupPresentation(summary: nil, state: session.doctorStore.state).primaryAction == nil)
        session.runCheckup(profile: profile)
        XCTAssertEqual(checker.checkCount, 1)
        XCTAssertTrue(fixture.runner.calls.isEmpty)

        checker.finish(.denied)
        try await waitUntilStoreState { session.doctorStore.state == .passed }
        XCTAssertEqual(fixture.runner.calls.count, 1)
        XCTAssertEqual(fixture.runner.calls[0].operation, "doctor")
        XCTAssertEqual(fixture.runner.calls[0].params["macos_local_network_preflight_result"], .string("denied"))
    }

    func testCheckupAndEnableSSHNeverWaitForMacOSAtTheSameTime() async throws {
        // Both reach the device: the one asked for second would only be refused
        // once the first starts, so it starts nothing and asks macOS nothing.
        for checkupFirst in [true, false] {
            let checker = GatedLocalNetworkPreflightChecker()
            let fixture = try await makeFixture(responses: [
                .init(events: [
                    checkupFirst
                        ? BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                            testDoctorCheck(status: "PASS", message: "ok", domain: "device")
                        ]))
                        : BackendEvent.error(operation: "set-ssh", code: "local_network_permission_denied", message: "denied")
                ])
            ], checker: checker)
            let profile = try await fixture.registry.storeTestProfile(
                configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
                discoveredDevice: nil,
                passwordState: .available,
                preferredID: "device-one"
            )
            try fixture.passwordStore.save("pw", for: profile.keychainAccount)
            let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

            if checkupFirst {
                session.runCheckup(profile: profile)
                try await waitUntilStoreState { checker.isWaiting }
                session.enableSSHAccess(profile: profile)
                XCTAssertFalse(session.maintenanceStore.sshAccessStore.isPreparing, "checkupFirst")
                // The ignored click leaves the waiting Checkup in view.
                XCTAssertEqual(session.selectedTab, .checkup)
                session.runCheckup(profile: profile)
                XCTAssertEqual(session.selectedTab, .checkup)
            } else {
                session.enableSSHAccess(profile: profile)
                try await waitUntilStoreState { checker.isWaiting }
                session.runCheckup(profile: profile)
                XCTAssertEqual(session.selectedTab, .maintenance)
                // A second click on its own flow shows it again from another tab.
                session.selectedTab = .overview
                session.enableSSHAccess(profile: profile)
                XCTAssertEqual(session.selectedTab, .maintenance)
            }
            XCTAssertEqual(checker.checkCount, 1, "checkupFirst: \(checkupFirst)")

            checker.finish(.denied)
            if checkupFirst {
                try await waitUntilStoreState { session.doctorStore.state == .passed }
                XCTAssertFalse(fixture.runner.calls.contains { $0.operation == "set-ssh" })
                XCTAssertEqual(session.maintenanceStore.sshAccessState, .idle)
            } else {
                try await waitUntilStoreState { session.maintenanceStore.sshAccessStore.error != nil }
                XCTAssertFalse(fixture.runner.calls.contains { $0.operation == "doctor" })
                XCTAssertNotEqual(session.doctorStore.state, .running)
            }
            XCTAssertEqual(checker.checkCount, 1, "checkupFirst: \(checkupFirst)")
        }
    }

    func testEnableSSHAsksForLocalNetworkPermissionFirstAndSendsTheAnswer() async throws {
        // With SSH off, only the app's preflight can show macOS blocking ACP.
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [
            .init(events: [BackendEvent.error(operation: "set-ssh", code: "local_network_permission_denied", message: "denied")])
        ], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.enableSSHAccess(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        // Running while macOS answers, and a second click starts nothing.
        XCTAssertEqual(session.maintenanceStore.sshAccessState, .running)
        XCTAssertFalse(session.maintenanceStore.canEnableSSHAccess)
        XCTAssertFalse(session.maintenanceStore.canCheckSSHAccess)
        // Nothing else starts in the meantime, so the enable cannot be refused.
        XCTAssertTrue(session.maintenanceStore.isBusy)
        XCTAssertFalse(session.maintenanceStore.canRunUninstall)
        XCTAssertFalse(session.maintenanceStore.canRunWipeDisk)
        session.performMaintenanceAction(.enableSSHAccess, profile: profile, showDiagnostics: {})
        XCTAssertEqual(checker.checkCount, 1)
        // Nor does an enable that skips the session's wait.
        guard case .rejected = session.maintenanceStore.enableSSHAccess(password: "pw", profile: profile) else {
            return XCTFail("an enable during the wait is refused as busy")
        }
        XCTAssertTrue(session.maintenanceStore.sshAccessStore.isPreparing)
        // The wait is Enable SSH's own job, so the refusal leaves it shown.
        XCTAssertNil(session.maintenanceStore.sshAccessStore.error)
        XCTAssertEqual(session.maintenanceStore.sshAccessState, .running)
        XCTAssertTrue(fixture.runner.calls.filter { $0.params["action"] == .string("enable") }.isEmpty)

        checker.finish(.denied)
        // The failed enable is followed by a status check of its own.
        let enables = { fixture.runner.calls.filter { $0.operation == "set-ssh" && $0.params["action"] == .string("enable") } }
        try await waitUntilStoreState {
            session.maintenanceStore.sshAccessStore.error?.code == "local_network_permission_denied"
        }
        XCTAssertEqual(enables().count, 1)
        XCTAssertEqual(enables().first?.params["macos_local_network_preflight_result"], .string("denied"))
        XCTAssertEqual(session.maintenanceStore.sshAccessStore.error?.code, "local_network_permission_denied")
        XCTAssertFalse(session.maintenanceStore.sshAccessStore.isPreparing)
    }

    func testACheckupForADeviceForgottenWhileMacOSAnswersStartsNothing() async throws {
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.runCheckup(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        XCTAssertEqual(session.doctorStore.state, .running)
        try await fixture.appStore.forget(profile)
        checker.finish(.allowed)

        try await waitUntilStoreState { session.doctorStore.state != .running }
        XCTAssertEqual(session.doctorStore.state, .idle)
        XCTAssertTrue(fixture.runner.calls.isEmpty)
    }

    func testEnableSSHWhileAnotherWorkflowRunsIsRefusedWithoutAskingMacOS() async throws {
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [
            .init(events: [BackendEvent(type: "stage", operation: "activate", stage: "activate_runtime")], pauseAfterEvents: true)
        ], checker: checker)
        defer { fixture.runner.finishAll() }
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)
        session.maintenanceStore.runActivation(password: "pw", profile: profile)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 }

        session.enableSSHAccess(profile: profile)

        XCTAssertEqual(checker.checkCount, 0)
        XCTAssertFalse(session.maintenanceStore.sshAccessStore.isPreparing)
        XCTAssertEqual(session.maintenanceStore.sshAccessState, .failed)
        XCTAssertEqual(fixture.runner.calls.map(\.operation), ["activate"])
    }

    func testEnableSSHForADeviceForgottenWhileMacOSAnswersStartsNothing() async throws {
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)

        session.enableSSHAccess(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        try await fixture.appStore.forget(profile)
        checker.finish(.allowed)

        try await waitUntilStoreState { !session.maintenanceStore.sshAccessStore.isPreparing }
        XCTAssertEqual(session.maintenanceStore.sshAccessState, .idle)
        XCTAssertFalse(session.maintenanceStore.isBusy)
        XCTAssertTrue(fixture.runner.calls.isEmpty)
    }

    func testSkippedSSHCheckupDoesNotMarkRuntimeInstalled() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "local checks passed", domain: "computer")
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        session.doctorStore.skipSSH = true

        session.runCheckup(profile: profile)

        try await waitUntilStoreState {
            session.doctorStore.state == .passed
                && fixture.registry.profile(id: profile.id)?.lastCheckup?.state == .passed
        }
        XCTAssertNil(fixture.registry.profile(id: profile.id)?.lastDeployState)
        XCTAssertNil(fixture.registry.profile(id: profile.id)?.runtimeState)
    }

    func testDeploySnapshotUsesStartedProfileWhenSelectionChanges() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload(payloadFamily: "netbsd6_samba4"))
            ], pauseBeforeEvents: true)
        ])
        let first = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let second = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.3"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-two"
        )
        try fixture.passwordStore.save("pw", for: first.keychainAccount)
        fixture.appStore.select(first)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: first)

        session.runInstall(profile: first)
        fixture.appStore.select(second)
        fixture.runner.finishAll()

        try await waitUntilStoreState { session.deployStore.state == .deployed }
        try await waitUntilStoreState {
            fixture.registry.profile(id: first.id)?.lastDeployState?.status == .succeeded
                && fixture.registry.profile(id: first.id)?.runtimeState?.state == .installedVerified
        }
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.lastDeployState?.status, .succeeded)
        XCTAssertEqual(fixture.registry.profile(id: first.id)?.runtimeState?.state, .installedVerified)
        XCTAssertNil(fixture.registry.profile(id: second.id)?.lastDeployState)
        XCTAssertNil(fixture.registry.profile(id: second.id)?.runtimeState)
    }

    func testPasswordLookupFailureMarksProfileMissing() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .unknown,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        session.runCheckup(profile: profile)

        XCTAssertEqual(session.profileEditorStore.passwordError, "Password is required.")
        XCTAssertEqual(session.selectedTab, .settings)
        try await waitUntilStoreState {
            fixture.registry.profile(id: profile.id)?.passwordState == .missing
        }
    }

    func testAuthFailureMarksSavedPasswordInvalid() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "error", operation: "doctor", code: "auth_failed", message: "Password rejected.")
            ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""))
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("bad-password", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)

        session.runCheckup(profile: profile)

        try await waitUntilStoreState {
            fixture.registry.profile(id: profile.id)?.passwordState == .invalid
        }
        let updated = try XCTUnwrap(fixture.registry.profile(id: profile.id))
        XCTAssertEqual(session.doctorStore.state, .runFailed)
        XCTAssertEqual(fixture.appStore.dashboardSummary(for: updated).primaryAction, .replacePassword)
    }

    func testRecoveryActionsRouteToMaintenanceAndPasswordWorkflows() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        let error = BackendErrorViewModel(operation: "doctor", code: "operation_failed", message: "Needs recovery.")

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Run Disk Repair", kind: .diskRepair),
            error: error,
            profile: profile
        ))
        XCTAssertEqual(session.selectedTab, .maintenance)
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .fsck)

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Activate", kind: .startSMB),
            error: error,
            profile: profile
        ))
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .activate)

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Open SSH Access", kind: .openSSHAccess),
            error: BackendErrorViewModel(operation: "deploy", code: "ssh_disabled", message: "SSH is turned off."),
            profile: profile
        ))
        XCTAssertEqual(session.selectedTab, .maintenance)
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .sshAccess)

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Replace Password", kind: .replacePassword),
            error: error,
            profile: profile
        ))
        XCTAssertEqual(session.selectedTab, .settings)
        XCTAssertNil(session.profileEditorStore.passwordError)
    }

    func testRecoveryActionLeavesTheBootHookCardForActivation() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", payloadFamily: "netbsd4_samba4"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        session.maintenanceStore.selectedWorkflow = .bootHook

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Activate", kind: .startSMB),
            error: BackendErrorViewModel(operation: "doctor", code: "operation_failed", message: "Needs recovery."),
            profile: profile
        ))

        XCTAssertEqual(session.selectedTab, .maintenance)
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .activate)
    }

    func testOpenBootHookInstallActionShowsTheBootHookCard() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", payloadFamily: "netbsd4_samba4"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore)
        session.selectedTab = .install
        session.maintenanceStore.selectedWorkflow = .uninstall
        var diagnosticsShown = false

        session.performInstallAction(.openBootHook, profile: profile) {
            diagnosticsShown = true
        }

        XCTAssertEqual(session.selectedTab, .maintenance)
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .bootHook)
        let presentation = MaintenanceDashboardPresentation(store: session.maintenanceStore, profile: profile)
        XCTAssertEqual(presentation.detail.workflow, .bootHook)
        XCTAssertFalse(diagnosticsShown)
        XCTAssertTrue(fixture.runner.calls.isEmpty)
    }

    func testBootHookButtonsRunThroughTheSessionAndRaiseThePowerCycleNotice() async throws {
        let (runner, session, profile) = try await makeBootHookSession(responses: testBootHookResponses(
            plan: testBootHookPlanPayload(mode: .patch),
            write: testBootHookWritePayload(.patchNeedsPowerCycle)
        ))
        let bootHook = session.maintenanceStore.bootHookStore

        session.performMaintenanceAction(.backUpAndInspectFirmware, profile: profile) {}
        try await waitUntilStoreState { bootHook.backup != nil && !bootHook.isBusy }
        session.performMaintenanceAction(.planPatch, profile: profile) {}
        try await waitUntilStoreState { bootHook.plan != nil && !bootHook.isBusy }
        session.performMaintenanceAction(.writePatch, profile: profile) {}
        try await waitUntilStoreState { bootHook.showsManualPowerCycleNotice && !bootHook.isBusy }

        let calls = runner.calls
        XCTAssertEqual(calls.map(\.operation), ["flash", "flash", "flash"])
        XCTAssertEqual(calls.map { $0.params["action"] }, [.string("backup"), .string("plan"), .string("write")])
        XCTAssertEqual(calls[0].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(calls[1].params["mode"], .string("patch"))
        XCTAssertEqual(calls[2].params["mode"], .string("patch"))
        XCTAssertEqual(session.maintenanceStore.selectedWorkflow, .bootHook)

        session.viewCheckupAfterPowerCycleNotice()

        XCTAssertFalse(bootHook.showsManualPowerCycleNotice)
        XCTAssertEqual(session.selectedTab, .checkup)
    }

    func testEachBootHookButtonAsksTheHelperForItsOwnStep() async throws {
        let plans: [(MaintenanceUserAction, mode: String)] = [
            (.planPatch, "patch"),
            (.planRestore, "restore"),
            (.checkAppleFirmware, "check_apple"),
            (.validateAppleFirmware, "download_only")
        ]
        for (action, mode) in plans {
            // Only the request is checked, so one plan reply serves every mode.
            let (runner, session, profile) = try await makeBootHookSession(
                responses: testBootHookResponses(plan: testBootHookPlanPayload(mode: .patch))
            )
            let bootHook = session.maintenanceStore.bootHookStore
            session.performMaintenanceAction(.backUpAndInspectFirmware, profile: profile) {}
            try await waitUntilStoreState { bootHook.backup != nil && !bootHook.isBusy }

            session.performMaintenanceAction(action, profile: profile) {}
            try await waitUntilStoreState { runner.calls.count == 2 && !bootHook.isBusy }

            let call = try XCTUnwrap(runner.calls.last)
            XCTAssertEqual(call.params["action"], .string("plan"), "\(action)")
            XCTAssertEqual(call.params["mode"], .string(mode), "\(action)")
            // Planning reads the saved backup: no password goes with it.
            XCTAssertNil(call.params["credentials"], "\(action)")
        }

        let writes: [(plan: MaintenanceUserAction, write: MaintenanceUserAction, mode: FlashPlanMode)] = [
            (.planPatch, .writePatch, .patch),
            (.planRestore, .writeRestore, .restore)
        ]
        for (planAction, writeAction, mode) in writes {
            let (runner, session, profile) = try await makeBootHookSession(responses: testBootHookResponses(
                plan: testBootHookPlanPayload(mode: mode),
                write: testBootHookWritePayload(.usual(for: mode))
            ))
            let bootHook = session.maintenanceStore.bootHookStore
            session.performMaintenanceAction(.backUpAndInspectFirmware, profile: profile) {}
            try await waitUntilStoreState { bootHook.backup != nil && !bootHook.isBusy }
            session.performMaintenanceAction(planAction, profile: profile) {}
            try await waitUntilStoreState { bootHook.plan != nil && !bootHook.isBusy }

            session.performMaintenanceAction(writeAction, profile: profile) {}
            try await waitUntilStoreState { bootHook.writeResult != nil && !bootHook.isBusy }

            let call = try XCTUnwrap(runner.calls.last)
            XCTAssertEqual(call.params["action"], .string("write"), "\(writeAction)")
            XCTAssertEqual(call.params["mode"], .string(mode.rawValue), "\(writeAction)")
            XCTAssertEqual(call.params["credentials"], .object(["password": .string("pw")]), "\(writeAction)")
        }
    }

    func testRecoveryRunCheckupAndInstallActionsStartBackendOperations() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload())
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        let error = BackendErrorViewModel(operation: "deploy", code: "operation_failed", message: "Needs recovery.")

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Run Checkup", kind: .runCheckup),
            error: error,
            profile: profile
        ))
        try await waitUntilStoreState { fixture.runner.calls.count == 1 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[0].operation, "doctor")
        XCTAssertEqual(fixture.runner.calls[0].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(session.selectedTab, .checkup)

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Install Samba", kind: .installSMB),
            error: error,
            profile: profile
        ))
        try await waitUntilStoreState { fixture.runner.calls.count == 2 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[1].operation, "deploy")
        XCTAssertNil(fixture.runner.calls[1].params["dry_run"])
        XCTAssertEqual(fixture.runner.calls[1].params["credentials"], .object(["password": .string("pw")]))
        XCTAssertEqual(session.selectedTab, .install)
    }

    func testRecoveryRunCheckupAndInstallAreNotOfferedWhileTheDeviceRunsAJob() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "uninstall", ok: true,
                             payload: testUninstallResultPayload(waited: true, verified: true))
            ], pauseBeforeEvents: true)
        ])
        defer { fixture.runner.finishAll() }
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)
        let error = BackendErrorViewModel(operation: "deploy", code: "operation_failed", message: "Needs recovery.")
        let kinds: [RecoveryActionKind] = [.runCheckup, .installSMB, .retry]
        for kind in kinds {
            XCTAssertNotNil(session.recoveryAction(kind, error: error, profile: profile), "\(kind)")
        }

        // Uninstall runs in a lane of its own, which neither Checkup's nor
        // Install's store sees: the device refuses them until it ends.
        _ = fixture.appStore.operationCoordinator.run(
            operation: "uninstall", params: [:], context: nil, activeDeviceID: profile.id,
            password: "pw", laneKey: .deviceWorkflow(profile.id, .maintenance)
        )
        try await waitUntilStoreState { fixture.appStore.operationCoordinator.isDeviceBusy(profile) }
        for kind in kinds {
            XCTAssertNil(session.recoveryAction(kind, error: error, profile: profile), "\(kind)")
        }

        fixture.runner.finishAll()
        try await waitUntilStoreState { !fixture.appStore.operationCoordinator.isDeviceBusy(profile) }
        for kind in kinds {
            XCTAssertNotNil(session.recoveryAction(kind, error: error, profile: profile), "\(kind)")
        }
    }

    func testRecoveryRunCheckupAndInstallAreNotOfferedWhileACheckupWaitsForMacOS() async throws {
        // Before its helper starts, a Checkup waits for macOS's Local Network
        // check: no lane is busy yet, but a second start would be refused.
        let checker = GatedLocalNetworkPreflightChecker()
        let fixture = try await makeFixture(responses: [
            .init(events: [BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
            ]))])
        ], checker: checker)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)
        let error = BackendErrorViewModel(operation: "deploy", code: "operation_failed", message: "Needs recovery.")

        session.runCheckup(profile: profile)
        try await waitUntilStoreState { checker.isWaiting }
        XCTAssertFalse(fixture.appStore.operationCoordinator.isDeviceBusy(profile))
        for kind in [RecoveryActionKind.runCheckup, .installSMB, .retry] {
            XCTAssertNil(session.recoveryAction(kind, error: error, profile: profile), "\(kind)")
        }

        checker.finish(.allowed)
        try await waitUntilStoreState { fixture.runner.calls.count == 1 && !fixture.appStore.operationCoordinator.isDeviceBusy(profile) }
        XCTAssertNotNil(session.recoveryAction(.installSMB, error: error, profile: profile))
    }

    func testRecoveryRetryUsesFailedOperation() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        let doctorError = BackendErrorViewModel(operation: "doctor", code: "operation_failed", message: "Doctor failed.")

        XCTAssertTrue(session.handleRecoveryAction(
            RecoveryAction(title: "Retry", kind: .retry),
            error: doctorError,
            profile: profile
        ))

        try await waitUntilStoreState { fixture.runner.calls.count == 1 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[0].operation, "doctor")
        XCTAssertEqual(session.selectedTab, .checkup)
    }

    func testRetryIsOfferedOnlyForOperationsTheDashboardCanRunAgain() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let session = DashboardStore(appStore: fixture.appStore).session(for: profile)
        func retry(_ operation: String) -> (() -> Void)? {
            session.retryAction(
                for: BackendErrorViewModel(operation: operation, code: "remote_error", message: "failed"),
                profile: profile
            )
        }

        for operation in ["doctor", "deploy"] {
            XCTAssertNotNil(retry(operation), operation)
        }
        // The maintenance steps confirm before they run, from the button beside
        // their box; a profile save and the flash steps have their own buttons.
        // A Retry would only show the screen already open, so none is offered.
        for operation in ["activate", "uninstall", "fsck", "update-config-settings", "flash", "set-ssh", "reachability"] {
            XCTAssertNil(retry(operation), operation)
            XCTAssertFalse(session.handleRecoveryAction(
                RecoveryAction(title: "Retry", kind: .retry),
                error: BackendErrorViewModel(operation: operation, code: "remote_error", message: "failed"),
                profile: profile
            ), operation)
        }
        XCTAssertTrue(fixture.runner.calls.isEmpty)
    }

    func testNonActionableRecoveryKindsReturnFalse() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        let dashboard = DashboardStore(appStore: fixture.appStore)
        let session = dashboard.session(for: profile)
        let error = BackendErrorViewModel(operation: "validate-install", code: "operation_failed", message: "Needs diagnostics.")

        XCTAssertFalse(session.handleRecoveryAction(
            RecoveryAction(title: "Open Diagnostics", kind: .diagnostics),
            error: error,
            profile: profile
        ))
        XCTAssertFalse(session.handleRecoveryAction(
            RecoveryAction(title: "Unknown", kind: .generic),
            error: error,
            profile: profile
        ))
    }

    func testInstallCompletionActionsRunThroughSession() async throws {
        let fixture = try await makeFixture(responses: [
            .init(events: [
                BackendEvent(type: "result", operation: "doctor", ok: true, payload: testDoctorPayload(checks: [
                    testDoctorCheck(status: "PASS", message: "smbd is running", domain: "device")
                ]))
            ]),
            .init(events: [
                BackendEvent(type: "result", operation: "deploy", ok: true, payload: testDeployResultPayload())
            ])
        ])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "root@10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let opener = RecordingURLOpener()
        let session = DeviceDashboardSession(profile: profile, appStore: fixture.appStore, urlOpener: opener)
        var diagnosticsShown = false

        session.performInstallAction(.openFinder, profile: profile) {
            diagnosticsShown = true
        }
        XCTAssertEqual(opener.openedURLs.map(\.absoluteString), ["smb://10.0.0.2"])
        XCTAssertFalse(diagnosticsShown)

        session.performInstallAction(.runCheckup, profile: profile) {
            diagnosticsShown = true
        }
        try await waitUntilStoreState { fixture.runner.calls.count == 1 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[0].operation, "doctor")
        XCTAssertEqual(session.selectedTab, .checkup)

        session.performInstallAction(.reinstall, profile: profile) {
            diagnosticsShown = true
        }
        try await waitUntilStoreState { fixture.runner.calls.count == 2 && !self.deviceLaneIsRunning(profile, appStore: fixture.appStore) }
        XCTAssertEqual(fixture.runner.calls[1].operation, "deploy")
        XCTAssertNil(fixture.runner.calls[1].params["dry_run"])
        XCTAssertEqual(session.selectedTab, .install)

        session.performInstallAction(.viewDiagnostics, profile: profile) {
            diagnosticsShown = true
        }
        XCTAssertTrue(diagnosticsShown)
    }

    func testForgetProfileDeletesRegistryConfigDirectoryAndPassword() async throws {
        let fixture = try await makeFixture(responses: [])
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        let configDirectory = URL(fileURLWithPath: profile.configPath).deletingLastPathComponent()
        XCTAssertTrue(FileManager.default.fileExists(atPath: configDirectory.path))
        fixture.appStore.select(profile)

        try await fixture.appStore.forget(profile)

        XCTAssertEqual(fixture.registry.profiles, [])
        XCTAssertNil(fixture.appStore.selectedProfile)
        XCTAssertNil(fixture.appStore.selectedDeviceID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: configDirectory.path))
        XCTAssertEqual(fixture.passwordStore.state(for: profile.keychainAccount), .missing)
    }

    private func deviceLaneIsRunning(_ profile: DeviceProfile, appStore: AppStore) -> Bool {
        appStore.operationCoordinator.isDeviceBusy(profile)
    }

    /// A dashboard for a NetBSD 4 device with a saved password.
    private func makeBootHookSession(
        responses: [StoreTestRunner.Response]
    ) async throws -> (runner: PausingStoreTestRunner, session: DeviceDashboardSession, profile: DeviceProfile) {
        let fixture = try await makeFixture(responses: responses)
        let profile = try await fixture.registry.storeTestProfile(
            configuredDevice: testConfiguredDevice(host: "10.0.0.2", payloadFamily: "netbsd4_samba4"),
            discoveredDevice: nil,
            passwordState: .available,
            preferredID: "device-one"
        )
        try fixture.passwordStore.save("pw", for: profile.keychainAccount)
        return (fixture.runner, DeviceDashboardSession(profile: profile, appStore: fixture.appStore), profile)
    }

    private func makeFixture(
        responses: [StoreTestRunner.Response],
        checker: LocalNetworkPreflightChecking? = nil
    ) async throws -> (
        appStore: AppStore,
        registry: DeviceRegistryStore,
        passwordStore: InMemoryPasswordStore,
        runner: PausingStoreTestRunner
    ) {
        let temp = try TemporaryDirectory()
        let registry = DeviceRegistryStore(applicationSupportURL: temp.url)
        await registry.load()
        let runner = PausingStoreTestRunner(responses: responses)
        let coordinator = OperationCoordinator(backend: BackendClient(runner: runner))
        let passwordStore = InMemoryPasswordStore()
        let appStore = AppStore(
            appReadinessStore: AppReadinessStore(backend: coordinator.backend),
            deviceRegistry: registry,
            operationCoordinator: coordinator,
            passwordStore: passwordStore,
            localNetworkPreflightChecker: checker
        )
        return (appStore, registry, passwordStore, runner)
    }
}

private final class RecordingURLOpener: URLOpening {
    private(set) var openedURLs: [URL] = []

    func open(_ url: URL) {
        openedURLs.append(url)
    }
}

private struct StaticSMBAccountResolver: SMBAccountResolving {
    let accounts: [DeviceProfile.ID: String]

    func account(for profile: DeviceProfile) -> String? {
        accounts[profile.id]
    }
}
