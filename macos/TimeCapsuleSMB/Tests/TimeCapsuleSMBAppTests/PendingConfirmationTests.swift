import XCTest
@testable import TimeCapsuleSMBApp

final class PendingConfirmationTests: XCTestCase {
    func testLocalizedStringsLoadFromResourceBundle() {
        XCTAssertEqual(L10n.string("screen.readiness"), "App readiness")
        XCTAssertEqual(L10n.string("toolbar.cancel"), "Cancel")
        XCTAssertEqual(L10n.string("toolbar.diagnostics"), "Diagnostics")
        XCTAssertEqual(L10n.string("helper.error.cancelled"), "Operation cancelled.")
        XCTAssertEqual(L10n.string("confirm.backend.message"), "Continue with this operation?")
        XCTAssertEqual(L10n.format("event.summary.result", "deploy", "Finished"), "deploy: Finished")
    }

    func testUninstallParamsCarryNoRebootSelectionAndNeverRequestADryRun() {
        let params = OperationParams.Uninstall.params(noReboot: true, noWait: true, mountWait: 9)

        XCTAssertNil(params["dry_run"])
        XCTAssertEqual(params["no_reboot"], .bool(true))
        XCTAssertEqual(params["no_wait"], .bool(true))
        XCTAssertEqual(params["mount_wait"], .number(9))
        XCTAssertNil(params["credentials"])
    }

    func testDeployRunParamsCarryOptionsWithoutFrontendConsentFlags() {
        let params = OperationParams.Deploy.params(
            noWait: true,
            debugLogging: true,
            ataIdleSeconds: 0,
            mountWait: 45
        )

        XCTAssertNil(params["dry_run"])
        XCTAssertNil(params["confirm_deploy"])
        XCTAssertNil(params["confirm_reboot"])
        XCTAssertNil(params["confirm_netbsd4_activation"])
        XCTAssertNil(params["no_reboot"])
        XCTAssertEqual(params["debug_logging"], .bool(true))
        XCTAssertEqual(params["ata_idle_seconds"], .number(0))
        XCTAssertEqual(params["mount_wait"], .number(45))
        XCTAssertEqual(params["no_wait"], .bool(true))
        XCTAssertEqual(params["internal_share_use_disk_root"], .bool(false))
        XCTAssertEqual(params["smb_browse_compatibility"], .bool(false))
        XCTAssertEqual(params["mdns_advertise_afp"], .bool(false))
        XCTAssertEqual(params["any_protocol"], .bool(false))
        XCTAssertEqual(params["require_smb_encryption"], .bool(false))
        XCTAssertEqual(params["disable_smb_encryption"], .bool(false))
        XCTAssertEqual(params["fruit_metadata_netatalk"], .bool(true))
        XCTAssertEqual(params["vfs_aio_fork_enabled"], .bool(true))
        XCTAssertNil(params["credentials"])
    }

    func testDeployParamsCarryAdvancedRuntimeOverridesWhenEnabled() {
        let params = OperationParams.Deploy.params(
            noWait: false,
            internalShareUseDiskRoot: true,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            requireSMBEncryption: false,
            disableSMBEncryption: true,
            fruitMetadataNetatalk: true,
            vfsAIOForkEnabled: true,
            debugLogging: false,
            ataIdleSeconds: 0,
            mountWait: 30
        )

        XCTAssertNil(params["dry_run"])
        XCTAssertEqual(params["internal_share_use_disk_root"], .bool(true))
        XCTAssertEqual(params["smb_browse_compatibility"], .bool(true))
        XCTAssertEqual(params["mdns_advertise_afp"], .bool(true))
        XCTAssertEqual(params["any_protocol"], .bool(true))
        XCTAssertEqual(params["require_smb_encryption"], .bool(false))
        XCTAssertEqual(params["disable_smb_encryption"], .bool(true))
        XCTAssertEqual(params["fruit_metadata_netatalk"], .bool(true))
        XCTAssertEqual(params["vfs_aio_fork_enabled"], .bool(true))
        XCTAssertEqual(params["debug_logging"], .bool(false))
        XCTAssertEqual(params["ata_idle_seconds"], .number(0))
        XCTAssertNil(params["credentials"])
    }

    func testConfigureParamsUseSelectedRecordInsteadOfManualHostWhenProvided() {
        let selectedRecord = JSONValue.object([
            "name": .string("TC"),
            "hostname": .string("tc.local."),
            "ipv4": .array([.string("10.0.0.2")]),
            "properties": .object(["syAP": .string("119")])
        ])

        let params = OperationParams.Configure.save(
            host: "root@manual",
            selectedRecord: selectedRecord,
            password: "pw",
            debugLogging: true,
            internalShareUseDiskRoot: false,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            fruitMetadataNetatalk: true,
            vfsAIOForkEnabled: true,
            ataIdleSeconds: 0
        )

        XCTAssertNil(params["host"])
        XCTAssertEqual(params["selected_record"], selectedRecord)
        XCTAssertEqual(params["password"], .string("pw"))
        XCTAssertEqual(params["debug_logging"], .bool(true))
        XCTAssertEqual(params["internal_share_use_disk_root"], .bool(false))
        XCTAssertEqual(params["smb_browse_compatibility"], .bool(true))
        XCTAssertEqual(params["mdns_advertise_afp"], .bool(true))
        XCTAssertEqual(params["any_protocol"], .bool(true))
        XCTAssertEqual(params["fruit_metadata_netatalk"], .bool(true))
        XCTAssertEqual(params["vfs_aio_fork_enabled"], .bool(true))
        XCTAssertEqual(params["ata_idle_seconds"], .number(0))
    }

    func testConfigureParamsDefaultBareManualHostToRootUser() {
        let params = OperationParams.Configure.save(
            host: " 10.0.0.2 ",
            password: "pw",
            debugLogging: false
        )

        XCTAssertEqual(params["host"], .string("root@10.0.0.2"))
        XCTAssertEqual(params["password"], .string("pw"))
        XCTAssertEqual(params["persist_password"], .bool(false))
        XCTAssertEqual(params["debug_logging"], .bool(false))
        XCTAssertNil(params["internal_share_use_disk_root"])
        XCTAssertNil(params["smb_browse_compatibility"])
        XCTAssertNil(params["any_protocol"])
        XCTAssertNil(params["fruit_metadata_netatalk"])
    }

    func testConfigureParamsDefaultBareIPv6ManualHostToRootUser() {
        let params = OperationParams.Configure.save(
            host: " fd00::2 ",
            password: "pw",
            debugLogging: false
        )

        XCTAssertEqual(params["host"], .string("root@fd00::2"))
    }

    func testUpdateConfigSettingsParamsCarryEveryEnvironmentBackedProfileSetting() {
        let settings = DeviceProfileSettings(
            rsyncEnabled: true,
            internalShareUseDiskRoot: true,
            smbBrowseCompatibility: true,
            mdnsAdvertiseAFP: true,
            anyProtocol: true,
            requireSMBEncryption: false,
            disableSMBEncryption: true,
            fruitMetadataNetatalk: false,
            vfsAIOForkEnabled: true,
            debugLogging: true,
            mountWaitSeconds: 45,
            ataIdleSeconds: 0
        )

        let params = OperationParams.Configure.updateSettings(settings)

        XCTAssertEqual(params["internal_share_use_disk_root"], .bool(true))
        XCTAssertEqual(params["smb_browse_compatibility"], .bool(true))
        XCTAssertEqual(params["mdns_advertise_afp"], .bool(true))
        XCTAssertEqual(params["any_protocol"], .bool(true))
        XCTAssertEqual(params["require_smb_encryption"], .bool(false))
        XCTAssertEqual(params["disable_smb_encryption"], .bool(true))
        XCTAssertEqual(params["fruit_metadata_netatalk"], .bool(false))
        XCTAssertEqual(params["vfs_aio_fork_enabled"], .bool(true))
        XCTAssertEqual(params["debug_logging"], .bool(true))
        XCTAssertEqual(params["ata_idle_seconds"], .number(0))
        XCTAssertNil(params["rsync_enabled"])
        XCTAssertNil(params["mount_wait"])
    }

    func testChineseFirmwareRestoreKeepsBuildAndHostInTheirRoles() throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        L10n.apply(language: .simplifiedChinese)
        let event = BackendEvent(
            type: "error", operation: "flash", code: "confirmation_required",
            details: .object([
                "confirmation_id": .string("restore-confirmation"),
                "presentation_id": .string("flash.restore_write"),
                "presentation_values": .object([
                    "target_bank": .string("primary"),
                    "firmware": .string("7.8.1"),
                    "host": .string("capsule.example")
                ])
            ])
        )
        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))
        XCTAssertEqual(confirmation.title, "恢复苹果固件？")
        XCTAssertEqual(confirmation.message, "将苹果原厂固件 7.8.1 恢复到主固件区（位于 capsule.example），并在验证后重启？")
        XCTAssertEqual(confirmation.actionTitle, "写入固件")
    }

    func testAPatchThatReplacesTheFirmwareNamesTheBuildThenTheDevice() throws {
        let originalLanguage = L10n.currentLanguage
        defer { L10n.apply(language: originalLanguage) }
        let values: [String: JSONValue] = ["firmware": .string("7.8.1"), "host": .string("capsule.example")]
        let cases: [(language: AppLanguage, title: String, message: String)] = [
            (.english, "Update Firmware and Add Boot Hook?",
             "This replaces the firmware in the primary bank with Apple firmware 7.8.1 and adds the boot hook. A manual power cycle is required after a successful write. Write it to the primary firmware bank on capsule.example?"),
            (.simplifiedChinese, "更新固件并添加启动钩子？",
             "这会将主固件区的固件替换为苹果固件 7.8.1，并添加启动钩子。成功写入后需要手动断电重启。要写入 capsule.example 的主固件区吗？"),
        ]
        for testCase in cases {
            L10n.apply(language: testCase.language)
            let event = BackendEvent(
                type: "error", operation: "flash", code: "confirmation_required",
                details: .object([
                    "confirmation_id": .string("update-confirmation"),
                    "presentation_id": .string("flash.patch_update_write"),
                    "presentation_values": .object(values)
                ])
            )
            let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))
            XCTAssertEqual(confirmation.title, testCase.title)
            XCTAssertEqual(confirmation.message, testCase.message)
        }
    }

    func testAPatchUpdateWithoutTheBuildItWritesFallsBackToTheHelpersText() throws {
        let event = BackendEvent(
            type: "error", operation: "flash", code: "confirmation_required",
            details: .object([
                "message": .string("Helper text?"),
                "confirmation_id": .string("update-confirmation"),
                "presentation_id": .string("flash.patch_update_write"),
                "presentation_values": .object(["host": .string("capsule.example")])
            ])
        )
        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))
        XCTAssertEqual(confirmation.message, "Helper text?")
    }

    func testAWriteTheDeviceAlreadyRunsTheResultOfSaysNoRestartFollows() throws {
        let cases: [(id: String, values: [String: JSONValue], message: String)] = [
            ("flash.patch_write_running", ["host": .string("capsule.example")],
             "The device still runs the boot hook, so no power cycle is needed after the write. Patch the primary firmware bank boot hook on capsule.example?"),
            ("flash.restore_write_running",
             ["target_bank": .string("primary"), "firmware": .string("7.8.1"), "host": .string("capsule.example")],
             "The device still runs Apple's boot script, so no restart is needed after the write. Restore Apple stock firmware 7.8.1 to the primary firmware bank on capsule.example?"),
        ]
        for testCase in cases {
            let event = BackendEvent(
                type: "error", operation: "flash", code: "confirmation_required",
                details: .object([
                    "confirmation_id": .string("running-confirmation"),
                    "presentation_id": .string(testCase.id),
                    "presentation_values": .object(testCase.values)
                ])
            )
            let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]), testCase.id)
            XCTAssertEqual(confirmation.message, testCase.message, testCase.id)
            XCTAssertEqual(confirmation.actionTitle, "Write Firmware", testCase.id)
        }
    }

    func testPendingConfirmationBuildsFromBackendEvent() throws {
        let event = BackendEvent(
            type: "error",
            operation: "uninstall",
            code: "confirmation_required",
            message: "Confirm uninstall.",
            details: .object([
                "title": .string("Confirm uninstall"),
                "message": .string("Remove files."),
                "action_title": .string("Uninstall"),
                "confirmation_id": .string("abc123")
            ])
        )
        let originalParams = OperationCredentialInjector.injectingPassword(
            "pw",
            into: OperationParams.Uninstall.params(noReboot: true, noWait: true, mountWait: 12)
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: originalParams))

        XCTAssertEqual(confirmation.operation, "uninstall")
        XCTAssertEqual(confirmation.title, "Confirm uninstall")
        XCTAssertEqual(confirmation.message, "Remove files.")
        XCTAssertEqual(confirmation.actionTitle, "Uninstall")
        XCTAssertEqual(confirmation.params["confirmation_id"], .string("abc123"))
        XCTAssertEqual(confirmation.params["no_reboot"], .bool(true))
        XCTAssertEqual(confirmation.params["mount_wait"], .number(12))
        XCTAssertEqual(confirmation.params["no_wait"], .bool(true))
        XCTAssertEqual(confirmation.params["credentials"], .object(["password": .string("pw")]))
    }

    func testPendingConfirmationPrefersLocalizedPresentationForKnownBackendKey() throws {
        let event = BackendEvent(
            type: "error",
            operation: "deploy",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("deploy.reboot"),
                "presentation_values": .object(["device_name": .string("Time Capsule")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Install / Update Samba and Reboot?")
        XCTAssertEqual(confirmation.message, "Install or update Samba and reboot this Time Capsule?")
        XCTAssertEqual(confirmation.actionTitle, "Install / Update Samba and Reboot")
    }

    func testPendingConfirmationUsesLocalizedConfigureEnableSSHCopy() throws {
        let event = BackendEvent(
            type: "error",
            operation: "configure",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("configure.enable_ssh_reboot"),
                "presentation_values": .object(["device_name": .string("Office Capsule")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Enable SSH And Reboot?")
        XCTAssertEqual(
            confirmation.message,
            "SSH is closed on Office Capsule. Enable SSH using AirPort ACP and reboot this AirPort device?"
        )
        XCTAssertEqual(confirmation.actionTitle, "Enable SSH and Reboot")
    }

    func testPendingConfirmationNamesTheCausesWhenTheSSHPortOnlyDidNotAnswer() throws {
        let event = BackendEvent(
            type: "error",
            operation: "configure",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("configure.enable_ssh_reboot_unanswered"),
                "presentation_values": .object(["device_name": .string("Office Capsule")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Enable SSH And Reboot?")
        XCTAssertEqual(
            confirmation.message,
            "SSH on Office Capsule did not answer. It may be turned off, or the device or the connection may be slow. "
                + "Enable SSH using AirPort ACP and reboot this AirPort device? If SSH was already on, the restart "
                + "changes nothing."
        )
        XCTAssertEqual(confirmation.actionTitle, "Enable SSH and Reboot")
    }

    func testPendingConfirmationUsesLocalizedActivationCopy() throws {
        let event = BackendEvent(
            type: "error",
            operation: "deploy",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("deploy.reboot"),
                "presentation_values": .object(["device_name": .string("Time Capsule")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Install / Update Samba and Reboot?")
        XCTAssertEqual(confirmation.message, "Install or update Samba and reboot this Time Capsule?")
        XCTAssertEqual(confirmation.actionTitle, "Install / Update Samba and Reboot")
    }

    func testPendingConfirmationUsesRestoreWriteRebootCopy() throws {
        let event = BackendEvent(
            type: "error",
            operation: "flash",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("flash.restore_write"),
                "presentation_values": .object([
                    "host": .string("10.0.0.2"),
                    "target_bank": .string("primary"),
                    "firmware": .string("7.8.1")
                ])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Restore Apple Firmware?")
        XCTAssertEqual(
            confirmation.message,
            "Restore Apple stock firmware 7.8.1 to the primary firmware bank on 10.0.0.2 and reboot after validation?"
        )
        XCTAssertEqual(confirmation.actionTitle, "Write Firmware")
    }

    func testPendingConfirmationUsesLocalizedNoWaitDeployCopy() throws {
        let event = BackendEvent(
            type: "error",
            operation: "deploy",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message."),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("deploy.netbsd4_no_wait"),
                "presentation_values": .object(["device_name": .string("Time Capsule")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Install / Update Samba and Request NetBSD 4 Reboot?")
        XCTAssertEqual(
            confirmation.message,
            "Install or update Samba on this Time Capsule, request reboot, and return immediately without starting Samba after SSH returns?"
        )
        XCTAssertEqual(confirmation.actionTitle, "Install / Update Samba and Request Reboot")
    }

    func testPendingConfirmationUsesLocalizedQuestionForUninstallWithoutReboot() throws {
        let event = BackendEvent(
            type: "error",
            operation: "uninstall",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "message": .string("Remove managed TimeCapsuleSMB files from the device."),
                "action_title": .string("Backend uninstall"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("uninstall.no_reboot"),
                "presentation_values": .object(["no_reboot": .bool(true)])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Uninstall?")
        XCTAssertEqual(confirmation.message, "Remove managed TimeCapsuleSMB files from the device?")
        XCTAssertEqual(confirmation.actionTitle, "Uninstall")
    }

    func testPendingConfirmationFormatsLocalizedPresentationValues() throws {
        let event = BackendEvent(
            type: "error",
            operation: "flash",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "message": .string("Patch firmware."),
                "action_title": .string("Backend patch"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("flash.patch_write"),
                "presentation_values": .object(["host": .string("capsule.example")])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Patch Firmware Boot Hook?")
        XCTAssertEqual(confirmation.message, "Patch the primary firmware bank boot hook on capsule.example? Manual power cycle is required after a successful write.")
        XCTAssertEqual(confirmation.actionTitle, "Write Firmware")
    }

    func testSecondaryBankRestoreConfirmationNamesTheHostAndSaysNoRebootIsNeeded() throws {
        let event = BackendEvent(
            type: "error",
            operation: "flash",
            code: "confirmation_required",
            message: "Backend fallback.",
            details: .object([
                "message": .string("Rewrite the backup bank."),
                "action_title": .string("Write Firmware"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("flash.restore_secondary_write"),
                "presentation_values": .object([
                    "host": .string("capsule.example"),
                    "target_bank": .string("secondary"),
                    "reboot_after_write": .bool(false)
                ])
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Restore Backup Firmware Bank?")
        XCTAssertEqual(
            confirmation.message,
            "The backup (secondary) firmware bank on capsule.example is damaged. Rewrite it with Apple stock firmware? "
                + "The primary bank is not changed, so the device keeps running it; keep the device powered for a few minutes."
        )
        XCTAssertEqual(confirmation.actionTitle, "Write Firmware")
    }

    func testInstallingOnAUSBDiskSaysWhyThenWhereThenThatDisksErrors() throws {
        func confirmation(_ values: [String: JSONValue]) throws -> PendingConfirmation {
            try XCTUnwrap(PendingConfirmation(confirmationEvent: BackendEvent(
                type: "error", operation: "deploy", code: "confirmation_required", message: "English",
                details: .object([
                    "title": .string("Helper title"), "message": .string("Helper message"),
                    "action_title": .string("Helper action"), "confirmation_id": .string("confirm-1"),
                    "presentation_id": .string("deploy.usb_disk"), "presentation_values": .object(values),
                ])
            ), originalParams: [:]))
        }
        let question = "Install on the USB disk “100% Backups” instead? File sharing stops when that disk is unplugged. "
            + "The device restarts during the install."
        let reasons = [
            "restart": "TimeCapsuleSMB cannot use the device's internal disk right now.",
            "repair": "The device mounted its internal disk read-only, so TimeCapsuleSMB cannot use it. “Disk Repair” may",
            "full": "The device's internal disk is full. Delete files you no longer need from the disk,",
            "format": "The device's internal disk has no volume TimeCapsuleSMB can use.",
            "replace": "The device's internal disk has failed and needs to be replaced.",
            "failing": "The internal disk reported errors it could not recover from, so it may be failing. Copy off",
            "failing_smart": "The internal disk's own health check (SMART) says it is failing. Copy off the files",
        ]
        for (outcome, reason) in reasons {
            for errors in [false, true] {
                let shown = try confirmation(["internal_disk_outcome": .string(outcome), "usb_disk": .string("100% Backups"),
                                              "usb_disk_errors": .bool(errors)])
                let paragraphs = shown.message.components(separatedBy: "\n\n")
                XCTAssertEqual(paragraphs.count, errors ? 3 : 2, outcome)
                XCTAssertTrue(paragraphs[0].hasPrefix(reason), paragraphs[0])
                XCTAssertEqual(paragraphs[1], question)
                if errors {
                    XCTAssertEqual(paragraphs[2], "That USB disk may be failing: the device reported errors on it.")
                }
                XCTAssertEqual(shown.title, "Install on a USB Disk?")
                XCTAssertEqual(shown.actionTitle, "Install on USB Disk")
                XCTAssertTrue(shown.prefersCancel)
            }
        }
        // A helper that sends an outcome this app does not know: its own text,
        // still with Cancel as the default.
        let unknown = try confirmation(["internal_disk_outcome": .string("later"), "usb_disk": .string("Backups")])
        XCTAssertEqual(unknown.message, "Helper message")
        XCTAssertEqual(unknown.title, "Helper title")
        XCTAssertTrue(unknown.prefersCancel)
    }

    func testPendingConfirmationFallsBackToBackendTextForUnknownPresentationKey() throws {
        let event = BackendEvent(
            type: "error",
            operation: "deploy",
            code: "confirmation_required",
            message: "Backend event fallback.",
            details: .object([
                "title": .string("Backend title"),
                "message": .string("Backend message?"),
                "action_title": .string("Backend action"),
                "confirmation_id": .string("abc123"),
                "presentation_id": .string("deploy.future")
            ])
        )

        let confirmation = try XCTUnwrap(PendingConfirmation(confirmationEvent: event, originalParams: [:]))

        XCTAssertEqual(confirmation.title, "Backend title")
        XCTAssertEqual(confirmation.message, "Backend message?")
        XCTAssertEqual(confirmation.actionTitle, "Backend action")
    }

    func testMaintenanceRunParamsDoNotCarryFrontendConsentFlags() {
        let fsck = OperationParams.Fsck.run(dryRun: false, volume: "Data", noReboot: true, noWait: true, mountWait: 18)

        XCTAssertNil(fsck["confirm_fsck"])
        XCTAssertEqual(fsck["dry_run"], .bool(false))
        XCTAssertEqual(fsck["no_reboot"], .bool(true))
        XCTAssertEqual(fsck["mount_wait"], .number(18))
        XCTAssertEqual(fsck["no_wait"], .bool(true))
        XCTAssertEqual(fsck["volume"], .string("Data"))
    }
}
