import Foundation

enum DeviceDashboardSnapshotMapper {
    static func checkupSnapshot(
        state: DoctorWorkflowState,
        summary: DoctorSummary,
        observedAt: Date
    ) -> DeviceCheckupSnapshot {
        DeviceCheckupSnapshot(
            checkedAt: observedAt,
            state: state,
            passCount: summary.passCount,
            warnCount: summary.warnCount,
            failCount: summary.failCount,
            summary: "",
            device: summary.sections[.device],
            thisMac: summary.sections[.thisMac]
        )
    }

    static func runtimeStateFromCheckup(
        profile: DeviceProfile?,
        skipSSH: Bool,
        state: DoctorWorkflowState,
        summary: DoctorSummary
    ) -> DeviceRuntimeStateSnapshot? {
        guard !skipSSH, let profile else {
            return nil
        }

        // The device's health is its own section's: a problem on this Mac
        // (its settings, its network, its saved password) leaves it green.
        guard state == .passed || state == .warning || state == .failed,
              let device = summary.sections[.device] else {
            return nil
        }
        let countSummary = L10n.format("summary.checkup_counts", device.passCount, device.warnCount, device.failCount)
        let countSummaryRef = BackendSummary(
            key: "summary.checkup_counts",
            arguments: [.int(device.passCount), .int(device.warnCount), .int(device.failCount)],
            text: countSummary
        )
        let payloadFamily = profile.runtimeState?.payloadFamily ?? profile.payloadFamily
        // A disk whose SMART check says it is failing, a failed Seagate beside
        // a USB disk that serves, an internal disk that is out beside one,
        // debug logging left on, or a setting changed
        // since the last install, leaves Samba serving: the Checkup row shows
        // the warning, the runtime stays verified.
        let status = device.status == .warn && onlyWarningsThatLeaveSambaServing(summary) ? .pass : device.status
        switch status {
        case .notChecked:
            // Nothing ran on the device: keep what was known about it.
            return nil
        case .pass:
            return DeviceRuntimeStateSnapshot(
                state: .installedVerified,
                source: .doctor,
                stage: nil,
                payloadFamily: payloadFamily,
                verified: true,
                summary: "",
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            )
        case .warn:
            return DeviceRuntimeStateSnapshot(
                state: .installedUnverified,
                source: .doctor,
                stage: nil,
                payloadFamily: payloadFamily,
                verified: false,
                summary: countSummary,
                summaryRef: countSummaryRef,
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            )
        case .fail:
            // Nothing installed, the installed files gone, or Samba's
            // damaged: only Install brings Samba back, unless the disk
            // needs replacing (files it could not read included) or
            // connecting, or the internal disk may still come back, which its
            // own line says how to try first.
            let diskIsOut = summary.replacesDisk || summary.internalDiskProblemCode != nil || summary.diskNotMounting
            let otherFix = summary.payloadProblem.map { !$0.installFixes } ?? false
            let installFixes = summary.payloadProblem?.stopsSamba ?? false
            // The device refuses Install meanwhile, and Activate could not help
            // or is refused too: the cause comes first. A disk check that
            // stopped responding counts as its disk.
            let refusesWork = summary.diskNotResponding || summary.deviceShortageCode != nil || summary.diskVolumesInMemory
                || summary.diskBusy
            if !diskIsOut && !otherFix && !refusesWork && (summary.runtimeNotInstalled || installFixes) {
                return DeviceRuntimeStateSnapshot(
                    state: .notInstalled,
                    source: .doctor,
                    stage: nil,
                    payloadFamily: payloadFamily,
                    verified: false,
                    summary: "",
                    errorCode: (installFixes ? summary.payloadProblem?.code : nil)
                        ?? DoctorSummary.runtimeNotInstalledResultCode,
                    errorMessage: nil,
                    recovery: nil
                )
            }
            return DeviceRuntimeStateSnapshot(
                // Installed but not running: on NetBSD4 that is what Activate
                // fixes, unless ACPd is gone, which refuses Activate until the
                // device is unplugged, or the disk is failing, which Activate
                // cannot start Samba from, or the internal disk is out and
                // nothing else holds Samba.
                state: summary.runtimeNotStarted && profile.traits.isNetBSD4 && !summary.acpdGone
                    && !diskIsOut && !refusesWork
                    ? .activationNeeded : .unhealthy,
                source: .doctor,
                stage: nil,
                payloadFamily: payloadFamily,
                verified: false,
                summary: countSummary,
                summaryRef: countSummaryRef,
                // A disk that will not mount has one fix the dashboard names,
                // and so does a damaged rsync when nothing else failed: with
                // other failures (Samba's own) the generic row sends the user
                // to the Checkup, which lists them all. An ACPd that is gone
                // takes diskd with it, so it explains a disk that will not mount,
                // and a disk that stopped responding holds up diskd, so it does too.
                // A device short of memory or programs comes after the disk's
                // verdict, as the helper ranks them, and before the rest, which
                // it explains. Its fix, and an absent ACPd's, is to restart or
                // unplug the device, which would cut off a check or erase of a
                // disk: the Checkup says what to wait for first.
                errorCode: summary.diskSeagateFailed ? DoctorSummary.diskSeagateFailedResultCode
                    : summary.diskFailing && summary.replacesSambaUsbDisk ? DoctorSummary.diskFailingUsbResultCode
                    : summary.diskFailing ? DoctorSummary.diskFailingResultCode
                    : summary.diskCheckNotResponding ? DoctorSummary.diskCheckNotRespondingResultCode
                    : summary.diskNotResponding ? DoctorSummary.diskNotRespondingResultCode
                    : summary.diskBusy && (summary.deviceShortageCode != nil || summary.acpdGone) ? "doctor_failed"
                    : summary.deviceShortageCode != nil ? summary.deviceShortageCode
                    : summary.acpdGone ? DoctorSummary.acpdBrokenResultCode
                    // Files saved now vanish at the next restart: before any
                    // other fix, which may restart the device.
                    : summary.diskVolumesInMemory ? DoctorSummary.diskVolumesInMemoryResultCode
                    // The internal disk's own line comes before the one that
                    // may be about a USB disk Samba does not need.
                    : summary.internalDiskProblemCode != nil ? summary.internalDiskProblemCode
                    : summary.diskNotMounting ? DoctorSummary.diskNotMountingResultCode
                    // Work on a disk holds back Install, which a payload
                    // problem's row may offer.
                    : device.failCount == 1 && !summary.diskBusy ? summary.payloadProblemCode ?? "doctor_failed"
                    : "doctor_failed",
                errorMessage: nil,
                recovery: nil
            )
        }
    }

    private static func onlyWarningsThatLeaveSambaServing(_ summary: DoctorSummary) -> Bool {
        let warnings = summary.checks.filter {
            DoctorCheckDomainPolicy.normalizedStatus($0.status) == "WARN"
                && DoctorCheckDomainPolicy.domain(for: $0) == .device
        }
        return !warnings.isEmpty && warnings.allSatisfy {
            $0.code == DoctorSummary.diskSmartFailingResultCode || $0.code == DoctorSummary.debugLoggingOnResultCode
                || $0.code == DoctorSummary.diskSeagateFailedResultCode
                || $0.code == DoctorSummary.settingsNotAppliedResultCode
                || DoctorSummary.diskErrorsLoggedResultCodes.contains($0.code ?? "")
                || DoctorSummary.internalDiskResultCodes.contains($0.code ?? "")
        }
    }

    static func startedDeploySnapshots(
        operation: ActiveOperation,
        payloadFamily: String?,
        stage: String?,
        startedAt: Date
    ) -> (deployState: DeviceDeployStateSnapshot, runtimeState: DeviceRuntimeStateSnapshot) {
        (
            deployState: DeviceDeployStateSnapshot(
                operationID: operation.id.uuidString,
                startedAt: startedAt,
                updatedAt: startedAt,
                finishedAt: nil,
                status: .deploying,
                stage: stage,
                payloadFamily: payloadFamily,
                rebootRequested: nil,
                verified: nil,
                summary: "",
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            ),
            runtimeState: DeviceRuntimeStateSnapshot(
                state: .installing,
                source: .deploy,
                stage: stage,
                payloadFamily: payloadFamily,
                verified: nil,
                summary: "",
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            )
        )
    }

    static func inProgressDeploySnapshots(
        current: DeviceDeployStateSnapshot,
        runtimeState: DeviceRuntimeStateSnapshot?,
        status: DeviceDeployStateStatus,
        stage: String?,
        observedAt: Date
    ) -> (deployState: DeviceDeployStateSnapshot, runtimeState: DeviceRuntimeStateSnapshot) {
        var deployState = current
        deployState.updatedAt = observedAt
        deployState.finishedAt = nil
        deployState.status = status
        deployState.stage = stage
        deployState.diagnosticText = nil
        return (
            deployState: deployState,
            runtimeState: DeviceRuntimeStateSnapshot(
                state: .installing,
                source: .deploy,
                stage: stage,
                payloadFamily: runtimeState?.payloadFamily ?? current.payloadFamily,
                verified: runtimeState?.verified,
                summary: runtimeState?.summary ?? "",
                summaryRef: runtimeState?.summaryRef,
                errorCode: runtimeState?.errorCode,
                errorMessage: runtimeState?.errorMessage,
                recovery: runtimeState?.recovery
            )
        )
    }

    static func failedDeploySnapshots(
        operation: ActiveOperation,
        profile: DeviceProfile?,
        stage: String?,
        payloadFamily: String?,
        error: BackendErrorViewModel?,
        failedAt: Date
    ) -> (deployState: DeviceDeployStateSnapshot, runtimeState: DeviceRuntimeStateSnapshot) {
        let current = profile?.lastDeployState?.operationID == operation.id.uuidString
            ? profile?.lastDeployState : nil
        let errorCode = error?.code
        // The helper's English text; the dashboard translates it when shown.
        let errorMessage = error?.diagnosticMessage ?? error?.message ?? L10n.string("install.state.deploy_failed")
        let recovery = error?.recovery.map(DeviceRecoverySnapshot.init)
        // A restart under way refused the deploy before it changed anything:
        // the install is as it was, which only a Checkup can tell.
        let runtime: DeviceRuntimeState = errorCode == DoctorSummary.deviceRestartingResultCode
            ? .unknown : .installFailed
        return (
            deployState: DeviceDeployStateSnapshot(
                operationID: operation.id.uuidString,
                startedAt: current?.startedAt ?? failedAt,
                updatedAt: failedAt,
                finishedAt: failedAt,
                status: .failed,
                stage: stage,
                payloadFamily: payloadFamily,
                rebootRequested: nil,
                verified: nil,
                summary: "",
                errorCode: errorCode,
                errorMessage: errorMessage,
                recovery: recovery,
                diagnosticText: error?.diagnosticText
            ),
            runtimeState: DeviceRuntimeStateSnapshot(
                state: runtime,
                source: .deploy,
                stage: stage,
                payloadFamily: payloadFamily,
                verified: false,
                summary: "",
                errorCode: errorCode,
                errorMessage: errorMessage,
                recovery: recovery
            )
        )
    }

    static func succeededDeploySnapshots(
        operation: ActiveOperation,
        profile: DeviceProfile,
        result: DeployResultPayload,
        payloadFamily: String?,
        stage: String?,
        finishedAt: Date
    ) -> (deployState: DeviceDeployStateSnapshot, runtimeState: DeviceRuntimeStateSnapshot) {
        let current = profile.lastDeployState?.operationID == operation.id.uuidString
            ? profile.lastDeployState : nil
        let runtimeState: DeviceRuntimeState = result.verified == true ? .installedVerified : .installedUnverified
        let summary = result.message ?? ""
        let summaryRef = result.summaryRef
        return (
            deployState: DeviceDeployStateSnapshot(
                operationID: operation.id.uuidString,
                startedAt: current?.startedAt ?? finishedAt,
                updatedAt: finishedAt,
                finishedAt: finishedAt,
                status: .succeeded,
                stage: stage,
                payloadFamily: payloadFamily,
                rebootRequested: result.rebootRequested,
                verified: result.verified,
                summary: summary,
                summaryRef: summaryRef,
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            ),
            runtimeState: DeviceRuntimeStateSnapshot(
                state: runtimeState,
                source: .deploy,
                stage: stage,
                payloadFamily: payloadFamily,
                verified: result.verified,
                summary: summary,
                summaryRef: summaryRef,
                errorCode: nil,
                errorMessage: nil,
                recovery: nil
            )
        )
    }
}
