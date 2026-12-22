import Combine
import Foundation

@MainActor
final class DeviceDashboardSession: ObservableObject, Identifiable {
    let id: DeviceProfile.ID
    @Published var selectedTab: DeviceDashboardTab = .overview

    let appStore: AppStore
    var deployStore: DeployWorkflowStore
    var doctorStore: DoctorStore
    var maintenanceStore: MaintenanceStore
    let profileEditorStore: DeviceProfileEditorStore

    private let urlOpener: URLOpening
    private let smbAccountResolver: SMBAccountResolving
    private let lane: OperationLane
    private let stateSynchronizer: DeviceDashboardStateSynchronizer
    private var cancellables: Set<AnyCancellable> = []
    private var pendingSSHRefresh: (operation: String, requestID: String, sshOutcomeIDs: Set<UUID>)?
    private var handledSSHFailures: [String: String] = [:]
    // By event, not request: a confirmed replay reuses its confirmation's request ID.
    private var checkedAddressOutcomes: Set<UUID> = []
    // A Checkup or Enable SSH waiting for the Local Network preflight before
    // it starts (afterLocalNetworkPreflight), and the tab that shows it.
    private var localNetworkPreflight: (task: Task<Void, Never>, tab: DeviceDashboardTab)?

    var events: [BackendEvent] {
        lane.backend.events
    }

    init(
        profile: DeviceProfile,
        appStore: AppStore,
        urlOpener: URLOpening = WorkspaceURLOpener(),
        smbAccountResolver: SMBAccountResolving = KeychainSMBAccountResolver()
    ) {
        self.id = profile.id
        self.appStore = appStore
        self.urlOpener = urlOpener
        self.smbAccountResolver = smbAccountResolver
        let configureLaneKey = OperationLaneKey.deviceWorkflow(profile.id, .configure)
        self.lane = appStore.operationCoordinator.lane(for: configureLaneKey)
        self.deployStore = DeployWorkflowStore(
            coordinator: appStore.operationCoordinator,
            laneKey: .deviceWorkflow(profile.id, .deploy)
        )
        self.doctorStore = DoctorStore(
            coordinator: appStore.operationCoordinator,
            laneKey: .deviceWorkflow(profile.id, .doctor)
        )
        self.maintenanceStore = MaintenanceStore(
            coordinator: appStore.operationCoordinator,
            laneKey: .deviceWorkflow(profile.id, .maintenance)
        )
        self.profileEditorStore = DeviceProfileEditorStore(profile: profile, appStore: appStore)
        self.stateSynchronizer = DeviceDashboardStateSynchronizer(
            appStore: appStore,
            doctorStore: doctorStore,
            deployStore: deployStore,
            maintenanceStore: maintenanceStore
        )
        applyProfileSettings(profile.settings)
        forwardChildChanges()
        forwardLaneEvents()
        observeProfileEditor()
        // Outcomes from before this dashboard opened were answered then.
        checkedAddressOutcomes = Set(addressOutcomeEvents().map(\.id))
        observeRemoteWorkflowFailures()
        observeSSHAccessMaintenanceResults()
    }

    func summary(for profile: DeviceProfile) -> DeviceDashboardSummary {
        appStore.dashboardSummary(for: profile)
    }

    func staleEndpointNotice(for profile: DeviceProfile) -> StaleEndpointNotice? {
        appStore.deviceDiscovery.staleEndpointNotice(for: latestProfile(for: profile))
    }

    func sshAccessNotice(for profile: DeviceProfile) -> SSHAccessNotice? {
        let currentProfile = latestProfile(for: profile)
        return appStore.sshAccessStore.notice(
            for: currentProfile,
            staleEndpointNotice: staleEndpointNotice(for: currentProfile)
        )
    }

    func refreshSSHAccessStatus(profile: DeviceProfile) {
        appStore.sshAccessStore.refresh(profile: latestProfile(for: profile))
    }

    /// What the page checks on every visit: SSH access, then, once that check
    /// has ended, reachability with the installed version. A device runs one
    /// background check at a time, so started together the second would be
    /// refused. Returns early when the task is cancelled, as when the user
    /// switches to another device.
    func refreshDeviceStatus(profile: DeviceProfile) async {
        refreshSSHAccessStatus(profile: profile)
        let sshCheck = appStore.operationCoordinator.lane(for: .deviceWorkflow(profile.id, .sshStatus))
        for await isRunning in sshCheck.backend.$isRunning.values where !isRunning {
            break
        }
        guard !Task.isCancelled else { return }
        // Without a password the store skips the check, whose failed login
        // would blame the password on every visit: none is saved, it is
        // invalid, or reading it would show a keychain prompt.
        let current = latestProfile(for: profile)
        appStore.reachabilityStore.refreshIfNeeded(profile: current, password: self.appStore.passwordWithoutPrompt(for: current))
    }

    func openSSHAccess(profile: DeviceProfile) {
        selectedTab = .maintenance
        maintenanceStore.selectedWorkflow = .sshAccess
        refreshSSHAccessStatus(profile: profile)
    }

    func enableSSHAccess(profile: DeviceProfile) {
        // A Checkup waiting for macOS keeps its tab; the click changes nothing.
        if let waiting = localNetworkPreflight, waiting.tab != .maintenance {
            return
        }
        selectedTab = .maintenance
        maintenanceStore.selectedWorkflow = .sshAccess
        if let password = maintenancePassword(for: profile) {
            startEnableSSHAccess(password: password, profile: profile)
        }
    }

    /// Enabling SSH reaches the device through ACP from the helper, which
    /// macOS can block; with SSH off, only the app's preflight can show it.
    private func startEnableSSHAccess(password: String, profile: DeviceProfile) {
        guard localNetworkPreflight == nil else {
            return
        }
        // Something else running refuses it at once, without asking macOS.
        guard let checker = appStore.localNetworkPreflightChecker, !maintenanceStore.isBusy else {
            maintenanceStore.enableSSHAccess(password: password, profile: profile)
            return
        }
        afterLocalNetworkPreflight(
            checker: checker,
            profile: profile,
            tab: .maintenance,
            begin: { maintenanceStore.sshAccessStore.beginPreparing() },
            abandon: { session in session.maintenanceStore.sshAccessStore.endPreparing() },
            start: { session, result in
                // Its own wait is over; any other maintenance job asked for
                // meanwhile was refused as busy.
                session.maintenanceStore.sshAccessStore.endPreparing()
                session.maintenanceStore.enableSSHAccess(password: password, profile: profile, localNetworkPreflight: result)
            }
        )
    }

    /// Starts an operation once macOS answers the Local Network preflight.
    /// One wait at a time: Checkup and Enable SSH both reach the device, and
    /// one asked for meanwhile would only be refused once the first starts.
    /// A device forgotten while the app waited gets no operation.
    private func afterLocalNetworkPreflight(
        checker: LocalNetworkPreflightChecking,
        profile: DeviceProfile,
        tab: DeviceDashboardTab,
        begin: () -> Void,
        abandon: @escaping (DeviceDashboardSession) -> Void,
        start: @escaping (DeviceDashboardSession, LocalNetworkPreflightResult) -> Void
    ) {
        begin()
        let task = Task { [weak self] in
            let result = await checker.check()
            guard let self else {
                return
            }
            self.localNetworkPreflight = nil
            guard self.appStore.deviceRegistry.profile(id: profile.id) != nil else {
                abandon(self)
                return
            }
            start(self, result)
        }
        localNetworkPreflight = (task, tab)
    }

    func updateConfiguredAddressFromDiscovery(profile: DeviceProfile) {
        let currentProfile = latestProfile(for: profile)
        guard let notice = staleEndpointNotice(for: currentProfile) else {
            return
        }
        profileEditorStore.draft.host = notice.currentHost
        selectedTab = .settings
        guard appStore.password(for: currentProfile) != nil else {
            profileEditorStore.requestPasswordReplacement(error: L10n.string("password.error.required"))
            return
        }
        Task { @MainActor in
            await profileEditorStore.save(profile: currentProfile)
        }
    }

    func performPrimaryAction(_ action: DashboardPrimaryAction, profile: DeviceProfile) {
        switch action {
        case .replacePassword:
            showPasswordReplacement()
        case .runCheckup:
            runCheckup(profile: profile)
        case .installSMB:
            runInstall(profile: profile)
        case .viewCheckup:
            selectedTab = .checkup
        case .openSMB:
            openSMBAddress(for: profile)
        }
    }

    func performSecondaryAction(_ action: DashboardSecondaryAction, profile: DeviceProfile) {
        switch action {
        case .refreshStatus:
            refreshReachability(profile: profile)
        case .runCheckup:
            runCheckup(profile: profile)
        case .installUpdate:
            runInstall(profile: profile)
        case .openFinder:
            openSMBAddress(for: profile)
        case .replacePassword:
            showPasswordReplacement()
        case .viewCheckup:
            selectedTab = .checkup
        case .startSMB:
            selectedTab = .maintenance
            maintenanceStore.selectedWorkflow = .activate
        case .settings:
            selectedTab = .settings
        }
    }

    func performInstallAction(_ action: InstallUserAction, profile: DeviceProfile, showDiagnostics: () -> Void) {
        switch action {
        case .reinstall, .installUpdate:
            runInstall(profile: profile)
        case .openFinder:
            openSMBAddress(for: profile)
        case .runCheckup:
            runCheckup(profile: profile)
        case .viewCheckup:
            selectedTab = .checkup
        case .viewDiagnostics:
            showDiagnostics()
        case .openBootHook:
            selectedTab = .maintenance
            maintenanceStore.selectedWorkflow = .bootHook
        }
    }

    func performCheckupAction(_ action: CheckupUserAction, profile: DeviceProfile, showDiagnostics: () -> Void) {
        switch action {
        case .runCheckup:
            runCheckup(profile: profile)
        case .installUpdate:
            runInstall(profile: profile)
        case .startSMB:
            selectedTab = .maintenance
            maintenanceStore.selectedWorkflow = .activate
        case .replacePassword:
            showPasswordReplacement()
        case .openFinder:
            openSMBAddress(for: profile)
        case .viewDiagnostics:
            showDiagnostics()
        }
    }

    func performMaintenanceAction(_ action: MaintenanceUserAction, profile: DeviceProfile, showDiagnostics: () -> Void) {
        switch action {
        case .runActivation:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.runActivation(password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        case .runUninstall:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.runUninstall(password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        case .findVolumes:
            if let password = maintenancePassword(for: profile) {
                maintenanceStore.refreshFsckTargets(password: password, profile: profile)
            }
        case .planFsck:
            if let password = maintenancePassword(for: profile) {
                maintenanceStore.planFsck(password: password, profile: profile)
            }
        case .runFsck:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.runFsck(password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        case .runWipeDisk:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.runWipeDisk(password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        case .installSMB:
            runInstall(profile: profile)
        case .checkSSHAccess:
            maintenanceStore.checkSSHAccess(profile: profile)
        case .enableSSHAccess:
            if let password = maintenancePassword(for: profile) {
                startEnableSSHAccess(password: password, profile: profile)
            }
        case .viewDiagnostics:
            showDiagnostics()
        case .backUpAndInspectFirmware:
            if let password = maintenancePassword(for: profile) {
                maintenanceStore.backUpAndInspectFirmware(password: password, profile: profile)
            }
        case .planPatch:
            maintenanceStore.planFirmware(mode: .patch, profile: profile)
        case .planRestore:
            maintenanceStore.planFirmware(mode: .restore, profile: profile)
        case .checkAppleFirmware:
            maintenanceStore.planFirmware(mode: .checkApple, profile: profile)
        case .validateAppleFirmware:
            maintenanceStore.planFirmware(mode: .downloadOnly, profile: profile)
        case .writePatch:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.writeFirmware(mode: .patch, password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        case .writeRestore:
            if let password = maintenancePassword(for: profile) {
                let start = maintenanceStore.writeFirmware(mode: .restore, password: password, profile: profile)
                stateSynchronizer.invalidateCheckupIfStarted(start)
            }
        }
    }

    func viewCheckupAfterPowerCycleNotice() {
        maintenanceStore.bootHookStore.dismissManualPowerCycleNotice()
        selectedTab = .checkup
    }

    func runCheckup(profile: DeviceProfile) {
        // A button made before a settings save holds the profile as it was;
        // the Checkup compares the device with the saved settings.
        let profile = latestProfile(for: profile)
        guard let password = appStore.password(for: profile) else {
            promptForPasswordReplacement(error: L10n.string("password.error.required"))
            return
        }
        profileEditorStore.clearPasswordAttention()
        if let waiting = localNetworkPreflight {
            // Its own wait shows on the Checkup tab; Enable SSH's keeps its tab.
            if waiting.tab == .checkup {
                selectedTab = .checkup
            }
            return
        }
        selectedTab = .checkup
        guard let checker = appStore.localNetworkPreflightChecker else {
            startCheckup(password: password, profile: profile, localNetworkPreflight: nil)
            return
        }
        // Checkup's This Mac section reports whether macOS lets the app reach
        // the local network; asking takes milliseconds once macOS has answered.
        afterLocalNetworkPreflight(
            checker: checker,
            profile: profile,
            tab: .checkup,
            begin: { doctorStore.beginPreparing() },
            abandon: { session in session.doctorStore.clear() },
            start: { session, result in session.startCheckup(password: password, profile: profile, localNetworkPreflight: result) }
        )
    }

    private func startCheckup(password: String, profile: DeviceProfile, localNetworkPreflight: LocalNetworkPreflightResult?) {
        // Settings saved during the Local Network check: the Checkup
        // compares the device with them, not with the ones it was asked with.
        let profile = latestProfile(for: profile)
        doctorStore.runDoctor(password: password, profile: profile, localNetworkPreflight: localNetworkPreflight)
    }

    func runInstall(profile: DeviceProfile) {
        guard let password = appStore.password(for: profile) else {
            promptForPasswordReplacement(error: L10n.string("password.error.required"))
            return
        }
        profileEditorStore.clearPasswordAttention()
        selectedTab = .install
        if case .started(let operation) = deployStore.runDeploy(password: password, profile: profile) {
            stateSynchronizer.trackDeployStart(operation, profile: profile)
        }
    }

    func refreshReachability(profile: DeviceProfile) {
        appStore.reachabilityStore.refresh(profile: profile, password: appStore.password(for: profile))
    }

    func maintenancePassword(for profile: DeviceProfile) -> String? {
        guard let password = appStore.password(for: profile) else {
            promptForPasswordReplacement(error: L10n.string("password.error.required"))
            return nil
        }
        profileEditorStore.clearPasswordAttention()
        selectedTab = .maintenance
        return password
    }

    /// A job runs on the device, in any of its lanes, or a Checkup or Enable
    /// SSH still waits for macOS's Local Network check before its helper
    /// starts. A Checkup started now is refused, or does nothing during that
    /// wait; an Install would take the device from the waiting job, which
    /// would then be refused.
    private func deviceJobUnderway(_ profile: DeviceProfile) -> Bool {
        appStore.operationCoordinator.isDeviceBusy(profile.id) || localNetworkPreflight != nil
    }

    /// What the dashboard does for a recovery action, or nil where it can do
    /// nothing; an error box shows a button only for an action that does
    /// something. A tab adds Diagnostics.
    func recoveryAction(_ kind: RecoveryActionKind, error: BackendErrorViewModel, profile: DeviceProfile) -> (() -> Void)? {
        switch kind {
        case .retry:
            return retryAction(for: error, profile: profile)
        case .runCheckup:
            // No button while a job runs on the device: it would only be refused.
            guard !deviceJobUnderway(profile) else {
                return nil
            }
            return { [weak self] in self?.runCheckup(profile: profile) }
        case .installSMB:
            guard !deviceJobUnderway(profile) else {
                return nil
            }
            return { [weak self] in self?.runInstall(profile: profile) }
        case .startSMB:
            return { [weak self] in self?.showMaintenance(.activate) }
        case .uninstall:
            return { [weak self] in self?.showMaintenance(.uninstall) }
        case .diskRepair:
            return { [weak self] in self?.showMaintenance(.fsck) }
        case .wipeDisk:
            return { [weak self] in self?.showMaintenance(.wipeDisk) }
        case .replacePassword:
            return { [weak self] in self?.showPasswordReplacement() }
        case .openSystemSettings:
            guard let url = LocalNetworkRecovery.settingsURL else {
                return nil
            }
            return { [weak self] in self?.urlOpener.open(url) }
        case .openSSHAccess:
            return { [weak self] in self?.openSSHAccess(profile: profile) }
        case .diagnostics, .copyDiagnostics, .generic:
            return nil
        }
    }

    @discardableResult
    func handleRecoveryAction(_ action: RecoveryAction, error: BackendErrorViewModel, profile: DeviceProfile) -> Bool {
        guard let perform = recoveryAction(action.kind, error: error, profile: profile) else {
            return false
        }
        perform()
        return true
    }

    private func showMaintenance(_ workflow: MaintenanceWorkflow) {
        selectedTab = .maintenance
        maintenanceStore.selectedWorkflow = workflow
    }

    private func showPasswordReplacement() {
        promptForPasswordReplacement(error: nil)
    }

    private func promptForPasswordReplacement(error: String?) {
        profileEditorStore.requestPasswordReplacement(error: error)
        selectedTab = .settings
    }

    private func latestProfile(for profile: DeviceProfile) -> DeviceProfile {
        appStore.deviceRegistry.profile(id: profile.id) ?? profile
    }

    /// The settings the stores below were last given, to tell whether a save
    /// changed one deploy writes. Set only by applyProfileSettings.
    private var appliedSettings: DeviceProfileSettings?

    func applyProfileSettings(_ settings: DeviceProfileSettings) {
        appliedSettings = settings
        deployStore.rsyncEnabled = settings.rsyncEnabled
        deployStore.internalShareUseDiskRoot = settings.internalShareUseDiskRoot
        deployStore.smbBrowseCompatibility = settings.smbBrowseCompatibility
        deployStore.mdnsAdvertiseAFP = settings.mdnsAdvertiseAFP
        deployStore.anyProtocol = settings.anyProtocol
        deployStore.requireSMBSigning = settings.requireSMBSigning
        deployStore.requireSMBEncryption = settings.requireSMBEncryption
        deployStore.disableSMBEncryption = settings.disableSMBEncryption
        deployStore.fruitMetadataNetatalk = settings.fruitMetadataNetatalk
        deployStore.vfsAIOForkEnabled = settings.vfsAIOForkEnabled
        deployStore.debugLogging = settings.debugLogging
        deployStore.ataIdleSeconds = String(settings.ataIdleSeconds)
        deployStore.ataStandby = settings.ataStandby.map { String($0) } ?? ""
        deployStore.mountWait = String(settings.mountWaitSeconds)
        maintenanceStore.mountWait = String(settings.mountWaitSeconds)
    }

    private func observeProfileEditor() {
        profileEditorStore.$savedProfile
            .compactMap { $0 }
            .sink { [weak self] profile in
                guard let self else { return }
                let changedInstalled = self.appliedSettings.map { profile.settings.changesInstalledSettings(from: $0) } ?? false
                self.applyProfileSettings(profile.settings)
                // The save cleared a Checkup made with other settings
                // (DeviceRegistryRepository.updateEditableFields): so does
                // the Checkup tab. A running one is dropped when it finishes
                // (DeviceDashboardStateSynchronizer.updateCheckupSnapshot);
                // a preparing one starts with the saved settings
                // (startCheckup).
                if changedInstalled && !self.doctorStore.isUnderway {
                    self.doctorStore.invalidateResult()
                }
            }
            .store(in: &cancellables)
    }

    private func observeRemoteWorkflowFailures() {
        appStore.operationCoordinator.$lanesRevision
            .sink { [weak self] _ in
                // Published changes arrive before the stored value changes. Recheck
                // actual device ownership on the actor after that mutation finishes.
                Task { @MainActor [weak self] in
                    self?.runPendingSSHRefresh()
                    self?.refreshDiscoveryAfterAddressOutcome()
                }
            }
            .store(in: &cancellables)
        deployStore.$error
            .sink { [weak self] error in
                self?.refreshSSHAccessAfterRemoteFailure(error)
            }
            .store(in: &cancellables)
        doctorStore.$error
            .sink { [weak self] error in
                self?.refreshSSHAccessAfterRemoteFailure(error)
            }
            .store(in: &cancellables)
        for publisher in [
            maintenanceStore.activationStore.$error,
            maintenanceStore.uninstallStore.$error,
            maintenanceStore.fsckStore.$error,
            maintenanceStore.wipeDiskStore.$error,
            maintenanceStore.sshAccessStore.$error
        ] {
            publisher
                .sink { [weak self] error in
                    self?.refreshSSHAccessAfterRemoteFailure(error)
                }
                .store(in: &cancellables)
        }
        maintenanceStore.bootHookStore.$error
            .filter { [weak self] _ in self?.maintenanceStore.bootHookStore.lastRunConnectsToDevice == true }
            .sink { [weak self] error in
                self?.refreshSSHAccessAfterRemoteFailure(error)
            }
            .store(in: &cancellables)
    }

    private func observeSSHAccessMaintenanceResults() {
        maintenanceStore.sshAccessStore.$payload
            .compactMap { $0 }
            .sink { [weak self] payload in
                guard let self,
                      let profile = self.appStore.deviceRegistry.profile(id: self.id) else {
                    return
                }
                self.appStore.sshAccessStore.apply(payload: payload, profile: profile)
            }
            .store(in: &cancellables)
    }

    private func refreshSSHAccessAfterRemoteFailure(_ error: BackendErrorViewModel?) {
        // A refusal the app made itself never reached the device, and a
        // reply the app could not read came from a helper that reached it.
        guard let error, error.localError == nil,
              !["operation_rejected", "cancelled", "confirmation_cancelled", "contract_decode_failed",
                "flash_backup_outdated"].contains(error.code),
              let event = latestTerminalEvent(for: error.operation),
              let requestID = event.requestId,
              event.type == "error" || event.ok == false,
              handledSSHFailures[error.operation] != requestID else { return }
        handledSSHFailures[error.operation] = requestID
        pendingSSHRefresh = (error.operation, requestID, Set(sshCheckOutcomes().map(\.id)))
        Task { @MainActor [weak self] in self?.runPendingSSHRefresh() }
    }

    /// Error codes after which the device may be at another DHCP address, or
    /// its saved link-local address is on an interface this Mac no longer has.
    /// A device that stayed silent while this Mac stayed on its network
    /// (device_silent, restart_stuck) may come back at another address once it
    /// is unplugged. One this Mac is not on the network of (device_off_network,
    /// client_offline) is not looked for: discovery sees only this Mac's
    /// networks.
    static let addressOutcomeCodes: Set<String> = [
        "device_unreachable", "device_identity_mismatch", "reboot_not_finished", "link_local_interface_gone",
        "device_silent", "restart_stuck",
    ]
    /// Checkup's failed checks that mean the same.
    static let addressOutcomeCheckCodes: Set<String> = ["device_unreachable", "link_local_interface_gone", "device_silent"]

    /// The helper found the device at another address (`current_host`), or
    /// could not find it where it was saved: look again, so the stale-address
    /// banner offers the current one. The helper never saves an address itself.
    private func refreshDiscoveryAfterAddressOutcome() {
        var refresh = false
        var refreshSSH = false
        for event in addressOutcomeEvents() {
            guard checkedAddressOutcomes.insert(event.id).inserted else { continue }
            // A result carries the new address in its payload, a failure in its debug fields.
            let movedTo = event.payload?.stringValue(for: "current_host") ?? event.debug?.stringValue(for: "current_host")
            // Checkup reports a failed check in its result, not as an error.
            let checkCodes = Self.checkCodes(in: event)
            if movedTo != nil || Self.addressOutcomeCodes.contains(event.code ?? "")
                || !checkCodes.isDisjoint(with: Self.addressOutcomeCheckCodes) {
                refresh = true
            }
            refreshSSH = refreshSSH || checkCodes.contains("ssh_disabled")
        }
        if refresh {
            appStore.deviceDiscovery.refresh()
        }
        if refreshSSH, let profile = appStore.deviceRegistry.profile(id: id) {
            // Shows the SSH banner, whose button turns SSH on.
            appStore.sshAccessStore.refresh(profile: profile)
        }
    }

    private static func checkCodes(in event: BackendEvent) -> Set<String> {
        guard event.operation == "doctor", case .object(let payload)? = event.payload,
              case .array(let results)? = payload["results"] else { return [] }
        return Set(results.compactMap { result in
            guard case .object(let check) = result, case .object(let details)? = check["details"] else { return nil }
            return details["code"].flatMap { if case .string(let code) = $0 { return code } else { return nil } }
        })
    }

    /// Each finished lane's outcome. The revision moves on every event of every
    /// lane, so a running lane, whose outcome is still to come, is not scanned;
    /// a run has one outcome, and the next run starts only after this one ends.
    private func addressOutcomeEvents() -> [BackendEvent] {
        appStore.operationCoordinator.allLanes
            .filter { $0.key.deviceProfileID == id && !$0.backend.isRunning }
            .compactMap { lane in lane.backend.events.last { $0.type == "error" || $0.type == "result" } }
    }

    /// The last outcome of `operation` on this device's own lanes. A
    /// background check's never counts: it reports no failure of its own.
    private func latestTerminalEvent(for operation: String) -> BackendEvent? {
        appStore.operationCoordinator.allLanes
            .filter { $0.key.deviceProfileID == id && !$0.key.isBackground }
            .flatMap { $0.backend.events }
            .last { $0.operation == operation && ($0.type == "error" || $0.type == "result") }
    }

    /// Each lane's last SSH check outcome, the background check's included.
    /// Their order across lanes is unknown, so each is compared with what
    /// that lane held before, never with another lane's.
    private func sshCheckOutcomes() -> [BackendEvent] {
        appStore.operationCoordinator.allLanes
            .filter { $0.key.deviceProfileID == id }
            .compactMap { lane in
                lane.backend.events.last { $0.operation == "set-ssh" && ($0.type == "error" || $0.type == "result") }
            }
    }

    private func runPendingSSHRefresh() {
        guard let pending = pendingSSHRefresh else { return }
        guard let profile = appStore.deviceRegistry.profile(id: id) else {
            pendingSSHRefresh = nil
            return
        }
        // A successful retry or a newer SSH check already answers this failure.
        let succeeded = { (event: BackendEvent) in event.type == "result" && event.ok == true }
        if let retry = latestTerminalEvent(for: pending.operation), succeeded(retry), retry.requestId != pending.requestID {
            pendingSSHRefresh = nil
            return
        }
        // By event: a confirmed replay reuses its request ID, and an event may have none.
        if sshCheckOutcomes().contains(where: { succeeded($0) && !pending.sshOutcomeIDs.contains($0.id) }) {
            pendingSSHRefresh = nil
            return
        }
        // Waits out a background check too: the device refuses a second one
        // meanwhile, and a running SSH check answers this one once it ends.
        guard !appStore.operationCoordinator.isDeviceBusy(id),
              !appStore.operationCoordinator.isRunningBackgroundCheck(id) else { return }
        pendingSSHRefresh = nil
        appStore.sshAccessStore.refresh(profile: profile)
    }

    /// What reruns the failed operation, or nil for one the dashboard cannot
    /// run again from its error box. Activate, Uninstall and Disk Repair ask
    /// for confirmation first, and their error box sits beside the button that
    /// does that; a profile save and the boot hook steps have buttons of their own.
    func retryAction(for error: BackendErrorViewModel, profile: DeviceProfile) -> (() -> Void)? {
        // A refused retry would replace the error it is shown beside.
        guard !deviceJobUnderway(profile) else {
            return nil
        }
        switch error.operation {
        case "doctor":
            return { [weak self] in self?.runCheckup(profile: profile) }
        case "deploy":
            return { [weak self] in self?.runInstall(profile: profile) }
        default:
            return nil
        }
    }

    private func openSMBAddress(for profile: DeviceProfile) {
        guard let url = SMBAddressPolicy.url(for: profile, account: smbAccountResolver.account(for: profile)) else {
            return
        }
        urlOpener.open(url)
    }

    private func forwardChildChanges() {
        Publishers.MergeMany(
            deployStore.objectWillChange,
            doctorStore.objectWillChange,
            maintenanceStore.objectWillChange,
            profileEditorStore.objectWillChange,
            appStore.deviceDiscovery.objectWillChange
        )
        .sink { [weak self] _ in
            self?.objectWillChange.send()
        }
        .store(in: &cancellables)
    }

    private func forwardLaneEvents() {
        lane.backend.$events
            .sink { [weak self] _ in
                self?.objectWillChange.send()
            }
            .store(in: &cancellables)
    }
}
