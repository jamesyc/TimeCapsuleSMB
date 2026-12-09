import Combine
import Foundation

@MainActor
final class DeviceDashboardStateSynchronizer {
    private let appStore: AppStore
    private let doctorStore: DoctorStore
    private let deployStore: DeployWorkflowStore
    private let maintenanceStore: MaintenanceStore

    private var cancellables: Set<AnyCancellable> = []

    init(
        appStore: AppStore,
        doctorStore: DoctorStore,
        deployStore: DeployWorkflowStore,
        maintenanceStore: MaintenanceStore
    ) {
        self.appStore = appStore
        self.doctorStore = doctorStore
        self.deployStore = deployStore
        self.maintenanceStore = maintenanceStore
        observeSnapshots()
        observeCredentialInvalidProfileIDs(doctorStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(deployStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.activationStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.uninstallStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.fsckStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.wipeDiskStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.sshAccessStore.$passwordInvalidProfileID)
        observeCredentialInvalidProfileIDs(maintenanceStore.bootHookStore.$passwordInvalidProfileID)
    }

    func trackDeployStart(_ operation: ActiveOperation, profile: DeviceProfile) {
        persistStartedDeployState(operation: operation, profile: profile)
        invalidateCheckup(for: operation)
    }

    func invalidateCheckupIfStarted(_ start: OperationStartResult) {
        guard case .started(let operation) = start else {
            return
        }
        invalidateCheckup(for: operation)
    }

    /// Each store's run (WorkflowRun) names the operation it reports on, so a
    /// refused start or a later run is never saved against another one; a
    /// phase is handled once, when the run reaches it.
    private func observeSnapshots() {
        doctorStore.$run
            .removeDuplicates()
            .sink { [weak self] run in
                guard case .finished(let operation, _) = run.phase else { return }
                self?.updateCheckupSnapshot(operation: operation)
            }
            .store(in: &cancellables)
        deployStore.$run
            .removeDuplicates()
            .sink { [weak self] run in
                self?.updateDeployState(run: run)
            }
            .store(in: &cancellables)
        deployStore.$currentStage
            .sink { [weak self] stage in
                self?.updateCurrentDeployStage(stage: stage)
            }
            .store(in: &cancellables)
        maintenanceStore.uninstallStore.$state
            .sink { [weak self] state in
                self?.updateUninstallSnapshot(state: state)
            }
            .store(in: &cancellables)
        maintenanceStore.wipeDiskStore.$state
            .sink { [weak self] state in
                self?.updateWipeDiskSnapshot(state: state)
            }
            .store(in: &cancellables)
    }

    private func observeCredentialInvalidProfileIDs(_ publisher: Published<DeviceProfile.ID?>.Publisher) {
        publisher
            .sink { [weak self] profileID in
                guard let profileID else { return }
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    await self.appStore.profilePersistence.markCredentialInvalid(profileID: profileID)
                }
            }
            .store(in: &cancellables)
    }

    private func updateCheckupSnapshot(operation: ActiveOperation) {
        let state = doctorStore.state
        guard [.passed, .warning, .failed].contains(state),
              let profileID = operation.profileID,
              let summary = doctorStore.summary else {
            return
        }
        guard appStore.operationCoordinator.activeOperation(for: .deviceWorkflow(profileID, .deploy)) == nil else {
            return
        }
        // A device going down for a restart was not checked: the dashboard
        // keeps what it knew. The Checkup tab still shows why.
        guard !summary.deviceRestarting else {
            return
        }
        let observedAt = Date()
        let skipSSH = doctorStore.skipSSH
        let observedMAC = doctorStore.payload?.airportMAC
        let checkedSettings = doctorStore.checkedSettings
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            let runtimeState = DeviceDashboardSnapshotMapper.runtimeStateFromCheckup(
                profile: appStore.deviceRegistry.profile(id: profileID),
                skipSSH: skipSSH,
                state: state,
                summary: summary
            )
            await appStore.deviceRegistry.updateCheckup(
                DeviceDashboardSnapshotMapper.checkupSnapshot(
                    state: state,
                    summary: summary,
                    observedAt: observedAt
                ),
                runtimeState: runtimeState,
                observedMAC: observedMAC,
                checkedSettings: checkedSettings,
                for: profileID
            )
            // Settings saved while it ran: the Checkup tab drops the result
            // too, as it does for a save after a Checkup
            // (DeviceDashboardSession). A later Checkup, preparing, running
            // or run with the new settings, keeps its own.
            if let checkedSettings,
               let current = appStore.deviceRegistry.profile(id: profileID),
               current.settings.changesInstalledSettings(from: checkedSettings),
               !doctorStore.isUnderway, doctorStore.checkedSettings == checkedSettings {
                doctorStore.invalidateResult()
            }
        }
    }

    private func persistStartedDeployState(operation: ActiveOperation, profile: DeviceProfile) {
        let startedAt = Date()
        let payloadFamily = profile.payloadFamily
        let stage = deployStore.currentStage?.stage
        let snapshots = DeviceDashboardSnapshotMapper.startedDeploySnapshots(
            operation: operation,
            payloadFamily: payloadFamily,
            stage: stage,
            startedAt: startedAt
        )
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            await appStore.deviceRegistry.updateInstallOperationState(
                deployState: snapshots.deployState,
                runtimeState: snapshots.runtimeState,
                for: profile.id
            )
        }
    }

    private func updateCurrentDeployStage(stage: OperationStageState?) {
        guard [.deploying, .awaitingConfirmation].contains(deployStore.state),
              let operation = deployStore.run.operation,
              let profileID = operation.profileID else {
            return
        }
        let observedAt = Date()
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            guard let profile = appStore.deviceRegistry.profile(id: profileID),
                  let current = profile.lastDeployState,
                  current.operationID == operation.id.uuidString,
                  current.status.isInProgress else {
                return
            }
            let stage = stage?.stage ?? current.stage
            let snapshots = DeviceDashboardSnapshotMapper.inProgressDeploySnapshots(
                current: current,
                runtimeState: profile.runtimeState,
                status: current.status,
                stage: stage,
                observedAt: observedAt
            )
            await appStore.deviceRegistry.updateInstallOperationState(
                deployState: snapshots.deployState,
                runtimeState: snapshots.runtimeState,
                for: profileID
            )
        }
    }

    private func updateDeployState(run: WorkflowRun) {
        switch run.phase {
        case .awaitingConfirmation(let operation):
            if let profileID = operation.profileID {
                persistAwaitingConfirmationDeployState(operation: operation, profileID: profileID)
            }
        case .finished(let operation, let outcome):
            guard let profileID = operation.profileID else { return }
            // A cancelled confirmation is saved as a failed install.
            if outcome == .succeeded {
                persistSucceededDeployState(operation: operation, profileID: profileID)
            } else {
                persistFailedDeployState(operation: operation, profileID: profileID)
            }
        case .idle, .preparing, .running:
            break
        }
    }

    private func persistFailedDeployState(operation: ActiveOperation, profileID: DeviceProfile.ID) {
        let failedAt = Date()
        let stage = deployStore.currentStage?.stage
        let error = deployStore.error
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            let profile = appStore.deviceRegistry.profile(id: profileID)
            let payloadFamily = profile?.lastDeployState?.payloadFamily
                ?? profile?.payloadFamily
            let snapshots = DeviceDashboardSnapshotMapper.failedDeploySnapshots(
                operation: operation,
                profile: profile,
                stage: stage,
                payloadFamily: payloadFamily,
                error: error,
                failedAt: failedAt
            )
            await appStore.deviceRegistry.updateInstallOperationState(
                deployState: snapshots.deployState,
                runtimeState: snapshots.runtimeState,
                for: profileID
            )
        }
    }

    private func persistSucceededDeployState(operation: ActiveOperation, profileID: DeviceProfile.ID) {
        guard let result = deployStore.result else {
            return
        }
        let finishedAt = Date()
        let currentStage = deployStore.currentStage?.stage
        let rsyncEnabled = deployStore.runOptions?.rsyncEnabled
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            guard let profile = appStore.deviceRegistry.profile(id: profileID) else { return }
            let stage = currentStage ?? profile.lastDeployState?.stage
            let payloadFamily = profile.payloadFamily
            let snapshots = DeviceDashboardSnapshotMapper.succeededDeploySnapshots(
                operation: operation,
                profile: profile,
                result: result,
                payloadFamily: payloadFamily,
                stage: stage,
                finishedAt: finishedAt
            )
            await appStore.deviceRegistry.updateInstallOperationState(
                deployState: snapshots.deployState,
                runtimeState: snapshots.runtimeState,
                rsyncEnabled: rsyncEnabled,
                for: profile.id
            )
        }
    }

    private func persistAwaitingConfirmationDeployState(operation: ActiveOperation, profileID: DeviceProfile.ID) {
        let observedAt = Date()
        let stage = deployStore.currentStage?.stage
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            guard let profile = appStore.deviceRegistry.profile(id: profileID),
                  let current = profile.lastDeployState,
                  current.operationID == operation.id.uuidString,
                  current.status.isInProgress else {
                return
            }
            let stage = stage ?? current.stage
            let snapshots = DeviceDashboardSnapshotMapper.inProgressDeploySnapshots(
                current: current,
                runtimeState: profile.runtimeState,
                status: .awaitingConfirmation,
                stage: stage,
                observedAt: observedAt
            )
            await appStore.deviceRegistry.updateInstallOperationState(
                deployState: snapshots.deployState,
                runtimeState: snapshots.runtimeState,
                for: profileID
            )
        }
    }

    private func invalidateCheckup(for operation: ActiveOperation) {
        guard let profileID = operation.profileID else {
            return
        }
        doctorStore.invalidateResult()
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            await appStore.deviceRegistry.clearCheckup(for: profileID)
        }
    }

    private func updateUninstallSnapshot(state: MaintenanceOperationState) {
        // The run the store followed (updated before the store reads the
        // event) names the device the uninstall ran on.
        guard state == .succeeded,
              case .finished(let operation, .succeeded) = maintenanceStore.uninstallStore.run.phase,
              let profileID = operation.profileID else {
            return
        }
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            await appStore.deviceRegistry.clearInstallState(for: profileID)
        }
    }

    /// A wipe of the disk that held the Samba files (the result's
    /// offer_install) removed the install, as Uninstall does. After a failed
    /// wipe the app cannot tell where the files were, so the install state
    /// stays; the Checkup the wipe cleared when it started tells.
    private func updateWipeDiskSnapshot(state: MaintenanceOperationState) {
        guard state == .succeeded,
              maintenanceStore.wipeDiskStore.result?.offerInstall == true,
              case .finished(let operation, .succeeded) = maintenanceStore.wipeDiskStore.run.phase,
              let profileID = operation.profileID else {
            return
        }
        appStore.deviceRegistry.enqueueOperationUpdate { [self] in
            await appStore.deviceRegistry.clearInstallState(for: profileID)
        }
    }
}
