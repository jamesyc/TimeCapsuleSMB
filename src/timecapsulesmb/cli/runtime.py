from __future__ import annotations

import argparse
import getpass
import io
import json
import os
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Callable, Iterator, Optional, TextIO

from timecapsulesmb.core.config import ConfigError
from timecapsulesmb.core.redaction import redact_sensitive_fields
from timecapsulesmb.device.compat import (
    DeviceCompatibility,
    is_netbsd4_payload_family,
    render_compatibility_message,
)
from timecapsulesmb.deploy.planner import DEFAULT_APPLE_MOUNT_WAIT_SECONDS
from timecapsulesmb.device.disk_errors import (
    DiskFailingEvidence,
    disk_failing_fields,
    disk_failing_warning,
)


LogCallback = Optional[Callable[[str], None]]


class NonInteractivePromptError(ConfigError, EOFError):
    """A prompt read no answer: stdin ended (closed, or a pipe ran dry) or
    the user pressed Ctrl-D. It is an EOFError, so callers that treat end
    of input as an answer still catch it, and a ConfigError, so an uncaught
    one ends the command with its message instead of a traceback."""


NONINTERACTIVE_INPUT_MESSAGE = (
    "No input was read for this prompt. Run the command in a terminal, or "
    "rerun it with --no-input and the options listed in --help."
)

DEVICE_PASSWORD_NONINTERACTIVE_MESSAGE = (
    "No device password was read, and none is saved. Run the command in a "
    "terminal, or save the password first with: tcapsule configure --no-input "
    "--host root@<device IP> --password-stdin"
)


def add_config_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to the TimeCapsuleSMB config file. Overrides TCAPSULE_CONFIG and the repo-local .env.",
    )


def add_no_input_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-input",
        action="store_true",
        help="Do not prompt; fail if required input or confirmation is missing",
    )


def no_input_enabled(args: argparse.Namespace | object) -> bool:
    return bool(getattr(args, "no_input", False))


TERMINAL_INPUT_ATTEMPTS = 3


def terminal_encoding_message() -> str:
    encoding = getattr(sys.stdin, "encoding", None) or "the terminal's"
    return (
        f"That input could not be read as {encoding} text. "
        "Check the keyboard layout, or set the terminal to UTF-8, and try again."
    )


def read_terminal_line(text: str, *, secret: bool = False, noninteractive_message: str | None = None) -> str:
    """Read one line with input() or getpass(), asking again when the terminal
    sends bytes that are not text in its encoding (a non-UTF-8 terminal under
    a UTF-8 locale), instead of failing with a UnicodeDecodeError traceback.
    End of input raises NonInteractivePromptError with noninteractive_message,
    which should name the options that answer this prompt."""
    for _ in range(TERMINAL_INPUT_ATTEMPTS):
        try:
            return getpass.getpass(text) if secret else input(text)
        except UnicodeDecodeError:
            print(terminal_encoding_message())
        except EOFError as exc:
            print()  # end the unanswered prompt's line
            raise NonInteractivePromptError(noninteractive_message or NONINTERACTIVE_INPUT_MESSAGE) from exc
    raise ConfigError(terminal_encoding_message())


def prompt_device_password(prompt: str) -> str:
    return read_terminal_line(prompt, secret=True, noninteractive_message=DEVICE_PASSWORD_NONINTERACTIVE_MESSAGE)


def add_password_source_arguments(parser: argparse.ArgumentParser) -> None:
    password_group = parser.add_mutually_exclusive_group()
    password_group.add_argument(
        "--password-env",
        metavar="NAME",
        help="Read the device password from environment variable NAME",
    )
    password_group.add_argument(
        "--password-file",
        type=Path,
        metavar="PATH",
        help="Read the device password from PATH",
    )
    password_group.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the device password from stdin",
    )


def read_password_source_args(args: argparse.Namespace) -> str | None:
    env_name = getattr(args, "password_env", None)
    if env_name:
        if env_name not in os.environ:
            raise ConfigError(f"Password environment variable is not set: {env_name}")
        return os.environ[env_name]

    password_file = getattr(args, "password_file", None)
    if password_file is not None:
        try:
            return Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise ConfigError(f"Failed to read password file {password_file}: {exc}") from exc

    if getattr(args, "password_stdin", False):
        return sys.stdin.read().rstrip("\r\n")

    return None


def non_negative_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def add_mount_wait_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mount-wait",
        type=non_negative_int_arg,
        default=DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
        metavar="SECONDS",
        help=f"Seconds each diskd.useVolume mount guard attempt waits for the volume to mount (default: {DEFAULT_APPLE_MOUNT_WAIT_SECONDS})",
    )


def add_no_wait_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-wait", action="store_true", help="Do not wait for the device to restart and come back after reboot")


def add_boolean_override_arguments(
    parser: argparse.ArgumentParser,
    *,
    dest: str,
    positive_flags: tuple[str, ...],
    negative_flags: tuple[str, ...],
    help: str = argparse.SUPPRESS,
    hidden_positive_flags: tuple[str, ...] = (),
    hidden_negative_flags: tuple[str, ...] = (),
) -> None:
    """Add an explicit true/false pair whose omitted value preserves config.

    Hidden flags are older spellings: they share the group, so any two
    contradictory spellings are refused, and they stay out of --help.
    """
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        *positive_flags,
        dest=dest,
        action="store_const",
        const=True,
        default=None,
        help=help,
    )
    group.add_argument(
        *negative_flags,
        dest=dest,
        action="store_const",
        const=False,
        help=argparse.SUPPRESS,
    )
    for flags, const in ((hidden_positive_flags, True), (hidden_negative_flags, False)):
        if flags:
            group.add_argument(*flags, dest=dest, action="store_const", const=const, help=argparse.SUPPRESS)


def json_text(data: object) -> str:
    return json.dumps(data, indent=2, sort_keys=True)


class _JsonModeStdout(io.TextIOBase):
    """sys.stdout while a command runs with --json.

    stdout then carries only the JSON document, which print_json writes to
    `json_stream`. Every other line, a failure message or a prompt included,
    goes to stderr, so a consumer parsing stdout never sees it.
    """

    def __init__(self, json_stream: TextIO) -> None:
        super().__init__()
        self.json_stream = json_stream

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        return sys.stderr.write(text)

    def flush(self) -> None:
        sys.stderr.flush()


@contextmanager
def json_mode_stdout(enabled: bool) -> Iterator[None]:
    if not enabled:
        yield
        return
    # A nested scope keeps writing the document to the outer scope's stream.
    with redirect_stdout(_JsonModeStdout(getattr(sys.stdout, "json_stream", sys.stdout))):
        yield


def print_json(data: object) -> None:
    stream = getattr(sys.stdout, "json_stream", sys.stdout)
    print(json_text(redact_sensitive_fields(data)), file=stream, flush=True)


def prefixed_logger(prefix: str, *, enabled: bool) -> LogCallback:
    if not enabled:
        return None

    def emit(message: str) -> None:
        print(f"[{prefix}] {message}", flush=True)

    return emit


def emit_progress(log: LogCallback, message: str) -> None:
    if log is not None:
        log(message)


def _confirm_suffix(default: bool) -> str:
    return "[Y/n]" if default else "[y/N]"


_ANYWAY_PROMPTS = {
    "install": "Install anyway?", "uninstall": "Uninstall anyway?", "repair": "Run fsck anyway?", "wipe": "Wipe anyway?",
}


def confirm_despite_failing_disk(
    evidence: DiskFailingEvidence | None, operation: str, *, yes: bool, command: str, update_fields,
) -> bool | None:
    """The preflight before an operation that may not fix a failing disk
    ("install", "uninstall", "repair" or "wipe"): None when nothing says the disk may
    be failing; else whether to go on, which --yes answers after printing the
    warning. update_fields records that it warned, and on what, for telemetry."""
    if evidence is None:
        return None
    update_fields(**disk_failing_fields(evidence, operation))
    # stderr, so a --json run's output stays JSON.
    print(f"Warning: {disk_failing_warning(evidence, operation, client='cli')}", file=sys.stderr, flush=True)
    if yes:
        return True
    return confirm(
        _ANYWAY_PROMPTS[operation],
        default=False,
        noninteractive_message=f"No answer was read for the failing-disk warning. Use `{command} --yes` to go on anyway.",
    )


def confirm_usb_disk(question: str, *, yes: bool, command: str) -> bool:
    """Whether to install on a USB disk in place of the internal one, which
    --yes answers after printing why (PayloadDiskChoice.question)."""
    # stderr, as for the failing-disk warning.
    print(f"Warning: {question}", file=sys.stderr, flush=True)
    if yes:
        return True
    return confirm(
        "Install on the USB disk?",
        default=False,
        noninteractive_message=f"No answer was read for the USB disk question. Use `{command} --yes` to go on anyway.",
    )


def confirm(
    prompt_text: str,
    *,
    default: bool,
    eof_default: bool | None = None,
    interrupt_default: bool | None = None,
    noninteractive_message: str | None = None,
) -> bool:
    while True:
        try:
            answer = read_terminal_line(
                f"{prompt_text} {_confirm_suffix(default)}: ",
                noninteractive_message=noninteractive_message,
            ).strip().lower()
        except EOFError:
            if eof_default is None:
                raise
            return eof_default
        except KeyboardInterrupt:
            if interrupt_default is not None:
                print()
                return interrupt_default
            raise

        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer 'y' or 'n'.")


def require_supported_device_compatibility(
    command_context,
    *,
    allow_unsupported: bool = False,
    json_output: bool = False,
) -> tuple[DeviceCompatibility, str]:
    compatibility = command_context.require_compatibility()
    compatibility_message = render_compatibility_message(compatibility)
    if not compatibility.supported:
        if not allow_unsupported:
            raise SystemExit(compatibility_message)
        if not json_output:
            print(f"Warning: {compatibility_message}")
            print("Continuing because --allow-unsupported was provided.")
    elif not json_output:
        print(compatibility_message)
    return compatibility, compatibility_message


def require_netbsd4_device_compatibility(
    command_context,
    *,
    command_name: str,
    json_output: bool = False,
    unsupported_message: str | None = None,
) -> tuple[DeviceCompatibility, str]:
    compatibility, compatibility_message = require_supported_device_compatibility(
        command_context,
        json_output=json_output,
    )
    netbsd4_payload = is_netbsd4_payload_family(compatibility.payload_family)
    command_context.update_fields(
        compatibility_supported=compatibility.supported,
        netbsd4_payload=netbsd4_payload,
    )
    if not netbsd4_payload:
        message = unsupported_message or f"{command_name} is only supported for NetBSD 4 AirPort storage devices."
        raise SystemExit(message)
    return compatibility, compatibility_message
