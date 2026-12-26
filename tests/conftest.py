from __future__ import annotations

from unittest import mock

import pytest

# Native children close every descriptor up to the soft limit, which macOS can
# set above a million: about 0.1 s per child. `make test` runs pytest under
# `ulimit -n 256`; give a direct pytest run the same limit.
OPEN_FILE_LIMIT = 256


def pytest_configure(config: pytest.Config) -> None:
    import os
    import resource

    # Set this before urllib builds its default opener. Proxy tests can opt in.
    os.environ["no_proxy"] = os.environ["NO_PROXY"] = "*"

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft > OPEN_FILE_LIMIT:
        resource.setrlimit(resource.RLIMIT_NOFILE, (OPEN_FILE_LIMIT, hard))

    # Native test objects for the whole run (tests/native/build.py). xdist
    # workers inherit the variable, so they share one directory, which goes
    # when the run ends.
    if not hasattr(config, "workerinput") and "TC_NATIVE_OBJECT_DIR" not in os.environ:
        import tempfile

        config._tc_native_objects = os.environ["TC_NATIVE_OBJECT_DIR"] = tempfile.mkdtemp(prefix="tc-native-objects-")


def pytest_unconfigure(config: pytest.Config) -> None:
    objects = getattr(config, "_tc_native_objects", None)
    if objects:
        import os
        import shutil

        shutil.rmtree(objects, ignore_errors=True)
        os.environ.pop("TC_NATIVE_OBJECT_DIR", None)


def selected_shard() -> tuple[int, int] | None:
    """TC_TEST_SHARD=N/COUNT: this run's share of the tests, for CI jobs that
    split one suite."""
    import os

    value = os.environ.get("TC_TEST_SHARD")
    if not value:
        return None
    index, _, count = value.partition("/")
    if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
        raise pytest.UsageError(f"TC_TEST_SHARD must be N/COUNT with 1 <= N <= COUNT, not {value!r}")
    return int(index), int(count)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = selected_shard()
    if shard is None:
        return
    import zlib

    # By test, not by file: test_manager.py alone is most of the native suite.
    # crc32, unlike hash(), is the same in every xdist worker, which must all
    # collect the same tests.
    index, count = shard
    kept, dropped = [], []
    for item in items:
        (kept if zlib.crc32(item.nodeid.encode()) % count == index - 1 else dropped).append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=dropped)


@pytest.fixture(autouse=True)
def block_unmocked_telemetry_posts(monkeypatch: pytest.MonkeyPatch):
    post_mock = mock.Mock(side_effect=AssertionError("tests must not send telemetry"))
    monkeypatch.setattr("timecapsulesmb.telemetry.http_post_json", post_mock)
    yield
    post_mock.assert_not_called()


@pytest.fixture(autouse=True)
def run_as_the_cli(monkeypatch: pytest.MonkeyPatch):
    # TCAPSULE_CLIENT says who runs the code (core.install): the macOS app
    # gets its Local Network checks, and Homebrew's wrapper gets `tcapsule`
    # in messages. A value left in the shell would change both, so each test
    # starts as the CLI from a checkout; one that runs as the app or Homebrew
    # sets it.
    monkeypatch.delenv("TCAPSULE_CLIENT", raising=False)
    yield


@pytest.fixture(autouse=True)
def hide_host_crypto_policy(monkeypatch: pytest.MonkeyPatch):
    # On Fedora and RHEL the host's OpenSSL refuses SHA-1 signatures, which
    # gives every ssh child an OpenSSL config and doctor another check.
    # Tests see neither the host's distribution nor its policy unless they
    # pass their own paths.
    import os
    from pathlib import Path

    missing = Path(os.devnull) / "missing"
    monkeypatch.setattr("timecapsulesmb.transport.openssl_sha1.OS_RELEASE_PATH", missing)
    monkeypatch.setattr("timecapsulesmb.transport.openssl_sha1.CRYPTO_POLICY_OPENSSL_PATH", missing)
    yield


@pytest.fixture(autouse=True)
def refuse_unlisted_stages(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # The app shows a stage without a policy by its bare name: its title is
    # checked only for the listed ones (test_stage_titles.py). Collected, since
    # an operation would report an error raised here as its own.
    from timecapsulesmb.app import events

    listed, unlisted = events.stage_policy, []

    def policy(operation: str, stage: str):
        found = listed(operation, stage)
        if found is None:
            unlisted.append((operation, stage))
        return found

    monkeypatch.setattr(events, "stage_policy", policy)
    yield
    if request.node.get_closest_marker("unlisted_stages") is None:
        assert unlisted == [], "stages without a policy in app/stage_policy.py"


@pytest.fixture(autouse=True)
def block_real_keep_awake(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # Device commands hold off macOS sleep with a real caffeinate child.
    # Only tests marked real_keep_awake may start one.
    if request.node.get_closest_marker("real_keep_awake") is None:
        monkeypatch.setattr("timecapsulesmb.core.keep_awake._start_caffeinate", lambda: None)
    yield


@pytest.fixture(autouse=True)
def block_real_adisk_recheck(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # A verified start makes this Mac re-check its cached Bonjour record for the
    # device over SSH and through libSystem. Tests skip that unless marked
    # real_adisk_recheck; recheck_cached_adisk's own tests pass it fakes.
    if request.node.get_closest_marker("real_adisk_recheck") is None:
        monkeypatch.setattr("timecapsulesmb.services.runtime_verification.recheck_cached_adisk",
                            lambda *_args, **_kwargs: None)
        monkeypatch.setattr("timecapsulesmb.discovery.native_dns_sd._reconfirm_record", lambda: None)
    yield


@pytest.fixture(autouse=True)
def block_real_acp_connections(monkeypatch: pytest.MonkeyPatch):
    # Every reboot now talks to the device's AirPort ACP over the network.
    # Tests use tests.reboot_support.FakeAcpDevice, or patch the socket the ACP
    # client opens; an unpatched call must fail instead of reaching a device.
    import socket

    from timecapsulesmb.integrations import acp

    real_create_connection = socket.create_connection
    open_connection = acp._open_connection

    def guarded(host: str, *, timeout: float, port: int = acp.ACP_PORT):
        if acp.socket.create_connection is real_create_connection:
            raise AssertionError(f"tests must not open a real ACP connection to {host}")
        return open_connection(host, timeout=timeout, port=port)

    monkeypatch.setattr(acp, "_open_connection", guarded)
    yield


@pytest.fixture(autouse=True)
def block_real_acpd_network_reads(monkeypatch: pytest.MonkeyPatch):
    # A network ACP read that goes unanswered makes the ACPd checks read the
    # listener again through a real SSH forward. A test that gets there patches
    # timecapsulesmb.device.acpd.acpd_answers_network with the answer it needs.
    from timecapsulesmb.device import acpd

    def unpatched(connection):
        raise AssertionError(f"tests must not open a real SSH forward to {connection.host}'s ACP")

    monkeypatch.setattr(acpd, "acpd_answers_network", unpatched)
    yield


@pytest.fixture(autouse=True)
def ssh_master_still_up(monkeypatch: pytest.MonkeyPatch):
    # A deploy that fails mid-install asks whether its shared SSH connection
    # survived; tests have no real one. They answer "up", so the failure keeps
    # its own message; a test of a lost connection patches it to False.
    monkeypatch.setattr("timecapsulesmb.services.deploy.ssh_master_alive", lambda _connection: True)
    yield


@pytest.fixture(autouse=True)
def device_password_matches(monkeypatch: pytest.MonkeyPatch):
    # Commands that reboot read the device over network ACP first, which checks
    # the admin password. Tests answer "match"; a test that needs another answer
    # patches timecapsulesmb.device.probe.read_airport_acp itself.
    from timecapsulesmb.device import probe

    from tests.reboot_support import acp_reading

    monkeypatch.setattr(probe, "read_airport_acp", lambda *_args, **_kwargs: acp_reading(True))
    yield


@pytest.fixture(autouse=True)
def no_real_router_reads(monkeypatch: pytest.MonkeyPatch):
    # Reading this computer's routers runs netstat and arp, or reads /proc.
    # Tests see no routers, which their callers treat as unknown; a test that
    # needs some fakes them (tests/reboot_support.py), and tests of the reader
    # call transport.local.lan_routers itself.
    from timecapsulesmb.checks import connection, home, network
    from timecapsulesmb.core.net import RouteSelection, ipv4_literal, ipv6_literal

    monkeypatch.setattr(network, "lan_routers", lambda *_args, **_kwargs: ())
    # A device is judged against this computer's place (checks.home): tests
    # get none, which is "unknown", unless they patch one, so the host's own
    # networks never decide.
    for module in (network, home):
        monkeypatch.setattr(module, "read_network_place", lambda *_args, **_kwargs: None)
    # Keep the VPN check off the host too. Even with empty interfaces, a
    # real route lookup would open a UDP socket for every simulated poll.
    route = RouteSelection("unknown")
    monkeypatch.setattr(connection, "select_route_to_address", lambda _host: route)
    monkeypatch.setattr(home, "select_route_to_address", lambda _host: route)
    monkeypatch.setattr(connection, "local_interface_networks", lambda *_args, **_kwargs: ())
    # Nor are names looked up to find which network a device is on.
    look_up = home.host_networks
    monkeypatch.setattr(home, "host_networks", lambda host: look_up(host) if ipv4_literal(host) or ipv6_literal(host) else [])
    yield


@pytest.fixture(autouse=True)
def waits_after_a_restart_take_no_time(monkeypatch: pytest.MonkeyPatch):
    # services.home_wait sleeps for minutes on a device that stays lost. Its
    # clock runs by its own sleeps here; a simulated device brings another.
    from types import SimpleNamespace

    from timecapsulesmb.services import home_wait

    now = [1000.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(home_wait, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    yield


@pytest.fixture(autouse=True)
def a_connection_is_judged_as_on_linux(monkeypatch: pytest.MonkeyPatch):
    # checks.connection asks a Mac's ssh and routing table about the device.
    # Tests run as on Linux on every host, with an ssh that gets no answer and
    # no wait before a second look; a test of a Mac patches these. A connect
    # this Mac turned down is one on macOS 15 or later.
    from timecapsulesmb.checks import connection
    from timecapsulesmb.transport import local

    def ask_ssh(host: str, connect_seconds: int):
        return connection.SshAnswer.NONE, f"ssh: connect to host {host} port 22: Operation timed out"

    monkeypatch.setattr(connection, "on_a_mac", lambda: False)
    monkeypatch.setattr(connection, "has_local_network_setting", lambda: True)
    monkeypatch.setattr(connection, "ask_ssh", ask_ssh)
    monkeypatch.setattr(connection, "_pause", lambda seconds: None)
    monkeypatch.setattr(local, "looked_for_device", lambda address: True)
    yield


@pytest.fixture(autouse=True)
def ssh_port_answers(monkeypatch: pytest.MonkeyPatch):
    # The ACPd preflight first looks at port 22 (services.runtime.ssh_port_error):
    # tests reach the device's SSH through fakes, so the port connects unless a
    # test patches another answer.
    from timecapsulesmb.services import runtime

    monkeypatch.setattr(runtime, "ssh_port_error", lambda *_args, **_kwargs: None)
    yield


@pytest.fixture(autouse=True)
def apple_acpd_healthy(monkeypatch: pytest.MonkeyPatch):
    # Reboots, flash and doctor ask the device over SSH whether Apple's ACPd
    # answers syUT, has no stuck fork and ran the last restart requested, and
    # a reboot marks the restart on the device first (timecapsulesmb.device.acpd).
    # Tests answer "healthy", "no restart marked" and "marked", and a silent
    # listener's evidence read finds nothing and no DHCPv6 release; a test
    # that needs another answer patches that function.
    from timecapsulesmb.device import acpd, dhcp6_release

    monkeypatch.setattr(acpd, "acpd_answers", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(acpd, "read_processes", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(acpd, "restart_verdict", lambda *_args, **_kwargs: acpd.RestartVerdict("none"))
    monkeypatch.setattr(acpd, "mark_restart", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(acpd, "network_silent_details", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(dhcp6_release, "find_release", lambda *_args, **_kwargs: dhcp6_release.ReleaseLook(read=True))
    monkeypatch.setattr(dhcp6_release, "stop_stuck_release", lambda *_args, **_kwargs: set())
    # A listing without ACPd is read again after a pause; tests do not wait.
    monkeypatch.setattr(acpd, "pause", lambda *_args, **_kwargs: None)
    yield


@pytest.fixture(autouse=True)
def acpd_runs_after_start(monkeypatch: pytest.MonkeyPatch):
    # Every wait for the runtime ends by reading whether ACPd still runs, for
    # telemetry (services.runtime_verification.acpd_after_start_measurement).
    # Tests answer "running"; a test that needs another answer passes
    # read_start_state or patches this function.
    from timecapsulesmb.device.probe import ManagerStartupAgeProbeResult

    monkeypatch.setattr(
        "timecapsulesmb.services.runtime_verification.probe_manager_startup_age_conn",
        lambda *_args, **_kwargs: ManagerStartupAgeProbeResult(None, "manager started 30s ago", 24, 54000,
                                                               acpd_running=True, acpd_pids=(190,)),
    )
    yield


@pytest.fixture(autouse=True)
def device_disks_healthy(monkeypatch: pytest.MonkeyPatch):
    # Install, uninstall and disk repair read the device's kernel log for disk
    # errors before they ask, and a runtime that does not start reads it to
    # say why (timecapsulesmb.device.disk_errors). Tests answer "no errors";
    # a test that needs some patches read_disk_errors_conn where it is used.
    # The preflight also reads the manager's title for a disk it could not
    # read: no verdicts.
    monkeypatch.setattr("timecapsulesmb.device.disk_errors.read_remote_command_conn", lambda *_args, **_kwargs: "")
    monkeypatch.setattr("timecapsulesmb.device.disk_errors.manager_payload_problems", lambda *_args, **_kwargs: ())
    yield


@pytest.fixture(autouse=True)
def block_real_network_connections(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # Tests use made-up device addresses such as 10.0.0.2 and capsule.local.
    # A real TCP connect to one, a UDP datagram to it (an NBNS query), or a
    # lookup of the name, waits seconds for a timeout and reaches whatever
    # answers on the user's network. Loopback servers, address literals,
    # multicast and UDP route lookups (a UDP connect sends nothing) stay
    # allowed. Code under test may swallow the error, so the attempt also
    # fails the test. Only opt-in tests marked real_network reach out.
    if request.node.get_closest_marker("real_network") is not None:
        yield
        return
    import ipaddress
    import socket

    attempts: list[object] = []
    # A link-local address scoped to a loopback interface (fe80::1%lo0)
    # stays on this host too.
    loopback_scopes = {index for index, name in socket.if_nameindex() if name.startswith("lo")}

    def on_host(ip, address: object) -> bool:
        return ip.is_loopback or (ip.is_link_local and isinstance(address, tuple) and len(address) >= 4
                                  and address[3] in loopback_scopes)

    def remote(sock: socket.socket, address: object) -> bool:
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or sock.type != socket.SOCK_STREAM:
            return False
        host = str(address[0]) if isinstance(address, tuple) else str(address)
        try:
            return not on_host(ipaddress.ip_address(host.split("%", 1)[0]), address)
        except ValueError:
            return host != "localhost"

    def guard(real):
        def connect(sock: socket.socket, address: object):
            if remote(sock, address):
                attempts.append(address)
                raise AssertionError(f"tests must not open a real TCP connection to {address}")
            return real(sock, address)
        return connect

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in (None, "", "localhost"):
            try:
                ipaddress.ip_address(str(name).split("%", 1)[0])
            except ValueError:
                attempts.append(name)
                raise socket.gaierror(socket.EAI_NONAME, f"tests must not look up {name}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_sendto = socket.socket.sendto

    def sendto(sock: socket.socket, data, *args):
        address = args[-1]
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            try:
                ip = ipaddress.ip_address(str(address[0]).split("%", 1)[0])
            except ValueError:
                ip = None
            if ip is None or not (on_host(ip, address) or ip.is_multicast):
                attempts.append(address)
                raise AssertionError(f"tests must not send a real datagram to {address}")
        return real_sendto(sock, data, *args)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket.socket, "connect", guard(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(socket.socket.connect_ex))
    yield
    assert not attempts, f"tests must not reach the real network: {attempts}"


# ssh's queries that never leave this computer: its version, its options,
# and a running master's state.
LOCAL_SSH_QUERIES = frozenset({"-V", "-G", "-Q", "-O"})


@pytest.fixture(autouse=True)
def block_real_ssh_connections(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # Tests use made-up device addresses such as 10.0.0.2. A real ssh to one
    # waits on whatever the user's network does with that address, seconds or
    # minutes per test, so starting it raises at once, and fails the test:
    # code under test may take the error for a device that is down and pass
    # by accident, as the network guard above says. A test's own fake ssh
    # (another file) runs. Tests marked real_ssh get the real one. The fixture
    # yields the attempts, for the guard's own tests.
    import os
    import shutil
    import subprocess

    real = shutil.which("ssh")
    attempts: list[str] = []
    if real is None or request.node.get_closest_marker("real_ssh") is not None:
        yield attempts
        return
    real = os.path.realpath(real)
    real_init = subprocess.Popen.__init__

    def init(self, args, *more, **kwargs):
        argv = [str(arg) for arg in args] if isinstance(args, (list, tuple)) else [str(args)]
        path = (kwargs.get("env") or os.environ).get("PATH")
        program = shutil.which(argv[0], path=path) if argv else None
        if program and os.path.realpath(program) == real and not LOCAL_SSH_QUERIES.intersection(argv[1:]):
            attempts.append(" ".join(argv))
            raise AssertionError("tests must not run ssh to a device; mock the call")
        real_init(self, args, *more, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    yield attempts
    # The host and the remote command come last, after ssh's options.
    assert not attempts, f"tests must not run ssh to a device; mock the call: {[a[-400:] for a in attempts]}"
