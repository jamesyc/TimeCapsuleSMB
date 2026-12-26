from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
import atexit
import hashlib
import math
import shlex
import shutil
import subprocess
import os
import re
import selectors
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from timecapsulesmb.transport import deadline
from timecapsulesmb.core.install import this_computer
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCannotForkError,
    SshClientConfigError,
    SshClientError,
    SshClientCrashedError as SshClientCrashedError,
    ssh_signal_error,
    SshCommandTimeout,
    SshConnectionLostError,
    SshConnectTimeout,
    SshError,
    SshLocalNetworkFilteredError,
    SshNetworkError,
    SshUploadTimeout,
    ends_cannot_fork,
    local_network_filtered_message,
    remote_command_error,
)

if TYPE_CHECKING:
    from timecapsulesmb.checks.home import HomeNetwork

from timecapsulesmb.core.process import popen_process, run_process

from .local import LOOPBACK_HOSTS, find_free_local_port, tcp_open
from .openssl_sha1 import sha1_signature_env
from .ssh_client import require_local_ssh


@dataclass
class SshConnection:
    host: str
    password: str
    ssh_opts: str
    # The network the device was reached on (checks.home), which copies of the
    # connection share.
    home: HomeNetwork | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class SshClientDiagnostics:
    text: str
    authenticated: bool
    error: SshError | None
    # (address, port) of each local forward address ssh could not listen on.
    unbound_forward_addresses: frozenset[tuple[str, int]] = frozenset()


# ssh's exit status when it failed itself; any other is the command's own.
SSH_FAILED_STATUS = 255
# ssh's lines when its ConnectTimeout runs out: on the TCP connection (macOS
# says "Operation timed out", Linux "Connection timed out"), or on the SSH
# banner exchange.
SSH_CONNECT_TIMEOUT_PATTERN = re.compile(
    r"ssh: connect to host .+ port \d+: (?:Operation|Connection) timed out|Connection timed out during banner exchange"
)
# A forward with no bind address listens on each loopback address the system
# has (ssh asks getaddrinfo for no host, so ::1 and 127.0.0.1). ssh logs each
# address whose socket(), bind() or listen() fails and carries on with the
# rest; only when none of them listens does it log the listen failure, and
# ExitOnForwardFailure then makes it exit. That happens on this computer
# before the device is asked anything.
SSH_FORWARD_ADDRESS_FAILURE_PATTERN = re.compile(r"(?:socket|bind|listen) \[(?P<address>[^\]]+)\]:(?P<port>\d+): ")
SSH_FORWARD_LISTEN_FAILURE_PATTERN = re.compile(r"channel_setup_fwd_listener_tcpip: cannot listen to port: (?P<port>\d+)$")
SSH_TRANSPORT_ERROR_PATTERNS = (
    "could not resolve hostname",
    "connection refused",
    "connection timed out",
    "no route to host",
    "connection closed by remote host",
    "kex_exchange_identification:",
    "ssh: ",
)
LEGACY_AIRPORT_MACS = (
    "hmac-sha1",
    "hmac-md5-96",
    "hmac-md5",
    "hmac-sha1-96",
    "hmac-ripemd160",
)

# Match only the socket error. "Permission denied" during authentication
# means the device answered. See SshLocalNetworkFilteredError for EBADF.
SSH_LOCAL_NETWORK_FILTERED_PATTERN = re.compile(
    r"ssh: connect to host \S+ port \d+: (?:Bad file descriptor|Operation not permitted|Permission denied)"
)
SSH_AUTH_FAILURE_PATTERNS = (
    re.compile(r"^Permission denied, please try again\.$", re.IGNORECASE),
    re.compile(r"^(?:.+:\s*)?Permission denied \([^\r\n()]+\)\.$", re.IGNORECASE),
)
SSH_STARTUP_CONFIG_ERROR_PATTERNS = (
    "bad configuration option",
    "couldn't open logfile",
    "illegal option -- e",
    "unknown option -- e",
)
SSH_CLIENT_LOG_PREFIX = "timecapsulesmb-ssh-"
# OpenSSL refused part of the key exchange. Against a Time Capsule that is
# its SHA-1 ssh-rsa signature, where openssl_sha1's config cannot take
# effect (FIPS mode, or a config of the user's own). The default policy is
# already overridden, so the advice adds SHA1 to whatever policy is set
# rather than replacing it with DEFAULT:SHA1.
SSH_LIBCRYPTO_FAILURE = "error in libcrypto"
SSH_SHA1_ALLOW_COMMAND = 'sudo update-crypto-policies --set "$(update-crypto-policies --show):SHA1"'
SSH_SHA1_REFUSED_MESSAGE = "This computer's OpenSSL refused the SHA-1 signature the Time Capsule's SSH server uses"
# Linux only: the command comes last, so copying it to the end of the line
# takes no full stop into the policy name.
SSH_SHA1_ALLOW_ADVICE = (
    "With an OPENSSL_CONF of your own, set rh-allow-sha1-signatures = yes in the section its alg_section "
    "names. Otherwise add SHA-1 to this computer's crypto policy (Fedora, RHEL and similar Linux) with: "
    f"{SSH_SHA1_ALLOW_COMMAND}"
)


def sha1_refused_message(line: str, *, platform: str | None = None) -> str:
    """The refused-signature error for ssh's log line. Only Red Hat's OpenSSL
    refuses SHA-1 signatures, so only Linux gets the crypto-policy advice."""
    message = f"{SSH_SHA1_REFUSED_MESSAGE} ({line})."
    if not (platform or sys.platform).startswith("linux"):
        return message
    return f"{message} {SSH_SHA1_ALLOW_ADVICE}"


# ssh runs this with each prompt; it answers the password from SSH_PASSWORD_ENV.
SSH_ASKPASS_PATH = Path(__file__).with_name("ssh-askpass")
SSH_PASSWORD_ENV = "TCAPSULE_SSH_PASSWORD"
# ssh logs this when SSH_ASKPASS cannot run; it then sends an empty password.
SSH_ASKPASS_EXEC_FAILURE = "ssh_askpass: exec("
# Uploads get at least their size at this rate. A Time Capsule that joins
# another Wi-Fi network can move the 10 MB smbd at 13-16 KB/s for hours.
UPLOAD_MIN_BYTES_PER_SECOND = 12288
# Every command shares one authenticated SSH connection per device. A new
# login costs about a second against a Time Capsule (key exchange on its CPU,
# then password authentication), a shared session about 40 ms, and a deploy
# runs nearly 200 commands. The first command authenticates and its ssh
# becomes the background master (ControlMaster=auto); while it lives, later
# commands open sessions over it, and once it is gone ssh logs in afresh.
# A master quits after ControlPersist idle seconds, when this process exits,
# and before every reboot request; ServerAlive ends one whose device vanished
# some other way. During an upload the device answers only when it opens more
# window, after each 1 MiB it takes in, so ServerAlive allows twice the time
# 1 MiB takes at the slowest upload rate allowed (180 s). A command over the
# master that times out stops it taking new sessions (_stop_master), so a
# dead link holds that one command, not every command until ServerAlive ends.
SSH_CONTROL_DIR_PREFIX = "tcsmb-ssh-"
SSH_CONTROL_PERSIST_SECONDS = 180
SSH_SERVER_ALIVE_INTERVAL_SECONDS = 15
SSH_SERVER_ALIVE_COUNT_MAX = math.ceil(2 * 1024 * 1024 / UPLOAD_MIN_BYTES_PER_SECOND / SSH_SERVER_ALIVE_INTERVAL_SECONDS)
# Added to the deadline of an ssh run that logs in, so the command's own
# deadline times the command. Apple's sshd looks the client up in DNS at
# every password login (client_hosts_line_command), 15 s or more per lookup
# when the DNS server never answers, and a Time Capsule that joins another
# Wi-Fi network can lose packets for seconds at a time, each loss doubling
# TCP's retransmission wait (1+2+4+8+16 s). It stays under sshd's default
# LoginGraceTime of 120 s. It is also ssh's ConnectTimeout, its own limit on
# the TCP connection, the SSH handshake and the key exchange: a device that
# is off then fails within it, as a timeout (SshConnectTimeout), rather than
# a command's deadline plus this.
SSH_LOGIN_SECONDS = 60
SSH_CONTROL_EXIT_TIMEOUT_SECONDS = 5
SSH_MASTER_CHECK_TIMEOUT_SECONDS = 5
# A session over a master never authenticates itself, so its log has no
# "Authenticated to" line; at DEBUG1 ssh logs this line for it instead.
SSH_MUX_SESSION_MARKER = "mux_client_request_session: master session id:"
REMOTE_COMMAND_SUMMARY_LIMIT = 500
SSH_ERROR_STDERR_LIMIT_BYTES = 65536
SSH_ERROR_STDOUT_PREFIX_BYTES = 8192
UPLOAD_SIZE_PROBE_TIMEOUT_SECONDS = 30
DEVICE_HOSTS_PATH = "/etc/hosts"


def client_hosts_line_command(hosts_path: str = DEVICE_HOSTS_PATH) -> str:
    """Return the shell prefix that maps this client's address in hosts_path.

    Apple's sshd looks up the client's hostname at every password login:
    NetBSD's allowed_user() calls get_canonical_hostname(1) for login.conf's
    host.allow and host.deny, whatever UseDNS says (OpenSSH 4.4 on NetBSD 4,
    5.9 on NetBSD 6). When the device's DNS server never answers, every login
    waits 15 seconds or more. The resolver reads /etc/hosts before DNS
    (hosts: files dns), so each command adds one line for the address sshd
    saw, named after it so the name maps back to it from the file too, and
    later logins from that address skip DNS.

    /etc/hosts is on the RAM root and Apple writes it fresh at boot, so the
    first command after any reboot waits once and adds the line again. Lines
    are only appended, never rewritten: Apple's lines and the manager's own
    mapping stay byte for byte, and a line lost to a concurrent rewrite comes
    back with the next command. Commands that start together before the line
    exists (doctor runs some in parallel) may each append it; the duplicates
    are harmless and go at reboot. The leading newline keeps a last line without
    one intact. Link-local addresses are skipped, since a hosts line cannot
    carry their scope. The prefix is silent and ends in ";", so the caller's
    command runs after it with its own stdin, output and exit status. It is a
    subshell for that: a redirected { } in the shell itself would also silence
    that shell's "Cannot fork", and a device without a process to spare would
    end the command with no word of why.
    """
    hosts = shlex.quote(hosts_path)
    return (
        "( _tc=${SSH_CLIENT%% *}\n"
        "case $_tc in ''|*%*|[Ff][Ee]80:*) ;;\n"
        f'*) case "\n$(cat {hosts})" in *"\n$_tc tcsmb-"*) ;;\n'
        f"""*) printf '\\n%s tcsmb-%s\\n' "$_tc" "$(echo "$_tc" | sed 's/[.:]/-/g')" >> {hosts} ;;\n"""
        "esac ;;\n"
        "esac ) </dev/null >/dev/null 2>&1; "
    )


CLIENT_HOSTS_LINE_COMMAND = client_hosts_line_command()


def _with_client_hosts_line(remote_cmd: str) -> str:
    return CLIENT_HOSTS_LINE_COMMAND + remote_cmd


def _summarize_remote_command(remote_cmd: str) -> str:
    summary = " ".join(remote_cmd.split())
    if len(summary) <= REMOTE_COMMAND_SUMMARY_LIMIT:
        return summary
    return summary[: REMOTE_COMMAND_SUMMARY_LIMIT - 3] + "..."


def _decode_remote_error_output(stderr: bytes, stdout: bytes = b"", *, include_stdout: bool = True) -> str:
    stderr_text = stderr[:SSH_ERROR_STDERR_LIMIT_BYTES].decode("utf-8", errors="replace")
    stdout_text = stdout[:SSH_ERROR_STDOUT_PREFIX_BYTES].decode("utf-8", errors="replace") if include_stdout else ""
    return stderr_text + stdout_text


def _failed_command_error(
    proc: subprocess.CompletedProcess[bytes], fallback: str, *, include_stdout: bool = True,
) -> SshError:
    """failed_run_error for a command whose stderr was kept apart."""
    if proc.returncode == SSH_FAILED_STATUS:
        return SshConnectionLostError()
    return remote_command_error(
        _decode_remote_error_output(proc.stderr, proc.stdout, include_stdout=include_stdout), fallback,
        stderr=proc.stderr[-SSH_ERROR_STDERR_LIMIT_BYTES:].decode("utf-8", errors="replace"),
    )


def _parse_no_matching_algorithm(line: str) -> SshAlgorithmNegotiationError | None:
    match = re.search(
        r"no matching (?P<algorithm>MAC|key exchange method|host key type) found\. "
        r"Their offer: (?P<offered>.+)$",
        line,
        re.IGNORECASE,
    )
    if match is None:
        return None
    raw_algorithm = match.group("algorithm").lower()
    algorithm = {
        "mac": "mac",
        "key exchange method": "kex",
        "host key type": "host_key",
    }[raw_algorithm]
    offered = tuple(item.strip() for item in match.group("offered").split(",") if item.strip())
    return SshAlgorithmNegotiationError(line, algorithm=algorithm, offered=offered)


def _classify_ssh_client_error_line(line: str) -> SshError | None:
    algorithm_error = _parse_no_matching_algorithm(line)
    if algorithm_error is not None:
        return algorithm_error

    lowered = line.lower()
    if lowered.endswith(SSH_LIBCRYPTO_FAILURE):
        return SshAlgorithmNegotiationError(
            sha1_refused_message(line),
            algorithm="signature",
            offered=(),
        )
    if "bad configuration option" in lowered:
        return SshClientConfigError(f"Connecting to the device failed, SSH error: {line}")
    if SSH_ASKPASS_EXEC_FAILURE in line:
        return SshClientConfigError(f"The SSH password helper could not run; reinstall TimeCapsuleSMB. ({line})")
    if SSH_LOCAL_NETWORK_FILTERED_PATTERN.fullmatch(line):
        return SshLocalNetworkFilteredError(f"{local_network_filtered_message()} ({line})")
    if SSH_CONNECT_TIMEOUT_PATTERN.fullmatch(line):
        return SshConnectTimeout(f"Timed out connecting to the device over SSH: {line}")
    if any(pattern in lowered for pattern in SSH_TRANSPORT_ERROR_PATTERNS):
        return SshNetworkError(f"Connecting to the device failed, SSH error: {line}")
    if any(pattern.fullmatch(line) for pattern in SSH_AUTH_FAILURE_PATTERNS):
        return SshAuthenticationError(line)
    return None


# OpenSSH 8.7 and later (Apple's bundled SSH on macOS 13+) add the method:
# 'Authenticated to device ([192.0.2.1]:22) using "password".'; 8.4 to 8.6
# end at the address. ssh logs it before it sets up any forward.
SSH_AUTHENTICATED_PATTERN = re.compile(r'Authenticated to .+ \((?:\[[^\]]+\]:\d+|via proxy)\)(?: using ".+")?\.')


def _is_authenticated_log_line(line: str) -> bool:
    return SSH_AUTHENTICATED_PATTERN.fullmatch(line) is not None


def parse_ssh_client_diagnostics(output: str) -> SshClientDiagnostics:
    authenticated = False
    auth_error: SshAuthenticationError | None = None
    other_error: SshError | None = None
    address_failures: list[tuple[str, int, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("debug1:") and SSH_MUX_SESSION_MARKER in line:
            # The master authenticated this session's connection.
            authenticated = True
            continue
        if not line or line.startswith(("debug1:", "debug2:", "debug3:")):
            continue
        if _is_authenticated_log_line(line):
            authenticated = True
        if (failed := SSH_FORWARD_ADDRESS_FAILURE_PATTERN.match(line)) is not None:
            address_failures.append((failed["address"], int(failed["port"]), line))
            continue
        if (listen := SSH_FORWARD_LISTEN_FAILURE_PATTERN.match(line)) is not None:
            # No address of this forward could listen; its address lines say why.
            reasons = "; ".join(text for _, port, text in address_failures if port == int(listen["port"]))
            error: SshError | None = SshClientError(
                f"{this_computer(capitalized=True)} could not listen on local port {listen['port']} for an SSH forward"
                + (f": {reasons}" if reasons else "")
            )
        else:
            error = _classify_ssh_client_error_line(line)
        if isinstance(error, SshAuthenticationError):
            auth_error = error
        elif error is not None and other_error is None:
            other_error = error
    return SshClientDiagnostics(
        text=output,
        authenticated=authenticated,
        error=other_error or (None if authenticated else auth_error),
        unbound_forward_addresses=frozenset((address, port) for address, port, _ in address_failures),
    )


def _classify_ssh_startup_error(output: str) -> SshClientConfigError | None:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        lowered = line.lower()
        if line and any(pattern in lowered for pattern in SSH_STARTUP_CONFIG_ERROR_PATTERNS):
            return SshClientConfigError(f"Connecting to the device failed, SSH error: {line}")
    return None


def _client_failure_detail(diagnostics: SshClientDiagnostics) -> str:
    ignored_prefixes = (
        "Authenticated to ",
        "Transferred: ",
        "Bytes per second: ",
        "Warning: Permanently added ",
    )
    lines = [
        line.strip()
        for line in diagnostics.text.splitlines()
        if line.strip()
        and not line.strip().startswith(("debug1:", "debug2:", "debug3:", *ignored_prefixes))
    ]
    return lines[-1] if lines else ""


@contextmanager
def _ssh_client_log_path():
    with tempfile.TemporaryDirectory(prefix=SSH_CLIENT_LOG_PREFIX, dir="/tmp") as directory:
        yield Path(directory) / "client.log"


def _read_ssh_client_diagnostics(path: Path) -> SshClientDiagnostics:
    try:
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    except OSError as exc:
        raise SshClientConfigError(f"Could not read SSH client diagnostics: {exc}") from exc
    return parse_ssh_client_diagnostics(text)


def _should_retry_password_auth(
    connection: SshConnection,
    diagnostics: SshClientDiagnostics,
    attempt: int,
) -> bool:
    return (
        bool(connection.password)
        and attempt < 2
        and not diagnostics.authenticated
        and isinstance(diagnostics.error, SshAuthenticationError)
    )


def _ssh_client_error_for_result(
    diagnostics: SshClientDiagnostics,
    *,
    returncode: int,
    startup_output: str,
) -> SshError | None:
    if diagnostics.error is not None:
        return diagnostics.error
    if not diagnostics.text:
        startup_error = _classify_ssh_startup_error(startup_output)
        if startup_error is not None:
            return startup_error
    if returncode == SSH_FAILED_STATUS and not diagnostics.authenticated:
        detail = _client_failure_detail(diagnostics)
        return SshConnectionLostError(detail or startup_output.strip())
    return None


@lru_cache(maxsize=None)
def _ssh_option_supported(option_name: str) -> bool:
    try:
        proc = run_process(
            ["ssh", "-F", "/dev/null", "-G", "localhost", "-o", f"{option_name}=+ssh-rsa"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError:
        return False
    stderr = proc.stderr or ""
    return proc.returncode == 0 and "Bad configuration option" not in stderr


@lru_cache(maxsize=None)
def _local_ssh_macs() -> tuple[str, ...]:
    try:
        proc = run_process(
            ["ssh", "-Q", "mac"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
    except OSError:
        return ()
    if proc.returncode != 0:
        return ()
    return tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _legacy_airport_macs_supported_locally() -> tuple[str, ...]:
    available = set(_local_ssh_macs())
    return tuple(mac for mac in LEGACY_AIRPORT_MACS if mac in available)


def _tokens_include_mac_option(tokens: list[str]) -> bool:
    i = 0
    while i < len(tokens):
        token = tokens[i]
        lowered = token.lower()
        if lowered == "-m" or (lowered.startswith("-m") and lowered != "-m"):
            return True
        if lowered == "-o" and i + 1 < len(tokens) and tokens[i + 1].lower().startswith("macs="):
            return True
        if lowered.startswith("-omacs="):
            return True
        i += 1
    return False


_TRANSPORT_OWNED_SSH_OPTIONS = {
    "controlmaster",
    "controlpath",
    "controlpersist",
    "exitonforwardfailure",
    "forwardagent",
    "forwardx11",
    "forwardx11trusted",
    "loglevel",
    "logverbose",
    "numberofpasswordprompts",
    "requesttty",
    "stdinnull",
}
_TRANSPORT_OWNED_SHORT_FLAGS = set("qvytTnAaXYx")
_SSH_NO_ARGUMENT_SHORT_FLAGS = set("46AaCfGgKkMNnqsTtVvXxYyZ")


def _ssh_option_name(option: str) -> str:
    return option.casefold().replace("=", " ", 1).split(None, 1)[0]


def _without_transport_owned_tokens(tokens: list[str]) -> list[str]:
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in {"-E", "-F", "-S"}:
            i += 2
            continue
        if token.startswith(("-E", "-F", "-S")) and len(token) > 2:
            i += 1
            continue
        if token == "-o":
            option = tokens[i + 1] if i + 1 < len(tokens) else ""
            if _ssh_option_name(option) in _TRANSPORT_OWNED_SSH_OPTIONS:
                i += 2
                continue
            kept.extend((token, option))
            i += 2
            continue
        if token.startswith("-o") and _ssh_option_name(token[2:]) in _TRANSPORT_OWNED_SSH_OPTIONS:
            i += 1
            continue
        if token.startswith("-") and len(token) > 1 and set(token[1:]) <= _SSH_NO_ARGUMENT_SHORT_FLAGS:
            remaining = "".join(char for char in token[1:] if char not in _TRANSPORT_OWNED_SHORT_FLAGS)
            if remaining:
                kept.append("-" + remaining)
            i += 1
            continue
        kept.append(token)
        i += 1
    return kept


def _normalize_ssh_tokens(ssh_opts: str) -> list[str]:
    tokens = _without_transport_owned_tokens(shlex.split(ssh_opts))
    rewritten = tokens
    if not _ssh_option_supported("PubkeyAcceptedAlgorithms") and _ssh_option_supported("PubkeyAcceptedKeyTypes"):
        rewritten = []
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token == "-o" and i + 1 < len(tokens):
                value = tokens[i + 1]
                if value.startswith("PubkeyAcceptedAlgorithms="):
                    value = value.replace("PubkeyAcceptedAlgorithms=", "PubkeyAcceptedKeyTypes=", 1)
                rewritten.extend([token, value])
                i += 2
                continue
            if token.startswith("-oPubkeyAcceptedAlgorithms="):
                rewritten.append(token.replace("-oPubkeyAcceptedAlgorithms=", "-oPubkeyAcceptedKeyTypes=", 1))
            else:
                rewritten.append(token)
            i += 1

    expanded: list[str] = []
    i = 0
    while i < len(rewritten):
        token = rewritten[i]
        if token == "-i" and i + 1 < len(rewritten):
            expanded.extend([token, os.path.expanduser(rewritten[i + 1])])
            i += 2
            continue
        if token.startswith("-oIdentityFile="):
            expanded.append("-oIdentityFile=" + os.path.expanduser(token.split("=", 1)[1]))
            i += 1
            continue
        if token == "-o" and i + 1 < len(rewritten) and rewritten[i + 1].startswith("IdentityFile="):
            expanded.extend([token, "IdentityFile=" + os.path.expanduser(rewritten[i + 1].split("=", 1)[1])])
            i += 2
            continue
        expanded.append(token)
        i += 1
    if not _tokens_include_mac_option(expanded):
        legacy_macs = _legacy_airport_macs_supported_locally()
        if legacy_macs:
            expanded.extend(["-o", f"MACs=+{','.join(legacy_macs)}"])
    return expanded


_KEY_SOURCE_OPTIONS = {
    "identityfile",
    "identityagent",
    "certificatefile",
    "pkcs11provider",
    "securitykeyprovider",
}
_PUBKEY_ENABLED_VALUES = {"yes", "unbound", "host-bound"}


def _ssh_option_assignments(tokens: list[str]) -> Iterator[tuple[str, str]]:
    tokens = iter(tokens)
    for token in tokens:
        if token == "-o":
            option = next(tokens, "")
        elif token.startswith("-o"):
            option = token[2:]
        else:
            continue

        parts = option.casefold().replace("=", " ", 1).split(None, 1)
        if len(parts) == 2:
            yield parts[0], parts[1]


def _tokens_request_public_key_auth(tokens: list[str]) -> bool:
    for index, token in enumerate(tokens):
        if token in {"-i", "-I"}:
            value = tokens[index + 1] if index + 1 < len(tokens) else ""
        elif token[:2] in {"-i", "-I"}:
            value = token[2:]
        else:
            continue

        if value and value.casefold() != "none":
            return True

    return any(
        (name in _KEY_SOURCE_OPTIONS and value != "none")
        or (name == "pubkeyauthentication" and value in _PUBKEY_ENABLED_VALUES)
        or (
            name == "preferredauthentications"
            and "publickey" in re.split(r"\s*,\s*", value)
        )
        or (name == "batchmode" and value == "yes")
        for name, value in _ssh_option_assignments(tokens)
    )


_control_lock = threading.Lock()
_control_dir: str | None = None
# Control socket path -> device host, for closing a device's master.
_control_hosts: dict[str, str] = {}


def _control_path(connection: SshConnection) -> str:
    """Return this process's master socket path for the connection.

    The name covers the password and options too, so a command never rides on
    a master that another password or option set authenticated: a password
    check must log in itself. The private directory is short because macOS
    limits socket paths to 104 bytes.
    """
    global _control_dir
    key = hashlib.sha256(
        "\0".join((connection.host, connection.ssh_opts, connection.password)).encode("utf-8")
    ).hexdigest()[:16]
    with _control_lock:
        if _control_dir is None:
            _control_dir = tempfile.mkdtemp(prefix=SSH_CONTROL_DIR_PREFIX, dir="/tmp")
            atexit.register(close_ssh_masters)
        path = os.path.join(_control_dir, key)
        _control_hosts[path] = endpoint_host(connection.host)
    return path


def close_ssh_masters(host: str | None = None) -> None:
    """Close this process's shared SSH connections, to `host` or to every device.

    Call before anything that drops the device's SSH connections, such as a
    reboot: a master left to a rebooting device would hold the next commands
    until ServerAlive gives up on it.
    """
    global _control_dir
    wanted = endpoint_host(host) if host is not None else None
    with _control_lock:
        paths = [path for path, path_host in _control_hosts.items() if wanted is None or path_host == wanted]
        for path in paths:
            del _control_hosts[path]
        directory = None
        if wanted is None:
            # The directory goes too; the next shared command makes a new one.
            directory, _control_dir = _control_dir, None
    for path in paths:
        if os.path.exists(path):
            _master_control(path, "exit", SSH_CONTROL_EXIT_TIMEOUT_SECONDS)
    if directory is not None:
        shutil.rmtree(directory, ignore_errors=True)


def ssh_master_alive(connection: SshConnection) -> bool:
    """Whether the device's shared SSH connection is still up.

    A session over the master never touches the network itself, so a lost
    connection (this computer slept, the link dropped, the device went away)
    always takes the master with it. A remote shell killed by a signal also
    makes ssh exit 255, but leaves the master running. A check that cannot run
    counts as alive. A command on another thread can open a new master once the
    old one is gone; that also reads as alive. It assumes the connection's
    commands run over a master: every shared command does (ControlMaster=auto),
    and close_ssh_masters only runs before a reboot or at exit.
    """
    status = _master_control(_control_path(connection), "check", SSH_MASTER_CHECK_TIMEOUT_SECONDS)
    return status is None or status == 0


def _stop_master(connection: SshConnection) -> None:
    """Stop the device's master taking new sessions, after a command over it
    timed out: its link may be dead, and ServerAlive would hold every later
    command for minutes. Sessions still open over it, such as the migrator's,
    keep running; the master exits after the last one, and the next command
    logs in afresh (ssh -O stop removes the socket)."""
    path = _control_path(connection)
    if os.path.exists(path):
        _master_control(path, "stop", SSH_CONTROL_EXIT_TIMEOUT_SECONDS)


def _master_control(path: str, operation: str, timeout: int) -> int | None:
    """`ssh -O operation` (exit, check or stop) on the master at `path`: its
    exit status, or None when it could not run in time."""
    try:
        return run_process(
            ["ssh", "-F", "/dev/null", "-o", f"ControlPath={path}", "-O", operation, "tcsmb-master"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def _with_login_allowance(connection: SshConnection, timeout: int | None, *, shared: bool) -> int | None:
    """`timeout` plus SSH_LOGIN_SECONDS when this run logs in.

    A shared run logs in when the device has no master socket yet. A master
    removes its socket when it exits, so a missing socket means a login; a
    socket left by a killed master makes ssh log in without the allowance.
    """
    if timeout is None:
        return None
    if shared and os.path.exists(_control_path(connection)):
        return timeout
    return timeout + SSH_LOGIN_SECONDS


def _connection_ssh_args(
    connection: SshConnection,
    *,
    client_log: Path,
    stdin_null: bool,
    shared: bool = False,
    tty: bool = False,
) -> list[str]:
    """Return config-isolated SSH args with transport-owned session behavior.

    `shared` sends the command over the device's shared connection; `tty`
    gives the remote command a terminal.
    """
    tokens = _normalize_ssh_tokens(connection.ssh_opts)

    if not connection.password:
        auth_args = ["-o", "BatchMode=yes"]
    elif _tokens_request_public_key_auth(tokens):
        auth_args = []
    else:
        # Avoid passphrase prompts from unintended default keys while preserving
        # explicit key configuration and keyboard-interactive password servers.
        auth_args = ["-o", "PubkeyAuthentication=no"]

    if shared:
        session_args = [
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={_control_path(connection)}",
            "-o", f"ControlPersist={SSH_CONTROL_PERSIST_SECONDS}",
        ]
        # After the user's options (TC_SSH_OPTS), which may set their own:
        # ssh takes an option's first value.
        keepalive_args = [
            "-o", f"ServerAliveInterval={SSH_SERVER_ALIVE_INTERVAL_SECONDS}",
            "-o", f"ServerAliveCountMax={SSH_SERVER_ALIVE_COUNT_MAX}",
        ]
    else:
        session_args = ["-S", "none"]
        keepalive_args = []

    return [
        "-F", "/dev/null",
        "-o", f"LogLevel={'DEBUG1' if shared else 'VERBOSE'}",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ExitOnForwardFailure=yes",
        *auth_args,
        *tokens,
        "-o", f"ConnectTimeout={SSH_LOGIN_SECONDS}",
        *keepalive_args,
        "-E", str(client_log),
        *session_args,
        "-tt" if tty else "-T",
        "-a",
        "-x",
        *(["-n"] if stdin_null else []),
    ]


def _ssh_env(connection: SshConnection) -> dict[str, str] | None:
    """ssh's environment, or None to inherit ours.

    ssh asks SSH_ASKPASS for every prompt when SSH_ASKPASS_REQUIRE is force
    (OpenSSH 8.4+), so it needs no terminal and starts like any other program.
    Only this child's copy holds the password. Where Red Hat's OpenSSL
    refuses SHA-1 signatures, ssh gets an OpenSSL config that allows them
    (openssl_sha1), with or without a password: the refusal fails the key
    exchange before any login.
    """
    extra = sha1_signature_env(os.environ)
    if connection.password:
        extra.update({
            "SSH_ASKPASS": str(SSH_ASKPASS_PATH),
            "SSH_ASKPASS_REQUIRE": "force",
            SSH_PASSWORD_ENV: connection.password,
        })
    if not extra:
        return None
    return {**os.environ, **extra}


def _output_line(raw: bytes) -> str:
    # A remote terminal ends its lines with \r\n.
    return raw.rstrip(b"\r").decode("utf-8", errors="replace")


def _stream_process(
    cmd: list[str],
    *,
    env: dict[str, str] | None,
    timeout: int | None,
    on_line: Callable[[str], None],
    join_stderr: bool,
) -> subprocess.CompletedProcess[bytes]:
    """Run cmd, passing each line of its stdout to on_line as it arrives.

    `join_stderr` sends stderr down stdout; otherwise it is returned apart.
    Returns all of the output, as run_process does; a final line without a
    newline is passed on at the end.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    chunks: dict[int, list[bytes]] = {}
    pending = b""
    with popen_process(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if join_stderr else subprocess.PIPE, env=env,
    ) as process:
        try:
            streams = [stream for stream in (process.stdout, process.stderr) if stream is not None]
            chunks = {stream.fileno(): [] for stream in streams}
            stdout_fd = streams[0].fileno()
            with selectors.DefaultSelector() as selector:
                for stream in streams:
                    selector.register(stream, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    for key, _events in selector.select(remaining):
                        data = os.read(key.fd, 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                            continue
                        chunks[key.fd].append(data)
                        if key.fd != stdout_fd:
                            continue
                        *lines, pending = (pending + data).split(b"\n")
                        for line in lines:
                            on_line(_output_line(line))
            if pending:
                on_line(_output_line(pending))
            process.wait(None if deadline is None else max(deadline - time.monotonic(), 0))
        except BaseException:
            process.kill()
            process.wait()
            raise
    outputs = [b"".join(parts) for parts in chunks.values()]
    return subprocess.CompletedProcess(
        process.args, process.returncode, outputs[0], None if join_stderr else outputs[1],
    )


def _run_ssh(
    connection: SshConnection,
    remote_cmd: str,
    *,
    input_bytes: bytes | None = None,
    merge_stderr: bool = False,
    timeout: int | None,
    timeout_message: str,
    shared: bool = True,
    tty: bool = False,
    on_line: Callable[[str], None] | None = None,
    logs_in: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run one remote command over the device's shared SSH connection.

    `shared=False` logs in on a connection of its own instead. `tty` runs the
    command on a remote terminal, whose \r\n line endings are returned as
    \n. The terminal joins the command's stderr to its stdout, so ssh's own
    stderr ("Shared connection to ... closed.") stays apart even with
    `merge_stderr`. `on_line` receives each line of the joined output as it
    arrives; it needs `merge_stderr` and no input. `logs_in=False` is for a
    run meant to be turned away: `timeout` is all it gets.

    ssh sends it over the live master, or logs in itself and becomes the
    master (ControlMaster=auto), so the command runs once either way. A
    rejected login is retried: the remote command never started, so it cannot
    run twice. NetBSD 4 devices sometimes refuse the right password while
    busy. Any other failure is returned or raised at once.
    """
    if on_line is not None and (input_bytes is not None or not merge_stderr):
        raise ValueError("on_line needs merge_stderr and no input")
    stdin_kwargs: dict[str, object] = (
        {"stdin": subprocess.DEVNULL} if input_bytes is None else {"input": input_bytes}
    )
    executable = require_local_ssh() if connection.password else "ssh"
    join_stderr = merge_stderr and not tty
    if logs_in:
        timeout = _with_login_allowance(connection, timeout, shared=shared)
    attempt = 0
    while True:
        with _ssh_client_log_path() as client_log:
            cmd = [
                executable,
                *_connection_ssh_args(
                    connection,
                    client_log=client_log,
                    stdin_null=input_bytes is None,
                    shared=shared,
                    tty=tty,
                ),
                connection.host,
                _with_client_hosts_line(remote_cmd),
            ]
            remaining = deadline.cap(timeout)
            try:
                if on_line is None:
                    proc = run_process(
                        cmd,
                        **stdin_kwargs,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT if join_stderr else subprocess.PIPE,
                        env=_ssh_env(connection),
                        timeout=remaining,
                        check=False,
                    )
                else:
                    proc = _stream_process(
                        cmd, env=_ssh_env(connection), timeout=remaining, on_line=on_line, join_stderr=join_stderr,
                    )
            except subprocess.TimeoutExpired as exc:
                diagnostics = _read_ssh_client_diagnostics(client_log)
                if diagnostics.error is not None:
                    raise diagnostics.error
                if shared:
                    _stop_master(connection)
                raise SshCommandTimeout(timeout_message) from exc
            except OSError as exc:
                raise SshClientConfigError(f"Could not start local SSH client: {exc}") from exc
            diagnostics = _read_ssh_client_diagnostics(client_log)
        if tty:
            proc.stdout = proc.stdout.replace(b"\r\n", b"\n")
        if proc.returncode < 0:
            raise ssh_signal_error(-proc.returncode)
        client_error = _ssh_client_error_for_result(
            diagnostics,
            returncode=proc.returncode,
            startup_output=_decode_remote_error_output(
                proc.stdout if join_stderr else proc.stderr, include_stdout=False
            ),
        )
        if client_error is None:
            return proc
        if not _should_retry_password_auth(connection, diagnostics, attempt):
            raise client_error
        attempt += 1
        deadline.sleep(1, time.sleep)


def run_ssh(
    connection: SshConnection,
    remote_cmd: str,
    *,
    check: bool = True,
    timeout: int = 120,
    tty: bool = False,
    on_line: Callable[[str], None] | None = None,
    logs_in: bool = True,
    name: str | None = None,
    raise_no_answer: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command and return its stdout and stderr joined, as text.

    How it ends:

        it ran, exit 0                      returned
        it ran and failed                   SshError; returned with check=False
        the device could not start it       SshCannotForkError, with check=False
                                            too (see below)
        the session was lost partway,       SshConnectionLostError, the same
        or the shell was killed (255)
        no answer in time                   SshCommandTimeout
        the session never came up           another TransportError

    A command that was not started or did not finish says nothing of what was
    asked, so no caller can take it for an answer. raise_no_answer=False with
    check=False returns it, for a command whose output is what the caller
    judges.

    `tty`, `on_line` and `logs_in` are _run_ssh's: a program that buffers its
    output on a pipe writes each line at once on a terminal. `name` is what a
    timeout calls the command, when its shell text would say less.
    """
    proc = _run_ssh(
        connection,
        remote_cmd,
        merge_stderr=True,
        timeout=timeout,
        timeout_message=f"Timed out waiting for ssh command to finish: {name or _summarize_remote_command(remote_cmd)}",
        tty=tty,
        on_line=on_line,
        logs_in=logs_in,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise failed_run_error(proc.returncode, stdout)
    if raise_no_answer and (
            proc.returncode == SSH_FAILED_STATUS or proc.returncode != 0 and ends_cannot_fork(stdout)):
        raise failed_run_error(proc.returncode, stdout)
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout=stdout, stderr="")


def failed_run_error(returncode: int, output: str) -> SshError:
    """The error run_ssh raises for this status and output."""
    if returncode == SSH_FAILED_STATUS:
        return SshConnectionLostError()
    return remote_command_error(output, f"ssh command failed with rc={returncode}")


def run_ssh_input(
    connection: SshConnection,
    remote_cmd: str,
    *,
    input_bytes: bytes = b"",
    timeout: int | None = 120,
    raw_remote_status: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Send a bounded request, keeping stdout and logs separate.

    raw_remote_status returns a nonzero remote status instead of raising,
    except for a command the device could not start (see run_ssh).
    """
    proc = _run_ssh(
        connection, remote_cmd, input_bytes=input_bytes, timeout=timeout,
        timeout_message=f"Timed out waiting for ssh command to finish: {_summarize_remote_command(remote_cmd)}",
    )
    if proc.returncode:
        error = _failed_command_error(proc, f"ssh command failed with rc={proc.returncode}")
        if not raw_remote_status or isinstance(error, SshCannotForkError):
            raise error
    return proc


def run_ssh_capture_bytes(connection: SshConnection, remote_cmd: str, *, timeout: int = 120) -> bytes:
    """Run a remote command over SSH and return raw stdout bytes, such as a firmware bank."""
    proc = _run_ssh(
        connection,
        remote_cmd,
        timeout=timeout,
        timeout_message=f"Timed out waiting for ssh command to finish: {_summarize_remote_command(remote_cmd)}",
    )
    if proc.returncode != 0:
        raise _failed_command_error(proc, f"ssh command failed with rc={proc.returncode}", include_stdout=False)
    return proc.stdout


@contextmanager
def ssh_local_forward(
    connection: SshConnection,
    *,
    remote_host: str,
    remote_port: int,
    ready_timeout: int = 20,
) -> Iterator[tuple[str, int]]:
    """Forward a free port on this computer's loopback to remote_host:remote_port
    as the device sees it; yields (loopback address, port) to connect to."""
    deadline.cap(None)
    try:
        local_port = find_free_local_port()
    except OSError as exc:
        raise SshClientError(f"{this_computer(capitalized=True)} has no free local port for the SSH tunnel: {exc}") from exc
    with _ssh_client_log_path() as client_log:
        # A tunnel keeps its own connection: a forward opened through a
        # master belongs to the master and would outlive this tunnel.
        cmd = [
            require_local_ssh() if connection.password else "ssh",
            *_connection_ssh_args(connection, client_log=client_log, stdin_null=True),
            "-N",
            "-L",
            f"{local_port}:{remote_host}:{remote_port}",
            connection.host,
        ]
        try:
            child = popen_process(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                # ssh logs to client_log; only a startup error comes here.
                stderr=subprocess.PIPE,
                env=_ssh_env(connection),
            )
        except OSError as exc:
            raise SshClientConfigError(f"Could not start local SSH client: {exc}") from exc
        try:
            # A tunnel always logs in on a connection of its own.
            ready_by = time.monotonic() + deadline.cap(ready_timeout + SSH_LOGIN_SECONDS)
            while True:
                diagnostics = _read_ssh_client_diagnostics(client_log)
                if diagnostics.error is not None:
                    raise diagnostics.error
                returncode = child.poll()
                if returncode is not None:
                    if returncode < 0:
                        raise ssh_signal_error(-returncode)
                    startup_output = child.stderr.read().decode("utf-8", errors="replace") if child.stderr else ""
                    startup_error = _classify_ssh_startup_error(startup_output) if not diagnostics.text else None
                    if startup_error is not None:
                        raise startup_error
                    raise SshError(
                        _client_failure_detail(diagnostics)
                        or startup_output.strip()
                        or "ssh tunnel exited before becoming ready"
                    )
                listening = _forward_listening_address(diagnostics, local_port)
                if listening is not None:
                    break
                if time.monotonic() >= ready_by:
                    # A timeout like a command's: the device did not answer the
                    # login in time, and gets the same guidance.
                    raise SshCommandTimeout(
                        "Timed out waiting for ssh tunnel to become ready: "
                        f"localhost:{local_port} -> {remote_host}:{remote_port} via {connection.host}"
                    )
                time.sleep(deadline.cap(0.2))
            deadline.cap(None)
            yield listening, local_port
        finally:
            child.terminate()
            try:
                child.wait(timeout=deadline.cap(SSH_CONTROL_EXIT_TIMEOUT_SECONDS))
            except (subprocess.TimeoutExpired, deadline.Expired):
                child.kill()
                child.wait()
            if child.stderr is not None:
                child.stderr.close()


def _forward_listening_address(diagnostics: SshClientDiagnostics, port: int) -> str | None:
    """The loopback address on which ssh's forward of `port` answers, if any.

    ssh binds its forwards only after it logs in, so a connection before then
    reaches some other program, as does one to an address ssh logged it could
    not listen on. ssh logs nothing when a bind succeeds, so a program that
    takes the port in the moment between ssh's login and its bind would pass
    for ssh's listener; find_free_local_port makes that unlikely.
    """
    if not diagnostics.authenticated:
        return None
    return next(
        (
            address for address in LOOPBACK_HOSTS
            if (address, port) not in diagnostics.unbound_forward_addresses and tcp_open(address, port, timeout=0.2)
        ),
        None,
    )


def upload_timeout_seconds(size: int, timeout: int) -> int:
    """How long an upload of `size` bytes may take: `timeout`, or longer at UPLOAD_MIN_BYTES_PER_SECOND."""
    return max(timeout, size // UPLOAD_MIN_BYTES_PER_SECOND)


def _remote_size(connection: SshConnection, quoted_dest: str) -> int | None:
    # A connection of its own: the shared one can still be sending up to the
    # ssh window (2 MiB) of the abandoned upload, a minute on a slow link.
    script = f'set -- $(ls -l {quoted_dest}) && echo "$5"'
    try:
        proc = _run_ssh(
            connection,
            f"/bin/sh -c {shlex.quote(script)}",
            timeout=UPLOAD_SIZE_PROBE_TIMEOUT_SECONDS,
            timeout_message="Timed out reading an upload's size",
            shared=False,
        )
    except SshError:
        return None
    sizes = re.findall(rb"^\s*([0-9]+)\s*$", proc.stdout, flags=re.MULTILINE)
    return int(sizes[-1]) if proc.returncode == 0 and sizes else None


def upload_file(connection: SshConnection, src: Path, dest: str, *, timeout: int = 120) -> None:
    """Write src to dest on the device and check the written size.

    dd gathers the pipe's short reads into 1 MiB writes: NetBSD 4 mounts
    /mnt/Flash synchronously, so every write is a flash write, and cat's small
    ones took the 333 KB service 124 s against 99 s. The same command prints
    the size the device then has, so a short file fails here.

    A slow disk or Wi-Fi link can move the 10 MB smbd at tens of KB/s, so the
    timeout grows with the file (upload_timeout_seconds). A timeout reports how
    much reached the device.
    """
    quoted_dest = shlex.quote(dest)
    remote_script = f'dd of={quoted_dest} ibs=65536 obs=1048576 && set -- $(ls -l {quoted_dest}) && echo "$5"'
    expected_size = src.stat().st_size
    remote_cmd = f"/bin/sh -c {shlex.quote(remote_script)}"
    message = f"Timed out copying {src.name} to remote path {dest} over SSH"
    started = time.monotonic()
    try:
        proc = _run_ssh(
            connection,
            remote_cmd,
            input_bytes=src.read_bytes(),
            timeout=upload_timeout_seconds(expected_size, timeout),
            timeout_message=message,
        )
    except SshCommandTimeout as exc:
        elapsed = time.monotonic() - started
        on_device = _remote_size(connection, quoted_dest)
        reached = "unknown" if on_device is None else str(on_device)
        raise SshUploadTimeout(
            f"{message} ({reached} of {expected_size} bytes reached the device)",
            bytes_on_device=on_device, elapsed_sec=elapsed,
        ) from exc
    if proc.returncode != 0:
        raise _failed_command_error(
            proc, f"SSH upload failed for {src.name} to remote path {dest} with rc={proc.returncode}")
    sizes = re.findall(rb"^\s*([0-9]+)\s*$", proc.stdout, flags=re.MULTILINE)
    actual_size = int(sizes[-1]) if sizes else None
    if actual_size != expected_size:
        raise SshError(
            f"upload verification failed for {src.name} -> {dest}: expected {expected_size} bytes, "
            f"got {actual_size if actual_size is not None else 'unknown'} bytes"
        )
