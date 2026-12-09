import Foundation

/// What the boot hook panel knows about the firmware banks, as one state
/// machine: `reduce` makes every change, and BootHookStore only turns the
/// helper's events into `Event`s.
///
/// The session lasts between runs:
///
///     session    holds                        reached by
///     noBackup   nothing                      launch; a backup starting
///     backedUp   a backup                     its result; a plan starting; a plan
///                                             for fields since changed; a write
///                                             the helper found not needed; a
///                                             firmware field changed while idle
///     planned    a backup, a plan, and the    a plan's result for the fields as
///                fields it was planned for    they still are
///     stale      the backup, which no longer  a write that may have changed the
///                describes the banks          banks (the helper says so, or a
///                                             failed write began); the helper
///                                             finding the device changed since
///
/// A run is a backup, a plan for the firmware fields as they were when it
/// started, or a write, which has `begun` once it reaches a destructive stage
/// the helper declares not cancellable (app/stage_policy.py): from then on
/// the banks may have changed, however it ends. Only a stale or empty session
/// asks for a new backup; nothing plans or writes from a stale one.
struct BootHookModel: Equatable {
    enum Session: Equatable {
        case noBackup
        case backedUp(FlashBackupPayload)
        case planned(FlashBackupPayload, FlashPlanPayload, BootHookFirmwareSelection)
        case stale(FlashBackupPayload?)
    }

    enum Run: Equatable {
        case backup
        case plan(BootHookFirmwareSelection)
        case write(begun: Bool)
    }

    enum Event: Equatable {
        /// The lane started this run.
        case started(Run)
        case stage(name: String, risk: String?, cancellable: Bool?)
        case backedUp(FlashBackupPayload)
        /// A plan's result, beside the firmware fields as they are now.
        case planned(FlashPlanPayload, current: BootHookFirmwareSelection)
        case written(FlashWritePayload)
        case confirmationRequired
        case confirmationCancelled
        /// The run failed: an error, a false result, or a result the app could
        /// not read. `backupOutdated` when the helper found the device changed.
        case failed(backupOutdated: Bool)
        /// The store refused to start a run.
        case refused
        /// The firmware fields as they are now, checked once no run is going.
        case selection(BootHookFirmwareSelection)
        case noticeDismissed
    }

    private(set) var session: Session = .noBackup
    private(set) var run: Run?
    private(set) var state: BootHookState = .ready
    private(set) var writeResult: FlashWritePayload?
    private(set) var showsManualPowerCycleNotice = false

    var backup: FlashBackupPayload? {
        switch session {
        case .noBackup: return nil
        case .backedUp(let backup), .planned(let backup, _, _): return backup
        case .stale(let backup): return backup
        }
    }

    var plan: FlashPlanPayload? {
        if case .planned(_, let plan, _) = session { return plan }
        return nil
    }

    var plannedSelection: BootHookFirmwareSelection? {
        if case .planned(_, _, let selection) = session { return selection }
        return nil
    }

    var backupStale: Bool {
        if case .stale = session { return true }
        return false
    }

    var writeBegun: Bool { run == .write(begun: true) }

    mutating func reduce(_ event: Event) {
        switch event {
        case .started(let run):
            self.run = run
            showsManualPowerCycleNotice = false
            writeResult = nil
            switch run {
            case .backup:
                session = .noBackup
                state = .readingBanks
            case .plan:
                dropPlan()
                state = .analyzingBanks
            case .write:
                state = .writing
            }
        case .stage(let name, let risk, let cancellable):
            state = Self.state(forStage: name) ?? state
            if run == .write(begun: false), risk == "destructive", cancellable == false {
                run = .write(begun: true)
            }
        case .backedUp(let backup):
            session = .backedUp(backup)
            state = .planAvailable
            run = nil
        case .planned(let plan, let current):
            // A plan always works from a backup; one for fields changed since it started is dropped.
            if case .plan(let selection) = run, selection == current, let backup {
                session = .planned(backup, plan, selection)
                state = Self.state(after: plan)
            } else {
                dropPlan()
                state = .planAvailable
            }
            run = nil
        case .written(let result):
            writeResult = result
            if result.writeMayHaveModifiedDevice {
                session = .stale(backup)
                state = .writeValidatedSnapshotStale
                showsManualPowerCycleNotice = result.manualStepRequired
            } else if result.writeStatus == "not_needed" {
                // The helper planned again and found the bank already as asked:
                // the plan that said otherwise is wrong.
                dropPlan()
                state = .writeNotNeeded
            } else {
                // Success that says neither: nothing to drop the plan for.
                state = .planAvailable
            }
            run = nil
        case .confirmationRequired:
            state = .awaitingStrongConfirmation
        case .confirmationCancelled:
            // Only a write asks for confirmation, and it keeps its plan.
            state = .planAvailable
            run = nil
        case .failed(let backupOutdated):
            if writeBegun || backupOutdated {
                session = .stale(backup)
            }
            state = .failed
            run = nil
        case .refused:
            state = .failed
        case .selection(let current):
            // A step that is still running, or waiting for its confirmation,
            // keeps its plan; the check runs again when it ends.
            guard run == nil, let planned = plannedSelection, planned != current else {
                return
            }
            dropPlan()
            writeResult = nil
            if state != .failed {
                state = .planAvailable
            }
        case .noticeDismissed:
            showsManualPowerCycleNotice = false
        }
    }

    private mutating func dropPlan() {
        if case .planned(let backup, _, _) = session {
            session = .backedUp(backup)
        }
    }

    static func state(after plan: FlashPlanPayload) -> BootHookState {
        switch plan.mode {
        case .checkApple:
            // The helper decides the outcome with the rule that picks its
            // sentence: a bank with the boot hook, or one Apple's catalog no
            // longer lists, is still Apple firmware.
            switch plan.appleCheckOutcome {
            case "mismatch":
                return .appleFirmwareMismatch
            case "incomplete":
                return .appleCheckIncomplete
            default:
                return .appleCheckComplete
            }
        case .downloadOnly:
            return .appleFirmwareReady
        case .patch, .restore:
            return .planAvailable
        }
    }

    static func state(forStage stage: String) -> BootHookState? {
        switch stage {
        case "read_flash":
            return .readingBanks
        case "save_raw_backup":
            return .savingBackup
        case "inspect_backup", "analyze_flash", "plan_flash":
            return .analyzingBanks
        case "confirm_write":
            return .awaitingStrongConfirmation
        case "pre_write_validation", "post_write_validation":
            return .readbackValidating
        case "write_primary_bank", "write_secondary_bank":
            return .writing
        case "reboot", "wait_for_reboot_down", "wait_for_reboot_up":
            return .restoreRebooting
        default:
            return nil
        }
    }
}
