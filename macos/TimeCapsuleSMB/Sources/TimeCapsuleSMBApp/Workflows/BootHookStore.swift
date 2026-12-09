import Combine
import Foundation

enum FlashPlanMode: String, Codable, CaseIterable, Equatable, Identifiable {
    case patch
    case restore
    case checkApple = "check_apple"
    case downloadOnly = "download_only"

    var id: String { rawValue }
}

enum BootHookState: String, CaseIterable, Equatable {
    case readingBanks
    case savingBackup
    case analyzingBanks
    case planAvailable
    case appleCheckComplete
    case appleCheckIncomplete
    case appleFirmwareMismatch
    case appleFirmwareReady
    case ready
    case awaitingStrongConfirmation
    case writing
    case readbackValidating
    case writeNotNeeded
    case writeValidatedSnapshotStale
    case restoreRebooting
    case failed

    var title: String {
        switch self {
        case .readingBanks:
            return L10n.string("workflow.state.reading_firmware_banks")
        case .savingBackup:
            return L10n.string("workflow.state.saving_backup")
        case .analyzingBanks:
            return L10n.string("workflow.state.analyzing_firmware")
        case .planAvailable:
            return L10n.string("workflow.state.plan_available")
        case .appleCheckComplete:
            return L10n.string("workflow.state.apple_check_complete")
        case .appleCheckIncomplete:
            return L10n.string("workflow.state.apple_check_incomplete")
        case .appleFirmwareMismatch:
            return L10n.string("workflow.state.apple_firmware_mismatch")
        case .appleFirmwareReady:
            return L10n.string("workflow.state.apple_firmware_ready")
        case .ready:
            return L10n.string("workflow.state.ready")
        case .awaitingStrongConfirmation:
            return L10n.string("workflow.state.awaiting_confirmation")
        case .writing:
            return L10n.string("workflow.state.writing_firmware")
        case .readbackValidating:
            return L10n.string("workflow.state.validating_write")
        case .writeNotNeeded:
            return L10n.string("workflow.state.write_not_needed")
        case .writeValidatedSnapshotStale:
            return L10n.string("workflow.state.snapshot_stale")
        case .restoreRebooting:
            return L10n.string("workflow.state.rebooting_after_restore")
        case .failed:
            return L10n.string("workflow.state.failed")
        }
    }
}

/// The firmware fields a plan or write uses.
struct BootHookFirmwareSelection: Equatable {
    let version: String
    let templatePath: String
}

/// The boot hook panel's store. Its model (BootHookModel) is one state
/// machine that makes every change; the store starts runs, turns the
/// helper's events into the model's events, and keeps the view's error and
/// stage.
@MainActor
final class BootHookStore: ObservableObject {
    @Published private(set) var model = BootHookModel()
    @Published private(set) var currentStage: OperationStageState?
    @Published private(set) var error: BackendErrorViewModel?
    @Published private(set) var passwordInvalidProfileID: DeviceProfile.ID?
    @Published var firmwareVersion = "" {
        didSet {
            invalidatePlanIfFirmwareSelectionChanged()
        }
    }
    @Published var firmwareTemplatePath = "" {
        didSet {
            invalidatePlanIfFirmwareSelectionChanged()
        }
    }

    /// Whether the latest run connects to the device: a backup or a write. A
    /// plan reads only the saved backup, so its failure says nothing about
    /// the device.
    private(set) var lastRunConnectsToDevice = false
    private let operation: MaintenanceWorkflowOperation

    init(
        backend: BackendClient,
        coordinator: OperationCoordinator? = nil,
        laneKey: OperationLaneKey? = nil
    ) {
        self.operation = MaintenanceWorkflowOperation(
            name: "flash",
            backend: backend,
            coordinator: coordinator,
            laneKey: laneKey
        )
        self.operation.bind(onEvent: { [weak self] event, activeOperation in
            self?.handle(event, activeOperation: activeOperation)
        }, onRunningChanged: { [weak self] in
            self?.objectWillChange.send()
        })
    }

    var state: BootHookState { model.state }
    var backup: FlashBackupPayload? { model.backup }
    var plan: FlashPlanPayload? { model.plan }
    var writeResult: FlashWritePayload? { model.writeResult }
    var backupSnapshotStale: Bool { model.backupStale }
    /// The dashboard's alert asking the user to unplug the device.
    var showsManualPowerCycleNotice: Bool { model.showsManualPowerCycleNotice }

    var events: [BackendEvent] { operation.events }
    var isRunning: Bool { operation.isRunning }
    var isBusy: Bool { operation.isBusy }

    var canPlan: Bool {
        !isBusy && backup != nil && !backupSnapshotStale
    }

    var canWritePatch: Bool {
        canWrite(mode: .patch)
    }

    var canWriteRestore: Bool {
        canWrite(mode: .restore)
    }

    var manualPowerCycleRequiredAfterWrite: Bool {
        writeResult?.manualStepRequired ?? false
    }

    @discardableResult
    func backUpAndInspectFirmware(password: String, profile: DeviceProfile? = nil) -> OperationStartResult {
        startRun(.backup, params: OperationParams.Flash.backup(), profile: profile, password: password)
    }

    @discardableResult
    func planFirmware(mode: FlashPlanMode, profile: DeviceProfile? = nil) -> OperationStartResult {
        guard !isBusy else {
            return rejectAlreadyRunning()
        }
        guard let backupDir = backup?.backupDir, !backupSnapshotStale else {
            return reject(.flashBackupRequired)
        }
        let selection = currentFirmwareSelection
        return startRun(
            .plan(selection),
            params: OperationParams.Flash.plan(
                backupDir: backupDir,
                mode: mode,
                firmwareVersion: selection.version,
                firmwareTemplate: selection.templatePath
            ),
            profile: profile
        )
    }

    @discardableResult
    func writeFirmware(mode: FlashPlanMode, password: String, profile: DeviceProfile? = nil) -> OperationStartResult {
        guard !isBusy else {
            return rejectAlreadyRunning()
        }
        guard let plan, plan.mode == mode, plan.writeRequested, let backupDir = backup?.backupDir else {
            return reject(.flashPlanRequired)
        }
        let selection = currentFirmwareSelection
        // A field change drops the plan, so this cannot fail today; it keeps a
        // firmware write from ever using values that were never planned.
        guard model.plannedSelection == selection else {
            return reject(.flashPlanStale)
        }
        return startRun(
            .write(begun: false),
            params: OperationParams.Flash.write(
                backupDir: backupDir,
                mode: mode,
                firmwareVersion: selection.version,
                firmwareTemplate: selection.templatePath
            ),
            profile: profile,
            password: password
        )
    }

    @discardableResult
    func rejectAlreadyRunning() -> OperationStartResult {
        operation.refuseAlreadyRunning { _ = reject(.operationAlreadyRunning) }
    }

    func dismissManualPowerCycleNotice() {
        model.reduce(.noticeDismissed)
    }

    private func canWrite(mode: FlashPlanMode) -> Bool {
        !isBusy
            && plan?.mode == mode
            && plan?.writeRequested == true
            && model.plannedSelection == currentFirmwareSelection
            && [.planAvailable, .failed].contains(state)
    }

    private func handle(_ event: BackendEvent, activeOperation: ActiveOperation) {
        guard event.operation == operation.name else {
            return
        }

        if let stage = OperationStageState(event: event) {
            currentStage = stage
            model.reduce(.stage(name: stage.stage, risk: stage.risk, cancellable: stage.cancellable))
            return
        }

        if event.type == "error" {
            applyError(event, activeOperation: activeOperation)
            return
        }

        guard event.type == "result" else {
            return
        }
        if event.ok == false {
            error = operation.falseResultError(from: event)
            fail()
            return
        }
        applyResult(event)
    }

    private func applyResult(_ event: BackendEvent) {
        do {
            switch model.run {
            case .backup:
                model.reduce(.backedUp(try event.decodePayload(FlashBackupPayload.self)))
            case .plan:
                model.reduce(.planned(try event.decodePayload(FlashPlanPayload.self), current: currentFirmwareSelection))
            case .write:
                model.reduce(.written(try event.decodePayload(FlashWritePayload.self)))
            case nil:
                break
            }
            error = nil
            currentStage = nil
        } catch {
            self.error = operation.contractDecodeError(error)
            model.reduce(.failed(backupOutdated: false))
        }
        finishRun()
    }

    private func applyError(_ event: BackendEvent, activeOperation: ActiveOperation) {
        if event.code == "confirmation_required" {
            // Without a confirmation the app can read there is nothing to
            // confirm, and the helper has already exited: the write failed.
            guard PendingConfirmation(confirmationEvent: event, originalParams: [:]) != nil else {
                error = operation.contractDecodeError(BackendContractError.payloadDecodeFailed(
                    operation: operation.name, payloadType: "PendingConfirmation", message: "no confirmation_id"
                ))
                fail()
                return
            }
            error = nil
            model.reduce(.confirmationRequired)
            return
        }
        if event.code == "confirmation_cancelled" {
            error = nil
            currentStage = nil
            model.reduce(.confirmationCancelled)
            finishRun()
            return
        }
        if event.code == "auth_failed" {
            passwordInvalidProfileID = activeOperation.profileID
        }
        error = BackendErrorViewModel(event: event)
        // The live bank no longer matches the backup the plan came from.
        fail(backupOutdated: event.code == "flash_backup_outdated")
    }

    private func fail(backupOutdated: Bool = false) {
        model.reduce(.failed(backupOutdated: backupOutdated))
        finishRun()
    }

    /// A template file is the build it holds, so a version applies only
    /// without one; the helper refuses both.
    var firmwareVersionApplies: Bool {
        firmwareTemplatePath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var currentFirmwareSelection: BootHookFirmwareSelection {
        BootHookFirmwareSelection(
            version: firmwareVersionApplies ? firmwareVersion.trimmingCharacters(in: .whitespacesAndNewlines) : "",
            templatePath: firmwareTemplatePath.trimmingCharacters(in: .whitespacesAndNewlines)
        )
    }

    private func invalidatePlanIfFirmwareSelectionChanged() {
        model.reduce(.selection(currentFirmwareSelection))
    }

    private func reject(_ localError: WorkflowLocalError) -> OperationStartResult {
        error = operation.localError(localError)
        model.reduce(.refused)
        return .rejected(localError.message)
    }

    private func startRun(
        _ run: BootHookModel.Run,
        params: [String: JSONValue],
        profile: DeviceProfile?,
        password: String? = nil
    ) -> OperationStartResult {
        let start = operation.start(
            params: params,
            profile: profile,
            password: password,
            resetRunState: resetRunState,
            rejectRun: { message in
                error = operation.rejectedError(message: message)
                model.reduce(.refused)
            }
        )
        if case .started = start {
            model.reduce(.started(run))
            if case .plan = run {
                lastRunConnectsToDevice = false
            } else {
                lastRunConnectsToDevice = true
            }
        }
        return start
    }

    private func resetRunState() {
        operation.resetForRun()
        error = nil
        currentStage = nil
        passwordInvalidProfileID = nil
    }

    private func finishRun() {
        operation.finishObserver()
        // The fields are locked while busy, but a template chosen in a panel
        // opened before the run can still land during it. The lane can still
        // be busy after this, while the helper exits.
        invalidatePlanIfFirmwareSelectionChanged()
    }
}
