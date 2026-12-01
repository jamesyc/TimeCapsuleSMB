import Foundation

/// What the boot hook panel shows beyond the parts every maintenance panel has.
enum BootHookPresentation {
    /// The panel's status line.
    @MainActor
    static func statusMessage(store: MaintenanceStore) -> String {
        let bootHook = store.bootHookStore
        // An error shows in its own box below, not in this line.
        return bootHook.writeResult?.localizedSummary
            // Only while Write Patch can be pressed, and only for a plan whose
            // summary says nothing more: an update or a running device says
            // itself. During the confirmation and the write, the plan's own
            // summary is still true.
            ?? (store.canWritePatch && bootHook.plan?.summaryKey == "flash.patch_write_plan_generated"
                ? L10n.string("flash.message.patch_plan_ready") : nil)
            ?? bootHook.plan?.localizedSummary
            ?? bootHook.backup?.localizedSummary
            // A backup clears the earlier one when it starts, so while it runs
            // nothing above is left to show; say so as the other panels do.
            ?? (bootHook.isRunning ? L10n.string("maintenance.state.running") : L10n.string("flash.status.ready"))
    }

    @MainActor
    static func rows(store: BootHookStore) -> [PresentationRow] {
        var rows: [PresentationRow] = []
        if let backup = store.backup {
            rows.append(PresentationRow(label: L10n.string("flash.row.backup_dir"), value: backup.backupDir))
            // After a write this backup no longer describes the banks; the
            // stale-snapshot warning asks for a new one.
            if !store.backupSnapshotStale {
                // The bank Apple's bootloader starts (the helper's flash_boot);
                // none when no bank passes its checksum or the reads disagree,
                // which the boot warning explains.
                if let activeBank = backup.activeBank {
                    rows.append(PresentationRow(label: L10n.string("flash.row.starts_from"), value: bankName(activeBank)))
                }
                let primary = backup.banks.first { $0.name == "primary" }
                let secondary = backup.banks.first { $0.name == "secondary" }
                rows.append(PresentationRow(label: L10n.string("flash.row.firmware_banks"), value: bankHealth(primary?.backupValid ?? false, secondary?.backupValid ?? false)))
                rows.append(PresentationRow(label: L10n.string("flash.row.boot_hook"), value: bootHook(primary)))
            }
        }
        if let plan = store.plan {
            rows.append(PresentationRow(label: L10n.string("flash.row.mode"), value: plan.mode.title))
            rows.append(PresentationRow(label: L10n.string("flash.row.write_requested"), value: plan.writeRequested ? L10n.string("value.yes") : L10n.string("value.no")))
            // Check Apple Firmware reports every bank; a restore reports what its
            // target bank holds: the build it puts back, with or without the boot hook.
            if plan.mode == .checkApple || plan.mode == .restore, !plan.appleFirmwareMatches.isEmpty {
                // The backup lists both banks; Check Apple Firmware compares each one it could read.
                appendAppleCheckRows(
                    &rows, results: plan.appleFirmwareMatches,
                    banks: plan.mode == .checkApple ? (store.backup?.banks.map(\.name) ?? []) : []
                )
            } else if let match = plan.appleFirmwareMatch {
                rows.append(PresentationRow(label: L10n.string("flash.row.apple_match"), value: match.matched ? L10n.string("value.yes") : L10n.string("value.no")))
                appendIfPresent(&rows, label: L10n.string("flash.row.apple_version"), value: match.templateVersion)
                appendIfPresent(&rows, label: L10n.string("flash.row.apple_product"), value: match.templateProductID)
                appendIfPresent(&rows, label: L10n.string("flash.row.apple_source"), value: match.templateSource)
                appendIfPresent(&rows, label: L10n.string("flash.row.apple_payload_sha256"), value: match.innerSHA256)
            }
            if let payload = plan.firmwarePayload {
                appendIfPresent(&rows, label: L10n.string("flash.row.firmware_version"), value: payload.templateVersion)
                appendIfPresent(&rows, label: L10n.string("flash.row.firmware_product"), value: payload.templateProductID)
                appendIfPresent(&rows, label: L10n.string("flash.row.firmware_source"), value: payload.templateSource)
                appendIfPresent(&rows, label: L10n.string("flash.row.firmware_payload_path"), value: plan.firmwarePayloadPath)
                appendIfPresent(&rows, label: L10n.string("flash.row.firmware_payload_sha256"), value: payload.payloadSHA256)
                if let payloadSize = payload.payloadSize {
                    rows.append(PresentationRow(label: L10n.string("flash.row.firmware_payload_size"), value: Self.byteCount(payloadSize)))
                }
            }
        }
        if let result = store.writeResult {
            rows.append(PresentationRow(label: L10n.string("flash.row.write_status"), value: writeStatus(result.writeStatus)))
            rows.append(PresentationRow(label: L10n.string("flash.row.write_validated"), value: result.writeValidated ? L10n.string("value.yes") : L10n.string("value.no")))
        }
        return rows
    }

    /// Check Apple Firmware: what each bank holds, the builds compared when one
    /// matched none, and where the matching build came from.
    /// `banks` are the banks the backup holds; under Check Apple Firmware one with no result could not be read.
    private static func appendAppleCheckRows(
        _ rows: inout [PresentationRow], results: [FlashBankAppleFirmwareMatchPayload], banks: [String]
    ) {
        // Each row names its bank: a lone result may be either bank, when the other could not be read.
        for result in results {
            let bank = result.bank.isEmpty ? L10n.string("value.unknown") : bankName(result.bank)
            rows.append(PresentationRow(label: L10n.format("flash.row.apple_match_bank", bank), value: appleMatchValue(result)))
        }
        for bank in banks where !results.contains(where: { $0.bank == bank }) {
            rows.append(PresentationRow(
                label: L10n.format("flash.row.apple_match_bank", bankName(bank)), value: L10n.string("flash.apple_match.unread")
            ))
        }
        // The full list of builds compared is only on a bank that matched none:
        // a search stops at its first match.
        if let compared = results.first(where: { $0.content == .noMatch })?.match.comparedVersions,
           let newest = compared.first, let oldest = compared.last {
            rows.append(PresentationRow(
                label: L10n.string("flash.row.apple_compared"),
                value: compared.count > 1 ? L10n.format("flash.value.version_range", oldest, newest) : newest
            ))
        }
        if let match = results.first(where: { $0.content == .apple || $0.content == .appleWithBootHook })?.match {
            appendIfPresent(&rows, label: L10n.string("flash.row.apple_product"), value: match.templateProductID)
            appendIfPresent(&rows, label: L10n.string("flash.row.apple_source"), value: match.templateSource)
            appendIfPresent(&rows, label: L10n.string("flash.row.apple_payload_sha256"), value: match.innerSHA256)
        }
    }

    private static func appleMatchValue(_ result: FlashBankAppleFirmwareMatchPayload) -> String {
        let version = result.match.templateVersion.flatMap { $0.isEmpty ? nil : $0 }
        switch result.content {
        case .apple:
            return version.map { L10n.format("flash.apple_match.yes_version", $0) } ?? L10n.string("flash.apple_match.yes")
        case .appleWithBootHook:
            return version.map { L10n.format("flash.apple_match.boot_hook_version", $0) } ?? L10n.string("flash.apple_match.boot_hook")
        case .bootHookNotInCatalog:
            return L10n.string("flash.apple_match.boot_hook_unpublished")
        case .noMatch:
            // "Not in Apple's catalog" only when the whole catalog was compared;
            // otherwise the bank is not the one build or file named.
            if result.match.scope == "catalog" {
                return L10n.string("flash.apple_match.not_published")
            }
            return version.map { L10n.format("flash.apple_match.no_version", $0) } ?? L10n.string("flash.apple_match.no")
        case .unchecked:
            return L10n.string("flash.apple_match.unchecked")
        case .unrecognized:
            return L10n.string("flash.apple_match.unrecognized")
        }
    }

    /// The helper's write status: a validated write or one not needed; any other shows as sent.
    private static func writeStatus(_ status: String) -> String {
        switch status {
        case "validated":
            return L10n.string("flash.write_status.validated")
        case "not_needed":
            return L10n.string("flash.write_status.not_needed")
        default:
            return status
        }
    }

    private static func bankName(_ name: String) -> String {
        switch name {
        case "primary":
            return L10n.string("flash.bank.primary")
        case "secondary":
            return L10n.string("flash.bank.secondary")
        default:
            return name
        }
    }

    // Both banks passing every check is the normal state; the bootloader
    // starts the primary then ("Starts From"), and a patch writes it.
    private static func bankHealth(_ primaryValid: Bool, _ secondaryValid: Bool) -> String {
        switch (primaryValid, secondaryValid) {
        case (true, true):
            return L10n.string("flash.banks.both_valid")
        case (true, false):
            return L10n.string("flash.banks.secondary_failed")
        case (false, true):
            return L10n.string("flash.banks.primary_failed")
        case (false, false):
            return L10n.string("flash.banks.both_failed")
        }
    }

    // The patch replaces the primary bank's LOGIN script, so that bank says
    // whether the hook is in place.
    private static func bootHook(_ primary: FlashBankPayload?) -> String {
        switch primary?.login?.stringValue(for: "classification") {
        case "stock":
            return L10n.string("flash.boot_hook.not_installed")
        case "already_patched":
            return L10n.string("flash.boot_hook.installed")
        default:
            return L10n.string("flash.boot_hook.not_recognized")
        }
    }

    private static func appendIfPresent(_ rows: inout [PresentationRow], label: String, value: String?) {
        guard let value else {
            return
        }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return
        }
        rows.append(PresentationRow(label: label, value: trimmed))
    }

    /// A patch or restore plan's summary already says what the boot state means
    /// for it: the device still waits for its power cycle or restart, or the
    /// write leaves it running what it holds. A secondary rewrite leaves the
    /// primary, and what it waits for, as they are.
    private static func planSpeaksForBootState(_ plan: FlashPlanPayload?) -> Bool {
        guard let plan, plan.mode == .patch || plan.mode == .restore else {
            return false
        }
        if case .object(let raw) = plan.flashPlan, let refresh = raw["secondary_refresh"], refresh != .null {
            return false
        }
        return true
    }

    private static func byteCount(_ value: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(value), countStyle: .file)
    }

    /// The code each unsafe boot state refuses a plan with (flash_workflow's
    /// _UNSAFE_BOOT_STATES). That refusal's card says what the state's warning
    /// would, so the warning is not shown beside it.
    static let bootStateRefusalCodes: [String: String] = [
        "reads_disagree": "flash_reads_disagree",
        "nothing_bootable": "flash_no_bootable_bank",
        "primary_damaged": "flash_primary_damaged",
    ]

    @MainActor
    private static func refusalCardSaysIt(state: String, store: BootHookStore) -> Bool {
        guard let code = store.error?.code, let refusal = bootStateRefusalCodes[state] else {
            return false
        }
        return code == refusal
    }

    @MainActor
    static func warnings(store: BootHookStore) -> [String] {
        var warnings: [String] = []
        if store.backupSnapshotStale {
            warnings.append(L10n.string("flash.warning.snapshot_stale"))
        } else if let backup = store.backup, backup.bootNeedsAttention, let state = backup.bootState,
                  !planSpeaksForBootState(store.plan), !refusalCardSaysIt(state: state, store: store) {
            // What the device needs before anything else (the helper's flash_boot).
            warnings.append(L10n.string("flash.warning.\(state)"))
        }
        if store.manualPowerCycleRequiredAfterWrite {
            warnings.append(L10n.string("flash.warning.manual_power_cycle"))
        }
        if let plan = store.plan {
            warnings.append(contentsOf: plan.warnings.map(\.localized))
        }
        return warnings
    }
}

extension FlashPlanMode {
    var title: String {
        switch self {
        case .patch:
            return L10n.string("flash.mode.patch")
        case .restore:
            return L10n.string("flash.mode.restore")
        case .checkApple:
            return L10n.string("flash.mode.check_apple")
        case .downloadOnly:
            return L10n.string("flash.mode.download_only")
        }
    }
}
