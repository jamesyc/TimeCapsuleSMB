from __future__ import annotations

import sys

from dataclasses import dataclass, replace

from timecapsulesmb.checks.network import CLI_TERMINAL_APP_BLOCKED
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.held_up import DISK_CHECK_STALL_WAIT
from timecapsulesmb.device.storage import DISK_WRITE_TEST_UNRESPONSIVE_MESSAGE
from timecapsulesmb.device.wipe import SEAGATE_FAILED_GUIDE_URL, SEAGATE_FAILED_REPORTS_URL
from timecapsulesmb.transport.errors import (
    CANNOT_START_PROGRAMS_MESSAGE,
    LOCAL_NETWORK_FILTERED_MESSAGE,
    SSH_TIMEOUT_SLOW_DEVICE_MESSAGE,
    ssh_timeout_slow_device_message,
)
from timecapsulesmb.services.runtime import WIFI_LINK_SLOW_MESSAGE


@dataclass(frozen=True)
class RecoveryInfo:
    title: str
    message: str
    actions: tuple[str, ...]
    retryable: bool
    suggested_operation: str | None = None
    action_ids: tuple[str, ...] = ()
    docs_anchor: str | None = None
    localization_key: str | None = None
    localization_values: dict[str, str] | None = None
    # Steps only the CLI has, after the app's own (cli_steps); never sent to
    # the app.
    cli_extra: tuple[str, ...] = ()
    # The card for macOS's Local Network block, or for a refusal it is the
    # likeliest cause of: the app puts what it sees about its own copies and
    # version first.
    local_network_block: bool = False

    def to_jsonable(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "title": self.title,
            "message": self.message,
            "actions": list(self.actions),
            "action_ids": list(self.action_ids),
            "retryable": self.retryable,
            "suggested_operation": self.suggested_operation,
        }
        if self.docs_anchor:
            payload["docs_anchor"] = self.docs_anchor
        if self.localization_key:
            payload["localization_key"] = self.localization_key
        if self.localization_values:
            payload["localization_values"] = dict(self.localization_values)
        # Whether macOS blocks the app, which decides what the app adds about
        # itself (LocalNetworkAppFacts): "proven" on a card for this Mac
        # refusing the connection, and possible on one whose step asks whether
        # AirPort Utility sees the device.
        if self.local_network_block:
            payload["local_network_block"] = "proven"
        elif _BLOCKED_IF_AIRPORT_UTILITY_SEES_IT in self.actions:
            payload["local_network_block"] = "possible"
        return payload


# A failing disk's way out: the data first, then a new disk.
_DISK_FAILING_STEPS = (
    "Copy off the files you need. If file sharing is off, take the disk out and connect it to a Mac "
    "with a SATA-to-USB adapter.",
    "Replace the disk.",
    "Erase the new disk in AirPort Utility, then run “Install / Update Samba”. Time Machine starts a new, "
    "full backup on it.",
)
# A process stuck on the disk: a restart clears a passing stall; one that
# comes back may be a failing disk, whose way out follows. A wait is not
# proof of one (a diskd and ACPd race, F19, looked the same), so only "may".
_DISK_NOT_RESPONDING_STEPS = (
    "Unplug the device, wait 10 seconds and plug it back in.",
    "Wait 2 minutes for the device to start up, then try again.",
    "If the disk stops responding again, it may be failing: copy off the files you need. Connect a USB "
    "disk to a Mac; if file sharing is off, take an internal disk out and connect it to a Mac with a "
    "SATA-to-USB adapter.",
    *_DISK_FAILING_STEPS[1:],
)

# AirPort Utility has its own Local Network access, so it can see a device that
# macOS keeps TimeCapsuleSMB from reaching: a check the user can run and the helper cannot.
_BLOCKED_IF_AIRPORT_UTILITY_SEES_IT = (
    "If AirPort Utility can see the device but TimeCapsuleSMB cannot, macOS is blocking TimeCapsuleSMB: open "
    "“System Settings” > “Privacy & Security” > “Local Network”, then turn TimeCapsuleSMB off and on."
)

# The app and its helper from different releases send requests the other does not know.
_MISMATCH_TITLE = "TimeCapsuleSMB components do not match"
_MISMATCH_MESSAGE = "Parts of this TimeCapsuleSMB installation are from different versions."
_MISMATCH_STEPS = (
    "Update or reinstall TimeCapsuleSMB.",
    "If “Helper path” is set in “Settings”, clear it.",
)

# Unplugging ends a restart that stopped partway (services.reboot); only a
# computer on the device's network can tell that the device went silent.
_UNPLUG_STEP = "Unplug the device, wait 10 seconds and plug it back in."
# After a wipe that was cut off: the device goes on with what it was asked for,
# and a restart meanwhile would leave a broken volume.
_WAIT_FOR_FORMAT_STEP = "If the device is still formatting the disk, wait until it finishes."
# Inside the install window, where Samba is stopped until an install finishes.
_INSTALL_AGAIN_STEPS = (
    "Wait a minute, then run “Install / Update Samba” again.",
    "If it fails the same way, restart the device, then run “Install / Update Samba” again.",
)
# A Time Capsule whose internal disk is not listed: its kernel looks for the
# disk only while it starts, so a power cycle comes before opening the device.
_POWER_CYCLE_THEN_INSTALL_STEPS = (
    _UNPLUG_STEP,
    "Wait 2 minutes for the device to start up, then run “Install / Update Samba”.",
    "If the disk is still not detected, check that it is connected and seated.",
)
_ERASE_USB_DISK_ON_A_MAC_STEPS = (
    "If the USB disk holds nothing you need, erase it on a Mac in Disk Utility as “Mac OS Extended (Journaled)”. "
    "This deletes everything on it.",
    "Connect it to the device, then run “Install / Update Samba”.",
)
_UNPLUG_IF_ON_NETWORK_STEP = (
    "If this Mac is on the device's network, unplug the device, wait 10 seconds and plug it back in."
)
_LOCAL_NETWORK_STEPS = (
    "Open “System Settings” > “Privacy & Security” > “Local Network”.",
    "Enable TimeCapsuleSMB in “Local Network”.",
    "Quit and reopen TimeCapsuleSMB, then try again.",
    # macOS can block a copy of the app that "Local Network" shows as allowed,
    # as when several copies of the app are on the Mac.
    "If TimeCapsuleSMB is already on, turn it off and on again. If that doesn't help, "
    "delete other copies of TimeCapsuleSMB and restart the Mac.",
)
_VPN_OR_FIREWALL_STEP = "Turn off any VPN or firewall that filters local network traffic, then try again."
_RECONNECT_STEP = "Connect this Mac to the device's network again, by Wi-Fi or one of its LAN ports."
_SAME_NETWORK_STEP = "Make sure you are connected to the same network or Wi-Fi as the device."
_START_UP_THEN_RETRY_STEP = "Wait 2 minutes for the device to start up, then try again."
_START_UP_THEN_CHECKUP_STEP = "Wait 2 minutes for the device to start up, then run “Checkup”."
_RESETS_ITSELF_STEP = "If your device resets itself, see https://github.com/jamesyc/TimeCapsuleSMB/issues/177."
_RESTART_STUCK_TITLE = "The device has not come back"
_RESTART_STUCK_NEW_ADDRESS = "If the network blocks Bonjour, it may instead be back at a new address."
# The restart wait follows a device that moved only through Bonjour
# (services.locate), so a device back at a new DHCP address on a network that
# drops multicast looks stuck. AirPort Utility finds devices through Bonjour
# too, so the router's own list is where to look.
_NEW_ADDRESS_STEP = (
    "If your network blocks Bonjour, the device may have come back at a new address: look for it in your router's "
    "list of connected devices."
)
# The app saves the router toward the device after each operation that reaches
# it, so a new router looks like another network until then, while the device
# answers nothing. The CLI's own step runs configure again.
_NEW_ROUTER_STEP = (
    "If you replaced the router on the device's network, make sure the device is plugged in and its status light "
    "is on, then try again."
)
# After a restart on NetBSD 4, whose boot hook may be missing.
_NETBSD4_ACTIVATE_STEP = "On NetBSD 4 devices, run “Activate” if the checkup says Samba is not running."
# services.reboot.reboot_device: two ACP reads just before the request did
# not answer, so nothing was requested. SSH answered moments before, so a
# slow link and a busy or deaf ACPd are both possible.
_RESTART_STEP = "Try restarting the device in AirPort Utility."
_RESTART_OR_UNPLUG_STEP = "Try restarting the device in AirPort Utility, or unplug it for 10 seconds and plug it back in."
# flash_boot's note on a damaged primary ends with this sentence, followed by
# _REINSTALL_STEP's instructions.
_PRIMARY_STILL_DAMAGED_STEP = (
    "If the primary bank still fails its checksum after the restart, install the firmware again with AirPort Utility."
)
# AirPort Utility offers to update only to a newer build, and patch writes
# Apple's newest, so installing the firmware again goes through its Option-click
# menu of versions.
_REINSTALL_STEP = (
    "To install the firmware again, select the device in AirPort Utility, hold Option and click its version number, "
    "then choose the newest version."
)
_REBOOT_NOT_REQUESTED_CAUSE = (
    "TimeCapsuleSMB got no answer from AirPort ACP on the device just before the restart, so it did not ask the device "
    "to restart. The connection may be slow or blocked on this Mac, or Apple's AirPort service may be busy or no longer "
    "answer the network (a bug in Apple's firmware)."
)
_REBOOT_NOT_REQUESTED = RecoveryInfo(
    "The restart was not requested",
    f"{_REBOOT_NOT_REQUESTED_CAUSE} The work before the restart is finished; file sharing may stay off until the "
    "device restarts.",
    (
        _RESTART_OR_UNPLUG_STEP,
        "Then run “Checkup”.",
    ),
    retryable=True,
    suggested_operation="doctor",
    action_ids=("run_checkup",),
)


_DEFAULTS: dict[str, RecoveryInfo] = {
    ErrorCode.INVALID_REQUEST: RecoveryInfo(
        _MISMATCH_TITLE,
        _MISMATCH_MESSAGE,
        _MISMATCH_STEPS,
        retryable=True,
    ),
    ErrorCode.UNKNOWN_PARAM: RecoveryInfo(
        _MISMATCH_TITLE,
        _MISMATCH_MESSAGE,
        _MISMATCH_STEPS,
        # Resending the same request fails the same way.
        retryable=False,
    ),
    ErrorCode.UNKNOWN_OPERATION: RecoveryInfo(
        _MISMATCH_TITLE,
        _MISMATCH_MESSAGE,
        _MISMATCH_STEPS,
        retryable=False,
    ),
    ErrorCode.VALIDATION_FAILED: RecoveryInfo(
        "Request validation failed",
        "One or more operation parameters were missing or invalid.",
        ("Review the highlighted fields.", "Retry with valid values."),
        retryable=True,
    ),
    # Adding a device, or changing its address in the device editor, took
    # text that is no IP address or hostname as the device's name
    # (services.configure_target). No single AirPort has that name; finding
    # none at all may also be another network or a Local Network block, which
    # a search by name does not see:
    ErrorCode.DEVICE_NAME_NOT_FOUND: RecoveryInfo(
        "Device not found by name",
        "What you entered is not an IP address or a hostname this Mac can find, so TimeCapsuleSMB searched for an "
        "AirPort with that name. No AirPort on this network has that name, or more than one does.",
        (
            "Check that the name matches the one AirPort Utility shows, spaces and punctuation included.",
            "Confirm you are on the same network as the device.",
            "Or enter the device's IP address, which AirPort Utility shows when you click the device.",
            # Last, as on every card: the app's Local Network steps follow it.
            _BLOCKED_IF_AIRPORT_UTILITY_SEES_IT,
        ),
        retryable=True,
    ),
    # or the search did not finish: Bonjour reported an error, or the AirPort
    # with the name gave no address in time (a Local Network denial has its
    # own card).
    ErrorCode.DEVICE_NAME_SEARCH_FAILED: RecoveryInfo(
        "Search by name did not finish",
        "What you entered is not an IP address or a hostname this Mac can find, so TimeCapsuleSMB searched for an "
        "AirPort with that name. The search did not finish: Bonjour reported an error, or the AirPort did not give "
        "its address in time.",
        (
            "Confirm you are on the same network as the device.",
            "Or enter the device's IP address, which AirPort Utility shows when you click the device.",
        ),
        retryable=True,
    ),
    # The device chosen in discovery, or named, advertised only addresses it
    # gave itself, and none answered (services.configure_target).
    ErrorCode.DEVICE_LINK_LOCAL_ONLY: RecoveryInfo(
        "Device has no address from your network",
        "The device advertised only link-local addresses, which a device gives itself when no router gives it an "
        "address, and none of them answered from this Mac.",
        (
            "Connect the device to your network so your router gives it an IP address, then try again.",
            "Confirm you are on the same network as the device.",
        ),
        retryable=True,
    ),
    ErrorCode.DEVICE_IDENTITY_MISMATCH: RecoveryInfo(
        "Device identity could not be confirmed",
        "The device at this address did not identify itself as the saved device.",
        ("Refresh discovery and reconnect the saved device.",),
        retryable=True,
        suggested_operation="configure",
    ),
    ErrorCode.CONFIG_ERROR: RecoveryInfo(
        "Configuration error",
        "The current .env configuration could not be read or used.",
        ("Open the configuration step.", "Verify host, password, and SSH options."),
        retryable=True,
        suggested_operation="configure",
        action_ids=("replace_password",),
    ),
    ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED: RecoveryInfo(
        "Local Network access blocked",
        "macOS is blocking TimeCapsuleSMB from accessing devices on your local network.",
        _LOCAL_NETWORK_STEPS,
        # No suggested operation: Add Device, SSH Access and every command that
        # reaches the device show this card, and each retries its own operation.
        retryable=True,
        local_network_block=True,
        action_ids=("open_system_settings", "retry"),
    ),
    # This Mac refused the connections before looking for the device
    # (checks.connection), which Local Network access, a firewall and a VPN
    # all look like: the setting first, as it is the most common.
    ErrorCode.ACP_NO_ROUTE: RecoveryInfo(
        "This Mac refused the connection",
        "This Mac did not let TimeCapsuleSMB connect to the device. macOS may be blocking TimeCapsuleSMB from your "
        "local network, or a VPN, firewall or security app may be filtering its traffic.",
        (*_LOCAL_NETWORK_STEPS, _VPN_OR_FIREWALL_STEP),
        retryable=True,
        local_network_block=True,
        action_ids=("open_system_settings", "retry"),
    ),
    # The helper's own message names the address and this Mac's networks.
    # The device's address is on none of this Mac's networks, or it is on
    # another network with the same addresses, which only its router told
    # apart (checks.connection).
    ErrorCode.DEVICE_OFF_NETWORK: RecoveryInfo(
        "Device not on this Mac's network",
        "This Mac isn't on the device's network: the device's address isn't on it, or it is another network with "
        "the same addresses. Connect this Mac to the device's network by Wi-Fi or one of its LAN ports, then try "
        "again.",
        (_NEW_ROUTER_STEP,),
        retryable=True,
        cli_extra=(
            "Check the address, or connect this computer to the device's network by Wi-Fi or one of its LAN ports, "
            "then try again.",
            "If the device's network has a new router, run `tcapsule configure` again.",
        ),
    ),
    # Nothing was asked of the device (checks.connection's OFFLINE).
    ErrorCode.CLIENT_OFFLINE: RecoveryInfo(
        "This Mac has no network connection",
        "TimeCapsuleSMB cannot reach the device while this Mac is offline.",
        ("Connect this Mac to the device's network by Wi-Fi or one of its LAN ports, then try again.",),
        retryable=True,
    ),
    # No step: the filtering app may be a VPN the user cannot turn off.
    ErrorCode.LOCAL_NETWORK_FILTERED: RecoveryInfo(
        "Connection blocked on this Mac",
        LOCAL_NETWORK_FILTERED_MESSAGE,
        (),
        retryable=True,
    ),
    ErrorCode.AUTH_FAILED: RecoveryInfo(
        "Authentication failed",
        "The device rejected the supplied password or SSH credentials.",
        ("Re-enter the AirPort admin password.", "Verify that SSH is enabled on the device."),
        retryable=True,
        suggested_operation="configure",
        action_ids=("replace_password",),
    ),
    # SSH rejects the password the device's AirPort service accepts
    # (services.runtime.ssh_password_error): re-entering it would not help.
    # The device writes the SSH password at boot from the AirPort password,
    # which ACP accepts, so an ordinary restart applies it. That is the likely
    # cause, not an observed one: the card says "may".
    ErrorCode.SSH_PASSWORD_NOT_APPLIED: RecoveryInfo(
        "The device may not have applied its password",
        "SSH on the device rejects the AirPort admin password that its AirPort service accepts. The device may not "
        "have applied its current settings.",
        (_RESTART_OR_UNPLUG_STEP, _START_UP_THEN_RETRY_STEP),
        retryable=True,
    ),
    # Shared by causes that are not an unsupported model, such as flash or Activate
    # on NetBSD 6, so it must not tell the user to forget a working device.
    ErrorCode.UNSUPPORTED_DEVICE: RecoveryInfo(
        "Unsupported device",
        "This operation is not supported on the detected AirPort model or OS.",
        (
            "Check the detected model and OS.",
            "TimeCapsuleSMB supports AirPort Time Capsule and AirPort Extreme. AirPort Express is not supported.",
        ),
        retryable=False,
    ),
    ErrorCode.SSH_COMPATIBILITY_FAILED: RecoveryInfo(
        "SSH connection could not be set up",
        "This Mac's SSH program and the device could not agree on how to secure the connection.",
        (
            "Update TimeCapsuleSMB, then try again.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    # The SSH probe's other outcomes (services.runtime.probe_failure_error).
    # None of them says anything about the model, so none may suggest it is
    # unsupported or that the device should be forgotten.
    ErrorCode.SSH_DISABLED: RecoveryInfo(
        "SSH is turned off",
        "The device answers AirPort ACP, but its SSH port is closed. SSH turns off after a reset, "
        "or when it is disabled in “SSH Access”.",
        ("Open “SSH Access” and choose “Enable SSH”, then try again.",),
        retryable=True,
        action_ids=("open_ssh_access",),
    ),
    # SSH answered neither this program nor ssh, while ACP answers
    # (checks.connection): off, or on and slow or stuck. Never "turn SSH on"
    # alone, as it may be on.
    ErrorCode.SSH_NOT_ANSWERING: RecoveryInfo(
        "SSH did not answer",
        "The device answers AirPort ACP, but SSH did not answer. SSH may be turned off, or the device or the "
        "connection may be slow.",
        ("Wait 2 minutes, then try again.", _RESTART_OR_UNPLUG_STEP),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # Nothing showed the device is up (services.runtime.probe_failure_error):
    # a device that is off or gone, or a block nothing could prove.
    ErrorCode.DEVICE_UNREACHABLE: RecoveryInfo(
        "Device not reachable",
        "Neither SSH nor AirPort ACP answered at the device's saved address.",
        (
            "Make sure the device is turned on and connected to the same network or Wi-Fi as this Mac.",
            "If the device is restarting, wait a few minutes, then try again.",
            _UNPLUG_IF_ON_NETWORK_STEP,
            _BLOCKED_IF_AIRPORT_UTILITY_SEES_IT,
        ),
        retryable=True,
        # Not `doctor`, which needs a saved device: configure may have none yet.
        cli_extra=("Run `tcapsule discover` to see which AirPorts answer on this network.",),
    ),
    # What was seen says nothing of the device (checks.connection's UNSETTLED
    # and SLEPT).
    ErrorCode.CHECK_INTERRUPTED: RecoveryInfo(
        "The check was interrupted",
        "This Mac went to sleep, or its network changed, while the device was being checked.",
        ("Try again.",),
        retryable=True,
    ),
    # Nothing answers at the device's address while this Mac is on the network
    # it last reached the device on, by its router (checks.connection):
    # off, unplugged, or stopped partway through a restart.
    # A device that moved to another address, where Bonjour does not show it
    # or no MAC is saved to find it by, looks the same: Checkup lists the
    # AirPorts this Mac sees.
    ErrorCode.DEVICE_SILENT: RecoveryInfo(
        "Device not answering",
        "Nothing answers at the device's address, and this Mac is on the same network as when it last reached the "
        "device. The device may be off or unplugged, it may have stopped partway through a restart, or it may have "
        "a new address.",
        (
            "Make sure the device is plugged in and its status light is on.",
            _UNPLUG_STEP,
            _START_UP_THEN_RETRY_STEP,
            "Run “Checkup” for details.",
            # A device that reset itself to factory settings sits in router mode
            # on its own network: its old address is silent, and unplugging
            # does not bring it back.
            _RESETS_ITSELF_STEP,
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # The saved address is a link-local one on an interface this Mac no longer
    # has (checks.connection): its connects get no route.
    ErrorCode.LINK_LOCAL_INTERFACE_GONE: RecoveryInfo(
        "The saved address no longer works",
        (
            "The device's saved address is a link-local IPv6 address on a network connection this Mac no longer "
            "has, such as a USB Ethernet adapter that was unplugged."
        ),
        (
            "Reconnect the adapter or cable this Mac used to reach the device, then try again.",
            "Refresh discovery and reconnect the saved device.",
        ),
        retryable=True,
        # The same way out as a device whose identity could not be confirmed.
        suggested_operation="configure",
    ),
    ErrorCode.SSH_CLIENT_FAILED: RecoveryInfo(
        "SSH on this Mac failed",
        "The SSH program on this Mac could not finish.",
        (
            "Try again.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
    ),
    ErrorCode.SSH_TRANSPORT_FAILED: RecoveryInfo(
        "SSH connection dropped",
        "The device accepted the SSH connection, then closed it before login. "
        "This can happen while the device is starting up or busy.",
        ("Wait a minute, then try again.", "If this keeps happening, restart the device."),
        retryable=True,
    ),
    ErrorCode.DEVICE_PROBE_FAILED: RecoveryInfo(
        "Device check failed",
        "TimeCapsuleSMB logged in over SSH but could not read the device's system information.",
        ("Try again.", "Run “Checkup” for details."),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # Configure and set-ssh: ACP took the request but SSH did not open within
    # services.reboot.REBOOT_UP_TIMEOUT_SECONDS, counted again from an unplug
    # request, so the message names no length. A restart that takes that long
    # has stopped partway, and only unplugging the device ends it, so waiting
    # longer does not help.
    ErrorCode.SSH_ENABLE_TIMEOUT: RecoveryInfo(
        "The device has not come back",
        (
            "Turning on SSH restarts the device, and it did not come back with SSH open before the wait ended. Some "
            "devices stop partway through a restart and stay off the network, Wi-Fi included, until they are "
            "unplugged."
        ),
        (
            _SAME_NETWORK_STEP,
            _UNPLUG_IF_ON_NETWORK_STEP,
            _START_UP_THEN_RETRY_STEP,
        ),
        retryable=True,
    ),
    # Configure and set-ssh: the restart that turns SSH on finished (ACP
    # answered on a new boot), but SSH stayed closed for
    # services.reboot.REBOOT_SSH_TIMEOUT_SECONDS (4 minutes): the device is on
    # the network, and the setting may not have taken. Enabling it again sets
    # it again.
    ErrorCode.SSH_CLOSED_AFTER_RESTART: RecoveryInfo(
        "SSH did not turn on",
        (
            "Turning on SSH restarted the device, and it came back, but SSH stayed off for 4 minutes after that. "
            "The device may not have kept the setting."
        ),
        (
            "Try again.",
            "If SSH still does not turn on, unplug the device, wait 10 seconds and plug it back in, then try again "
            "after 2 minutes.",
        ),
        retryable=True,
    ),
    # Configure: SSH opened after the restart that turns it on, and then no
    # check of the device got through (services.configure). SSH is on, so
    # nothing restarts the device again, and nothing is saved yet to run a
    # Checkup on.
    ErrorCode.SSH_ENABLED_NOT_CHECKED: RecoveryInfo(
        "SSH is on, but the device was not checked",
        "The device restarted and SSH turned on, but the device did not answer in time to be checked. It may still be "
        "starting up. Trying again does not restart it again.",
        (_SAME_NETWORK_STEP, _START_UP_THEN_RETRY_STEP),
        retryable=True,
        suggested_operation="configure",
    ),
    ErrorCode.REBOOT_NOT_REQUESTED: _REBOOT_NOT_REQUESTED,
    # services.reboot.reboot_device: every reboot that does not finish.
    ErrorCode.REBOOT_NOT_STARTED: RecoveryInfo(
        "Reboot did not start",
        "The reboot request was sent, but the device did not restart.",
        ("Power-cycle the device.", "Try again once the device is reachable."),
        retryable=True,
        suggested_operation="doctor",
    ),
    ErrorCode.REBOOT_NOT_FINISHED: RecoveryInfo(
        "Reboot did not finish",
        (
            "The device went offline or restarted, but did not come back in time. It may still be "
            "starting up, or it may have a new IP address."
        ),
        (
            _SAME_NETWORK_STEP,
            _UNPLUG_IF_ON_NETWORK_STEP,
            _START_UP_THEN_CHECKUP_STEP,
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # The device stayed silent through the restart wait while this Mac stayed
    # on its network (services.reboot): it may have stopped partway through
    # the restart, which only unplugging it ends, or be back at an address
    # Bonjour did not show.
    ErrorCode.RESTART_STUCK: RecoveryInfo(
        _RESTART_STUCK_TITLE,
        "The device went off the network when it restarted and has not come back, while this Mac stayed on that "
        "network. It may have stopped partway through the restart, and only unplugging it ends that. "
        f"{_RESTART_STUCK_NEW_ADDRESS}",
        # A device reset to factory settings comes back in router mode on its
        # own network and looks the same from here.
        (_UNPLUG_STEP, _START_UP_THEN_CHECKUP_STEP, _NEW_ADDRESS_STEP, _RESETS_ITSELF_STEP),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # This Mac joined another network while the device restarted and never
    # came back (services.reboot): whether the device came back is unknown,
    # and a Checkup tells without restarting it again.
    ErrorCode.CLIENT_LEFT_NETWORK: RecoveryInfo(
        "This Mac left the device's network",
        (
            "While the device restarted, this Mac moved to another network and did not come back, so "
            "TimeCapsuleSMB could not see whether the device restarted."
        ),
        (
            _RECONNECT_STEP,
            "Then run “Checkup” to see whether the device came back.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # The new boot was seen, and then this Mac was off its network, so whether
    # SSH or file sharing came back is not known (services.reboot,
    # services.runtime.left_network_error).
    ErrorCode.RESTART_NOT_CHECKED: RecoveryInfo(
        "The result of the restart was not checked",
        "The device restarted, but this Mac left its network before TimeCapsuleSMB could check the result.",
        (_RECONNECT_STEP, "Then run “Checkup”."),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # ACPd took the connection and the request that turns SSH on, and then said
    # nothing (services.acp_ssh): it may still act on it, or be stuck.
    ErrorCode.ACP_STOPPED_ANSWERING: RecoveryInfo(
        "AirPort service stopped answering",
        "The device's AirPort service stopped answering while SSH was being turned on.",
        (
            "Wait 2 minutes, then try again.",
            "If it still does not answer, unplug the device, wait 10 seconds and plug it back in.",
        ),
        retryable=True,
    ),
    # Nothing was sent, and the port opens again (services.acp_ssh).
    ErrorCode.ACP_CONNECTION_LOST: RecoveryInfo(
        "Connection lost before SSH was turned on",
        "The connection to the device's AirPort service failed just before SSH was turned on, and works again now. "
        "Nothing was changed.",
        ("Try again.",),
        retryable=True,
    ),
    # A restart TimeCapsuleSMB asked for, often by another command, was under
    # way (device.acpd.restart_verdict): commands refused before changing
    # anything (services.runtime.require_acpd_ready, services.activation).
    ErrorCode.DEVICE_RESTARTING: RecoveryInfo(
        "Device is restarting",
        "The device is restarting, so nothing was done.",
        ("Wait a few minutes for the device to start up, then try again.",),
        retryable=True,
    ),
    # A read or an upload timed out on a device whose link to its network is
    # Wi-Fi (services.runtime.wifi_link_error): such a link can crawl at a few
    # KB/s for hours. A restart comes first, as for any device that did not
    # answer: devices up for years answer slowly until one, and the device
    # joins the network afresh. Then a cable that leaves the Wi-Fi link out,
    # and last the lasting fix, which takes AirPort Utility. The timeout does
    # not prove the link was the cause, so only "can".
    ErrorCode.WIFI_LINK_SLOW: RecoveryInfo(
        "The device did not answer in time over Wi-Fi",
        WIFI_LINK_SLOW_MESSAGE,
        (
            "Restart the device, then try again: it joins the Wi-Fi network afresh, which can make the link faster.",
            "If it times out again, connect this Mac with a cable to one of the device's LAN ports, then try again.",
            "Or try again later: the link is often fast again within a few hours.",
            "For a lasting fix, connect the device to your router with an Ethernet cable, then in AirPort Utility "
            "change its wireless mode so it no longer joins another network.",
        ),
        retryable=True,
    ),
    # Apple's firmware, not ours: a stuck ACPd refused before anything changed,
    # tore itself down without restarting the device, stopped answering
    # syUT (services.runtime.require_acpd_ready, services.reboot), or left its
    # port unanswered on a device that answers on port 22 (services.acp_ssh,
    # checks.connection).
    ErrorCode.ACPD_BROKEN: RecoveryInfo(
        "Apple ACPd is broken",
        (
            "Apple's AirPort service (ACPd) on the device is stuck or no longer running. This is a bug in Apple's "
            "firmware, not TimeCapsuleSMB."
        ),
        (
            "Unplug the device, wait 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then try again.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # Neither this Mac's ACP read nor one through SSH answered
    # (device.acpd's network_silent). The SSH read is tunnelled over the same
    # link, so a slow link comes first, then a full kernel file table (which
    # leaves connections queued, as a silent ACPd does), then ACPd's listener.
    ErrorCode.ACPD_NETWORK_SILENT: RecoveryInfo(
        "No answer from Apple ACPd over the network",
        "The device did not answer an AirPort ACP read, either from this Mac or through SSH. Either the connection to "
        "the device is too slow, the device has too many files open (several Macs connected at once can cause this), "
        "or Apple's AirPort service (ACPd) no longer answers the network (a bug in Apple's firmware). File sharing may "
        "still work. Nothing was changed.",
        (
            "If the connection to the device may be slow, such as a weak Wi-Fi link, try again over Ethernet.",
            "Otherwise, try unplugging the device for 10 seconds, plugging it back in and waiting 2 minutes.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # One of Apple's own programs held ACPd's network listener through the wait
    # for it and could not be stopped (device.dhcp6_release). The cause was
    # seen, so no slow link, VPN or open files. The next try waits and stops
    # it again, which costs less than the unplug.
    ErrorCode.ACPD_RELEASE_HELD: RecoveryInfo(
        "Apple ACPd is waiting for a stuck program",
        "Apple's AirPort service is waiting for one of its own programs, which is stuck, and does not answer over the "
        "network (a bug in Apple's firmware). TimeCapsuleSMB waited 2 minutes without getting an answer. File sharing "
        "may still work. Nothing was changed.",
        (
            "Wait 2 minutes, then try again.",
            "If it happens again, try unplugging the device for 10 seconds, plugging it back in and waiting 2 minutes.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # ACPd quit: the wait for the runtime ended once ACPd was gone, Activate
    # refused before starting it (services.activation.require_acpd_for_start),
    # or a command refused before changing anything (services.runtime.
    # require_acpd_ready), where a Samba started before ACPd quit may still
    # serve. A restart brings ACPd back; NetBSD 4 then needs Activate unless
    # its boot hook starts file sharing.
    ErrorCode.ACPD_QUIT: RecoveryInfo(
        "Apple ACPd quit",
        (
            "Apple's AirPort service (ACPd) on the device quit and does not start again until the device "
            "restarts. Without it, file sharing cannot start and the device cannot be updated or restarted over "
            "the network. This is a bug in Apple's firmware, not TimeCapsuleSMB."
        ),
        (
            "Unplug the device, wait 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then run “Checkup”.",
            _NETBSD4_ACTIVATE_STEP,
        ),
        retryable=False,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # ACPd answers the device's own acp and, through SSH, the network, but
    # not this Mac: the path is blocked (services.runtime.require_acpd_ready).
    ErrorCode.ACP_UNREACHABLE: RecoveryInfo(
        "AirPort ACP not reachable",
        "This Mac cannot reach AirPort ACP (port 5009) on the device, although the device's own ACP works.",
        (
            "Connect this Mac to the device's network by Wi-Fi or one of its LAN ports.",
            _VPN_OR_FIREWALL_STEP,
        ),
        retryable=True,
    ),
    # Every service check that did not pass timed out
    # (services.runtime_verification.runtime_failure_error): the services'
    # state is unknown, beside a slow link or a device still starting.
    ErrorCode.RUNTIME_NOT_ANSWERED: RecoveryInfo(
        "Services not checked",
        "The device did not answer TimeCapsuleSMB's service checks in time, so it is not known whether file sharing "
        "started. The device may still be starting up or busy, or the connection may be slow.",
        (
            "Wait a few minutes, then run “Checkup”.",
            "If Checkup cannot reach the device either, try restarting it.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # fsck: the reboot finished, but the installed runtime did not start again
    # (services.activation.start_netbsd4_runtime_after_reboot).
    ErrorCode.RUNTIME_NOT_RESTARTED: RecoveryInfo(
        "File sharing did not restart",
        "The device restarted, but the installed TimeCapsuleSMB services did not start.",
        ("Run “Activate”.", "Run “Checkup” for details."),
        retryable=True,
        suggested_operation="activate",
        action_ids=("start_smb", "run_checkup"),
    ),
    # Activation or a deploy's check found no payload
    # (device.errors.DiskPayloadMissingError).
    ErrorCode.PAYLOAD_MISSING_FROM_DISK: RecoveryInfo(
        "Samba files are missing",
        "No mounted disk on the device holds this install's Samba files.",
        ("Run “Install / Update Samba”.",),
        retryable=False,
        suggested_operation="deploy",
    ),
    # A payload binary on the disk did not match its deployed checksum
    # (device.errors.DiskPayloadDamagedError).
    ErrorCode.PAYLOAD_DAMAGED_ON_DISK: RecoveryInfo(
        "Samba files are damaged",
        "The TimeCapsuleSMB files on the device's disk are damaged and no longer match what was installed.",
        ("Run “Install / Update Samba”.", "If the files are damaged again after reinstalling, the disk may be failing."),
        retryable=False,
        suggested_operation="deploy",
    ),
    # The payload has no rsync or rsyncd.conf; Samba serves without it
    # (device.errors.RsyncMissingError).
    ErrorCode.RSYNC_MISSING_FROM_DISK: RecoveryInfo(
        "rsync files are missing",
        "The rsync files are missing from the disk, so rsync is off. File sharing and Time Machine keep working.",
        ("Run “Install / Update Samba”.",),
        retryable=False,
        suggested_operation="deploy",
    ),
    # rsync on the disk did not match its deployed checksum; Samba serves
    # without it (device.errors.RsyncDamagedError).
    ErrorCode.RSYNC_DAMAGED_ON_DISK: RecoveryInfo(
        "rsync file is damaged",
        "The rsync file on the disk is damaged and no longer matches what was installed, so rsync is off. "
        "File sharing and Time Machine keep working.",
        ("Run “Install / Update Samba”.", "If the files are damaged again after reinstalling, the disk may be failing."),
        retryable=False,
        suggested_operation="deploy",
    ),
    # The disk could not return smbd, or only too slowly
    # (device.errors.DiskPayloadUnreadableError): the manager's own evidence
    # of a failing disk, which NetBSD 4's kernel log often keeps no line of.
    # The way out is the failing disk's.
    ErrorCode.PAYLOAD_UNREADABLE_ON_DISK: RecoveryInfo(
        "The disk cannot read the Samba files",
        "The device's disk could not read the TimeCapsuleSMB files, or only too slowly, so it is probably failing "
        "and file sharing is off. Reinstalling will not fix the disk, and AirPort Utility may still show it as OK.",
        _DISK_FAILING_STEPS,
        retryable=False,
    ),
    # The disk could not return rsync, or only too slowly; Samba serves
    # without it (device.errors.RsyncUnreadableError). The disk is failing,
    # so a reinstall would not help: the data comes first, then a new disk.
    ErrorCode.RSYNC_UNREADABLE_ON_DISK: RecoveryInfo(
        "The disk cannot read rsync",
        "The device's disk could not read the rsync file, or only too slowly, so rsync is off and the disk is "
        "probably failing. File sharing and Time Machine keep working for now.",
        (
            "Copy off the files you need.",
            "Replace the disk.",
            "Erase the new disk in AirPort Utility, then run “Install / Update Samba”. Time Machine starts a new, "
            "full backup on it.",
        ),
        retryable=False,
    ),
    # File sharing serves, but rsync did not start, with no verdict saying why
    # (device.errors.RsyncNotRunningError): a port in use, a configuration
    # rsync refuses, a crash. Checkup says which; a reinstall fixes only some.
    ErrorCode.RSYNC_NOT_RUNNING: RecoveryInfo(
        "rsync is not running",
        "File sharing and Time Machine are running, but rsync did not start.",
        ("Run “Checkup” for details.", "Run “Install / Update Samba”."),
        retryable=False,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # This boot's kernel log says the disk failed transfers it could not
    # recover from, and file sharing is off (device.disk_errors). Nothing on
    # the device fixes that: the data comes first, then a new disk.
    ErrorCode.DISK_FAILING: RecoveryInfo(
        "The disk is failing",
        (
            "The device's disk reported errors it could not recover from, so it is probably failing. File sharing "
            "and Time Machine will not work reliably on it, and reinstalling will not fix the disk. AirPort Utility "
            "may still show the disk as OK: its own check does not catch these errors."
        ),
        _DISK_FAILING_STEPS,
        retryable=False,
    ),
    # The internal disk's own SMART verdict, on a disk no install can use
    # (device.disk_state). No restart, Disk Repair or wipe: the files first.
    ErrorCode.INTERNAL_DISK_FAILING: RecoveryInfo(
        "The disk is failing",
        "The internal disk's own health check (SMART) says it is failing, and the device cannot use it.",
        _DISK_FAILING_STEPS,
        retryable=False,
    ),
    # The manager has not taken over the disks from Apple's diskd
    # (device.diskd.DiskdHandoff.verdict): still under way, or stuck on
    # something only a restart clears.
    ErrorCode.DISKD_HANDOFF_PENDING: RecoveryInfo(
        "File sharing is still starting",
        "Apple's disk service is still preparing file sharing.",
        ("Leave the device powered on and wait, then run “Checkup” again.",),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ErrorCode.DISKD_RESTART_NEEDED: RecoveryInfo(
        "The disk service needs a restart",
        "Apple's disk service is stuck, and file sharing cannot use the disks until the device restarts.",
        ("After backups and disk operations finish, restart the device, then run “Checkup” again.",),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # Apple's diskd asleep on netio for good (device.diskd.stuck_diskd): only
    # a restart ends it. Unplugging comes first: ACPd stops answering the
    # network soon after, so a restart asked for from this Mac fails, and the
    # device's own runtime needs Activate after a restart unless the boot
    # hook starts it.
    ErrorCode.DISKD_STUCK: RecoveryInfo(
        "Apple's disk service is stuck",
        "Apple's disk service is waiting for Apple's AirPort service and will not finish (a bug in Apple's "
        "firmware). File sharing cannot use the disks until the device restarts.",
        (
            "Unplug the device for 10 seconds, plug it back in and wait 2 minutes.",
            "Then run “Activate”.",
        ),
        retryable=True,
        suggested_operation="activate",
        action_ids=("start_smb", "run_checkup"),
    ),
    # A process has waited minutes for the disk (device.processes.disk_io_stalls),
    # and Apple's ACPd waits behind it: the preflight of every command that
    # restarts the device or writes it, and a MaSt read that hangs or fails
    # (device.storage.raise_if_acpd_silent).
    ErrorCode.DISK_NOT_RESPONDING: RecoveryInfo(
        "The disk is not responding",
        (
            "A disk operation on the device has waited for minutes without finishing. Apple's AirPort service "
            "waits for the disk too, so the device cannot be updated or restarted over the network."
        ),
        _DISK_NOT_RESPONDING_STEPS,
        retryable=True,
    ),
    # The stuck processes all wait for kernel memory, not on the disk
    # (device.held_up.HeldUp), at a preflight
    # (device.processes.preflight_stalls) or wherever disk_not_responding is
    # raised. Only a restart ends the wait. Whether ACPd's restart goes
    # through meanwhile is not known, so AirPort Utility's comes first, with
    # the unplug beside it; nothing says the disk is failing, so no disk steps
    # follow.
    ErrorCode.KERNEL_MEMORY_LOW: RecoveryInfo(
        "The device has run short of memory",
        (
            "A process on the device has waited for minutes for kernel memory and cannot be stopped while it "
            "waits. Until the device restarts, work on it may not finish."
        ),
        (_RESTART_OR_UNPLUG_STEP, _START_UP_THEN_RETRY_STEP),
        retryable=True,
    ),
    # sh on the device could not start a process: in the process list a
    # preflight or a failed step reads (device.held_up.HeldUp), or in the
    # command that failed (transport.errors.SshCannotForkError), so it may come
    # before anything changed or partway. Often a burst that ends by itself,
    # so waiting comes first. No disk step: such a device answers no question
    # about its disk, which then looks missing. A repair may still run in the
    # background there: nothing could look for one.
    ErrorCode.DEVICE_CANNOT_START_PROGRAMS: RecoveryInfo(
        "The device cannot start programs",
        CANNOT_START_PROGRAMS_MESSAGE,
        (
            "Wait a minute, then try again.",
            DISK_CHECK_STALL_WAIT,
            "If it happens again, try restarting the device in AirPort Utility, or unplug it for 10 seconds and "
            "plug it back in.",
            _START_UP_THEN_RETRY_STEP,
        ),
        retryable=True,
    ),
    # The stuck process is a disk checker, at the preflight of a command that
    # restarts the device or of Activate (device.held_up.HeldUp). A
    # repair on a failing disk can wait that long on one read and still finish,
    # and the unplug would stop it, so the first step gives it time.
    ErrorCode.DISK_CHECK_NOT_RESPONDING: RecoveryInfo(
        "A disk check is not responding",
        (
            "A disk check on the device, such as a disk repair, has waited for minutes on the disk without "
            "finishing. Apple's AirPort service waits for the disk too, so the device cannot be updated or restarted "
            "over the network. On a failing disk, a repair can wait that long on one read and still finish."
        ),
        (
            DISK_CHECK_STALL_WAIT,
            *_DISK_NOT_RESPONDING_STEPS,
        ),
        retryable=True,
    ),
    # A disk checker still runs at the preflight of every command that restarts
    # the device or writes it, and of Activate (services.runtime.
    # require_no_disk_check): most often a Disk Repair that went on after its
    # connection ended.
    ErrorCode.FSCK_ALREADY_RUNNING: RecoveryInfo(
        "Disk check still running",
        (
            "A disk check is still running on the device, such as a disk repair that kept running after this "
            "Mac's connection to the device ended. The disk cannot be used until it finishes, and restarting or "
            "unplugging the device now would interrupt it."
        ),
        (
            "Keep the device plugged in and wait. On a large disk the check can take an hour or more.",
            "Then try again.",
        ),
        retryable=True,
    ),
    # newfs_hfs runs on the device (services.runtime.DiskCheckRunningError):
    # AirPort Utility's erase, or a disk Apple's diskd formats by itself.
    ErrorCode.DISK_FORMAT_RUNNING: RecoveryInfo(
        "The device is formatting a disk",
        "The device is formatting a disk. Restarting or unplugging it now could leave the disk unusable.",
        ("Keep the device plugged in and wait a few minutes.", "Then try again."),
        retryable=True,
    ),
    # A Seagate internal disk running from its ROM: it cannot load its
    # firmware from the platters, so restarting does not help and its files
    # need a recovery lab (device.storage.seagate_disk_failed). The data comes
    # first, so the first step says not to erase it.
    ErrorCode.DISK_SEAGATE_FAILED: RecoveryInfo(
        "The Seagate disk has failed",
        "The internal disk reports itself as 3.86 GB. A Seagate disk does this when it cannot load its own "
        "firmware, usually because its heads or its firmware area failed. Restarting or reinstalling will not fix "
        "it, and the device cannot read its files.",
        (
            "If you need its files, do not erase the disk: a data recovery service may be able to get them back. "
            f"Other owners describe the same failure on Tom's Hardware ({SEAGATE_FAILED_REPORTS_URL}).",
            f"Replace the disk (replacement guide: {SEAGATE_FAILED_GUIDE_URL}).",
            _DISK_FAILING_STEPS[2],
        ),
        retryable=False,
    ),
    # Any other internal disk that reports a size far below its real one
    # (device.storage.disk_size_misreported), from Install or Wipe Internal
    # Disk. Erasing it would format it as that size, so no step offers an erase
    # or a wipe.
    ErrorCode.DISK_SIZE_MISREPORTED: RecoveryInfo(
        "The disk is reporting the wrong size",
        "The device reports the internal disk as much smaller than it is. A restart sometimes clears this; "
        "if it keeps happening, the disk is probably failing.",
        (
            "Restart the device, then try again after the disk spins up.",
            "If it keeps reporting the wrong size, the disk needs replacing. Its files cannot be reached while it "
            "does this; a data recovery service may be able to get them back.",
            "Run “Checkup” and copy the diagnostics if you need help.",
        ),
        retryable=True,
    ),
    # AirPort Utility's erase formatted volumes on a partition table Apple's
    # gpt could not replace, and Install, Disk Repair, Uninstall or Wipe
    # Internal Disk (USB volumes only) stopped because its restart would take
    # them and anything saved there (services.storage.require_no_in_memory_volumes).
    ErrorCode.DISK_VOLUMES_IN_MEMORY: RecoveryInfo(
        "The disk's volumes vanish at the next restart",
        "AirPort Utility's “Erase Disk” could not replace the internal disk's partition table, so its volumes exist "
        "only until the next restart. Anything saved on them since that erase, Time Machine backups included, is "
        "lost at the next restart. This restarts the device, so it stopped before changing anything.",
        (
            "Copy off anything you need from the disk first.",
            "Then use “Wipe Internal Disk”. It deletes everything on the internal disk and formats it for the "
            "device.",
            "Try again after the wipe.",
        ),
        retryable=False,
        action_ids=("wipe_disk",),
    ),
    # Wipe Internal Disk never takes a USB disk, so no button: disconnecting it
    # lets the command go on.
    ErrorCode.USB_DISK_VOLUMES_IN_MEMORY: RecoveryInfo(
        "The disk's volumes vanish at the next restart",
        "AirPort Utility's “Erase Disk” could not replace the USB disk's partition table, so its volumes exist "
        "only until the next restart. Anything saved on them since that erase, Time Machine backups included, is "
        "lost at the next restart. This restarts the device, so it stopped before changing anything.",
        (
            "Copy off anything you need from the disk first.",
            "Then disconnect the disk from the device and try again.",
            "Before connecting the disk to the device again, erase it on a Mac in Disk Utility as "
            "“Mac OS Extended (Journaled)”.",
        ),
        retryable=False,
    ),
    # Wipe Internal Disk's own codes carry no "wipe_disk" action: Wipe
    # Internal Disk's screen is the one showing them.
    # Wipe Internal Disk stopped before it changed the disk
    # (services.wipe_disk): the disk's size unreadable, the erase request not
    # accepted, or file sharing not stopped. A restart clears each.
    ErrorCode.WIPE_DISK_RESTART_NEEDED: RecoveryInfo(
        "Restart the device first",
        "The device could not start wiping the disk. Nothing on the disk was changed.",
        (
            "Restart the device.",
            "Then run “Wipe Internal Disk” again.",
            "If it still does not start, try “Erase Disk” in AirPort Utility instead.",
        ),
        retryable=True,
    ),
    # A format of this disk still running at the end of the wait: a restart
    # now would leave a broken volume.
    ErrorCode.WIPE_DISK_ERASE_RUNNING: RecoveryInfo(
        "An erase is still running",
        "The device is still erasing or formatting this disk. Restarting it now could leave the disk unusable.",
        ("Wait half an hour.", "Then restart the device, or run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    # acp gave no list of disks (storage.disks_unreadable_error): nothing is
    # known of any disk, so no step is about one.
    ErrorCode.DISKS_UNREADABLE: RecoveryInfo(
        "Could not read the list of disks",
        "Apple's AirPort service on the device did not return its list of disks, so it is not known which disks are "
        "connected.",
        ("Wait a minute, then try again.", "If this keeps happening, restart the device."),
        retryable=True,
    ),
    # prepare_wipe found no internal disk (an AirPort Extreme): retrying cannot
    # help, and a USB disk is erased on a Mac instead.
    ErrorCode.WIPE_DISK_NO_INTERNAL_DISK: RecoveryInfo(
        "This device has no internal disk",
        "Wipe Internal Disk formats a Time Capsule's internal disk, and this device has none.",
        _ERASE_USB_DISK_ON_A_MAC_STEPS,
        retryable=False,
    ),
    # A Time Capsule, or a model that could not be read, whose disk list has no
    # internal disk (services.wipe_disk.no_internal_disk_error). Its kernel
    # looks for the disk only while it starts, so a power cycle comes before
    # opening the device; the last two steps are for a disk that is really
    # gone, and for an AirPort Extreme whose model could not be read.
    ErrorCode.WIPE_DISK_NOT_DETECTED: RecoveryInfo(
        "No internal disk detected",
        "Wipe Internal Disk formats only a Time Capsule's internal disk, never a USB disk, and the device did not "
        "report any internal disk.",
        (
            _UNPLUG_STEP,
            "Wait 2 minutes for the device to start up, then run “Wipe Internal Disk” again.",
            "If the disk is still not detected, check that it is connected and seated.",
            *_ERASE_USB_DISK_ON_A_MAC_STEPS,
        ),
        retryable=True,
    ),
    # diskd is formatting a disk, or checking or mounting a volume, before the
    # wipe (services.wipe_disk.require_no_disk_jobs), or the process list did
    # not answer: diskd's jobs name no disk.
    ErrorCode.WIPE_DISK_JOB_RUNNING: RecoveryInfo(
        "The device is busy with a disk",
        "The device is formatting a disk, or checking or mounting a volume. Wiping a disk now could interrupt it.",
        ("Wait until it finishes.", "Then run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    # Another disk carries Apple's partition names, or its tables could not
    # be read (services.wipe_disk.disks_with_apple_labels): the device's erase
    # could format that disk instead of the internal one.
    ErrorCode.WIPE_DISK_OTHER_DISK: RecoveryInfo(
        "Disconnect the other disk first",
        "Another connected disk has partitions named like an internal disk's, or could not be read. While it is "
        "connected, the device's erase can format that disk instead of the internal one.",
        (
            "Disconnect every USB disk from the device.",
            "Then run “Wipe Internal Disk” again.",
            "Connect the USB disks again after the wipe.",
        ),
        retryable=True,
    ),
    # diskd said it is already erasing this disk: a secure erase started in
    # AirPort Utility runs for hours, and a restart would cut it short.
    ErrorCode.WIPE_DISK_BUSY: RecoveryInfo(
        "Another erase is running",
        "The device is already erasing this disk, perhaps with a secure erase started in AirPort Utility, which can "
        "take hours. Restarting the device now could leave the disk unusable.",
        ("Wait until that erase finishes.", "Then run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    # MaSt no longer lists the internal disk under the confirmed uuid, or
    # drvctl's size differs right before the zeroing (services.wipe_disk).
    # Nothing was written; in the second case file sharing is already off,
    # and the restart turns it back on.
    ErrorCode.WIPE_DISK_CHANGED: RecoveryInfo(
        "The disk no longer matches",
        "The device stopped reporting the internal disk the way it did when you confirmed the wipe, so nothing was "
        "wiped.",
        ("Restart the device.", "Then run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    # Past the wipe: the device did not format the disk, or the new volume was
    # gone after the restart. The disk's old files are gone either way.
    # The zeroing never reported its end: the disk may be failing, but a
    # timeout is not proof, so the wipe is run again before the disk is
    # replaced. Its partition table may already be cleared.
    ErrorCode.WIPE_DISK_NO_RESPONSE: RecoveryInfo(
        "The wipe did not finish",
        "The disk did not finish being wiped in time, so it may be failing. Its partition table may already be "
        "cleared, so its volumes may not show up anywhere. File sharing stays off until the device restarts.",
        (
            "Restart the device.",
            "Then run “Wipe Internal Disk” again.",
            "If the wipe stops again, the disk may be failing: replace it.",
        ),
        retryable=True,
    ),
    # The connection dropped mid-wipe: nothing is known of the disk, but its
    # partition table may already be cleared.
    ErrorCode.WIPE_DISK_CONNECTION_LOST: RecoveryInfo(
        "Connection lost during the wipe",
        "The connection to the device was lost while the disk was being wiped. Its partition table may already be "
        "cleared, so its volumes may not show up anywhere. File sharing may stay off until the device restarts.",
        ("Restart the device.", "Then run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    # After the restart MaSt never answered: the new volume is unconfirmed,
    # not gone (services.wipe_disk._check_persisted).
    ErrorCode.WIPE_DISK_UNCONFIRMED: RecoveryInfo(
        "The new volume was not confirmed",
        "The device restarted after the wipe but did not list its disks in time, so it is not known whether the new "
        "volume is there. The device may still be starting up, its AirPort service may be slow to answer, or the "
        "connection may have stalled.",
        (
            "Wait a few minutes, then run “Checkup” to see whether the disk shows up.",
            "If it does not show up, unplug the device, wait 10 seconds and plug it back in, then run “Checkup” again.",
            "Run “Wipe Internal Disk” again only if the disk shows up without its new volume.",
        ),
        # Retry would wipe a disk that may be fine a second time.
        retryable=False,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # After the restart MaSt answered, without the internal disk: it was
    # formatted, and another start may bring it back. Retry would wipe it a
    # second time, so the button is Install, which looks for the disk itself.
    ErrorCode.WIPE_DISK_MISSING_AFTER_RESTART: RecoveryInfo(
        "The disk was not detected after the restart",
        "The disk was wiped and formatted, but the device did not detect its internal disk when it restarted. The disk "
        "does not need another wipe.",
        _POWER_CYCLE_THEN_INSTALL_STEPS,
        retryable=False,
        suggested_operation="deploy",
    ),
    # The kernel's disk list did not come back, so other disks could not be
    # checked; nothing was changed (services.wipe_disk.disks_with_apple_labels).
    ErrorCode.WIPE_DISK_CHECK_UNANSWERED: RecoveryInfo(
        "Could not check for other disks",
        "The device did not list its disks in time, so TimeCapsuleSMB could not check whether another disk is "
        "connected. Nothing on the disk was changed. The device or the connection may be slow.",
        (
            "Try again in a few minutes.",
            "If it keeps happening, try restarting the device, then run “Wipe Internal Disk” again.",
        ),
        retryable=True,
    ),
    ErrorCode.WIPE_DISK_ERASE_FAILED: RecoveryInfo(
        "The disk was not formatted",
        "The device did not finish formatting the disk after wiping it, or the new volume was gone after the "
        "restart. The files that were on the disk are gone.",
        ("Run “Wipe Internal Disk” again.", "If it fails again, the disk may be failing."),
        retryable=True,
    ),
    ErrorCode.SSH_STILL_ENABLED: RecoveryInfo(
        "SSH is still enabled",
        "The device restarted, but SSH was still enabled afterwards.",
        ("Disable SSH again in “SSH Access”.", "If SSH stays enabled, restart the device, then try again."),
        retryable=True,
        action_ids=("open_ssh_access",),
    ),
    # The command that turns SSH off was cut short (services.set_ssh): the
    # device may have taken it. Asking again is safe either way, and restarts
    # the device, which applies it.
    ErrorCode.SSH_DISABLE_UNCONFIRMED: RecoveryInfo(
        "Turning off SSH was not confirmed",
        "The device did not answer when it was asked to turn off SSH, so it may or may not have made the change. SSH "
        "stays on until the device restarts.",
        (_SAME_NETWORK_STEP, "Disable SSH again in “SSH Access”."),
        retryable=True,
        action_ids=("open_ssh_access",),
    ),
    ErrorCode.CONFIRMATION_REQUIRED: RecoveryInfo(
        "Confirmation required",
        "This operation changes the device and needs explicit confirmation.",
        ("Review the plan.", "Confirm the operation in the app before retrying."),
        retryable=True,
    ),
    ErrorCode.CANCELLED: RecoveryInfo(
        "Operation cancelled",
        "It stopped before it finished.",
        ("Try again when you are ready.",),
        retryable=True,
    ),
    # The device's own error shows below the guidance, so this stays general.
    ErrorCode.REMOTE_ERROR: RecoveryInfo(
        "The device reported an error",
        "A step on the device did not finish as expected.",
        (
            "Make sure the device is turned on and on the same network as this Mac, then try again.",
            "If it keeps failing, run “Checkup”.",
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ErrorCode.OPERATION_FAILED: RecoveryInfo(
        "Something went wrong",
        "TimeCapsuleSMB ran into a problem it did not expect.",
        (
            "Try again.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
    ),
    # An SSH command timed out (device.storage.volume_write_error_conn):
    # a slow link or a slow disk, so the cheaper step comes first.
    ErrorCode.DISK_WRITE_TEST_UNRESPONSIVE: RecoveryInfo(
        "The test write did not finish",
        DISK_WRITE_TEST_UNRESPONSIVE_MESSAGE,
        ("If this Mac or the device is on Wi-Fi, connect it by Ethernet, then try again.", "If it times out again, run “Disk Repair”."),
        retryable=True,
        action_ids=("disk_repair",),
    ),
}


_STUCK_DEVICE_STEPS = (
    "Unplug the device, wait 10 seconds and plug it back in.",
    "Wait 2 minutes for the device to start up, then run “Install / Update Samba” again.",
)
_MIGRATION_INTRO = (
    "During the install, Samba metadata from the earlier version moves into the files' extended attributes. "
    "What was already moved is kept."
)
# The migrator stopped itself after no progress: it was waiting on something
# on the device, maybe the disk.
_MIGRATION_DISK_MESSAGE = f"{_MIGRATION_INTRO} The migration may be waiting on the disk."
# A command around the migrator, such as saving its progress, ran out its SSH
# deadline (the migrator itself has none): a slow link or a slow disk.
_MIGRATION_TIMEOUT_MESSAGE = (
    f"{_MIGRATION_INTRO} A command sent to the device during the migration did not finish in time. A slow "
    "connection to the device can cause this, and so can a slow disk."
)
# Steps for an SSH deadline that ran out: the cheaper step first. The Ethernet
# step names Wi-Fi so it reads right for a device known to be cabled too.
_SLOW_LINK_OR_DISK_STEPS = (
    "If this Mac or the device is on Wi-Fi, connect it by Ethernet, then run “Install / Update Samba” again.",
    "If it times out again, run “Disk Repair”.",
)
_MIGRATION_DISK_STEPS = ("Run “Disk Repair”.", "Then run “Install / Update Samba” again.")
# The way out for a disk with no usable volume that holds nothing needed: on
# a Time Capsule, Wipe Internal Disk, whose button the card carries. A device
# with no internal disk (an AirPort Extreme) gets the same card with these
# steps replaced (_NO_INTERNAL_DISK_RECOVERY).
_WIPE_INTERNAL_DISK_STEPS = (
    "If it is the internal disk and it holds nothing you need, use “Wipe Internal Disk”. It deletes everything "
    "on the internal disk and formats it for the device.",
    "Run “Install / Update Samba” again after the wipe.",
)
_MIGRATION_RERUN_MESSAGE = (
    "What was already moved into the files' extended attributes is kept; the rest moves when the install runs again."
)
_UNREADABLE_FOLDER_TITLE = "A folder on the disk cannot be read"
_UNREADABLE_FOLDER_MESSAGE = (
    "The device could not list the contents of a folder the Samba metadata migration must read. "
    "Samba was stopped for the install and is not running now."
)
_REPAIR_THEN_INSTALL = "Run “Disk Repair” on the disk, then run “Install / Update Samba” again."
_DISK_FULL_TITLE = "The disk is full"
# A write the disk's volume refused or failed (deploy_disk_io_error,
# deploy_disk_refused_folder).
_DISK_WRITE_REFUSED_STEPS = (
    "Run “Install / Update Samba” again.",
    "If it fails the same way, run “Disk Repair” on the disk, then run “Install / Update Samba” again.",
)

_OPERATION_CODE_RECOVERY: dict[tuple[str, str], RecoveryInfo] = {
    # An install whose restart was never requested: NetBSD 4 without the boot
    # hook also needs Activate once the device is back.
    ("deploy", ErrorCode.REBOOT_NOT_REQUESTED): replace(
        _REBOOT_NOT_REQUESTED, actions=(*_REBOOT_NOT_REQUESTED.actions, _NETBSD4_ACTIVATE_STEP),
    ),
    ("deploy", ErrorCode.PAYLOAD_UPLOAD_TIMEOUT): RecoveryInfo(
        "Copying the installation files timed out",
        "The files did not reach the device in time. A slow connection between this Mac and the device can cause "
        "this, and so can a disk that is slow to respond.",
        _SLOW_LINK_OR_DISK_STEPS,
        retryable=True,
        action_ids=("disk_repair",),
    ),
    # The stop left a process asleep on a disk wait, or the manager after
    # its budget (processes.StopFailure.stuck): maybe the disk, maybe not
    # (F19 looked the same).
    ("deploy", ErrorCode.MANAGER_STOP_TIMEOUT): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop for the install. It may be waiting on the disk.",
        _STUCK_DEVICE_STEPS,
        retryable=True,
    ),
    ("fsck", ErrorCode.MANAGER_STOP_TIMEOUT): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop for the disk repair. It may be waiting on the disk.",
        (_STUCK_DEVICE_STEPS[0], "Wait 2 minutes for the device to start up, then run “Disk Repair” again."),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    ("activate", ErrorCode.MANAGER_STOP_TIMEOUT): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop for Activate. It may be waiting on the disk.",
        (_STUCK_DEVICE_STEPS[0], "Wait 2 minutes for the device to start up, then run “Activate” again."),
        retryable=True,
    ),
    ("wipe-disk", ErrorCode.MANAGER_STOP_TIMEOUT): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop for the wipe. It may be waiting on the disk. Nothing on the disk was changed.",
        (_STUCK_DEVICE_STEPS[0], "Wait 2 minutes for the device to start up, then run “Wipe Internal Disk” again."),
        retryable=True,
    ),
    ("uninstall", ErrorCode.MANAGER_STOP_TIMEOUT): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop for the uninstall. It may be waiting on the disk.",
        (_STUCK_DEVICE_STEPS[0], "Wait 2 minutes for the device to start up, then run “Uninstall” again."),
        retryable=True,
    ),
    ("deploy", ErrorCode.PREVIOUS_MIGRATION_STALLED): RecoveryInfo(
        "An earlier metadata migration is stuck",
        "A Samba metadata migration left running by an earlier install stopped making progress. "
        "It may be waiting on the disk.",
        _STUCK_DEVICE_STEPS,
        retryable=True,
    ),
    ("deploy", ErrorCode.INSUFFICIENT_FLASH_SPACE): RecoveryInfo(
        "Not enough room in the device's flash storage",
        "The device's built-in flash storage has no room for the TimeCapsuleSMB startup files, "
        "even after removing the old ones.",
        (
            "Click “Copy Diagnostics” and report it at https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=False,
    ),
    # An unplug, as an ordinary restart does not clear this. Losing power may,
    # which is not known for certain, so the report comes right after it.
    ("deploy", ErrorCode.FLASH_WRITE_FAILED): RecoveryInfo(
        "Could not write to the device's flash storage",
        "The device's built-in flash storage reported an error while the startup files were written. "
        "It is not the disk, so repairing or wiping the disk will not help. "
        "Samba was stopped for the install and is not running now.",
        (
            *_STUCK_DEVICE_STEPS,
            "If it still fails, click “Copy Diagnostics” and report it at https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
    ),
    ("deploy", ErrorCode.FLASH_CAPACITY_PROBE_FAILED): RecoveryInfo(
        "Could not check the device's flash storage",
        "The device did not report how much room its built-in flash storage has, so the install stopped.",
        ("Run “Install / Update Samba” again.",),
        retryable=True,
    ),
    ("deploy", ErrorCode.XATTR_MIGRATION_TIMEOUT): RecoveryInfo(
        "A step of the metadata migration timed out",
        _MIGRATION_TIMEOUT_MESSAGE,
        _SLOW_LINK_OR_DISK_STEPS,
        retryable=True,
        action_ids=("disk_repair",),
    ),
    ("deploy", ErrorCode.XATTR_MIGRATION_STALLED): RecoveryInfo(
        "The metadata migration made no progress",
        _MIGRATION_DISK_MESSAGE,
        _MIGRATION_DISK_STEPS,
        retryable=True,
        action_ids=("disk_repair",),
    ),
    ("deploy", ErrorCode.XATTR_MIGRATION_STOPPED): RecoveryInfo(
        "The metadata migration was stopped",
        _MIGRATION_RERUN_MESSAGE,
        ("Run “Install / Update Samba” again.",),
        retryable=True,
    ),
    ("deploy", ErrorCode.XATTR_MIGRATION_CONNECTION_LOST): RecoveryInfo(
        "Connection lost during the metadata migration",
        "The migration may still be running on the device. Running the install again waits for it to finish.",
        ("Run “Install / Update Samba” again.",),
        retryable=True,
    ),
    ("deploy", ErrorCode.XATTR_MIGRATION_FAILED): RecoveryInfo(
        "The metadata migration failed",
        "Samba metadata from the earlier version could not all be moved into the files' extended attributes. "
        "What was already moved is kept.",
        (
            *_MIGRATION_DISK_STEPS,
            "If it still fails, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    # The install is done; only its restart was not seen.
    ("deploy", ErrorCode.CLIENT_LEFT_NETWORK): RecoveryInfo(
        "This Mac left the device's network",
        "The installation files were copied and the restart was requested, but this Mac moved to another network "
        "while the device restarted and did not come back, so TimeCapsuleSMB could not see the device finish.",
        (
            _RECONNECT_STEP,
            "Then run “Checkup”.",
            _NETBSD4_ACTIVATE_STEP,
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ("deploy", ErrorCode.RESTART_NOT_CHECKED): RecoveryInfo(
        "The result of the restart was not checked",
        "The installation files were copied and the device restarted, but this Mac left its network before "
        "TimeCapsuleSMB could check the result.",
        (_RECONNECT_STEP, "Then run “Checkup”.", _NETBSD4_ACTIVATE_STEP),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    # The install is done; the device did not start again (services.reboot).
    ("deploy", ErrorCode.RESTART_STUCK): RecoveryInfo(
        _RESTART_STUCK_TITLE,
        "The installation files were copied and the restart was requested, but the device went off the network and "
        "has not come back, while this Mac stayed on that network. It may have stopped partway through the "
        f"restart. {_RESTART_STUCK_NEW_ADDRESS}",
        (_UNPLUG_STEP, _START_UP_THEN_CHECKUP_STEP, _NETBSD4_ACTIVATE_STEP, _NEW_ADDRESS_STEP, _RESETS_ITSELF_STEP),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ("deploy", ErrorCode.REBOOT_NOT_FINISHED): RecoveryInfo(
        "Reboot did not finish",
        "The installation files were copied and the restart was requested, but the device did not "
        "answer over SSH again in time. It may still be starting up, or it may have come back "
        "at a different IP address.",
        (
            _SAME_NETWORK_STEP,
            _UNPLUG_IF_ON_NETWORK_STEP,
            "On NetBSD 4 devices, run “Activate” once SSH is reachable; the install did not "
            "get far enough to activate Samba after the reboot.",
            _RESETS_ITSELF_STEP,
        ),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
        # The app offers a device that answers at a new address to save it.
        cli_extra=("If the device answers at a new IP address, update TC_HOST or run `tcapsule configure` again.",),
    ),
    ("configure", ErrorCode.AUTH_FAILED): RecoveryInfo(
        "AirPort password rejected",
        "ACP or SSH authentication failed while configuring the device.",
        ("Re-enter the AirPort admin password.", "Confirm the selected device is the intended Apple device."),
        retryable=True,
        suggested_operation="configure",
        action_ids=("replace_password",),
    ),
    ("configure", ErrorCode.UNSUPPORTED_DEVICE): RecoveryInfo(
        "Unsupported device",
        "This AirPort model cannot run TimeCapsuleSMB.",
        (
            "TimeCapsuleSMB supports AirPort Time Capsule and AirPort Extreme. AirPort Express is not supported.",
            "Add your Time Capsule or AirPort Extreme instead.",
        ),
        retryable=False,
    ),
    # The device answered SSH but its ACPd quit, so its AirPort identity
    # cannot be read: after the restart, adding it again works.
    ("configure", ErrorCode.ACPD_QUIT): RecoveryInfo(
        "Apple ACPd quit",
        (
            "Apple's AirPort service (ACPd) on the device quit, so the device cannot be identified until it "
            "restarts. This is a bug in Apple's firmware, not TimeCapsuleSMB."
        ),
        (
            "Unplug the device, wait 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then try again.",
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    # Add Device's address comes from discovery or is typed: nothing is saved yet.
    ("configure", ErrorCode.LINK_LOCAL_INTERFACE_GONE): RecoveryInfo(
        "This address no longer works",
        (
            "The device's address is a link-local IPv6 address on a network connection this Mac no longer has, "
            "such as a USB Ethernet adapter that was unplugged."
        ),
        (
            "Reconnect the adapter or cable this Mac used to reach the device, then try again.",
            "Refresh discovery and choose the device again.",
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    # Add Device logged in but could not read the device: it has no saved
    # device for a Checkup, so try again, then restart the device.
    ("configure", ErrorCode.DEVICE_PROBE_FAILED): RecoveryInfo(
        "Device check failed",
        "TimeCapsuleSMB logged in over SSH but could not read the device's system information.",
        (
            "Try again.",
            _RESTART_OR_UNPLUG_STEP,
            _START_UP_THEN_RETRY_STEP,
        ),
        retryable=True,
    ),
    ("configure", ErrorCode.RESTART_STUCK): RecoveryInfo(
        _RESTART_STUCK_TITLE,
        "Turning on SSH restarts the device. It went off the network and has not come back, while this Mac stayed "
        f"on that network: it may have stopped partway through the restart. {_RESTART_STUCK_NEW_ADDRESS}",
        (_UNPLUG_STEP, _START_UP_THEN_RETRY_STEP, _NEW_ADDRESS_STEP, _RESETS_ITSELF_STEP),
        retryable=True,
    ),
    # Nothing answers at an address being added while this Mac is on the
    # device's network (acp_ssh._probe_acp_port, checks.connection:
    # the device is this Mac's router, or the router an earlier Add Device
    # saved). Nothing is saved yet to run a Checkup on, and the address may
    # be a wrong or old one.
    ("configure", ErrorCode.DEVICE_SILENT): RecoveryInfo(
        "Device not answering",
        "Nothing answers at this address, and this Mac is on the device's network. The device may be off or "
        "unplugged, it may have stopped partway through a restart, or this may not be its current address.",
        (
            "Use discovery or enter the current LAN IP address.",
            "Make sure the device is plugged in and its status light is on.",
            _UNPLUG_STEP,
            _START_UP_THEN_RETRY_STEP,
            _RESETS_ITSELF_STEP,
        ),
        retryable=True,
    ),
    # Add Device has no saved device to run a Checkup on. Adding it again
    # restarts it only when SSH is still off.
    ("configure", ErrorCode.CLIENT_LEFT_NETWORK): RecoveryInfo(
        "This Mac left the device's network",
        (
            "Turning on SSH restarts the device. While it restarted, this Mac moved to another network and did not "
            "come back, so TimeCapsuleSMB could not see the device come back."
        ),
        (
            _RECONNECT_STEP,
            "Then try again. If SSH turned on, adding the device does not restart it again.",
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    # Adding a device saves it last, so none of its cards can suggest a Checkup.
    ("configure", ErrorCode.REMOTE_ERROR): replace(
        _DEFAULTS[ErrorCode.REMOTE_ERROR],
        actions=_DEFAULTS[ErrorCode.REMOTE_ERROR].actions[:1],
        suggested_operation="configure",
        action_ids=(),
    ),
    ("configure", ErrorCode.REBOOT_NOT_REQUESTED): replace(
        _REBOOT_NOT_REQUESTED,
        message=f"{_REBOOT_NOT_REQUESTED_CAUSE} SSH turns on when the device next restarts.",
        actions=(_RESTART_OR_UNPLUG_STEP, _START_UP_THEN_RETRY_STEP),
        suggested_operation="configure",
        action_ids=(),
    ),
    ("configure", ErrorCode.RESTART_NOT_CHECKED): RecoveryInfo(
        "The result of the restart was not checked",
        "The device restarted, but this Mac left its network before TimeCapsuleSMB could check the result.",
        (_RECONNECT_STEP, "Then try again. If SSH turned on, adding the device does not restart it again."),
        retryable=True,
        suggested_operation="configure",
    ),
    ("configure", ErrorCode.SSH_COMPATIBILITY_FAILED): RecoveryInfo(
        "SSH connection could not be set up",
        "The device offers only older SSH security methods, and this Mac's SSH program did not "
        "accept them.",
        (
            "Update TimeCapsuleSMB, then try again.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    ("deploy", ErrorCode.CONFIRMATION_REQUIRED): RecoveryInfo(
        "Install confirmation required",
        "“Install / Update Samba” needs confirmation before uploading the installation files, rebooting, or activating NetBSD 4.",
        ("Review the install plan.", "Confirm the install and any required reboot or activation prompt."),
        retryable=True,
    ),
    ("deploy", ErrorCode.VALIDATION_FAILED): RecoveryInfo(
        "The install could not start",
        "Some of the app's installation files are missing, or a setting is not valid.",
        (
            "Open “Diagnostics”.",
            "Reinstall TimeCapsuleSMB if files are missing, or correct the setting, then try "
            "again.",
        ),
        retryable=True,
        suggested_operation="validate-install",
        action_ids=("open_diagnostics",),
    ),
    ("deploy", ErrorCode.UNSUPPORTED_DEVICE): RecoveryInfo(
        "Unsupported device",
        "This AirPort model cannot run TimeCapsuleSMB.",
        (
            "TimeCapsuleSMB supports AirPort Time Capsule and AirPort Extreme. AirPort Express is not supported.",
            "Forget this device, then add your Time Capsule or AirPort Extreme.",
        ),
        retryable=False,
    ),
    ("deploy", ErrorCode.DEPLOY_NO_DISK_DETECTED): RecoveryInfo(
        "No internal disk detected",
        "The device did not report any internal disk.",
        _POWER_CYCLE_THEN_INSTALL_STEPS,
        retryable=True,
        suggested_operation="deploy",
    ),
    # The same finding on a Time Capsule that does list a USB disk, which the
    # install cannot use as it is. Erasing that disk comes last: the internal
    # one may come back, and the USB disk may hold files.
    ("deploy", ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED): RecoveryInfo(
        "No internal disk detected",
        "The device did not report any internal disk, and TimeCapsuleSMB cannot use the connected USB disk as it is.",
        (*_POWER_CYCLE_THEN_INSTALL_STEPS, *_ERASE_USB_DISK_ON_A_MAC_STEPS),
        retryable=True,
        suggested_operation="deploy",
    ),
    # The firmware disconnected the disk, or its partition table did not read
    # (services.deploy.DISK_NOT_READABLE_MESSAGE): the disk may hold files, so
    # no step erases it. Its kernel looks for the internal disk only while it
    # starts, hence the power cycle.
    ("deploy", ErrorCode.DEPLOY_DISK_NOT_USABLE): RecoveryInfo(
        "The disk could not be read",
        "The device found the disk but could not read it.",
        (
            *_POWER_CYCLE_THEN_INSTALL_STEPS[:2],
            "If this keeps happening, the disk may be failing. Copy off the files you need before you try anything else.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    # disks_unreadable and device_cannot_start_programs inside the install
    # window: a restart alone starts nothing, because the boot hook is gone
    # until an install finishes.
    ("deploy", ErrorCode.DEPLOY_DISKS_UNREADABLE): RecoveryInfo(
        "Could not read the list of disks",
        "Apple's AirPort service on the device did not return its list of disks during the install. Samba was stopped "
        "for the install and is not running now.",
        _INSTALL_AGAIN_STEPS,
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.DEPLOY_CANNOT_START_PROGRAMS): RecoveryInfo(
        "The device cannot start programs",
        f"{CANNOT_START_PROGRAMS_MESSAGE} Samba was stopped for the install and is not running now.",
        _INSTALL_AGAIN_STEPS,
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.DEPLOY_NO_USB_DISK_DETECTED): RecoveryInfo(
        "No USB disk detected",
        "An AirPort Extreme has no internal disk, and the device reported no USB disk.",
        (
            "Connect a USB disk formatted for Mac (HFS+).",
            "If a disk is connected, check its power and cable, then retry.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.DEPLOY_NO_HFS_PARTITION): RecoveryInfo(
        "The disk is not ready for installation",
        "A disk was found, but it has no usable HFS partition for TimeCapsuleSMB. "
        "The disk may need formatting (for example, if it is formatted as APFS, exFAT, FAT32 or NTFS), "
        "its partition information may be damaged, or the disk itself may be failing.",
        (
            "Try running “Install / Update Samba” again in a few minutes.",
            "If it still fails, restart the device and try again after the disk spins up.",
            *_WIPE_INTERNAL_DISK_STEPS,
        ),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("wipe_disk",),
    ),
    # No volume passed the test write (services.deploy
    # select_deploy_payload_home).
    ("deploy", ErrorCode.DEPLOY_DISK_NOT_WRITABLE): RecoveryInfo(
        "No writable volume for the installation files",
        "The device found HFS volumes, but none accepted the TimeCapsuleSMB installation folder.",
        (
            "Wake or remount the disk.",
            "Check available free space.",
            "Run “Install / Update Samba” again.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    # The volume is mounted read-only, found by the test write before anything
    # was stopped. A write refused later has deploy_disk_refused_folder.
    ("deploy", ErrorCode.DEPLOY_DISK_READ_ONLY): RecoveryInfo(
        "The disk is read-only",
        "The device does not let anything be written to the disk, so Samba cannot be installed on it. The volume may "
        "be damaged. Nothing was changed.",
        (_REPAIR_THEN_INSTALL,),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("disk_repair",),
    ),
    # Too little room, found before anything was stopped (services.deploy
    # _check_payload_disk_capacity). Deleting files comes first: file sharing
    # still runs on a volume with an earlier install. Uninstall is text only,
    # since it also deletes Finder tags not migrated yet. The wipe is for a
    # disk nothing can open; on a device with no internal disk, the USB
    # disk's erase on a Mac instead (_NO_INTERNAL_DISK_RECOVERY).
    ("deploy", ErrorCode.DEPLOY_DISK_FULL): RecoveryInfo(
        _DISK_FULL_TITLE,
        "The disk does not have enough free space for the installation files. Nothing was changed.",
        (
            "Delete files you no longer need from the disk, or older Time Machine backups, then run “Install / Update "
            "Samba” again.",
            "If file sharing does not work, run “Uninstall” first. It removes TimeCapsuleSMB's files from the disk, "
            "including Samba metadata from an earlier version that is not migrated yet, such as Finder tags; your "
            "files stay on the disk.",
            *_WIPE_INTERNAL_DISK_STEPS,
        ),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("wipe_disk",),
    ),
    # The disk filled up during the install, after Samba was stopped: a write
    # that ran out of space (services.deploy._device_write_error). Running the
    # install again comes first: it checks for room before changing anything
    # (a backup that raced the install may have finished), and Uninstall,
    # which also deletes Finder tags not migrated yet, only when that check
    # says the disk is full.
    ("deploy", ErrorCode.DEPLOY_DISK_FILLED_UP): RecoveryInfo(
        _DISK_FULL_TITLE,
        "The disk filled up during the install. Samba was stopped for the install and is not running now.",
        (
            "Run “Install / Update Samba” again. It checks the disk has room before it changes anything.",
            "If it says the disk is full, run “Uninstall”, then “Install / Update Samba”. Uninstall also deletes "
            "any Samba metadata from an earlier version that is not migrated yet, such as Finder tags; your files "
            "stay on the disk.",
        ),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("uninstall",),
    ),
    # A mounted volume answered a write of the install with an error of its
    # own (services.deploy._device_write_error); kernel disk errors beside an
    # I/O error give disk_failing instead. Running the install again costs
    # minutes and a repair can take hours, so it comes first: Apple may have
    # unmounted the volume underneath, which the next install mounts again.
    ("deploy", ErrorCode.DEPLOY_DISK_IO_ERROR): RecoveryInfo(
        "Input/output error on the disk",
        "Writing the installation files to the disk failed with an input/output error. The volume may be damaged, "
        "or the disk may be failing. Samba was stopped for the install and is not running now.",
        _DISK_WRITE_REFUSED_STEPS,
        retryable=True,
        suggested_operation="deploy",
        action_ids=("disk_repair",),
    ),
    # mkdir refused the install folder (EINVAL, EBADF), or the volume is
    # mounted read-only: one card, since Disk Repair is the way out of both.
    ("deploy", ErrorCode.DEPLOY_DISK_REFUSED_FOLDER): RecoveryInfo(
        "The disk refused the installation folder",
        "The disk's volume would not create the TimeCapsuleSMB installation folder, or would not let files be "
        "written to it. The volume may be damaged, or it may have been unmounted during the install. Samba was "
        "stopped for the install and is not running now.",
        _DISK_WRITE_REFUSED_STEPS,
        retryable=True,
        suggested_operation="deploy",
        action_ids=("disk_repair",),
    ),
    # The disk has Apple's HFS layout, but the volume did not mount, or diskd
    # unmounted it during the install (deploy.executor): Apple can unmount a
    # disk at any time, so waiting and a restart come first, and nothing here
    # offers to wipe a disk that may hold backups. Disk Repair is not offered
    # either: it repairs only volumes that mount. The case where Apple's disk
    # service lists no volume at all has its own card (stage read_mast).
    ("deploy", ErrorCode.DEPLOY_DISK_NOT_MOUNTED): RecoveryInfo(
        "HFS disk not mounted",
        "The disk has an HFS volume, but the device has not mounted it, and did not when asked.",
        (
            "Wait a minute, then run “Install / Update Samba” again.",
            "If the disk still does not mount, try restarting the device.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    # Not a volume that did not mount: the next run picks a disk again, the
    # internal one when it is back.
    ("deploy", ErrorCode.DEPLOY_DISK_CHANGED): RecoveryInfo(
        "Disk for the install not found",
        "The disk chosen for the install is no longer there, or came back under another name. Nothing was changed.",
        (
            "If you disconnected a USB disk, connect it to the device again.",
            "Wait a minute, then run “Install / Update Samba” again.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    # Deploy offers this only when uninstall deletes every legacy database
    # (services.deploy), so the second step cannot fail the same way.
    ("deploy", ErrorCode.XATTR_MIGRATION_UNREADABLE_FOLDER): RecoveryInfo(
        _UNREADABLE_FOLDER_TITLE,
        _UNREADABLE_FOLDER_MESSAGE,
        (
            _REPAIR_THEN_INSTALL,
            "If it still fails, run “Uninstall”, then “Install / Update Samba”. Uninstall also deletes any Samba "
            "metadata from an earlier version that is not migrated yet, such as Finder tags; your files stay on "
            "the disk.",
        ),
        # Running deploy again unchanged fails the same way.
        retryable=False,
        action_ids=("disk_repair", "uninstall"),
    ),
    # A legacy database outside the install folder survives Uninstall, and one
    # on a disk this deploy could not mount was never seen, so the next deploy
    # could walk the same folder: Uninstall is not offered. Copy Diagnostics is
    # on every recovery card.
    ("deploy", ErrorCode.XATTR_MIGRATION_UNREADABLE_FOLDER_REPAIR_ONLY): RecoveryInfo(
        _UNREADABLE_FOLDER_TITLE,
        _UNREADABLE_FOLDER_MESSAGE,
        (
            _REPAIR_THEN_INSTALL,
            "If it still fails, the disk may be failing. Click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues. Reports there are public, so remove any names you "
            "do not want to share.",
        ),
        retryable=False,
        action_ids=("disk_repair",),
    ),
    ("deploy", ErrorCode.DEPLOY_DISK_NOT_CONFIRMED): RecoveryInfo(
        "Disk not kept mounted",
        "An HFS volume is mounted, but the device would not keep it mounted for TimeCapsuleSMB, "
        "so it could be unmounted during the install.",
        ("Wait a minute, then run “Install / Update Samba” again.", "Restart the device if this keeps happening."),
        retryable=True,
        suggested_operation="deploy",
    ),
    # services.deploy raises it when the connection to the device was lost, or
    # a SIGINT (Ctrl-C in the CLI, or an app Cancel that landed after the
    # window opened) stopped it, while the old runtime was stopped and the
    # install unfinished (its install window, which the app cannot cancel).
    ("deploy", ErrorCode.INSTALL_INTERRUPTED): RecoveryInfo(
        "Install interrupted",
        "The install was interrupted. Run “Install / Update Samba” again to complete the install.",
        (),
        retryable=True,
        cli_extra=("Run `tcapsule deploy` again to complete the install.",),
    ),
    # flash_workflow: restore cannot rewrite the secondary on this model
    # (SECONDARY_REFRESH_SYAPS, FIRMWARE_BANK_SIZE), so unlike
    # SECONDARY_BANK_INVALID it suggests neither restore nor force.
    ("flash", ErrorCode.FLASH_SECONDARY_REFRESH_UNSUPPORTED): RecoveryInfo(
        "Backup firmware bank cannot be rewritten on this model",
        "The secondary (backup) firmware bank is not a valid copy, and rewriting it is not supported on this model "
        "yet. While it is invalid, patching the primary bank is refused: an interrupted write would leave nothing to "
        "start from. The firmware was not changed.",
        (
            "Leave the firmware as it is: the device keeps starting from the primary bank.",
            "Click “Copy Diagnostics” and report it at https://github.com/jamesyc/TimeCapsuleSMB/issues so support "
            "for this model can be added.",
        ),
        retryable=False,
    ),
    ("flash", ErrorCode.SECONDARY_BANK_INVALID): RecoveryInfo(
        "Backup firmware bank is damaged",
        "The secondary (backup) firmware bank is not a valid copy, so patching the primary bank is refused: "
        "an interrupted write would leave nothing to start from.",
        (
            "Choose “Plan Restore” to rewrite the backup bank with Apple firmware.",
            "Then choose “Back Up and Inspect Again”, and patch.",
        ),
        retryable=False,
    ),
    # flash_workflow: any disagreement between the reads of the secondary's
    # footer, whether or not the bank otherwise checks out.
    ("flash", ErrorCode.SECONDARY_BANK_READ_MISMATCH): RecoveryInfo(
        "Backup firmware bank read inconsistently",
        "Reads of the secondary (backup) firmware bank disagree, so it is not clear the device could start from it "
        "if a write stopped. The bank may still be a good copy, so it is not rewritten, and patching and restoring "
        "are refused.",
        (
            "Choose “Back Up and Inspect”.",
            "If the reads keep disagreeing, leave the firmware as it is: this device's flash may be failing.",
        ),
        retryable=False,
        cli_extra=(
            "When patching, `tcapsule flash --patch --force` patches the primary bank anyway, after you review "
            "the backup status.",
        ),
    ),
    # Patching needs both banks to be valid backups, so an interrupted write
    # leaves one to start from; the CLI alone can patch anyway (--force).
    ("flash", ErrorCode.FLASH_PATCH_REFUSED): RecoveryInfo(
        "Patching was refused",
        "The firmware banks are not in a state where patching is safe, so the firmware was not changed.",
        (
            "Choose “Back Up and Inspect Again” and review each bank's status.",
            "If a bank is damaged, leave the firmware as it is.",
        ),
        retryable=False,
        cli_extra=("`tcapsule flash --patch --force` patches the primary bank anyway, after you review that status.",),
    ),
    # The firmware changed after the backup (another write, an AirPort Utility
    # update), or a restart changed the boot script the device runs: a plan
    # from that backup no longer describes the device.
    ("flash", ErrorCode.FLASH_BACKUP_OUTDATED): RecoveryInfo(
        "Firmware changed since the backup",
        "The device's firmware no longer matches the saved backup, or the device restarted since then, so the write was "
        "refused and the firmware was not changed.",
        ("Choose “Back Up and Inspect Again”, then plan again.",),
        retryable=False,
    ),
    # flash_boot: the primary fails the bootloader's checksum and the secondary
    # passes ACPd's, so a restart starts the secondary and ACPd copies it over
    # the primary. That is Apple's own recovery; if it does not happen (the
    # Orion bootloader has not been read), an AirPort Utility update writes
    # the primary.
    ("flash", ErrorCode.FLASH_PRIMARY_DAMAGED): RecoveryInfo(
        "Primary firmware bank is damaged",
        "The primary firmware bank fails its checksum, so the device starts from the secondary (backup) bank, and "
        "Apple's firmware copies that bank over the primary when it starts. The firmware was not changed.",
        (
            _RESTART_OR_UNPLUG_STEP,
            "Choose “Back Up and Inspect Again”, then plan again.",
            _PRIMARY_STILL_DAMAGED_STEP,
            _REINSTALL_STEP,
        ),
        retryable=False,
    ),
    # flash_boot: the device runs from memory, but the bootloader would stop at
    # a serial shell, or start, unchecked, a secondary that fails its own
    # checksum, which ACPd will not copy and which may not start at all. Only a
    # firmware install through ACP while it still runs is sure to get it back.
    ("flash", ErrorCode.FLASH_NO_BOOTABLE_BANK): RecoveryInfo(
        "No firmware bank passes its checksum",
        "The primary firmware bank fails its checksum, and the secondary (backup) bank is erased or fails its own "
        "checksum. The device keeps running until it restarts, but it may not start again. The firmware was not "
        "changed.",
        ("Do not restart or unplug the device.", "Install the firmware again with AirPort Utility now.", _REINSTALL_STEP),
        retryable=False,
    ),
    # flash_boot: reads of a bank's footer disagree, so nothing is claimed
    # about which bank starts. A write is refused even when forced.
    ("flash", ErrorCode.FLASH_READS_DISAGREE): RecoveryInfo(
        "Firmware reads disagree",
        "Two reads of a firmware bank came back different, so it is not clear which bank the device starts from. "
        "The firmware was not changed.",
        (
            "Choose “Back Up and Inspect Again”, then plan again.",
            "If the reads keep disagreeing, leave the firmware as it is: this device's flash may be failing.",
        ),
        retryable=False,
    ),
    # Restore puts back the build the primary was patched from; one patched
    # from a file outside the catalog is not there, so restore needs that file
    # (the firmware template, in the app and the CLI). Without it, an AirPort
    # Utility install writes Apple's firmware over it, boot hook included.
    ("flash", ErrorCode.FLASH_PATCHED_FIRMWARE_NOT_PUBLISHED): RecoveryInfo(
        "Original firmware is not in Apple's catalog",
        "The primary firmware bank has the boot hook, but the firmware it was patched from is not in Apple's "
        "catalog, so restore cannot find it there. The firmware was not changed.",
        (
            "If you have the firmware file it was patched from, choose it under “Apple Firmware Options”, then choose "
            "“Plan Restore” again.",
            "Otherwise, install Apple's firmware again with AirPort Utility.",
            _REINSTALL_STEP,
        ),
        retryable=False,
    ),
    # flash_catalog: a build could not be downloaded, so whether it would have
    # matched is unknown. Of the reasons a build goes unused, only this one may
    # pass on its own. A run stops downloading once a connection to Apple's
    # server fails, so no connection is the likeliest cause.
    ("flash", ErrorCode.FLASH_FIRMWARE_UNCHECKED): RecoveryInfo(
        "Apple's firmware could not be downloaded",
        "Some of Apple's firmware for this model could not be downloaded. The firmware was not changed.",
        (
            "Check the internet connection, then try again in a few minutes.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=True,
    ),
    # flash_catalog: a build fails every known key, even freshly downloaded (a
    # damaged download fails them the same way). Only a new key helps.
    ("flash", ErrorCode.FLASH_FIRMWARE_KEY_MISSING): RecoveryInfo(
        "Apple's firmware could not be decrypted",
        "No known key decrypts some of Apple's firmware for this model, even freshly downloaded. The firmware was "
        "not changed.",
        (
            "Click “Copy Diagnostics” and report it at https://github.com/jamesyc/TimeCapsuleSMB/issues so the key "
            "can be added.",
        ),
        retryable=False,
    ),
    # flash_catalog: the file is for another model, or damaged even after a
    # fresh download, or Apple's catalog entry names no file. Trying again
    # does not change it.
    ("flash", ErrorCode.FLASH_FIRMWARE_UNUSABLE): RecoveryInfo(
        "Firmware file could not be used",
        "A firmware file is not usable firmware for this model: it may be for another model, or damaged. The "
        "firmware was not changed.",
        (
            "If you gave a firmware template path, give the file for this model, or leave the path empty to use "
            "Apple's catalog.",
            "Otherwise, click “Copy Diagnostics” and report it at https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=False,
    ),
    # The firmware to write is for this model, but this device cannot take it:
    # its kernel is not the one running (the installed TimeCapsuleSMB needs
    # it), its boot script is not Apple's, or it does not fit a bank. Apple's
    # newest build normally can be.
    ("flash", ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE): RecoveryInfo(
        "Firmware cannot be used on this device",
        "The firmware to write cannot be used on this device: it does not run the device's kernel, its boot script is "
        "not Apple's, or it does not fit a firmware bank. The firmware was not changed.",
        (
            "Leave the firmware version and template path empty to use Apple's newest firmware for this model, then "
            "plan again.",
            "If that also fails, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=False,
    ),
    # The error's detail lists the versions Apple's catalog has for the model.
    ("flash", ErrorCode.FLASH_FIRMWARE_VERSION_UNLISTED): RecoveryInfo(
        "Firmware version not found",
        "Apple's catalog has no firmware of the version given for this model. The firmware was not changed.",
        (
            "Leave the firmware version empty to use Apple's newest firmware for this model, or give a version Apple "
            "lists for it, then plan again.",
        ),
        retryable=False,
        cli_extra=("The error above lists the versions Apple publishes for this model.",),
    ),
    # flash_workflow: a bank passes its checksum, but its layout is not one
    # this program reads. In the primary, neither what a write changes nor its
    # read-back can be checked, and an AirPort Utility update writes Apple's
    # firmware over it. In the secondary, nothing says it is firmware the
    # device could start if the write stopped, and only ACPd's factory command
    # writes it, so the layout needs reporting.
    ("flash", ErrorCode.FLASH_BANK_UNREADABLE): RecoveryInfo(
        "Firmware could not be read",
        "A firmware bank passes its checksum, but the firmware in it could not be read, so it cannot be checked "
        "whether this write is safe. The firmware was not changed.",
        (
            # A misread is the cheap case to rule out first.
            "Choose “Back Up and Inspect Again”, then plan again.",
            "If the primary bank could not be read, install the firmware again with AirPort Utility.",
            _REINSTALL_STEP,
            "If the secondary (backup) bank could not be read, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=False,
    ),
    # flash_workflow: ACPd was sent the primary write (or the connection for
    # it failed) and its answer or the read-back did not confirm it, or ACPd's
    # checksum of the primary moved during a secondary rewrite. The primary may
    # be anything from untouched to half written, so the next inspection says
    # whether a restart is safe.
    ("flash", ErrorCode.FLASH_WRITE_NOT_VERIFIED): RecoveryInfo(
        "Firmware write could not be verified",
        "The firmware write could not be confirmed: the device did not finish answering it, or reading the firmware "
        "back did not show what was expected. The primary firmware bank may have changed.",
        (
            "Before you restart or unplug the device, choose “Back Up and Inspect Again”: it shows whether each "
            "firmware bank still passes its checksum.",
            "If no firmware bank passes its checksum, do not restart or unplug the device: install the firmware again "
            "with AirPort Utility now.",
            _REINSTALL_STEP,
        ),
        retryable=False,
    ),
    # services.flash.finish_validated_write: a restore asks for the restart
    # that finishes it only once its write is verified, so the primary holds
    # Apple's firmware, and until a restart the device runs what it started
    # with. Running the write again cannot ask for the restart: the backup is
    # outdated, and a plan from a new one has nothing to write.
    ("flash", ErrorCode.REBOOT_NOT_REQUESTED): RecoveryInfo(
        "The restart was not requested",
        f"{_REBOOT_NOT_REQUESTED_CAUSE} The primary bank holds Apple's firmware again, but the device still runs the "
        "firmware it started with until it restarts.",
        (
            _RESTART_OR_UNPLUG_STEP,
            "Then choose “Back Up and Inspect Again”: it shows whether the device still needs a restart.",
        ),
        retryable=False,
    ),
    # flash_workflow: the secondary rewrite (flashctl and dd, never ACPd) was
    # sent and its read-back, or ACPd's cks2, did not confirm it. Nothing wrote
    # the primary, which the device starts from, so a new backup and plan can
    # try again.
    ("flash", ErrorCode.FLASH_SECONDARY_WRITE_NOT_VERIFIED): RecoveryInfo(
        "Backup firmware bank could not be rewritten",
        "Rewriting the secondary (backup) firmware bank could not be confirmed. The primary bank, the one the device "
        "starts from, was not changed.",
        (
            "Choose “Back Up and Inspect Again”, then plan again.",
            "If it keeps failing, click “Copy Diagnostics” and report it at "
            "https://github.com/jamesyc/TimeCapsuleSMB/issues.",
        ),
        retryable=False,
    ),
    # flash_catalog: one named build or file was compared, and the bank is not
    # it. That says nothing about the rest of Apple's catalog.
    ("flash", ErrorCode.FLASH_FIRMWARE_NOT_SELECTED): RecoveryInfo(
        "Firmware does not match the one chosen",
        "The firmware bank is not the Apple firmware version or file that was chosen. The firmware was not changed.",
        ("Leave the firmware version and template path empty to compare with Apple's whole catalog, then plan again.",),
        retryable=False,
    ),
    # Restore puts back the build the primary is; a primary whose boot script
    # is neither Apple's nor the boot hook, and that no catalog build is, has
    # none. An AirPort Utility install writes Apple's firmware over it.
    ("flash", ErrorCode.FLASH_RESTORE_UNRECOGNIZED): RecoveryInfo(
        "Firmware not recognized",
        "The primary firmware bank's boot script is neither Apple's nor the boot hook, and its firmware matches none "
        "of the firmware Apple publishes for this model, so restore has no Apple firmware to put back. The firmware "
        "was not changed.",
        ("Install Apple's firmware again with AirPort Utility.", _REINSTALL_STEP),
        retryable=False,
    ),
    ("activate", ErrorCode.RUNTIME_NOT_INSTALLED): RecoveryInfo(
        "TimeCapsuleSMB not installed",
        "The device has no TimeCapsuleSMB installation to start.",
        ("Run “Install / Update Samba”.",),
        retryable=False,
        suggested_operation="deploy",
    ),
    ("activate", ErrorCode.RUNTIME_OUTDATED): RecoveryInfo(
        "Installation is out of date",
        "The installed TimeCapsuleSMB is too old for this app to start or check.",
        ("Run “Install / Update Samba”.",),
        retryable=False,
        suggested_operation="deploy",
    ),
    ("activate", ErrorCode.CLIENT_OUTDATED): RecoveryInfo(
        "App is out of date",
        "The installed TimeCapsuleSMB is from a newer major version, which this app cannot start or check.",
        ("Update TimeCapsuleSMB, then start it again.",),
        retryable=False,
    ),
    ("activate", ErrorCode.CONFIRMATION_REQUIRED): RecoveryInfo(
        "Activation confirmation required",
        "NetBSD 4 activation starts the deployed runtime and must be confirmed.",
        ("Review the NetBSD 4 activation guidance.", "Confirm activation before retrying."),
        retryable=True,
        action_ids=("start_smb",),
    ),
    ("uninstall", ErrorCode.CONFIRMATION_REQUIRED): RecoveryInfo(
        "Uninstall confirmation required",
        "Uninstall removes managed files and may reboot the device.",
        ("Review the uninstall plan.", "Confirm uninstall and reboot before retrying."),
        retryable=True,
        action_ids=("uninstall",),
    ),
    ("fsck", ErrorCode.CONFIRMATION_REQUIRED): RecoveryInfo(
        "Disk repair confirmation required",
        "Disk repair runs fsck, stops file sharing, unmounts the selected HFS disk, and may reboot the device.",
        ("Review the selected volume.", "Confirm disk repair before retrying."),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    ("fsck", ErrorCode.VALIDATION_FAILED): RecoveryInfo(
        "Volume selection failed",
        "“Disk Repair” could not choose an HFS volume.",
        (
            "Select a specific HFS volume.",
            "Refresh the volume list, then try again.",
        ),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    # A repair whose session dropped keeps running on the device, and diskd
    # can run a long check of its own: a repair must wait for either, refused
    # by the preflight (services.runtime.require_no_disk_check) or, without a
    # restart, by the repair's own script (services.maintenance).
    ("fsck", ErrorCode.FSCK_ALREADY_RUNNING): RecoveryInfo(
        "Disk repair already running",
        "A disk check, such as an earlier disk repair, is still running on the device. Restarting or unplugging "
        "the device now would interrupt it.",
        (
            "Keep the Time Capsule plugged in and wait; on a large disk the repair can take an hour or more.",
            "Then run “Disk Repair” again. It restarts the device when it finishes.",
        ),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    # fsck_hfs never started on a volume still mounted, and file sharing,
    # stopped for it, stays off until a restart starts it again.
    ("fsck", ErrorCode.FSCK_VOLUME_NOT_UNMOUNTED): RecoveryInfo(
        "The disk could not be unmounted",
        "The repair did not start because the disk could not be confirmed unmounted. File sharing stays off "
        "until the device restarts.",
        ("Restart the device.", "Then run “Disk Repair” again."),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    ("fsck", ErrorCode.FSCK_SESSION_DROPPED): RecoveryInfo(
        "Connection lost during disk repair",
        "The connection to the device ended while fsck_hfs was repairing the disk. The repair keeps running on the device, and file sharing stays off until the device restarts.",
        (
            "Keep the Time Capsule plugged in and do not restart it; on a large disk the repair can take an hour or more.",
            "Later, run “Disk Repair” again. It will not start while the earlier repair runs, and it restarts the device when it finishes.",
        ),
        retryable=True,
        action_ids=("disk_repair",),
    ),
    # Before the repair's script stopped file sharing, or after.
    ("fsck", ErrorCode.DEVICE_CANNOT_START_PROGRAMS): replace(
        _DEFAULTS[ErrorCode.DEVICE_CANNOT_START_PROGRAMS],
        message=f"{CANNOT_START_PROGRAMS_MESSAGE} File sharing may stay off until the device restarts.",
    ),
}


# An erase request that got no answer while ACPd waits behind something
# (services.wipe_disk): the table is already cleared, and only unplugging
# restarts the device.
_ERASE_UNANSWERED_STEPS = (
    _WAIT_FOR_FORMAT_STEP,
    _UNPLUG_STEP,
    "Wait 2 minutes for the device to start up, then run “Wipe Internal Disk” again.",
)


_STAGE_RECOVERY: dict[tuple[str, str, str], RecoveryInfo] = {
    # The USB disk has a volume, which was tried and cannot be used either
    # (full, read-only, or not mounting): deleting files or Disk Repair may fix
    # that without erasing anything. The internal disk still comes first.
    ("deploy", ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED, "select_payload_home"): RecoveryInfo(
        "No internal disk detected",
        "The device did not report any internal disk, and TimeCapsuleSMB cannot use the connected USB disk as it is.",
        (*_POWER_CYCLE_THEN_INSTALL_STEPS, "If the internal disk does not come back, free up space on the USB disk if it is "
         "full, or run “Disk Repair” on it, then run “Install / Update Samba” again."),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("disk_repair",),
        localization_key="deploy.deploy_internal_disk_not_detected",
    ),
    # Apple's disk service lists no volume of a disk whose partition table is
    # Apple's own (services.deploy.mast_no_volume_error, read before any
    # payload home is chosen), so Disk Repair, which repairs mounted volumes,
    # has nothing to work on: after a wait and a restart, wiping it is the way
    # out. Only this stage offers the wipe: the same code later in the install
    # is a volume that did not mount, or one diskd unmounted, on a disk that
    # may hold backups.
    ("deploy", ErrorCode.DEPLOY_DISK_NOT_MOUNTED, "read_mast"): RecoveryInfo(
        "HFS disk not mounted",
        "The disk has an HFS volume, but the device has not mounted it, and did not when asked.",
        (
            "Wait a minute, then run “Install / Update Samba” again.",
            "If the disk still does not mount, try restarting the device.",
            *_WIPE_INTERNAL_DISK_STEPS,
        ),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("wipe_disk",),
    ),
    # After the restart, the start that runs file sharing on a device without
    # the startup hook could not stop a service: the files are installed, and
    # Activate starts them once the device is unplugged and back.
    ("deploy", ErrorCode.MANAGER_STOP_TIMEOUT, "post_reboot_activation"): RecoveryInfo(
        "A service on the device is stuck",
        "It did not stop when the device started file sharing after the restart. It may be waiting on the disk.",
        (_STUCK_DEVICE_STEPS[0], "Wait 2 minutes for the device to start up, then run “Activate”."),
        retryable=True,
    ),
    # The erase request got no answer and ACPd is silent (services.wipe_disk):
    # the table is already cleared, and only unplugging restarts the device.
    ("wipe-disk", ErrorCode.ACPD_BROKEN, "erase_disk"): RecoveryInfo(
        "Apple ACPd stopped during the wipe",
        "Apple's AirPort service (ACPd) on the device stopped answering after the disk's partition table was "
        "cleared, so the device cannot restart itself. This is a bug in Apple's firmware, not TimeCapsuleSMB.",
        _ERASE_UNANSWERED_STEPS,
        retryable=True,
    ),
    # The erase request got no answer because a process is stuck on the disk,
    # which ACPd waits behind (services.wipe_disk): the table is already
    # cleared, and only unplugging restarts the device. A stall that comes back
    # is a failing disk; nothing on it is left to copy off.
    ("wipe-disk", ErrorCode.DISK_NOT_RESPONDING, "erase_disk"): RecoveryInfo(
        "The disk stopped responding during the wipe",
        (
            "The device's disk stopped responding after its partition table was cleared. Apple's AirPort service "
            "waits for the disk too, so the device cannot restart itself."
        ),
        (*_ERASE_UNANSWERED_STEPS, "If the disk stops responding again, it may be failing: replace the disk."),
        retryable=True,
    ),
    # The same, but the stuck disk process waits for kernel memory, not on the
    # disk (device.held_up.HeldUp): ACPd did not answer, so no
    # AirPort Utility restart, and nothing says the disk is failing.
    ("wipe-disk", ErrorCode.KERNEL_MEMORY_LOW, "erase_disk"): RecoveryInfo(
        "The device ran short of memory during the wipe",
        (
            "The device ran short of memory after the disk's partition table was cleared: a process on it has "
            "waited for minutes for kernel memory. Apple's AirPort service waits for that process too, so the "
            "device cannot restart itself."
        ),
        _ERASE_UNANSWERED_STEPS,
        retryable=True,
    ),
    ("configure", ErrorCode.REMOTE_ERROR, "acp_port_probe"): RecoveryInfo(
        "AirPort not reachable at this address",
        "TimeCapsuleSMB could not reach the AirPort ACP service before enabling SSH. "
        "Backups or AirPort Utility may still work even when ACP is blocked.",
        (
            "Disable VPN or security software that routes local network traffic, then try again.",
            "Check that the IP address is the Time Capsule or AirPort address.",
            "Confirm you are on the same network as the device.",
            "Use discovery or enter the current LAN IP address.",
            # An older macOS, or a firewall, can block without saying so.
            _BLOCKED_IF_AIRPORT_UTILITY_SEES_IT,
        ),
        retryable=True,
        suggested_operation="configure",
    ),
    ("configure", ErrorCode.REMOTE_ERROR, "acp_enable_ssh"): RecoveryInfo(
        "ACP SSH enablement failed",
        "Turning on SSH through AirPort ACP did not work.",
        (
            "Verify the AirPort admin password.",
            "Power-cycle the device if AirPort Utility also cannot manage it.",
        ),
        retryable=True,
        suggested_operation="configure",
        action_ids=("replace_password",),
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "read_mast"): RecoveryInfo(
        "No HFS volumes found",
        "The device did not report an HFS disk that TimeCapsuleSMB can install to.",
        (
            "Wake the disk by opening it in Finder.",
            "Check the disk is installed and formatted HFS.",
            "Run “Install / Update Samba” again.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "select_payload_home"): RecoveryInfo(
        "No writable volume for the installation files",
        "The device found HFS volumes, but none accepted the TimeCapsuleSMB installation folder.",
        (
            "Wake or remount the disk.",
            "Check available free space.",
            "Run “Install / Update Samba” again.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "verify_payload_upload"): RecoveryInfo(
        "The installation files could not be checked",
        "The copied installation files could not be checked on the HFS disk.",
        (
            "Wake the disk, then try again.",
            "If it keeps failing, run “Disk Repair”.",
        ),
        retryable=True,
        suggested_operation="deploy",
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "verify_runtime_reboot"): RecoveryInfo(
        "Runtime not ready",
        "The device rebooted, but the managed Samba runtime did not become healthy.",
        ("Run “Checkup” for details.", "Check boot logs from the CLI if the checkup still fails."),
        retryable=True,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "activate_runtime"): RecoveryInfo(
        "Runtime activation failed",
        "The deployed Samba runtime could not be started without rebooting.",
        ("Run “Install / Update Samba” again.", "Run “Checkup” for detailed service checks."),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("run_checkup",),
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "post_reboot_activation"): RecoveryInfo(
        "Post-reboot activation failed",
        "The device rebooted, but the deployed Samba runtime could not be started after SSH returned.",
        ("Run “Install / Update Samba” again.", "Run “Checkup” for detailed service checks."),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("run_checkup",),
    ),
    ("deploy", ErrorCode.REMOTE_ERROR, "verify_runtime_activation"): RecoveryInfo(
        "Activated runtime not ready",
        "The deployed Samba runtime was started but did not become healthy.",
        ("Run “Install / Update Samba” again.", "Run “Checkup” for detailed service checks."),
        retryable=True,
        suggested_operation="deploy",
        action_ids=("run_checkup",),
    ),
    # ACPd tore itself down at the deploy's reboot request and the device was
    # not unplugged while the wait asked: unlike the refusal before the
    # upload, the update is on the device already.
    ("deploy", ErrorCode.ACPD_BROKEN, "wait_for_reboot_up"): RecoveryInfo(
        "Apple ACPd is broken",
        (
            "The update is installed, but Apple's AirPort service (ACPd) stopped without restarting the device. "
            "This is a bug in Apple's firmware, not TimeCapsuleSMB."
        ),
        (
            "Unplug the device, wait 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then run “Checkup”.",
            _NETBSD4_ACTIVATE_STEP,
        ),
        retryable=False,
        suggested_operation="doctor",
        action_ids=("run_checkup",),
    ),
    ("uninstall", ErrorCode.REMOTE_ERROR, "verify_post_uninstall"): RecoveryInfo(
        "Post-uninstall verification failed",
        "Managed TimeCapsuleSMB files were still present after reboot.",
        ("Run “Uninstall” again.", "Run “Checkup” if the device is reachable."),
        retryable=True,
        suggested_operation="uninstall",
        action_ids=("uninstall",),
    ),
    ("fsck", ErrorCode.VALIDATION_FAILED, "select_fsck_volume"): RecoveryInfo(
        "Volume selection failed",
        "“Disk Repair” could not choose exactly one HFS volume.",
        (
            "Select the volume to repair.",
            "Refresh the volume list, then try again.",
        ),
        retryable=True,
        suggested_operation="fsck",
        action_ids=("disk_repair",),
    ),
}


# The app shows each entry from its catalogs as backend.recovery.<key>.title
# and .message, keyed by where the entry sits in these tables: "<code>",
# "<operation>.<code>" or "<operation>.<code>.<stage>", unless an entry of
# _STAGE_RECOVERY names the key whose title and message it shares. A step, which many
# entries share, is backend.recovery.step.<its English here>. The English
# catalog repeats this text (tests/test_error_catalog.py checks both).
_DEFAULTS = {code: replace(info, localization_key=code) for code, info in _DEFAULTS.items()}
_OPERATION_CODE_RECOVERY = {
    (operation, code): replace(info, localization_key=f"{operation}.{code}")
    for (operation, code), info in _OPERATION_CODE_RECOVERY.items()
}
_OPERATION_CODE_RECOVERY[("discover", ErrorCode.DISCOVERY_TIMEOUT_TOO_SHORT)] = replace(
    _DEFAULTS[ErrorCode.VALIDATION_FAILED], localization_key="discover.discovery_timeout_too_short",
)
_OPERATION_CODE_RECOVERY[("discover", ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED)] = replace(
    _DEFAULTS[ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED],
    actions=_DEFAULTS[ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED].actions[:2] + ("Enable access, then retry discovery.",),
    suggested_operation="discover", localization_key="discover.local_network_permission_denied",
)
_STAGE_RECOVERY = {
    (operation, code, stage): replace(info, localization_key=info.localization_key or f"{operation}.{code}.{stage}")
    for (operation, code, stage), info in _STAGE_RECOVERY.items()
}
# fsck and Wipe Internal Disk start file sharing after their restart the way
# deploy does (services.maintenance.reboot_and_restart_sharing): one card.
_STAGE_RECOVERY.update(dict.fromkeys(
    ((operation, ErrorCode.MANAGER_STOP_TIMEOUT, "post_reboot_activation") for operation in ("fsck", "wipe-disk")),
    _STAGE_RECOVERY[("deploy", ErrorCode.MANAGER_STOP_TIMEOUT, "post_reboot_activation")],
))
# ACPd quit at the deploy's start after its restart, with the boot hook
# (verify_runtime_reboot) or by NetBSD 4's activation (services.activation.
# start_netbsd4_runtime_after_reboot): unlike the refusal before the upload,
# the update is on the device already. One card for both.
_DEPLOY_ACPD_QUIT_AFTER_UPDATE = replace(
    _DEFAULTS[ErrorCode.ACPD_QUIT],
    message=(
        "The update is installed, but Apple's AirPort service (ACPd) on the device quit, so file sharing cannot "
        "start until the device restarts. This is a bug in Apple's firmware, not TimeCapsuleSMB."
    ),
    localization_key="deploy.acpd_quit.after_update",
)
_STAGE_RECOVERY.update(dict.fromkeys(
    (("deploy", ErrorCode.ACPD_QUIT, stage) for stage in ("verify_runtime_reboot", "verify_runtime_activation")),
    _DEPLOY_ACPD_QUIT_AFTER_UPDATE,
))
# The disk failed a write while Wipe Internal Disk zeroed its ends
# (wipe_disk), or did not keep the zeros (check_wipe): unlike a failing disk
# found anywhere else, its partition table may be gone, so a Mac may not show
# its volumes, and file sharing is off until a restart. One card for both. A
# zeroing that only never finished is wipe_disk_no_response.
_WIPE_DISK_FAILED_DURING_WIPE = RecoveryInfo(
    "The disk failed while it was being wiped",
    "The disk failed a write or a read, or did not keep the zeros written to it, so it is probably failing. Its partition "
    "table may already be cleared, so its volumes may not show up anywhere. File sharing stays off until the device "
    "restarts.",
    (
        "Restart the device.",
        "If you need the files that were on it, a data recovery service may be able to get them back.",
        *_DISK_FAILING_STEPS[1:],
    ),
    retryable=False,
    localization_key="wipe-disk.disk_failing.during_wipe",
)
_STAGE_RECOVERY.update(dict.fromkeys(
    (("wipe-disk", ErrorCode.DISK_FAILING, stage) for stage in ("wipe_disk", "check_wipe")),
    _WIPE_DISK_FAILED_DURING_WIPE,
))
# The device could not start a program partway through the wipe: nothing is
# known of the disk, but unlike this code anywhere else, waiting is not enough,
# since file sharing is off until a restart.
_WIPE_DISK_CANNOT_START_PROGRAMS = replace(
    _DEFAULTS[ErrorCode.DEVICE_CANNOT_START_PROGRAMS],
    message=(
        f"{CANNOT_START_PROGRAMS_MESSAGE} The disk's partition table may already be cleared, so its volumes may not show up "
        "anywhere. File sharing stays off until the device restarts."
    ),
    actions=("Restart the device.", "Then run “Wipe Internal Disk” again."),
    localization_key="wipe-disk.device_cannot_start_programs.during_wipe",
)
_STAGE_RECOVERY.update(dict.fromkeys(
    (("wipe-disk", ErrorCode.DEVICE_CANNOT_START_PROGRAMS, stage) for stage in ("wipe_disk", "check_wipe")),
    _WIPE_DISK_CANNOT_START_PROGRAMS,
))
# Once the erase was asked for, it may go on without us.
_STAGE_RECOVERY.update({
    ("wipe-disk", code, stage): replace(card, actions=(_WAIT_FOR_FORMAT_STEP, *card.actions))
    for code, stage, card in (
        (ErrorCode.DEVICE_CANNOT_START_PROGRAMS, "erase_disk", _WIPE_DISK_CANNOT_START_PROGRAMS),
        (ErrorCode.DEVICE_CANNOT_START_PROGRAMS, "wait_for_erase", _WIPE_DISK_CANNOT_START_PROGRAMS),
        (ErrorCode.WIPE_DISK_CONNECTION_LOST, "wait_for_erase", _DEFAULTS[ErrorCode.WIPE_DISK_CONNECTION_LOST]),
    )
})
# Reading the zeros back did not finish: nothing was read, so the disk is
# only possibly at fault, beside a stalled link.
_STAGE_RECOVERY[("wipe-disk", ErrorCode.WIPE_DISK_NO_RESPONSE, "check_wipe")] = RecoveryInfo(
    "Checking the wipe did not finish",
    "The disk was zeroed, but reading it back did not finish in time. The connection to the device may have "
    "stalled, or the disk may be slow or failing. Its partition table is cleared, so its volumes do not show up "
    "anywhere, and file sharing stays off until the device restarts.",
    (
        "Try restarting the device, then run “Wipe Internal Disk” again.",
        "If it stops here again, the disk may be failing.",
    ),
    retryable=True,
    localization_key="wipe-disk.wipe_disk_no_response.check_wipe",
)

# diskd answered the real erase that it is already erasing this disk: the
# zeroing has cleared the partition table and file sharing is off, but a
# restart before that erase ends could leave the disk unusable, so the run
# asks for none.
_STAGE_RECOVERY[("wipe-disk", ErrorCode.WIPE_DISK_BUSY, "erase_disk")] = RecoveryInfo(
    "Another erase is running",
    "The device is already erasing this disk, perhaps with a secure erase started in AirPort Utility, which can "
    "take hours. The disk's partition table is cleared, so its volumes do not show up anywhere, and file sharing "
    "stays off until the device restarts. Restarting the device now could leave the disk unusable.",
    (
        "Wait until that erase finishes.",
        "Restart the device.",
        "Wait 2 minutes for the device to start up, then run “Wipe Internal Disk” again.",
    ),
    retryable=True,
    localization_key="wipe-disk.wipe_disk_busy.erase_disk",
)

# A device with no internal disk (an AirPort Extreme), or a Time Capsule that
# lists none (OperationContext.has_no_internal_disk), gets these cards in
# place of the ones offering Wipe Internal Disk, which refuses it: its disk is
# a USB disk, erased on a Mac instead. Keyed by the card each replaces; the app shows
# each from "<that card's key>.no_internal_disk".
_NO_INTERNAL_DISK_RECOVERY: dict[str, RecoveryInfo] = {
    card.localization_key: replace(
        card,
        actions=(*(step for step in card.actions if step not in _WIPE_INTERNAL_DISK_STEPS),
                 *_ERASE_USB_DISK_ON_A_MAC_STEPS),
        action_ids=tuple(action for action in card.action_ids if action != "wipe_disk"),
        localization_key=f"{card.localization_key}.no_internal_disk",
    )
    for card in (
        _OPERATION_CODE_RECOVERY[("deploy", ErrorCode.DEPLOY_NO_HFS_PARTITION)],
        _STAGE_RECOVERY[("deploy", ErrorCode.DEPLOY_DISK_NOT_MOUNTED, "read_mast")],
        _OPERATION_CODE_RECOVERY[("deploy", ErrorCode.DEPLOY_DISK_FULL)],
    )
}


# Any SSH timeout without a cause of its own. The reboot comes first: devices
# up for years answer slowly until one. The timeout alone does not say the
# device was slow, so the connection is the last step.
_SSH_TIMEOUT_SLOW_DEVICE_RECOVERY = RecoveryInfo(
    "Device did not answer in time",
    SSH_TIMEOUT_SLOW_DEVICE_MESSAGE,
    (
        "Reboot the device.",
        "Wait for SSH to come back.",
        "Retry the operation.",
        "If it still does not answer, check the network connection to the device, such as Wi-Fi or a VPN.",
    ),
    retryable=True,
    suggested_operation="doctor",
    action_ids=("run_checkup",),
    localization_key="remote_error.ssh_timeout_slow_device",
)


# The restart was not requested because of this computer: it left the device's
# network, or something on it is in the way. The device is as it was, so the
# steps are to get back to it and restart it in Apple's app.
_NOT_REQUESTED_FROM_HERE_CAUSE = (
    "This Mac could not reach the device just before the restart, so TimeCapsuleSMB did not ask the device to restart. "
    "This Mac may have left the device's network, or a VPN, firewall or security app may block the connection."
)
_NOT_REQUESTED_FROM_HERE: dict[str, RecoveryInfo] = {
    card.localization_key: replace(
        card,
        message=card.message.replace(_REBOOT_NOT_REQUESTED_CAUSE, _NOT_REQUESTED_FROM_HERE_CAUSE),
        actions=(_RECONNECT_STEP, *(_RESTART_STEP if step == _RESTART_OR_UNPLUG_STEP else step for step in card.actions)),
        localization_key=f"{card.localization_key}.no_unplug",
    )
    for card in (
        _DEFAULTS[ErrorCode.REBOOT_NOT_REQUESTED], _OPERATION_CODE_RECOVERY[("deploy", ErrorCode.REBOOT_NOT_REQUESTED)],
        _OPERATION_CODE_RECOVERY[("flash", ErrorCode.REBOOT_NOT_REQUESTED)],
        _OPERATION_CODE_RECOVERY[("configure", ErrorCode.REBOOT_NOT_REQUESTED)],
    )
}

# The same card where the failure may be this computer's own
# (CodedError.unplug_may_help): unplugging a device that is up helps nobody.
_NO_UNPLUG_RECOVERY: dict[str, RecoveryInfo] = _NOT_REQUESTED_FROM_HERE | {
    card.localization_key: replace(
        card,
        actions=tuple(
            _RESTART_STEP if step == _RESTART_OR_UNPLUG_STEP else step
            for step in card.actions if step != _UNPLUG_IF_ON_NETWORK_STEP
        ),
        localization_key=f"{card.localization_key}.no_unplug",
    )
    for card in (
        _DEFAULTS[ErrorCode.DEVICE_UNREACHABLE], _DEFAULTS[ErrorCode.SSH_NOT_ANSWERING],
        _DEFAULTS[ErrorCode.REBOOT_NOT_FINISHED], _OPERATION_CODE_RECOVERY[("deploy", ErrorCode.REBOOT_NOT_FINISHED)],
    )
}


def _entry(
    operation: str, code: ErrorCode, stage: str | None, *, no_internal_disk: bool = False, no_unplug: bool = False,
) -> RecoveryInfo:
    """The most specific card for the error; for a device with no internal
    disk, its card that offers no Wipe Internal Disk where there is one; and
    with `no_unplug` its card without that step, likewise."""
    entry = _table_entry(operation, code, stage)
    if no_unplug:
        return _NO_UNPLUG_RECOVERY.get(entry.localization_key or "", entry)
    if no_internal_disk:
        return _NO_INTERNAL_DISK_RECOVERY.get(entry.localization_key or "", entry)
    return entry


def _table_entry(operation: str, code: ErrorCode, stage: str | None) -> RecoveryInfo:
    if stage:
        policy = _STAGE_RECOVERY.get((operation, code, stage))
        if policy is not None:
            return policy
    return _OPERATION_CODE_RECOVERY.get((operation, code)) or _DEFAULTS.get(code) or _DEFAULTS[ErrorCode.OPERATION_FAILED]


def recovery_for(
    operation: str,
    code: ErrorCode,
    *,
    stage: str | None = None,
    no_internal_disk: bool = False,
    no_unplug: bool = False,
) -> dict[str, object]:
    return _entry(operation, code, stage, no_internal_disk=no_internal_disk, no_unplug=no_unplug).to_jsonable()


# How the CLI says what a step tells the app's user to do. Each phrase must
# match some step (tests/test_app_recovery.py), so a reworded app step cannot
# silently lose its CLI form.
_CLI_WORDS = (
    (_BLOCKED_IF_AIRPORT_UTILITY_SEES_IT, f"{CLI_TERMINAL_APP_BLOCKED}."),
    ("Open “SSH Access” and choose “Enable SSH”", "Run `tcapsule set-ssh --enable`"),
    ("Disable SSH again in “SSH Access”.", "Run `tcapsule set-ssh --disable` again."),
    ("Re-enter the AirPort admin password.", "Run `tcapsule configure` again and enter the AirPort admin password."),
    ("Choose “Plan Restore” to rewrite", "Run `tcapsule flash --restore` to rewrite"),
    ("Then choose “Back Up and Inspect Again”, and patch.", "Then run `tcapsule flash --patch` again."),
    ("Choose “Back Up and Inspect Again” and review each bank's status.", "Review each bank's status above."),
    ("Choose “Back Up and Inspect”.", "Run `tcapsule flash --read-only` to back up and inspect the banks again."),
    ("choose “Back Up and Inspect Again”: it shows", "run `tcapsule flash --read-only`: it shows"),
    ("choose it under “Apple Firmware Options”, then choose “Plan Restore” again.",
     "run `tcapsule flash --restore --firmware-template FILE` with it."),
    # Each CLI flash run saves a new backup before it plans.
    ("Choose “Back Up and Inspect Again”, then plan again.", "Run the same `tcapsule flash` command again: it backs up the banks first."),
    ("Refresh discovery and reconnect the saved device.", "Run `tcapsule configure` to find the device again."),
    ("Refresh discovery and choose the device again.", "Run `tcapsule configure` again and choose the device it finds."),
    ("Forget this device, then add your Time Capsule or AirPort Extreme.",
     "Run `tcapsule configure` and choose your Time Capsule or AirPort Extreme."),
    ("Add your Time Capsule or AirPort Extreme instead.",
     "Run `tcapsule configure` again and choose your Time Capsule or AirPort Extreme."),
    ("Check boot logs from the CLI if the checkup still fails.",
     "If the checkup still fails, check the device's boot logs over SSH."),
    ("Review the highlighted fields.", "Check the command's arguments."),
    ("Open the configuration step.", "Run `tcapsule configure`."),
    ("Confirm the operation in the app before retrying.", "Run the command again and confirm when it asks."),
    ("Select a specific HFS volume.", "Name the volume with `tcapsule fsck --volume`."),
    ("Select the volume to repair.", "Name the volume with `tcapsule fsck --volume`."),
    ("“Install / Update Samba”", "`tcapsule deploy`"),
    ("“Disk Repair”", "`tcapsule fsck`"),
    ("“Wipe Internal Disk”", "`tcapsule wipe-internal-disk`"),
    # Disk Utility's format name, not one of our controls.
    ("“Mac OS Extended (Journaled)”", "Mac OS Extended (Journaled)"),
    ("“Erase Disk”", '"Erase Disk"'),
    ("“Checkup”", "`tcapsule doctor`"),
    ("“Uninstall”", "`tcapsule uninstall`"),
    ("“Activate”", "`tcapsule activate`"),
    ("Open “Diagnostics”.", "Run `tcapsule validate-install`."),
    ("click “Copy Diagnostics” and report it at", "report it, with this command's output, at"),
    ("Click “Copy Diagnostics” and report it at", "Report it, with this command's output, at"),
    ("this Mac", "this computer"),
    # The firmware choice is two options on the CLI, and each run plans again.
    ("Leave the firmware version and template path empty",
     "Run the command again without `--firmware-version` and `--firmware-template`"),
    ("Leave the firmware version empty", "Run the command again without `--firmware-version`"),
    ("If you gave a firmware template path, give the file for this model, or leave the path empty to use Apple's "
     "catalog.", "If you gave `--firmware-template`, give the file for this model, or leave it out to use Apple's catalog."),
    # After the "Back Up and Inspect Again, then plan again." step above has its own words.
    (", then plan again.", "."),
)


# App steps about a setting only the app has; the CLI leaves them out. Any
# other step reaches the CLI, so one naming an app control the table above does
# not cover fails tests/test_app_recovery.py instead of vanishing.
# Steps that only a Mac has a use for: the CLI also runs on Linux.
_MACOS_ONLY_STEPS = frozenset({_BLOCKED_IF_AIRPORT_UTILITY_SEES_IT})
_APP_ONLY_STEPS = frozenset({
    "If “Helper path” is set in “Settings”, clear it.",
    "Refresh the volume list, then try again.",
    _NEW_ROUTER_STEP,
})


def cli_steps(
    operation: str, code: ErrorCode, *, stage: str | None = None, platform: str | None = None,
    no_internal_disk: bool = False, no_unplug: bool = False,
) -> tuple[str, ...]:
    """The next steps the CLI prints for an error: the app's, in the CLI's
    words, then the entry's CLI-only steps. A step about macOS is left out
    on another `platform` (this computer's by default). `no_internal_disk`
    picks the card for a device with no internal disk and `no_unplug` the one
    without that step, as in the app."""
    entry = _entry(operation, code, stage, no_internal_disk=no_internal_disk, no_unplug=no_unplug)
    on_macos = (platform or sys.platform) == "darwin"
    steps = []
    for step in entry.actions:
        if step in _APP_ONLY_STEPS or (step in _MACOS_ONLY_STEPS and not on_macos):
            continue
        for app_words, cli_words in _CLI_WORDS:
            step = step.replace(app_words, cli_words)
        steps.append(step)
    return (*steps, *entry.cli_extra)


def ssh_timeout_slow_device_recovery(*, device_name: str | None = None) -> dict[str, object]:
    recovery = _SSH_TIMEOUT_SLOW_DEVICE_RECOVERY.to_jsonable()
    recovery["message"] = ssh_timeout_slow_device_message(device_name)
    recovery["localization_values"] = {
        "device_name": (device_name or "").strip() or "device",
    }
    return recovery
