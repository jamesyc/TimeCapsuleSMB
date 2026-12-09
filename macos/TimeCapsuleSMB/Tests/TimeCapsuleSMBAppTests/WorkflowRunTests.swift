import XCTest
@testable import TimeCapsuleSMBApp

final class WorkflowRunTests: XCTestCase {
    private let first = ActiveOperation(id: UUID(), operation: "deploy", profileID: nil, context: nil)
    private let second = ActiveOperation(id: UUID(), operation: "deploy", profileID: nil, context: nil)

    private func run(_ events: [WorkflowRun.Event]) -> WorkflowRun {
        var run = WorkflowRun()
        for event in events {
            run.reduce(event)
        }
        return run
    }

    func testEachRunEndsOnceWithItsOwnOperationAndOutcome() {
        let cases: [([WorkflowRun.Event], WorkflowRun.Phase)] = [
            ([], .idle),
            ([.started(first)], .running(first)),
            ([.started(first), .stage, .succeeded], .finished(first, .succeeded)),
            ([.started(first), .failed], .finished(first, .failed)),
            // The helper asks to confirm; the confirmed replay (the same
            // request, OperationLane.confirmPending) runs on from its first stage.
            ([.started(first), .confirmationRequired], .awaitingConfirmation(first)),
            ([.started(first), .confirmationRequired, .stage], .running(first)),
            ([.started(first), .confirmationRequired, .stage, .succeeded], .finished(first, .succeeded)),
            ([.started(first), .confirmationRequired, .succeeded], .finished(first, .succeeded)),
            ([.started(first), .confirmationRequired, .confirmationCancelled], .finished(first, .cancelled)),
            // A new start replaces the run whatever its phase.
            ([.started(first), .confirmationRequired, .started(second)], .running(second)),
            ([.preparing], .preparing),
            ([.preparing, .started(first)], .running(first)),
            ([.preparing, .failed], .idle),
            ([.started(first), .succeeded, .cleared], .idle),
        ]
        for (events, phase) in cases {
            XCTAssertEqual(run(events).phase, phase, "\(events)")
        }
    }

    func testEventsOutsideARunChangeNothing() {
        // A refusal or a local check with no run in flight, a late event from
        // a run already finished, or a second outcome for one.
        let finished: [WorkflowRun.Event] = [.started(first), .succeeded]
        let late: [WorkflowRun.Event] = [.failed, .succeeded, .stage, .confirmationRequired, .confirmationCancelled]
        for event in late {
            XCTAssertEqual(run([event]).phase, .idle, "\(event)")
            XCTAssertEqual(run(finished + [event]).phase, .finished(first, .succeeded), "\(event)")
        }
        // Preparing again only from rest.
        XCTAssertEqual(run([.started(first), .preparing]).phase, .running(first))
    }

    func testAResultTheStoreCannotReadFailsTheRunItSucceeded() {
        // A maintenance run takes its result before the store decodes it.
        XCTAssertEqual(run([.started(first), .succeeded, .resultUnreadable]).phase, .finished(first, .failed))
        XCTAssertEqual(run([.started(first), .confirmationRequired, .succeeded, .resultUnreadable]).phase,
                       .finished(first, .failed))
        // Only a success it took turns into a failure: every other phase
        // stays as it is.
        let others: [([WorkflowRun.Event], WorkflowRun.Phase)] = [
            ([], .idle),
            ([.preparing], .preparing),
            ([.started(first)], .running(first)),
            ([.started(first), .confirmationRequired], .awaitingConfirmation(first)),
            ([.started(first), .failed], .finished(first, .failed)),
            ([.started(first), .confirmationRequired, .confirmationCancelled], .finished(first, .cancelled)),
        ]
        for (events, phase) in others {
            XCTAssertEqual(run(events + [.resultUnreadable]).phase, phase, "\(events)")
        }
    }

    func testHelperEventsMapToRunEvents() {
        func event(_ type: String, code: String? = nil, details: JSONValue? = nil, ok: Bool? = nil) -> BackendEvent {
            BackendEvent(type: type, operation: "fsck", code: code, ok: ok, details: details)
        }
        // One the app cannot read arrives as a contract error instead
        // (BackendClientTests).
        let readable = event("error", code: "confirmation_required",
                             details: .object(["confirmation_id": .string("confirm-1")]))
        let cases: [(BackendEvent, WorkflowRun.Event?)] = [
            (readable, .confirmationRequired),
            (event("error", code: "contract_decode_failed"), .failed),
            (event("error", code: "confirmation_cancelled"), .confirmationCancelled),
            (event("error", code: "remote_error"), .failed),
            (event("result", ok: true), .succeeded),
            (event("result", ok: false), .failed),
            (event("stage"), .stage),
            // Logs and progress say nothing about the run's phase.
            (event("log"), nil),
            (event("progress"), nil),
        ]
        for (backendEvent, expected) in cases {
            XCTAssertEqual(MaintenanceWorkflowOperation.runEvent(backendEvent), expected,
                           "\(backendEvent.type) \(backendEvent.code ?? "")")
        }
    }

    func testOnlyPreparingRunningAndConfirmingAreInFlight() {
        XCTAssertFalse(run([]).isInFlight)
        XCTAssertTrue(run([.preparing]).isInFlight)
        XCTAssertTrue(run([.started(first)]).isInFlight)
        XCTAssertTrue(run([.started(first), .confirmationRequired]).isInFlight)
        XCTAssertFalse(run([.started(first), .failed]).isInFlight)
        XCTAssertEqual(run([.started(first), .confirmationRequired]).operation, first)
        XCTAssertNil(run([.started(first), .failed]).operation)
    }
}
