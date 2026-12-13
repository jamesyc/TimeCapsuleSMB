import Foundation

enum DashboardSecondaryAction: String, CaseIterable, Equatable, Hashable, Identifiable {
    case refreshStatus
    case runCheckup
    case installUpdate
    case openFinder
    case replacePassword
    case viewCheckup
    case startSMB
    case settings

    var id: String { rawValue }

    var title: String {
        switch self {
        case .refreshStatus:
            return L10n.string("dashboard.action.refresh_status")
        case .runCheckup:
            return L10n.string("dashboard.action.run_checkup")
        case .installUpdate:
            return L10n.string("dashboard.action.install_update_smb")
        case .openFinder:
            return L10n.string("dashboard.action.open_finder")
        case .replacePassword:
            return L10n.string("dashboard.action.replace_password")
        case .viewCheckup:
            return L10n.string("dashboard.action.view_checkup")
        case .startSMB:
            return L10n.string("dashboard.action.start_smb")
        case .settings:
            return L10n.string("dashboard.action.settings")
        }
    }

    var systemImage: String {
        switch self {
        case .refreshStatus:
            return "arrow.clockwise"
        case .runCheckup:
            return "stethoscope"
        case .installUpdate:
            return "square.and.arrow.down.on.square"
        case .openFinder:
            return "folder"
        case .replacePassword:
            return "key"
        case .viewCheckup:
            return "list.bullet.clipboard"
        case .startSMB:
            return "play.circle"
        case .settings:
            return "gearshape"
        }
    }
}

struct DeviceDashboardHeaderPresentation: Equatable {
    let title: String
    let connectionTarget: String
    let addressSummary: String
    let status: DeviceDisplayStatus
    let lastChecked: String
    let rows: [PresentationRow]

    init(summary: DeviceDashboardSummary, reachabilitySnapshot: DeviceReachabilitySnapshot? = nil) {
        let profile = summary.profile
        self.title = profile.title
        self.connectionTarget = profile.displayTarget
        self.addressSummary = profile.addressSummary
        self.status = summary.displayStatus
        let lastCheckedValue = profile.lastCheckup
            .map { Self.formattedDate($0.checkedAt) }
            ?? L10n.string("value.never")
        self.lastChecked = L10n.format("dashboard.header.last_checked_value", lastCheckedValue)
        self.rows = [
            PresentationRow(label: L10n.string("dashboard.overview.connection_target"), value: profile.connectionTarget),
            PresentationRow(label: L10n.string("dashboard.overview.addresses"), value: profile.addressSummary.isEmpty ? L10n.string("value.unknown") : profile.addressSummary),
            PresentationRow(label: L10n.string("dashboard.overview.model"), value: profile.model ?? L10n.string("value.unknown")),
            PresentationRow(label: L10n.string("dashboard.overview.generation"), value: Self.generationValue(for: profile)),
            PresentationRow(label: L10n.string("dashboard.overview.payload"), value: profile.payloadFamily ?? L10n.string("value.unknown")),
            PresentationRow(label: L10n.string("dashboard.overview.password"), value: summary.passwordState.title),
            PresentationRow(label: L10n.string("dashboard.overview.installed_version"), value: Self.installedVersionValue(
                runtimeState: profile.runtimeState?.state,
                payload: Self.currentVersionPayload(reachabilitySnapshot, profile: profile)
            )),
            PresentationRow(label: L10n.string("dashboard.overview.last_install"), value: Self.lastInstallValue(for: profile))
        ]
    }

    /// The snapshot's payload while it can still say what is installed: an
    /// install started after its check did may have changed the version,
    /// which then reads as not checked until the next check.
    static func currentVersionPayload(_ snapshot: DeviceReachabilitySnapshot?, profile: DeviceProfile) -> ReachabilityPayload? {
        guard let snapshot else { return nil }
        if let deploy = profile.lastDeployState, deploy.startedAt > snapshot.refreshedAt {
            return nil
        }
        return snapshot.payload
    }

    /// The version the last reachability login read. A device with nothing
    /// installed is "not installed" whatever the login read: its empty config
    /// would otherwise read as an unknown version.
    static func installedVersionValue(runtimeState: DeviceRuntimeState?, payload: ReachabilityPayload?) -> String {
        if runtimeState == .notInstalled {
            return L10n.string("dashboard.overview.installed_version.not_installed")
        }
        let unknown = L10n.string("value.unknown")
        let tag = payload?.installedReleaseTag ?? unknown
        switch payload?.installState {
        case "current":
            return tag
        case "outdated":
            return L10n.format("dashboard.overview.installed_version.outdated", tag, payload?.appReleaseTag ?? unknown)
        case "newer":
            return L10n.string("dashboard.overview.installed_version.newer")
        case "unknown":
            // No version in the device's config: an install from before
            // versions were recorded, or another one.
            return unknown
        case "not_checked", nil:
            return L10n.string("dashboard.overview.installed_version.not_checked")
        default:
            return unknown
        }
    }

    private static func lastInstallValue(for profile: DeviceProfile) -> String {
        profile.lastDeployState?.localizedSummary ?? L10n.string("value.never")
    }

    private static func generationValue(for profile: DeviceProfile) -> String {
        if let syapGeneration = generationFromSyAP(profile.syap) {
            return syapGeneration
        }
        if let modelGeneration = generationFromModel(profile.model) {
            return modelGeneration
        }
        if let coarseGeneration = generationFromCoarseValue(profile.deviceGeneration) {
            return coarseGeneration
        }
        return L10n.string("value.unknown")
    }

    private static func generationFromSyAP(_ syap: String?) -> String? {
        guard let syap = syap?.trimmingCharacters(in: .whitespacesAndNewlines), !syap.isEmpty else {
            return nil
        }
        return [
            "104": generationLabel(1),
            "105": generationLabel(2),
            "106": generationLabel(1),
            "108": generationLabel(3),
            "109": generationLabel(2),
            "113": generationLabel(3),
            "114": generationLabel(4),
            "116": generationLabel(4),
            "117": generationLabel(5),
            "119": generationLabel(5),
            "120": generationLabel(6)
        ][syap]
    }

    private static func generationFromModel(_ model: String?) -> String? {
        guard let model else {
            return nil
        }
        let pattern = #"([0-9]+)(?:st|nd|rd|th) generation"#
        guard let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) else {
            return nil
        }
        let range = NSRange(model.startIndex..<model.endIndex, in: model)
        guard let match = regex.firstMatch(in: model, range: range),
              let matchRange = Range(match.range(at: 1), in: model),
              let generation = Int(model[matchRange]) else {
            return nil
        }
        return generationLabel(generation)
    }

    private static func generationFromCoarseValue(_ value: String?) -> String? {
        let normalized = value?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch normalized {
        case "gen1", "tc_gen1":
            return generationLabel(1)
        case "gen2", "tc_gen2":
            return generationLabel(2)
        case "gen3", "tc_gen3":
            return generationLabel(3)
        case "gen4", "tc_gen4":
            return generationLabel(4)
        case "gen5", "tc_gen5":
            return generationLabel(5)
        case "gen6", "tc_gen6":
            return generationLabel(6)
        default:
            return nil
        }
    }

    private static func generationLabel(_ generation: Int) -> String {
        L10n.string("dashboard.generation.\(generation)")
    }

    private static func formattedDate(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.locale = L10n.currentLanguage.locale
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        return formatter.string(from: date)
    }
}

enum DashboardHealthDomain: String, CaseIterable, Equatable, Identifiable {
    case connection
    case runtime
    case checkup

    var id: String { rawValue }

    var title: String {
        switch self {
        case .connection:
            return L10n.string("dashboard.health.connection")
        case .runtime:
            return L10n.string("doctor.domain.device")
        case .checkup:
            return L10n.string("dashboard.health.checkup")
        }
    }
}

enum DashboardHealthStatus: String, Equatable {
    case unknown
    case good
    case warning
    case failed
    case running

    var title: String {
        switch self {
        case .unknown:
            return L10n.string("dashboard.health.status.unknown")
        case .good:
            return L10n.string("dashboard.health.status.good")
        case .warning:
            return L10n.string("dashboard.health.status.warning")
        case .failed:
            return L10n.string("dashboard.health.status.failed")
        case .running:
            return L10n.string("dashboard.health.status.running")
        }
    }

    var systemImage: String {
        switch self {
        case .unknown:
            return "questionmark.circle"
        case .good:
            return "checkmark.circle"
        case .warning:
            return "exclamationmark.triangle"
        case .failed:
            return "xmark.octagon"
        case .running:
            return "progress.indicator"
        }
    }
}

struct DashboardHealthRow: Equatable, Identifiable {
    let id: String
    let title: String
    let detail: String
    let status: DashboardHealthStatus
    let action: DashboardSecondaryAction?

    init(
        id: String,
        title: String,
        detail: String,
        status: DashboardHealthStatus,
        action: DashboardSecondaryAction? = nil
    ) {
        self.id = id
        self.title = title
        self.detail = detail
        self.status = status
        self.action = action
    }
}

struct DashboardHealthSection: Equatable, Identifiable {
    let domain: DashboardHealthDomain
    let rows: [DashboardHealthRow]

    var id: String { domain.rawValue }
    var title: String { domain.title }
}

struct DeviceDashboardOverviewPresentation: Equatable {
    let header: DeviceDashboardHeaderPresentation
    let primaryAction: DashboardPrimaryAction
    let isPrimaryActionEnabled: Bool
    let secondaryActions: [DashboardSecondaryAction]
    let disabledSecondaryActions: Set<DashboardSecondaryAction>
    let healthSections: [DashboardHealthSection]
    let hostWarning: HostCompatibilityWarning?
    let requiresPasswordReplacement: Bool

    init(
        summary: DeviceDashboardSummary,
        reachabilitySnapshot: DeviceReachabilitySnapshot? = nil,
        isReachabilityRunning: Bool = false
    ) {
        let secondaryActions = DashboardActionPolicy.secondaryActions(for: summary)
        self.header = DeviceDashboardHeaderPresentation(summary: summary, reachabilitySnapshot: reachabilitySnapshot)
        self.primaryAction = summary.primaryAction
        self.isPrimaryActionEnabled = DashboardActionPolicy.isEnabled(summary.primaryAction, for: summary)
            && !(isReachabilityRunning && summary.primaryAction.isMutatingOverviewAction)
        self.secondaryActions = secondaryActions
        self.disabledSecondaryActions = Set(DashboardSecondaryAction.allCases.filter {
            !DashboardActionPolicy.isEnabled($0, for: summary)
                || (isReachabilityRunning && $0.isMutatingOverviewAction)
        })
        self.healthSections = Self.healthSections(
            for: summary,
            reachabilitySnapshot: reachabilitySnapshot,
            isReachabilityRunning: isReachabilityRunning
        )
        self.hostWarning = summary.hostWarning
        self.requiresPasswordReplacement = DashboardActionPolicy.requiresPasswordReplacement(summary.passwordState)
    }

    func isEnabled(_ action: DashboardSecondaryAction) -> Bool {
        !disabledSecondaryActions.contains(action)
    }

    private static func healthSections(
        for summary: DeviceDashboardSummary,
        reachabilitySnapshot: DeviceReachabilitySnapshot?,
        isReachabilityRunning: Bool
    ) -> [DashboardHealthSection] {
        [
            DashboardHealthSection(domain: .connection, rows: [
                connectionRow(
                    for: summary,
                    reachabilitySnapshot: reachabilitySnapshot,
                    isReachabilityRunning: isReachabilityRunning
                )
            ]),
            DashboardHealthSection(domain: .runtime, rows: [runtimeRow(for: summary, reachabilitySnapshot: reachabilitySnapshot)]),
            DashboardHealthSection(domain: .checkup, rows: [checkupRow(summary: summary)] + checkupSectionRows(for: summary))
        ]
    }

    /// Under the Checkup's overall row: this Mac's section (its setup and its
    /// view of the device over the network) and a macOS release known to
    /// break Time Machine. The device's section is the Device row above.
    private static func checkupSectionRows(for summary: DeviceDashboardSummary) -> [DashboardHealthRow] {
        var rows: [DashboardHealthRow] = []
        if summary.displayStatus != .checking, let section = summary.profile.lastCheckup?.thisMac {
            let status = sectionStatus(section.status)
            rows.append(DashboardHealthRow(
                id: "checkup-this-mac",
                title: L10n.string("doctor.domain.this_mac"),
                detail: section.localizedSummary,
                status: status,
                action: status == .good ? nil : .viewCheckup
            ))
        }
        if let hostWarning = summary.hostWarning {
            rows.append(DashboardHealthRow(
                id: "checkup-host-warning",
                title: hostWarning.title,
                detail: hostWarning.message,
                status: .warning
            ))
        }
        return rows
    }

    private static func sectionStatus(_ status: DoctorSectionStatus) -> DashboardHealthStatus {
        switch status {
        case .pass:
            return .good
        case .warn:
            return .warning
        case .fail:
            return .failed
        case .notChecked:
            return .unknown
        }
    }

    private static func connectionRow(
        for summary: DeviceDashboardSummary,
        reachabilitySnapshot: DeviceReachabilitySnapshot?,
        isReachabilityRunning: Bool
    ) -> DashboardHealthRow {
        switch summary.displayStatus {
        case .checking, .installing, .maintaining:
            return DashboardHealthRow(
                id: "connection-running",
                title: DashboardHealthDomain.connection.title,
                detail: L10n.string("dashboard.health.connection.running"),
                status: .running,
                action: .viewCheckup
            )
        default:
            break
        }

        if isReachabilityRunning {
            return DashboardHealthRow(
                id: "connection-refreshing",
                title: DashboardHealthDomain.connection.title,
                detail: L10n.string("dashboard.health.connection.refreshing"),
                status: .running
            )
        }

        switch summary.passwordState {
        case .invalid:
            return passwordIssueRow(id: "connection-password-invalid", detailKey: "dashboard.health.connection.password_invalid")
        case .keychainUnavailable:
            return passwordIssueRow(id: "connection-keychain-unavailable", detailKey: "dashboard.health.connection.keychain_unavailable")
        case .available, .unknown, .missing:
            break
        }

        if let reachabilitySnapshot {
            return reachabilityRow(from: reachabilitySnapshot)
        }

        switch summary.passwordState {
        case .available, .unknown, .missing:
            return DashboardHealthRow(
                id: "connection-not-refreshed",
                title: DashboardHealthDomain.connection.title,
                detail: L10n.string("dashboard.health.connection.not_refreshed"),
                status: .unknown,
                action: .refreshStatus
            )
        case .invalid:
            return passwordIssueRow(id: "connection-password-invalid", detailKey: "dashboard.health.connection.password_invalid")
        case .keychainUnavailable:
            return passwordIssueRow(id: "connection-keychain-unavailable", detailKey: "dashboard.health.connection.keychain_unavailable")
        }
    }

    private static func passwordIssueRow(id: String, detailKey: String) -> DashboardHealthRow {
        DashboardHealthRow(
            id: id,
            title: DashboardHealthDomain.connection.title,
            detail: L10n.string(detailKey),
            status: .failed,
            action: .replacePassword
        )
    }

    private static func reachabilityRow(from snapshot: DeviceReachabilitySnapshot) -> DashboardHealthRow {
        let status: DashboardHealthStatus
        switch snapshot.payload.status.lowercased() {
        case "reachable":
            status = .good
        case "partial":
            status = .warning
        case "unreachable":
            status = .failed
        default:
            status = .unknown
        }
        return DashboardHealthRow(
            id: "connection-reachability-\(snapshot.payload.status.lowercased())",
            title: DashboardHealthDomain.connection.title,
            detail: snapshot.payload.localizedSummary,
            status: status,
            action: .refreshStatus
        )
    }

    /// An older install, or one whose version is unknown: offer Install /
    /// Update Samba. Only for a device the profile says is installed.
    private static func installedVersionRow(state: DeviceRuntimeState, payload: ReachabilityPayload?) -> DashboardHealthRow? {
        guard state == .installedVerified || state == .installedUnverified else {
            return nil
        }
        let detailKey: String
        switch payload?.installState {
        case "outdated":
            detailKey = "dashboard.health.runtime.outdated"
        case "unknown":
            detailKey = "dashboard.health.runtime.version_unknown"
        default:
            return nil
        }
        return DashboardHealthRow(
            id: "runtime-version-\(payload?.installState ?? "")",
            title: DashboardHealthDomain.runtime.title,
            detail: L10n.string(detailKey),
            status: .warning,
            action: .installUpdate
        )
    }

    private static func runtimeRow(
        for summary: DeviceDashboardSummary,
        reachabilitySnapshot: DeviceReachabilitySnapshot?
    ) -> DashboardHealthRow {
        if summary.displayStatus == .installing {
            return DashboardHealthRow(
                id: "runtime-installing",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("dashboard.health.runtime.installing"),
                status: .running
            )
        }
        if summary.displayStatus == .activationNeeded {
            return DashboardHealthRow(
                id: "runtime-activation-needed",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("dashboard.health.runtime.activation_needed"),
                status: .warning,
                action: .startSMB
            )
        }
        guard let runtimeState = summary.profile.runtimeState else {
            return runtimeNotInstalledRow()
        }
        if let versionRow = installedVersionRow(
            state: runtimeState.state,
            payload: DeviceDashboardHeaderPresentation.currentVersionPayload(reachabilitySnapshot, profile: summary.profile)
        ) {
            return versionRow
        }
        switch runtimeState.state {
        case .notInstalled:
            // Installed files missing from every disk, or damaged: say which,
            // and offer Install rather than the generic "not installed" text.
            guard let problem = DoctorSummary.payloadProblem(code: runtimeState.errorCode) else {
                return runtimeNotInstalledRow()
            }
            return payloadProblemRow(problem, newDiskAction: .viewCheckup)
        case .unknown:
            return runtimeNotInstalledRow()
        case .installing:
            return DashboardHealthRow(
                id: "runtime-install-interrupted",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("install.state.deploy_interrupted"),
                status: .failed,
                action: .runCheckup
            )
        case .installedVerified:
            return DashboardHealthRow(
                id: "runtime-installed",
                title: DashboardHealthDomain.runtime.title,
                detail: runtimeState.localizedSummary,
                status: .good,
                action: .openFinder
            )
        case .installedUnverified:
            return DashboardHealthRow(
                id: "runtime-installed-unverified",
                title: DashboardHealthDomain.runtime.title,
                detail: runtimeState.localizedSummary,
                status: .warning,
                action: .runCheckup
            )
        case .installFailed, .installInterrupted:
            // Installing again would not help a failing disk: the Checkup
            // says what does.
            if let code = runtimeState.errorCode, replaceDiskCodes.contains(code) {
                return replaceDiskRow(code: code, action: .runCheckup)
            }
            // A deploy that ended on a damaged rsync: name it, with Install
            // (or, for one the disk could not read, a Checkup).
            if let problem = DoctorSummary.payloadProblem(code: runtimeState.errorCode) {
                return payloadProblemRow(problem, newDiskAction: .runCheckup)
            }
            return DashboardHealthRow(
                id: "runtime-install-failed",
                title: DashboardHealthDomain.runtime.title,
                detail: runtimeState.localizedSummary,
                status: .failed,
                action: .installUpdate
            )
        case .activationNeeded:
            return DashboardHealthRow(
                id: "runtime-activation-needed",
                title: DashboardHealthDomain.runtime.title,
                detail: runtimeState.localizedSummary,
                status: .warning,
                action: .startSMB
            )
        case .unhealthy where replaceDiskCodes.contains(runtimeState.errorCode ?? ""):
            return replaceDiskRow(code: runtimeState.errorCode ?? "", action: .viewCheckup)
        // A stuck disk check gives a running repair a few more minutes first;
        // processes waiting for kernel memory leave the disk out.
        case .unhealthy where runtimeState.errorCode == DoctorSummary.diskNotRespondingResultCode
            || runtimeState.errorCode == DoctorSummary.diskCheckNotRespondingResultCode
            || runtimeState.errorCode == DoctorSummary.kernelMemoryLowResultCode:
            return DashboardHealthRow(
                id: "runtime-disk-not-responding",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string(runtimeState.errorCode == DoctorSummary.diskCheckNotRespondingResultCode
                    ? "doctor.check.disk_check_not_responding"
                    : runtimeState.errorCode == DoctorSummary.kernelMemoryLowResultCode
                    ? "doctor.check.kernel_memory_low" : "doctor.check.disk_not_responding"),
                status: .failed,
                action: .viewCheckup
            )
        case .unhealthy where runtimeState.errorCode == DoctorSummary.acpdBrokenResultCode:
            return DashboardHealthRow(
                id: "runtime-acpd-gone",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("doctor.check.acpd_gone"),
                status: .failed,
                action: .viewCheckup
            )
        case .unhealthy where runtimeState.errorCode == DoctorSummary.diskVolumesInMemoryResultCode:
            return DashboardHealthRow(
                id: "runtime-disk-volumes-in-memory",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("doctor.check.disk_volumes_in_memory"),
                status: .failed,
                action: .viewCheckup
            )
        case .unhealthy where runtimeState.errorCode == DoctorSummary.diskNotMountingResultCode:
            return DashboardHealthRow(
                id: "runtime-disk-not-mounting",
                title: DashboardHealthDomain.runtime.title,
                detail: L10n.string("doctor.check.disk_not_mounting"),
                status: .failed,
                action: .viewCheckup
            )
        case .unhealthy:
            // A damaged rsync, and nothing else failed: Install is the fix
            // (a new disk for one the disk could not read).
            if let problem = DoctorSummary.payloadProblem(code: runtimeState.errorCode) {
                return payloadProblemRow(problem, newDiskAction: .viewCheckup)
            }
            return DashboardHealthRow(
                id: "runtime-unhealthy",
                title: DashboardHealthDomain.runtime.title,
                detail: runtimeState.localizedSummary,
                status: .failed,
                action: .viewCheckup
            )
        }
    }

    /// Disks only a new disk fixes: one that reported errors it could not
    /// recover from, and a failed Seagate.
    private static let replaceDiskCodes: Set<String> = [
        DoctorSummary.diskFailingResultCode, DoctorSummary.diskSeagateFailedResultCode,
    ]

    /// A disk to replace, with the code's Checkup line: never Install.
    private static func replaceDiskRow(code: String, action: DashboardSecondaryAction) -> DashboardHealthRow {
        DashboardHealthRow(
            id: "runtime-" + code.replacingOccurrences(of: "_", with: "-"),
            title: DashboardHealthDomain.runtime.title,
            detail: L10n.string("doctor.check.\(code)"),
            status: .failed,
            action: action
        )
    }

    /// A reinstall fixes it, so the row offers Install; for files the disk
    /// could not read, a new disk does, which the text explains, and the row
    /// offers newDiskAction instead (never Install). A damaged or unreadable
    /// rsync fails the Checkup like anything else, though its text says file
    /// sharing keeps working.
    private static func payloadProblemRow(
        _ problem: PayloadProblem, newDiskAction: DashboardSecondaryAction
    ) -> DashboardHealthRow {
        DashboardHealthRow(
            id: problem.rowID,
            title: DashboardHealthDomain.runtime.title,
            detail: L10n.string(problem.detailKey),
            status: .failed,
            action: problem.replacesDisk ? newDiskAction : .installUpdate
        )
    }

    private static func runtimeNotInstalledRow() -> DashboardHealthRow {
        DashboardHealthRow(
            id: "runtime-not-installed",
            title: DashboardHealthDomain.runtime.title,
            detail: L10n.string("dashboard.health.runtime.not_installed"),
            status: .warning,
            action: .installUpdate
        )
    }

    private static func checkupRow(summary: DeviceDashboardSummary) -> DashboardHealthRow {
        if summary.displayStatus == .checking {
            return DashboardHealthRow(
                id: "checkup-running",
                title: DashboardHealthDomain.checkup.title,
                detail: L10n.string("checkup.presentation.headline.running"),
                status: .running,
                action: .viewCheckup
            )
        }
        guard let lastCheckup = summary.profile.lastCheckup else {
            return DashboardHealthRow(
                id: "checkup-unchecked",
                title: DashboardHealthDomain.checkup.title,
                detail: L10n.string("dashboard.health.unchecked"),
                status: .unknown,
                action: DashboardActionPolicy.checkupAction(for: summary)
            )
        }
        return DashboardHealthRow(
            id: "checkup-snapshot",
            title: DashboardHealthDomain.checkup.title,
            detail: lastCheckup.localizedSummary,
            status: snapshotStatus(lastCheckup),
            action: snapshotStatus(lastCheckup) == .good ? nil : .viewCheckup
        )
    }

    private static func snapshotStatus(_ snapshot: DeviceCheckupSnapshot) -> DashboardHealthStatus {
        if snapshot.failCount > 0 || snapshot.state == .failed || snapshot.state == .runFailed {
            return .failed
        }
        if snapshot.warnCount > 0 || snapshot.state == .warning {
            return .warning
        }
        if snapshot.passCount > 0 || snapshot.state == .passed {
            return .good
        }
        return .unknown
    }
}

private extension Array where Element: Hashable {
    func removingDuplicates() -> [Element] {
        var seen = Set<Element>()
        return filter { seen.insert($0).inserted }
    }
}
