import Foundation

/// A workflow store's run, as one state machine: `reduce` makes every change.
/// The store's own state says what the run found; this says whether one is
/// in flight and which, so a second start, an event from an old run or the
/// dashboard never mistakes another run for this one.
///
///     phase                     reached by
///     idle                      launch; `cleared`
///     preparing                 a local step before the helper starts
///                               (Checkup's Local Network check)
///     running(op)               the lane started `op`; a stage after its
///                               confirmation (the confirmed replay runs)
///     awaitingConfirmation(op)  the helper asked to confirm `op`
///     finished(op, outcome)     its result, error or false result, or the
///                               confirmation cancelled
///
/// `succeeded` means the run produced its result: a Checkup's report counts
/// even when its checks failed, while a maintenance result with `ok` false
/// counts as `failed` (MaintenanceWorkflowOperation.runEvent). The store's
/// own state says what the result was. A maintenance run takes a result
/// before its store reads it; `resultUnreadable` (the store could not decode
/// it) turns that success into `failed`.
///
/// `preparing`, `running` and `awaitingConfirmation` are in flight. A refused
/// start reaches the run only as `failed`: while preparing (the start was
/// refused after the local step) it returns to idle; in any other phase it
/// changes nothing, since a refusal must not end the run in flight, and with
/// nothing in flight there is no run to finish.
struct WorkflowRun: Equatable {
    enum Outcome: Equatable {
        case succeeded
        case failed
        case cancelled
    }

    enum Phase: Equatable {
        case idle
        case preparing
        case running(ActiveOperation)
        case awaitingConfirmation(ActiveOperation)
        case finished(ActiveOperation, Outcome)
    }

    enum Event: Equatable {
        case preparing
        case started(ActiveOperation)
        case stage
        case confirmationRequired
        case confirmationCancelled
        case succeeded
        case failed
        case resultUnreadable
        case cleared
    }

    private(set) var phase: Phase = .idle

    var isInFlight: Bool {
        switch phase {
        case .preparing, .running, .awaitingConfirmation:
            return true
        case .idle, .finished:
            return false
        }
    }

    /// Whether a start refused because the lane is busy is this store's to
    /// show: nothing of its own is in flight, and the lane is not still
    /// finishing its own run (the helper sends telemetry after its result,
    /// and showing the refusal then would replace that result).
    /// `laneOperation` is the operation the lane's helper runs, if any.
    func showsRefusal(laneOperation: String?, own operation: String) -> Bool {
        !isInFlight && laneOperation != operation
    }

    /// The operation running or waiting for its confirmation.
    var operation: ActiveOperation? {
        switch phase {
        case .running(let operation), .awaitingConfirmation(let operation):
            return operation
        case .idle, .preparing, .finished:
            return nil
        }
    }

    mutating func reduce(_ event: Event) {
        switch (event, phase) {
        case (.cleared, _):
            phase = .idle
        case (.preparing, .idle), (.preparing, .finished):
            phase = .preparing
        case (.started(let operation), _):
            phase = .running(operation)
        case (.stage, .awaitingConfirmation(let operation)):
            phase = .running(operation)
        case (.confirmationRequired, .running(let operation)):
            phase = .awaitingConfirmation(operation)
        case (.confirmationCancelled, .awaitingConfirmation(let operation)):
            // BackendClient answers only a confirmation it delivered, so the
            // store saw it first.
            phase = .finished(operation, .cancelled)
        case (.succeeded, .running(let operation)), (.succeeded, .awaitingConfirmation(let operation)):
            phase = .finished(operation, .succeeded)
        case (.failed, .running(let operation)), (.failed, .awaitingConfirmation(let operation)),
             (.resultUnreadable, .finished(let operation, .succeeded)):
            phase = .finished(operation, .failed)
        case (.failed, .preparing):
            // The start was refused after the local step: no run began.
            phase = .idle
        default:
            // An event this phase does not take: a late event from an
            // earlier run, or a refusal while this run is in flight.
            break
        }
    }
}
