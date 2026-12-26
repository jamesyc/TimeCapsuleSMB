import Foundation

struct PendingConfirmation: Identifiable {
    let id = UUID()
    let title: String
    let message: String
    let actionTitle: String
    let operation: String
    let params: [String: JSONValue]
    let requestID: String
    let context: DeviceRuntimeContext?
    /// The operation cannot help (a failing disk's warning): Cancel is the
    /// default button.
    let prefersCancel: Bool

    init?(
        confirmationEvent event: BackendEvent,
        originalParams: [String: JSONValue],
        requestID: String = UUID().uuidString,
        context: DeviceRuntimeContext? = nil
    ) {
        guard
            event.type == "error",
            event.code == "confirmation_required",
            case .object(let details)? = event.details,
            case .string(let confirmationId)? = details["confirmation_id"]
        else {
            return nil
        }

        let presentation = ConfirmationPresentation(details: details)
        // A warning that the disk may be failing, from the kernel's errors
        // (every disk_failing wording: plain, _wipe, _usb) or from files it
        // could not read, every Wipe Internal Disk confirmation (it deletes
        // everything on the disk), and an install on a USB disk in place of
        // the internal one: Cancel is the default. The id's
        // last part is matched, so a new disk_failing wording keeps it.
        let presentationID = Self.detailString(details, "presentation_id") ?? ""
        let presentationKind = presentationID.split(separator: ".").last.map(String.init) ?? ""
        self.prefersCancel = presentationKind.hasPrefix("disk_failing")
            || presentationKind == "disk_unreadable"
            || presentationID.hasPrefix("wipe-disk.")
            || presentationID == "deploy.usb_disk"
        self.title = presentation?.title
            ?? Self.detailString(details, "title")
            ?? L10n.string("confirm.backend.title")
        self.message = presentation?.message
            ?? Self.detailString(details, "message")
            ?? event.message
            ?? L10n.string("confirm.backend.message")
        self.actionTitle = presentation?.actionTitle
            ?? Self.detailString(details, "action_title")
            ?? L10n.string("action.confirm")
        self.operation = event.operation
        self.requestID = event.requestId ?? requestID
        var confirmedParams = originalParams
        confirmedParams["confirmation_id"] = .string(confirmationId)
        self.params = confirmedParams
        self.context = context
    }

    private static func detailString(_ details: [String: JSONValue], _ key: String) -> String? {
        guard case .string(let value)? = details[key] else {
            return nil
        }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : value
    }
}

private struct ConfirmationPresentation {
    let title: String
    let message: String
    let actionTitle: String

    init?(details: [String: JSONValue]) {
        guard
            let presentationKey = Self.detailString(details, "presentation_id"),
            let title = L10n.stringIfPresent("confirm.\(presentationKey).title"),
            let message = Self.localizedMessage(for: presentationKey, details: details)
        else {
            return nil
        }
        self.title = title
        self.message = message
        self.actionTitle = L10n.stringIfPresent("confirm.\(presentationKey).action")
            ?? Self.detailString(details, "action_title")
            ?? L10n.string("action.confirm")
    }

    private static func localizedMessage(for presentationKey: String, details: [String: JSONValue]) -> String? {
        let messageKey = "confirm.\(presentationKey).message"
        guard let template = L10n.stringIfPresent(messageKey) else {
            return nil
        }
        let values = detailObject(details, "presentation_values")
        switch presentationKey {
        case "configure.enable_ssh_reboot",
             "configure.enable_ssh_reboot_unanswered",
             "ssh_access.enable_reboot",
             "deploy.netbsd4",
             "deploy.netbsd4_no_wait",
             "deploy.reboot",
             "deploy.reboot_no_wait":
            guard let deviceName = stringValue(values, "device_name") else {
                return nil
            }
            return format(template, deviceName)
        case "flash.patch_write", "flash.patch_write_running", "flash.restore_secondary_write":
            guard let host = stringValue(values, "host") else {
                return nil
            }
            return format(template, host)
        case "flash.patch_update_write", "flash.restore_write", "flash.restore_write_running":
            // The build the write puts in the primary bank, then the device, as the helper names them.
            guard let host = stringValue(values, "host"), let firmware = stringValue(values, "firmware") else {
                return nil
            }
            return format(template, firmware, host)
        case "deploy.usb_disk":
            return usbDiskMessage(template: template, values: values)
        case "wipe-disk.confirm":
            return wipeDiskMessage(template: template, values: values)
        case "wipe-disk.disk_failing", "wipe-disk.disk_unreadable":
            // The warning follows what the wipe deletes; it never replaces it.
            guard let wipeTemplate = L10n.stringIfPresent("confirm.wipe-disk.confirm.message"),
                  let wipe = wipeDiskMessage(template: wipeTemplate, values: values) else {
                return template
            }
            return wipe + "\n\n" + template
        default:
            return template
        }
    }

    /// Installing on a USB disk in place of the internal one: why the internal
    /// disk is not used, what is offered, then that disk's own errors.
    private static func usbDiskMessage(template: String, values: [String: JSONValue]) -> String? {
        guard let disk = stringValue(values, "usb_disk"),
              let outcome = stringValue(values, "internal_disk_outcome"),
              let reason = L10n.stringIfPresent("internal_disk_out.\(outcome)") else {
            return nil
        }
        var paragraphs = [reason, format(template, disk)]
        if case .bool(true)? = values["usb_disk_errors"],
           let errors = L10n.stringIfPresent("confirm.deploy.usb_disk.disk_errors") {
            paragraphs.append(errors)
        }
        return paragraphs.joined(separator: "\n\n")
    }

    /// Wipe Internal Disk's confirmation: the disk by Apple's label and size,
    /// then what is on it. The helper sends data (sizes in MiB, format codes),
    /// worded and formatted here in the user's language.
    private static func wipeDiskMessage(template: String, values: [String: JSONValue]) -> String? {
        guard let disk = stringValue(values, "disk") else {
            return nil
        }
        let named = intValue(values, "size_mib").map { "\(disk) (\(DiskSize.decimalSize($0)))" } ?? disk
        let message = format(template, named)
        guard let contents = wipeDiskContents(values) else {
            return message
        }
        return message + " " + contents
    }

    /// Its named volumes with their used space; without any, its partition
    /// table in words (a table AirPort Utility cannot replace, no partitions,
    /// or the formats users know). Format codes without a name (EFI, Apple
    /// HFS, unknown) are left out.
    private static func wipeDiskContents(_ values: [String: JSONValue]) -> String? {
        let volumes = arrayValue(values, "volumes").compactMap { item -> String? in
            guard case .object(let volume) = item, let name = stringValue(volume, "name") else {
                return nil
            }
            guard let used = intValue(volume, "used_mib"),
                  let usedTemplate = L10n.stringIfPresent("confirm.wipe-disk.confirm.volume_used") else {
                return name
            }
            return format(usedTemplate, name, DiskSize.decimalSize(used))
        }
        if !volumes.isEmpty {
            return L10n.stringIfPresent("confirm.wipe-disk.confirm.volumes").map {
                format($0, ListFormatter.localizedString(byJoining: volumes))
            }
        }
        switch stringValue(values, "gpt_verdict") {
        case "bogus_map":
            return L10n.stringIfPresent("confirm.wipe-disk.confirm.bogus_map")
        case "blank":
            return L10n.stringIfPresent("confirm.wipe-disk.confirm.blank")
        case "foreign":
            var names: [String] = []
            for case .string(let code) in arrayValue(values, "formats") {
                if let name = L10n.stringIfPresent("maintenance.wipe_disk.format.\(code)"), !names.contains(name) {
                    names.append(name)
                }
            }
            guard !names.isEmpty, let formatsTemplate = L10n.stringIfPresent("confirm.wipe-disk.confirm.formats") else {
                return nil
            }
            return format(formatsTemplate, ListFormatter.localizedString(byJoining: names))
        default:
            return nil
        }
    }

    private static func format(_ template: String, _ arguments: CVarArg...) -> String {
        String(format: template, locale: Locale.current, arguments: arguments)
    }

    private static func detailString(_ details: [String: JSONValue], _ key: String) -> String? {
        guard case .string(let value)? = details[key] else {
            return nil
        }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : value
    }

    private static func detailObject(_ details: [String: JSONValue], _ key: String) -> [String: JSONValue] {
        guard case .object(let values)? = details[key] else {
            return [:]
        }
        return values
    }

    private static func stringValue(_ values: [String: JSONValue], _ key: String) -> String? {
        guard case .string(let value)? = values[key] else {
            return nil
        }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : value
    }

    private static func intValue(_ values: [String: JSONValue], _ key: String) -> Int? {
        guard case .number(let value)? = values[key], value >= 0, value == value.rounded() else {
            return nil
        }
        return Int(value)
    }

    private static func arrayValue(_ values: [String: JSONValue], _ key: String) -> [JSONValue] {
        guard case .array(let items)? = values[key] else {
            return []
        }
        return items
    }
}

/// Disk sizes in Wipe Internal Disk's confirmation.
enum DiskSize {
    /// A size in MiB the way disks are sold (3950 MiB is "4.1 GB"), in the
    /// user's language and units.
    static func decimalSize(_ mib: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(mib) * 1_048_576, countStyle: .file)
    }
}
