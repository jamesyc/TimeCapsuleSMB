import Combine
import Foundation

@MainActor
final class BackendClient: ObservableObject {
    @Published var helperPath: String
    @Published var events: [BackendEvent] = [] {
        didSet { didUpdateEvents.send(events) }
    }
    // Workflow completion must be consumed before a retry clears history, but
    // after that history is readable by observers of the resulting store state.
    let didUpdateEvents = PassthroughSubject<[BackendEvent], Never>()
    @Published var isRunning = false
    @Published var lastExitCode: Int32?
    @Published var pendingConfirmation: PendingConfirmation?
    @Published var currentStage: String?
    @Published var currentRisk: String?
    @Published var currentCancellable: Bool?
    @Published private(set) var activeOperationName: String?

    private let runner: any HelperRunning
    private var runTask: Task<Void, Never>?
    private var activeCall: BackendCall?
    /// Cancel was pressed during the current run. The helper can ask for a
    /// confirmation and still be running (it reports telemetry before it
    /// exits): that Cancel answers the confirmation once the run ends.
    private var cancelRequested = false

    init(
        runner: any HelperRunning = HelperRunner(),
        helperPath: String = ProcessInfo.processInfo.environment["TCAPSULE_HELPER"] ?? ""
    ) {
        self.runner = runner
        self.helperPath = helperPath
    }

    deinit {
        runTask?.cancel()
    }

    func makeSibling() -> BackendClient {
        BackendClient(runner: runner, helperPath: helperPath)
    }

    func clear() {
        guard !isRunning else {
            return
        }
        events.removeAll()
        lastExitCode = nil
        pendingConfirmation = nil
        currentStage = nil
        currentRisk = nil
        currentCancellable = nil
        activeOperationName = nil
    }

    var canCancel: Bool {
        isRunning && (currentCancellable ?? true)
    }

    func run(
        operation: String,
        params: [String: JSONValue] = [:],
        context: DeviceRuntimeContext? = nil,
        requestID: String = UUID().uuidString
    ) {
        guard !isRunning else { return }
        var runParams = params
        if let context, runParams["config"] == nil {
            runParams["config"] = .string(context.configURL.path)
        }
        if let airportMAC = context?.airportMAC, runParams["airport_mac"] == nil {
            runParams["airport_mac"] = .string(airportMAC)
        }
        if let lanRouterMAC = context?.lanRouterMAC, runParams["lan_router_mac"] == nil {
            runParams["lan_router_mac"] = .string(lanRouterMAC)
        }
        isRunning = true
        cancelRequested = false
        lastExitCode = nil
        pendingConfirmation = nil
        currentStage = nil
        currentRisk = nil
        currentCancellable = nil
        activeOperationName = operation
        activeCall = BackendCall(operation: operation, params: runParams, context: context, requestID: requestID)
        let helperPath = self.helperPath.trimmingCharacters(in: .whitespacesAndNewlines)
        let runner = self.runner
        let updateTarget = BackendClientUpdateTarget(
            appendEvent: { [weak self] event in
                self?.appendEvent(event)
            },
            finishRun: { [weak self] exitCode in
                self?.finishRun(exitCode: exitCode)
            }
        )
        runTask = Task.detached(priority: .userInitiated) { [runner, updateTarget, helperPath, operation, runParams, context, requestID] in
            let result = await runner.run(
                helperPath: helperPath.isEmpty ? nil : helperPath,
                operation: operation,
                params: runParams,
                requestID: requestID,
                context: context
            ) { event in
                await updateTarget.appendEvent(event)
            }
            await updateTarget.finishRun(exitCode: result.exitCode)
        }
    }

    func cancel() {
        guard canCancel else { return }
        cancelRequested = true
        runTask?.cancel()
    }

    func confirmPending() {
        guard let confirmation = pendingConfirmation, !isRunning else { return }
        pendingConfirmation = nil
        run(
            operation: confirmation.operation,
            params: confirmation.params,
            context: confirmation.context,
            requestID: confirmation.requestID
        )
    }

    func cancelPendingConfirmation() {
        guard let confirmation = pendingConfirmation, !isRunning else { return }
        pendingConfirmation = nil
        events.append(BackendEvent.error(
            operation: confirmation.operation,
            code: "confirmation_cancelled",
            message: L10n.string("helper.error.cancelled"),
            requestId: confirmation.requestID
        ))
    }

    fileprivate func appendEvent(_ event: BackendEvent) {
        // Filter before updating cancellation policy or creating a confirmation;
        // workflow observers cannot undo those backend changes. Legacy events
        // without a request ID are still accepted.
        if let requestID = event.requestId, requestID != activeCall?.requestID {
            return
        }
        let event = Self.readable(event)
        if event.type == "stage" {
            currentStage = event.stage
            currentRisk = event.risk
            currentCancellable = event.cancellable
        }
        // A migration reports progress every few seconds for many minutes;
        // keep only the latest report of a run of them.
        if event.type == "progress", let last = events.last, last.type == "progress",
           last.operation == event.operation, last.stage == event.stage {
            events[events.count - 1] = event
            return
        }
        if let activeCall, let confirmation = PendingConfirmation(
            confirmationEvent: event,
            originalParams: activeCall.params,
            requestID: activeCall.requestID,
            context: activeCall.context
        ) {
            pendingConfirmation = confirmation
        }
        events.append(event)
    }

    /// A `confirmation_required` the app cannot read (no confirmation_id)
    /// has nothing to confirm: it is kept as the contract error it is, so no
    /// workflow waits for a confirmation that never comes, and the timeline
    /// and diagnostics show the failure.
    private static func readable(_ event: BackendEvent) -> BackendEvent {
        guard event.type == "error", event.code == "confirmation_required",
              PendingConfirmation(confirmationEvent: event, originalParams: [:]) == nil else {
            return event
        }
        let decodeError = BackendContractError.payloadDecodeFailed(
            operation: event.operation, payloadType: "PendingConfirmation", message: "no confirmation_id"
        )
        return BackendEvent.error(operation: event.operation, code: "contract_decode_failed",
                                  message: decodeError.localizedDescription, requestId: event.requestId)
    }

    fileprivate func finishRun(exitCode: Int32) {
        lastExitCode = exitCode
        isRunning = false
        runTask = nil
        activeCall = nil
        activeOperationName = nil
        if cancelRequested {
            cancelRequested = false
            // No dialog opens after the user pressed Cancel.
            cancelPendingConfirmation()
        }
    }
}

private struct BackendCall: Sendable {
    let operation: String
    let params: [String: JSONValue]
    let context: DeviceRuntimeContext?
    let requestID: String
}

private final class BackendClientUpdateTarget: Sendable {
    private let appendEventOnMain: @MainActor @Sendable (BackendEvent) -> Void
    private let finishRunOnMain: @MainActor @Sendable (Int32) -> Void

    init(
        appendEvent: @escaping @MainActor @Sendable (BackendEvent) -> Void,
        finishRun: @escaping @MainActor @Sendable (Int32) -> Void
    ) {
        self.appendEventOnMain = appendEvent
        self.finishRunOnMain = finishRun
    }

    func appendEvent(_ event: BackendEvent) async {
        await appendEventOnMain(event)
    }

    func finishRun(exitCode: Int32) async {
        await finishRunOnMain(exitCode)
    }
}
