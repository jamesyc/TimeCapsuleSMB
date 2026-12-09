import Combine
import Foundation

@MainActor
final class MaintenanceWorkflowOperation {
    let name: String

    private let coordinator: OperationCoordinator
    private let lane: OperationLane
    private var backend: BackendClient { lane.backend }
    private let operationObserver = BackendOperationObserver()
    /// Whether a run of this workflow is in flight, followed from the helper's
    /// events (WorkflowRun). The store's own state says what the run found.
    private(set) var run = WorkflowRun()
    private var cancellables: Set<AnyCancellable> = []
    private var eventHandler: (BackendEvent, ActiveOperation) -> Void = { _, _ in }
    private var runningChangedHandler: () -> Void = {}

    init(
        name: String,
        backend: BackendClient,
        coordinator: OperationCoordinator? = nil,
        laneKey: OperationLaneKey? = nil
    ) {
        self.name = name
        let coordinator = coordinator ?? OperationCoordinator(backend: backend)
        self.coordinator = coordinator
        self.lane = coordinator.lane(for: laneKey ?? .app)

        self.backend.didUpdateEvents
            .sink { [weak self] events in
                // Consume terminal events before another run can clear this request's history.
                self?.process(events)
            }
            .store(in: &cancellables)
        self.backend.$isRunning
            .dropFirst()
            .sink { [weak self] _ in
                self?.runningChangedHandler()
            }
            .store(in: &cancellables)
    }

    func bind(
        onEvent: @escaping (BackendEvent, ActiveOperation) -> Void,
        onRunningChanged: @escaping () -> Void
    ) {
        eventHandler = onEvent
        runningChangedHandler = onRunningChanged
    }

    var events: [BackendEvent] { backend.events }
    var isRunning: Bool { backend.isRunning }
    var isBusy: Bool { lane.isBusy }

    func clear() {
        backend.clear()
        operationObserver.clear()
        run.reduce(.cleared)
    }

    func resetForRun() {
        clear()
    }

    func finishObserver() {
        operationObserver.finish()
    }

    /// Refuses a start because a job is already running. A store whose own job
    /// runs, or whose helper is still finishing it, keeps that job's state;
    /// any other store records the refusal (WorkflowRun.showsRefusal).
    func refuseAlreadyRunning(record: () -> Void) -> OperationStartResult {
        if run.showsRefusal(laneOperation: backend.activeOperationName, own: name) {
            record()
        }
        return .rejected(WorkflowLocalError.operationAlreadyRunning.message)
    }

    @discardableResult
    func start(
        params: [String: JSONValue],
        profile: DeviceProfile?,
        password: String?,
        resetRunState: () -> Void,
        rejectRun: (String) -> Void
    ) -> OperationStartResult {
        guard !isBusy else {
            return .rejected(WorkflowLocalError.operationAlreadyRunning.message)
        }
        resetRunState()
        let start = coordinator.run(
            operation: name,
            params: params,
            context: profile?.runtimeContext,
            activeDeviceID: profile?.id,
            password: password,
            laneKey: lane.key
        )
        switch start {
        case .started(let operation):
            operationObserver.start(operation)
            run.reduce(.started(operation))
        case .rejected(let message):
            rejectRun(message)
        }
        return start
    }

    private func process(_ events: [BackendEvent]) {
        operationObserver.process(events) { event, operation in
            if event.operation == name, let runEvent = Self.runEvent(event) {
                run.reduce(runEvent)
            }
            eventHandler(event, operation)
        }
    }

    /// What a helper event does to the run, before the store reads it: a
    /// stage, an outcome or a confirmation. Logs, progress and checks change
    /// nothing. A confirmation the app cannot read never gets here: the
    /// backend client turns it into a contract error.
    nonisolated static func runEvent(_ event: BackendEvent) -> WorkflowRun.Event? {
        switch (event.type, event.code) {
        case ("error", "confirmation_required"):
            return .confirmationRequired
        case ("error", "confirmation_cancelled"):
            return .confirmationCancelled
        case ("error", _):
            return .failed
        case ("result", _):
            return event.ok == false ? .failed : .succeeded
        case ("stage", _):
            return .stage
        default:
            return nil
        }
    }

    func localError(_ localError: WorkflowLocalError) -> BackendErrorViewModel {
        BackendErrorViewModel(operation: name, localError: localError)
    }

    func rejectedError(message: String) -> BackendErrorViewModel {
        BackendErrorViewModel(operation: name, code: "operation_rejected", message: message)
    }

    func falseResultError(from event: BackendEvent) -> BackendErrorViewModel {
        BackendErrorViewModel(event: event)
    }

    /// The run took the result as succeeded before the store read it; a
    /// result the store cannot decode failed it. Returns the error to show.
    func resultUnreadable(_ decodeError: Error) -> BackendErrorViewModel {
        run.reduce(.resultUnreadable)
        return BackendErrorViewModel(
            operation: name,
            code: "contract_decode_failed",
            message: decodeError.localizedDescription
        )
    }
}
