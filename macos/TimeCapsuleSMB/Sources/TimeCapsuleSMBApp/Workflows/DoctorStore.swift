import Combine
import Foundation

enum DoctorWorkflowState: String, CaseIterable, Equatable, Codable {
    case idle
    case running
    case passed
    case warning
    case failed
    case runFailed

    var title: String {
        switch self {
        case .idle:
            return L10n.string("workflow.state.idle")
        case .running:
            return L10n.string("workflow.state.running")
        case .passed:
            return L10n.string("workflow.state.passed")
        case .warning:
            return L10n.string("workflow.state.warning")
        case .failed:
            return L10n.string("workflow.state.failed")
        case .runFailed:
            return L10n.string("workflow.state.run_failed")
        }
    }
}

/// A Checkup section's verdict: either section failing fails the Checkup,
/// but each says on its own whether the device or this Mac is at fault.
enum DoctorSectionStatus: String, Equatable, Codable {
    case pass
    case warn
    case fail
    /// Nothing ran on the device: SSH was skipped or refused.
    case notChecked = "not_checked"
}

/// A manager verdict a Checkup result reports, with the dashboard row and the
/// Checkup text it shows. DoctorSummary.payloadProblems is the one list.
/// stopsSamba: file sharing is off for it; otherwise Samba serves and only
/// rsync, which is optional, is off. replacesDisk: the disk could not read
/// the files, so a new disk fixes it, not Install.
struct PayloadProblem: Equatable {
    let code: String
    let rowID: String
    let detailKey: String
    let stopsSamba: Bool
    var replacesDisk = false
}

struct DoctorSummary: Equatable {
    static let runtimeNotInstalledResultCode = "runtime_not_installed"
    static let runtimeNotStartedResultCode = "runtime_not_started"
    static let payloadMissingFromDiskResultCode = "payload_missing_from_disk"
    static let payloadDamagedOnDiskResultCode = "payload_damaged_on_disk"
    static let payloadUnreadableOnDiskResultCode = "payload_unreadable_on_disk"
    static let rsyncMissingFromDiskResultCode = "rsync_missing_from_disk"
    static let rsyncDamagedOnDiskResultCode = "rsync_damaged_on_disk"
    static let rsyncUnreadableOnDiskResultCode = "rsync_unreadable_on_disk"
    static let diskNotMountingResultCode = "disk_not_mounting"
    static let diskFailingResultCode = "disk_failing"
    /// The internal disk is a Seagate that cannot load its own firmware: a
    /// new disk is the only fix. FAIL when no other disk serves, WARN beside
    /// a USB disk that does.
    static let diskSeagateFailedResultCode = "disk_seagate_failed"
    /// A process has waited minutes for the disk, and Apple's ACPd waits
    /// behind it: a restart, or a new disk when it comes back.
    static let diskNotRespondingResultCode = "disk_not_responding"
    /// The dashboard's code for a disk check stuck on the disk, which Checkup
    /// reports as disk_not_responding with `disk_check`: a running repair gets
    /// a few more minutes before the unplug, which would stop it.
    static let diskCheckNotRespondingResultCode = "disk_check_not_responding"
    /// Stuck processes that all wait for kernel memory, not on the disk: a
    /// restart, and nothing about a failing disk. A disk process among them
    /// holds up ACPd and the disk as diskNotRespondingResultCode does.
    static let kernelMemoryLowResultCode = "kernel_memory_low"
    /// The device refused a command it was sent: too many programs running, or
    /// too little memory. The Checkup ends there, with nothing known about the disk.
    static let deviceCannotStartProgramsResultCode = "device_cannot_start_programs"
    /// An AirPort Utility erase left a volume only in memory: the next
    /// restart takes it and everything saved on it.
    static let diskVolumesInMemoryResultCode = "disk_volumes_in_memory"
    /// The disk's own SMART check says it is failing; Samba still serves.
    static let diskSmartFailingResultCode = "disk_smart_failing"
    /// Debug logging is on, which slows the device; Samba still serves.
    static let debugLoggingOnResultCode = "debug_logging_on"
    /// This Mac's settings differ from the device's installed ones: the
    /// device keeps those until the next install, and Samba still serves.
    static let settingsNotAppliedResultCode = "settings_not_applied"
    /// This boot's kernel disk errors while Samba still serves: the disk may
    /// be failing. One code per disk the helper could name, each with its
    /// own catalog sentence.
    static let diskErrorsLoggedResultCodes: Set<String> = [
        "disk_errors_logged", "disk_errors_logged_internal", "disk_errors_logged_usb",
    ]
    static let acpdBrokenResultCode = "apple_acpd_broken"
    /// A restart TimeCapsuleSMB asked for, often from another operation, was
    /// under way: the Checkup stopped before checking the device.
    static let deviceRestartingResultCode = "device_restarting"
    /// The installed files are missing from every disk, as after an Erase in
    /// AirPort Utility, the disk's copy of Samba is damaged, or the disk could
    /// not read it (a failing disk); or rsync's files are missing,
    /// damaged or unreadable, which leaves Samba serving. Those that stop
    /// Samba come first.
    static let payloadProblems = [
        PayloadProblem(code: payloadMissingFromDiskResultCode, rowID: "runtime-payload-missing",
                       detailKey: "doctor.check.payload_missing_from_disk", stopsSamba: true),
        PayloadProblem(code: payloadDamagedOnDiskResultCode, rowID: "runtime-payload-damaged",
                       detailKey: "doctor.check.payload_damaged_on_disk", stopsSamba: true),
        PayloadProblem(code: payloadUnreadableOnDiskResultCode, rowID: "runtime-payload-unreadable",
                       detailKey: "doctor.check.payload_unreadable_on_disk", stopsSamba: true, replacesDisk: true),
        PayloadProblem(code: rsyncMissingFromDiskResultCode, rowID: "runtime-rsync-missing",
                       detailKey: "doctor.check.rsync_missing_from_disk", stopsSamba: false),
        PayloadProblem(code: rsyncDamagedOnDiskResultCode, rowID: "runtime-rsync-damaged",
                       detailKey: "doctor.check.rsync_damaged_on_disk", stopsSamba: false),
        PayloadProblem(code: rsyncUnreadableOnDiskResultCode, rowID: "runtime-rsync-unreadable",
                       detailKey: "doctor.check.rsync_unreadable_on_disk", stopsSamba: false, replacesDisk: true),
    ]

    static func payloadProblem(code: String?) -> PayloadProblem? {
        payloadProblems.first { $0.code == code }
    }

    let passCount: Int
    let warnCount: Int
    let failCount: Int
    let infoCount: Int
    let runtimeNotInstalled: Bool
    let runtimeNotStarted: Bool
    /// The check code of a manager verdict (payloadProblems), the first in
    /// that list when there are several. nil when none.
    let payloadProblemCode: String?
    var payloadProblem: PayloadProblem? { Self.payloadProblem(code: payloadProblemCode) }
    /// A disk will not mount and no other holds the Samba files, as when
    /// diskd hangs on a disk that stopped answering.
    let diskNotMounting: Bool
    /// The disk reported errors it could not recover from: it outranks the
    /// payload problems, whose fix (Install) it would undo.
    let diskFailing: Bool
    /// The internal disk is a failed Seagate and no other disk serves (its
    /// line is a FAIL): only a new disk helps. Its WARN, beside a USB disk
    /// that serves, leaves Install and Activate the fixes for anything else.
    let diskSeagateFailed: Bool
    /// The disk has stopped responding (diskNotRespondingResultCode). It
    /// explains a silent ACPd and a disk that will not mount.
    let diskNotResponding: Bool
    /// What is stuck on the disk is a disk check (diskCheckNotRespondingResultCode).
    let diskCheckNotResponding: Bool
    /// The device itself is what is short, not its disk: kernelMemoryLowResultCode
    /// or deviceCannotStartProgramsResultCode. Neither Install nor Activate helps.
    let deviceShortageCode: String?
    /// The device checks or formats a disk, which Install and Activate must
    /// not interrupt.
    let diskBusy: Bool
    /// A volume exists only until the next restart (diskVolumesInMemoryResultCode).
    let diskVolumesInMemory: Bool
    /// Apple's ACPd is gone (an ACPd check's acpd_gone): it quit, or a restart
    /// tore it down without restarting the device. Only unplugging the device
    /// brings it back, and the device's disks go with it.
    let acpdGone: Bool
    /// The device was restarting (deviceRestartingResultCode).
    let deviceRestarting: Bool
    let checks: [DoctorCheckPayload]
    let sections: [DoctorCheckDomain: DoctorSection]
    /// nil only for a payload without one, which the bundled helper never sends.
    let overallStatus: DoctorSectionStatus?

    /// The checks a running Checkup has reported so far, shown as they arrive.
    static func liveChecks(from events: [BackendEvent]) -> [DoctorCheckPayload] {
        events
            .filter { $0.type == "check" && $0.operation == "doctor" }
            .map { DoctorCheckPayload(status: $0.status ?? "", message: $0.message ?? "", details: $0.details ?? .object([:])) }
    }

    init(payload: DoctorPayload) {
        self.passCount = Self.count(status: "PASS", in: payload)
        self.warnCount = Self.count(status: "WARN", in: payload)
        self.failCount = Self.count(status: "FAIL", in: payload)
        self.infoCount = Self.count(status: "INFO", in: payload)
        self.runtimeNotInstalled = Self.containsResultCode(Self.runtimeNotInstalledResultCode, in: payload)
        self.runtimeNotStarted = Self.containsResultCode(Self.runtimeNotStartedResultCode, in: payload)
        self.payloadProblemCode = Self.payloadProblems.first { Self.containsResultCode($0.code, in: payload) }?.code
        self.diskNotMounting = Self.containsResultCode(Self.diskNotMountingResultCode, in: payload)
        self.diskFailing = Self.containsResultCode(Self.diskFailingResultCode, in: payload)
        self.diskSeagateFailed = payload.results.contains { check in
            check.details.stringValue(for: "code") == Self.diskSeagateFailedResultCode
                && DoctorCheckDomainPolicy.normalizedStatus(check.status) == "FAIL"
        }
        self.diskNotResponding = Self.containsResultCode(Self.diskNotRespondingResultCode, in: payload)
        self.diskCheckNotResponding = payload.results.contains { check in
            guard case .object(let details) = check.details else { return false }
            return details["code"] == .string(Self.diskNotRespondingResultCode) && details["disk_check"] == .bool(true)
        }
        self.deviceShortageCode = [Self.kernelMemoryLowResultCode, Self.deviceCannotStartProgramsResultCode]
            .first { Self.containsResultCode($0, in: payload) }
        self.diskBusy = ["disk_check_running", "disk_format_running"].contains { Self.containsResultCode($0, in: payload) }
        self.diskVolumesInMemory = Self.containsResultCode(Self.diskVolumesInMemoryResultCode, in: payload)
        self.acpdGone = payload.results.contains { check in
            guard case .object(let details) = check.details else { return false }
            return details["acpd_gone"] == .bool(true)
        }
        self.deviceRestarting = Self.containsResultCode(Self.deviceRestartingResultCode, in: payload)
        self.checks = payload.results
        self.sections = Dictionary(
            (payload.sections ?? [:]).map { (DoctorCheckDomainPolicy.domain(for: $0.key), $0.value) },
            uniquingKeysWith: { first, _ in first }
        )
        self.overallStatus = payload.status
    }

    private static func count(status: String, in payload: DoctorPayload) -> Int {
        payload.counts[status] ?? payload.results.filter { $0.status == status }.count
    }

    private static func containsResultCode(_ code: String, in payload: DoctorPayload) -> Bool {
        payload.results.contains { check in
            check.details.stringValue(for: "code") == code
        }
    }
}

@MainActor
final class DoctorStore: ObservableObject {
    @Published var skipSSH = false
    @Published var skipBonjour = false
    @Published var skipSMB = false
    @Published private(set) var state: DoctorWorkflowState = .idle
    @Published private(set) var payload: DoctorPayload?
    @Published private(set) var summary: DoctorSummary?
    @Published private(set) var error: BackendErrorViewModel?
    @Published private(set) var currentStage: OperationStageState?
    @Published private(set) var passwordInvalidProfileID: DeviceProfile.ID?
    /// The profile settings the last Checkup sent, which its result compared
    /// with the device; nil when it sent none.
    private(set) var checkedSettings: DeviceProfileSettings?

    let backend: BackendClient
    private let coordinator: OperationCoordinator
    private let laneKey: OperationLaneKey

    private let operationObserver = BackendOperationObserver()
    /// Whether a Checkup of this store's own is in flight (WorkflowRun).
    @Published private(set) var run = WorkflowRun()
    private var cancellables: Set<AnyCancellable> = []

    convenience init() {
        self.init(backend: BackendClient())
    }

    convenience init(backend: BackendClient) {
        self.init(coordinator: OperationCoordinator(backend: backend), laneKey: .app)
    }

    convenience init(coordinator: OperationCoordinator) {
        self.init(coordinator: coordinator, laneKey: .app)
    }

    init(coordinator: OperationCoordinator, laneKey: OperationLaneKey) {
        let lane = coordinator.lane(for: laneKey)
        self.backend = lane.backend
        self.coordinator = coordinator
        self.laneKey = laneKey
        observeBackend(lane.backend)
    }

    private func observeBackend(_ backend: BackendClient) {
        backend.didUpdateEvents
            .sink { [weak self] events in
                // Consume terminal events before another run can clear this request's history.
                self?.process(events)
            }
            .store(in: &cancellables)
        backend.$isRunning
            .dropFirst()
            .sink { [weak self] _ in
                self?.objectWillChange.send()
            }
            .store(in: &cancellables)
    }

    var events: [BackendEvent] {
        backend.events
    }

    var isRunning: Bool {
        backend.isRunning
    }

    /// A Checkup is preparing (waiting for the Local Network check, which
    /// shows as running before the helper starts) or running.
    var isUnderway: Bool {
        isRunning || state == .running
    }

    var isBusy: Bool {
        backend.isRunning || backend.pendingConfirmation != nil
    }

    var canCancel: Bool {
        backend.canCancel
    }

    @discardableResult
    func runDoctor(
        password: String,
        profile: DeviceProfile? = nil,
        localNetworkPreflight: LocalNetworkPreflightResult? = nil
    ) -> OperationStartResult {
        guard !isBusy else {
            // A Checkup of this store's own, running or still finishing in
            // the helper, keeps its state; any other store records the
            // refusal (WorkflowRun.showsRefusal).
            if run.showsRefusal(laneOperation: backend.activeOperationName, own: "doctor") {
                rejectRun(.operationAlreadyRunning)
            }
            return .rejected(WorkflowLocalError.operationAlreadyRunning.message)
        }
        backend.clear()
        let start = coordinator.run(
            operation: "doctor",
            params: OperationParams.Doctor.run(
                skipSSH: skipSSH,
                skipBonjour: skipBonjour,
                skipSMB: skipSMB,
                settings: profile?.settings,
                localNetworkPreflight: localNetworkPreflight
            ),
            context: profile?.runtimeContext,
            activeDeviceID: profile?.id,
            password: password,
            laneKey: laneKey
        )
        guard case .started(let operation) = start else {
            if let message = start.rejectionMessage {
                rejectRun(message)
            } else {
                rejectRun(.operationCouldNotStart)
            }
            return start
        }
        operationObserver.start(operation)
        run.reduce(.started(operation))
        resetForRun()
        checkedSettings = profile?.settings
        passwordInvalidProfileID = nil
        process(backend.events)
        return start
    }

    /// Shows the Checkup as running while the app asks macOS about Local
    /// Network permission, before the helper starts: it neither looks idle
    /// nor offers to start again.
    func beginPreparing() {
        guard !isBusy else {
            return
        }
        backend.clear()
        resetForRun()
        run.reduce(.preparing)
    }

    private func resetForRun() {
        state = .running
        payload = nil
        summary = nil
        error = nil
        currentStage = nil
    }

    func clear() {
        backend.clear()
        operationObserver.clear()
        clearResultState()
    }

    func invalidateResult() {
        operationObserver.ignoreExistingEvents(backend.events)
        clearResultState()
    }

    private func clearResultState() {
        state = .idle
        payload = nil
        summary = nil
        error = nil
        currentStage = nil
        passwordInvalidProfileID = nil
        endRun(.cleared)
    }

    func cancel() {
        backend.cancel()
    }

    private func process(_ events: [BackendEvent]) {
        operationObserver.process(events) { event, operation in
            handle(event, activeOperation: operation)
        }
    }

    private func handle(_ event: BackendEvent, activeOperation: ActiveOperation) {
        guard event.operation == "doctor" else {
            return
        }

        if let stage = OperationStageState(event: event) {
            currentStage = stage
            return
        }

        if event.type == "error" {
            if event.code == "auth_failed" {
                passwordInvalidProfileID = activeOperation.profileID
            }
            error = BackendErrorViewModel(event: event)
            state = .runFailed
            endRun(.failed)
            return
        }

        guard event.type == "result" else {
            return
        }
        applyDoctorResult(event)
    }

    private func applyDoctorResult(_ event: BackendEvent) {
        do {
            let decoded = try event.decodePayload(DoctorPayload.self)
            payload = decoded
            summary = DoctorSummary(payload: decoded)
            error = nil
            switch summary?.overallStatus {
            case .fail?:
                state = .failed
            case .warn?:
                state = .warning
            default:
                state = decoded.fatal || event.ok == false ? .failed : .passed
            }
            endRun(.succeeded)
        } catch {
            self.error = BackendErrorViewModel(
                operation: "doctor",
                code: "contract_decode_failed",
                message: error.localizedDescription
            )
            state = .runFailed
            endRun(.failed)
        }
    }

    /// Stops following the helper and ends the run: every way a run ends
    /// goes through here, so the dashboard always sees it end.
    private func endRun(_ event: WorkflowRun.Event) {
        operationObserver.finish()
        run.reduce(event)
    }

    private func rejectRun(_ message: String) {
        error = BackendErrorViewModel(
            operation: "doctor",
            code: "operation_rejected",
            message: message
        )
        currentStage = nil
        state = .runFailed
        endRun(.failed)
    }

    private func rejectRun(_ localError: WorkflowLocalError) {
        error = BackendErrorViewModel(operation: "doctor", localError: localError)
        currentStage = nil
        state = .runFailed
        endRun(.failed)
    }

}
