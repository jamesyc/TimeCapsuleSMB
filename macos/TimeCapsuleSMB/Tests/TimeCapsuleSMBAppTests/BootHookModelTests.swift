import XCTest
@testable import TimeCapsuleSMBApp

/// BootHookModel's transitions, one event at a time.
final class BootHookModelTests: XCTestCase {
    private let fields = BootHookFirmwareSelection(version: "", templatePath: "")
    private let otherFields = BootHookFirmwareSelection(version: "7.8.1", templatePath: "")

    private func backup() throws -> FlashBackupPayload {
        try testBootHookBackupPayload().decode(FlashBackupPayload.self)
    }

    private func plan(_ mode: FlashPlanMode = .patch) throws -> FlashPlanPayload {
        try testBootHookPlanPayload(mode: mode).decode(FlashPlanPayload.self)
    }

    private func written(_ outcome: BootHookWriteOutcome) throws -> FlashWritePayload {
        try testBootHookWritePayload(outcome).decode(FlashWritePayload.self)
    }

    /// A model that has backed up, and planned a patch for `fields` when `planned`.
    private func model(planned: Bool = true) throws -> BootHookModel {
        var model = BootHookModel()
        model.reduce(.started(.backup))
        model.reduce(.backedUp(try backup()))
        if planned {
            model.reduce(.started(.plan(fields)))
            model.reduce(.planned(try plan(), current: fields))
        }
        return model
    }

    func testABackupThenAPlanForTheSameFieldsIsReadyToWrite() throws {
        let model = try model()

        XCTAssertEqual(model.session, .planned(try backup(), try plan(), fields))
        XCTAssertEqual(model.state, .planAvailable)
        XCTAssertNil(model.run)
        XCTAssertEqual(model.plannedSelection, fields)
    }

    func testAPlanForFieldsChangedWhileItRanIsDropped() throws {
        var model = try model(planned: false)
        model.reduce(.started(.plan(fields)))
        model.reduce(.planned(try plan(), current: otherFields))

        XCTAssertEqual(model.session, .backedUp(try backup()))
        XCTAssertEqual(model.state, .planAvailable)
    }

    func testStartingABackupForgetsTheOldOne() throws {
        var model = try model()
        model.reduce(.started(.write(begun: false)))
        model.reduce(.written(try written(.patchNeedsPowerCycle)))
        model.reduce(.started(.backup))

        XCTAssertEqual(model.session, .noBackup)
        XCTAssertNil(model.writeResult)
        XCTAssertFalse(model.showsManualPowerCycleNotice)
        XCTAssertEqual(model.state, .readingBanks)
    }

    func testStartingAPlanDropsThePreviousPlanButKeepsTheBackup() throws {
        var model = try model()
        model.reduce(.started(.plan(otherFields)))

        XCTAssertEqual(model.session, .backedUp(try backup()))
        XCTAssertEqual(model.state, .analyzingBanks)
    }

    func testAWriteTheHelperSaysMayHaveChangedTheBanksMakesTheBackupStale() throws {
        for (outcome, notice) in [(BootHookWriteOutcome.patchNeedsPowerCycle, true),
                                  (.restoreRebooted, false),
                                  (.patchAlreadyRunning, false),
                                  (.unvalidated, false)] {
            var model = try model()
            model.reduce(.started(.write(begun: false)))
            model.reduce(.written(try written(outcome)))

            XCTAssertEqual(model.session, .stale(try backup()), outcome.rawValue)
            XCTAssertEqual(model.state, .writeValidatedSnapshotStale, outcome.rawValue)
            XCTAssertEqual(model.showsManualPowerCycleNotice, notice, outcome.rawValue)
            XCTAssertNil(model.run, outcome.rawValue)
        }
    }

    func testAWriteTheHelperFoundNotNeededDropsThePlanAndKeepsTheBackup() throws {
        var model = try model()
        model.reduce(.started(.write(begun: false)))
        model.reduce(.written(try written(.notNeeded)))

        XCTAssertEqual(model.session, .backedUp(try backup()))
        XCTAssertEqual(model.state, .writeNotNeeded)
        XCTAssertFalse(model.showsManualPowerCycleNotice)
    }

    func testAFailedWriteMakesTheBackupStaleOnlyOnceItBegan() throws {
        // (stages heard, the backup still describes the banks)
        let cases: [([(String, String, Bool)], Bool)] = [
            ([], true),
            // A destructive stage that can still be cancelled: the confirmation.
            ([("confirm_write", "destructive", true), ("pre_write_validation", "remote_read", true)], true),
            ([("pre_write_validation", "remote_read", true), ("write_primary_bank", "destructive", false)], false),
        ]
        for (stages, fresh) in cases {
            var model = try model()
            model.reduce(.started(.write(begun: false)))
            for (name, risk, cancellable) in stages {
                model.reduce(.stage(name: name, risk: risk, cancellable: cancellable))
            }
            model.reduce(.failed(backupOutdated: false))

            XCTAssertEqual(model.backupStale, !fresh, "\(stages)")
            XCTAssertEqual(model.plan != nil, fresh, "a write that never began keeps its plan: \(stages)")
            XCTAssertEqual(model.state, .failed)
        }
    }

    func testTheHelperFindingTheDeviceChangedMakesTheBackupStaleFromAnyRun() throws {
        for run in [BootHookModel.Run.plan(fields), .write(begun: false)] {
            var model = try model()
            model.reduce(.started(run))
            model.reduce(.failed(backupOutdated: true))

            XCTAssertEqual(model.session, .stale(try backup()), "\(run)")
            XCTAssertEqual(model.state, .failed)
        }
    }

    func testAFailedBackupOrPlanLeavesTheSessionAsTheRunLeftIt() throws {
        var backingUp = try model()
        backingUp.reduce(.started(.backup))
        backingUp.reduce(.failed(backupOutdated: false))
        XCTAssertEqual(backingUp.session, .noBackup)

        var planning = try model()
        planning.reduce(.started(.plan(fields)))
        planning.reduce(.failed(backupOutdated: false))
        XCTAssertEqual(planning.session, .backedUp(try backup()))
    }

    func testACancelledConfirmationKeepsThePlan() throws {
        var model = try model()
        model.reduce(.started(.write(begun: false)))
        model.reduce(.stage(name: "confirm_write", risk: "destructive", cancellable: true))
        model.reduce(.confirmationRequired)
        XCTAssertEqual(model.state, .awaitingStrongConfirmation)
        XCTAssertEqual(model.run, .write(begun: false), "the run waits for the confirmation")

        model.reduce(.confirmationCancelled)

        XCTAssertEqual(model.session, .planned(try backup(), try plan(), fields))
        XCTAssertEqual(model.state, .planAvailable)
        XCTAssertNil(model.run)
    }

    func testChangedFieldsDropThePlanOnlyWhileNothingRuns() throws {
        var running = try model()
        running.reduce(.started(.write(begun: false)))
        running.reduce(.selection(otherFields))
        XCTAssertNotNil(running.plan, "a running write keeps its plan")

        var idle = try model()
        idle.reduce(.selection(fields))
        XCTAssertNotNil(idle.plan, "the same fields keep the plan")
        idle.reduce(.selection(otherFields))
        XCTAssertEqual(idle.session, .backedUp(try backup()))
        XCTAssertEqual(idle.state, .planAvailable)

        // A failure stays on screen.
        var failed = try model()
        failed.reduce(.refused)
        failed.reduce(.selection(otherFields))
        XCTAssertNil(failed.plan)
        XCTAssertEqual(failed.state, .failed)
    }

    func testAStageMapsToItsStateAndAnUnknownOneKeepsTheState() throws {
        var model = try model()
        model.reduce(.started(.write(begun: false)))
        model.reduce(.stage(name: "post_write_validation", risk: "remote_read", cancellable: false))
        XCTAssertEqual(model.state, .readbackValidating)
        model.reduce(.stage(name: "some_new_stage", risk: nil, cancellable: nil))
        XCTAssertEqual(model.state, .readbackValidating)
        // Only a write begins writing.
        var planning = try self.model()
        planning.reduce(.started(.plan(fields)))
        planning.reduce(.stage(name: "write_primary_bank", risk: "destructive", cancellable: false))
        XCTAssertEqual(planning.run, .plan(fields))
    }

    func testDismissingTheNoticeKeepsTheStaleBackup() throws {
        var model = try model()
        model.reduce(.started(.write(begun: false)))
        model.reduce(.written(try written(.patchNeedsPowerCycle)))
        model.reduce(.noticeDismissed)

        XCTAssertFalse(model.showsManualPowerCycleNotice)
        XCTAssertTrue(model.backupStale)
    }
}
