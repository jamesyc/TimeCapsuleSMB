"""Synthetic flash banks and Apple firmware templates for the flash tests."""
from __future__ import annotations

import functools
import plistlib
import re
import struct
import urllib.error
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from timecapsulesmb.apple_firmware import APPLE_FIRMWARE_CATALOG_URL
from timecapsulesmb.basebinary import (
    DEFAULT_BASEBINARY_KEYS,
    BasebinaryHeader,
    BasebinaryKey,
    compose_basebinary,
    parse_nested_basebinary,
)
from timecapsulesmb.flash import (
    PATCHED_LOGIN_SCRIPT,
    STOCK_LOGIN_NETBSD4_DUMMY,
    BankAnalysis,
    BankInspection,
    FlashInspection,
    FooterInfo,
    GzipMemberInfo,
    LoginInfo,
    analyze_bank,
    find_footer,
    hook_image,
    inspect_flash_banks,
    sha256_hex,
)
from timecapsulesmb.flash_boot import BootInfo, BootState
from timecapsulesmb.transport.http import HttpError
from timecapsulesmb.flash_payloads import AcpFlashPayload
from timecapsulesmb.flash_workflow import plan_restore_apple
from timecapsulesmb.services.flash import FlashInputs, save_flash_backup


def make_gzip_member(data: bytes) -> bytes:
    # A fixed header (no mtime, fastest level, OS unknown) around a raw deflate
    # stream. zlib and gzip.compress write the OS they run on (macOS 19,
    # Linux 3), which would change each bank's checksum and the fixture built
    # from them.
    compressor = zlib.compressobj(level=1, wbits=-zlib.MAX_WBITS)
    body = compressor.compress(data) + compressor.flush()
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x04\xff" + body + trailer


class FastFakeZopfliGzip:
    """Stands in for zopfli: a fast ordinary gzip member of the same data."""

    @staticmethod
    def compress(data: bytes, **_kwargs) -> bytes:
        return make_gzip_member(data)


@contextmanager
def zopfli_available() -> Iterator[None]:
    with mock.patch("timecapsulesmb.flash.require_python_module", return_value=None):
        with mock.patch("timecapsulesmb.flash._load_zopfli_gzip", return_value=FastFakeZopfliGzip):
            yield


def make_bank(
    *,
    login: bytes = STOCK_LOGIN_NETBSD4_DUMMY,
    release: bytes = b"NetBSD 4.0 #0: test",
    extra_gzip_magic: bytes = b"",
    room: int = 16,
) -> bytes:
    """A kernel bank: a gzip member holding the release and LOGIN, `room`
    erased bytes, then Apple's footer slot at bank end - 32."""
    decompressed = b"kernel " + release + b"\n" + (b"A" * 128) + login + (b"\x00" * 64)
    gz = make_gzip_member(decompressed)
    prefix = b"BOOT" + extra_gzip_magic + (b"\x00" * 16)
    body = prefix + gz + b"\x00\x00"
    end_offset = len(body)
    checksum = zlib.adler32(body) & 0xFFFFFFFF
    return body + (b"\xff" * room) + struct.pack(">II", checksum, end_offset) + (b"\xff" * 24)


def bank_checksum(bank: bytes) -> int:
    return find_footer(bank).checksum


def bank_end_offset(bank: bytes) -> int:
    return find_footer(bank).end_offset


def flash_inputs(
    primary: bytes,
    secondary: bytes,
    *,
    cks1: int | None = None,
    cks2: int | None = None,
    syap: str = "113",
    live_login: bytes = STOCK_LOGIN_NETBSD4_DUMMY,
    primary_footer_reread: bytes | None = None,
    secondary_footer_reread: bytes | None = None,
) -> FlashInputs:
    """What reading both banks, their ACP checksums (as ACPd reports them,
    unless given), each footer slot again and the live LOGIN returns."""
    return FlashInputs(
        primary=primary,
        secondary=secondary,
        cks1=acpd_checksum(primary) if cks1 is None else cks1,
        cks2=acpd_checksum(secondary) if cks2 is None else cks2,
        syap=syap,
        live_login=live_login,
        primary_footer_reread=primary_footer_reread,
        secondary_footer_reread=secondary_footer_reread,
    )


def firmware_template(
    bank: bytes,
    *,
    product_id: int = 113,
    key: BasebinaryKey | None = None,
) -> bytes:
    """An Apple basebinary whose inner payload is this bank up to its footer."""
    selected_key = key or next(key for key in DEFAULT_BASEBINARY_KEYS if key.key_id == "observed-k30a-78100")
    version = 0x07818000
    inner_header = BasebinaryHeader(
        iv_suffix=0x2E,
        model=product_id,
        version=version,
        byte_0x18=0,
        byte_0x19=0,
        byte_0x1a=0,
        flags=0x02,
        unk_0x1c=0,
    )
    outer_header = BasebinaryHeader(
        iv_suffix=0x2E,
        model=product_id,
        version=version,
        byte_0x18=0,
        byte_0x19=0,
        byte_0x1a=0,
        flags=0,
        unk_0x1c=0,
    )
    inner = compose_basebinary(inner_header, bank[: bank_end_offset(bank)], key=selected_key)
    return compose_basebinary(outer_header, inner)


@contextmanager
def serve_apple_catalog(
    *builds: tuple[str, bytes | None],
    syap: str = "113",
    cache_root: Path | None = None,
) -> Iterator[list[str]]:
    """Apple's catalog listing `builds` (version, basebinary) for `syap`, newest
    first, and their downloads; a None basebinary's download gets an error status
    (the server answered, so the search goes on to the next build). Yields
    every URL fetched, in order. `cache_root` stands in for the default
    template cache (the CLI's); unit tests pass their own cache_dir."""
    catalog = plistlib.dumps({"firmwareUpdates": [
        {"productID": syap, "version": version, "location": build_url(version, syap=syap),
         "sizeInBytes": len(template or b"x"), "newest": index == 0}
        for index, (version, template) in enumerate(builds)
    ]})
    served = {download_url(version, syap=syap): template for version, template in builds}
    fetched: list[str] = []

    def get(url: str, **_kwargs: object) -> bytes:
        fetched.append(url)
        if url == APPLE_FIRMWARE_CATALOG_URL:
            return catalog
        template = served.get(url)
        if template is None:
            raise HttpError(f"{url}: HTTP Error 404: Not Found") from urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return template

    with mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=get):
        if cache_root is None:
            yield fetched
        else:
            with mock.patch("timecapsulesmb.apple_firmware.default_firmware_template_cache_root", return_value=cache_root):
                yield fetched


def build_url(version: str, *, syap: str = "113") -> str:
    """Where serve_apple_catalog's catalog says a build downloads from (http, like Apple's)."""
    return f"http://example.invalid/{syap}/{version}.basebinary"


def download_url(version: str, *, syap: str = "113") -> str:
    """The URL a build is fetched from: the catalog's, over HTTPS (apple_firmware.secure_url)."""
    return f"https://example.invalid/{syap}/{version}.basebinary"


def patched_bank(bank: bytes) -> bytes:
    """This stock bank after a patch of its own build: the boot hook in place of
    its LOGIN script, and the footer checksum that ACPd writes for it."""
    end = bank_end_offset(bank)
    with zopfli_available():
        hooked = hook_image(bank[:end])
    rebuilt = bytearray(bank)
    rebuilt[:end] = hooked
    rebuilt[-32:-28] = struct.pack(">I", zlib.adler32(hooked) & 0xFFFFFFFF)
    return bytes(rebuilt)


def acpd_wrote(previous: bytes, image: bytes, *, erase_tail: bool = True) -> bytes:
    """Bank `previous` after ACPd writes firmware `image` into it: the image,
    then 0xFF (`erase_tail`) or the bytes already there, and the footer slot's
    checksum and length at bank end - 32."""
    footer = len(previous) - 32
    bank = bytearray(b"\xff" * len(previous)) if erase_tail else bytearray(previous)
    bank[: len(image)] = image
    bank[footer : footer + 8] = struct.pack(">II", zlib.adler32(image) & 0xFFFFFFFF, len(image))
    return bytes(bank)


def acp_flash_write(reply: object = None, *, fails: Exception | None = None,
                    refused: Exception | None = None) -> mock.Mock:
    """A stand-in for integrations.acp.flash_firmware_bank. ACPd refuses the
    connection with `refused`, so nothing is sent; otherwise it takes it (the
    caller's on_sending), then fails with `fails` or answers `reply`."""
    def flash(*_args: object, on_sending: Callable[[], None] | None = None, **_kwargs: object) -> object:
        if refused is not None:
            raise refused
        if on_sending is not None:
            on_sending()
        if fails is not None:
            raise fails
        return reply

    return mock.Mock(side_effect=flash)


class FakeAcpdWriter:
    """ACPd writing the primary bank, for write tests.

    It records the basebinary ACP sends and reads the bank back as ACPd
    leaves it (acpd_wrote), with cks1 its footer checksum. Before a write it
    reads back `previous`. `damage` changes what is read back after a write;
    `cks1_error` fails the cks1 read; `connect_error` is ACPd refusing the
    connection, before anything is sent.
    """

    def __init__(
        self,
        previous: bytes,
        *,
        erase_tail: bool = True,
        damage: Callable[[bytes], bytes] | None = None,
        cks1_error: Exception | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self.previous = previous
        self.erase_tail = erase_tail
        self.damage = damage
        self.cks1_error = cks1_error
        self.connect_error = connect_error
        self.payload: bytes | None = None
        self.writes = 0

    @property
    def image(self) -> bytes:
        """The firmware image ACP sent, as ACPd writes it into the bank."""
        assert self.payload is not None, "nothing was written"
        return parse_nested_basebinary(self.payload).inner.payload

    def flash(self, _host: str, _password: str, payload: bytes, *,
              on_sending: Callable[[], None] | None = None, **_kwargs: object) -> SimpleNamespace:
        if self.connect_error is not None:
            raise self.connect_error
        if on_sending is not None:
            on_sending()
        self.writes += 1
        self.payload = payload
        return SimpleNamespace(command=0x03, reply_body=b"")

    def readback(self, _connection: object, _device: str, **_kwargs: object) -> bytes:
        if self.payload is None:
            return self.previous
        bank = acpd_wrote(self.previous, self.image, erase_tail=self.erase_tail)
        return bank if self.damage is None else self.damage(bank)

    def cks1(self, _host: str, _password: str, name: str, **_kwargs: object) -> int:
        assert name == "cks1", name
        if self.cks1_error is not None:
            raise self.cks1_error
        return zlib.adler32(self.image) & 0xFFFFFFFF

    @contextmanager
    def patched(self) -> Iterator["FakeAcpdWriter"]:
        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank", side_effect=self.flash), \
                mock.patch("timecapsulesmb.services.flash.dump_remote_bank", side_effect=self.readback), \
                mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=self.cks1):
            yield self


# Full-size banks for the secondary bank rewrite (tests/test_flash_secondary.py).

FULL_BANK_SIZE = 0x700000
FULL_BANK_OS_RELEASE = "4.0_STABLE"


def make_full_bank(
    release: bytes = b"NetBSD 4.0_STABLE #0: current",
    *,
    login: bytes = STOCK_LOGIN_NETBSD4_DUMMY,
    size: int = FULL_BANK_SIZE,
) -> bytes:
    """A bank as Apple lays it out: loader stub, gzip member, 0xFF, footer at bank end - 32."""
    decompressed = b"kernel " + release + b"\n" + (b"A" * 128) + login + (b"\x00" * 64)
    prefix = b"BOOT" + (b"\x00" * 16) + make_gzip_member(decompressed) + b"\x00\x00"
    bank = bytearray(b"\xff" * size)
    bank[: len(prefix)] = prefix
    bank[size - 32 : size - 24] = struct.pack(">II", zlib.adler32(prefix) & 0xFFFFFFFF, len(prefix))
    return bytes(bank)


def acpd_checksum(bank: bytes) -> int:
    """What ACPd's cks1/cks2 return: the adler32 it computes up to the footer slot's end offset.

    ACPd returns what it computed even when that does not match the footer, and
    0 when the footer slot at bank end - 32 holds no plausible end offset.
    """
    _checksum, end_offset = struct.unpack_from(">II", bank, len(bank) - 32)
    if end_offset == 0 or end_offset > len(bank) - 32:
        return 0
    return zlib.adler32(bank[:end_offset]) & 0xFFFFFFFF


def without_footer(bank: bytes) -> bytes:
    """As every field report reads: "expected exactly one valid footer, found 0"."""
    return bank[:-32] + b"\x00" * 8 + bank[-24:]


def with_flipped_byte(bank: bytes, offset: int = 5) -> bytes:
    """The bank with one byte inside its checksummed range changed: the footer no longer matches."""
    return bank[:offset] + bytes([bank[offset] ^ 0x01]) + bank[offset + 1 :]


class FakeFlashDevice:
    """Raw flash banks behind SSH and ACP, as the kernel and ACPd behave.

    The write command runs as the shell would: `flashctl <dev> erase` fills that
    device with 0xFF, then `dd of=<dev>` writes stdin to it, cut off at the end
    of the bank. Any other command, or one with `unlock`, is recorded so a test
    can fail on it. cks1/cks2 are computed from the banks as ACPd computes them.
    """

    COMMAND = re.compile(r"^/sbin/flashctl (\S+) erase </dev/null && /bin/dd of=(\S+) ibs=4096 obs=65536$")

    def __init__(self, *, primary: bytes, secondary: bytes) -> None:
        self.banks = {"/dev/rflash0.raw": primary, "/dev/rflash1.raw": secondary}
        # The running /etc/rc.d/LOGIN: what the device booted.
        self.live_login = STOCK_LOGIN_NETBSD4_DUMMY
        self.commands: list[tuple[str, int]] = []
        self.erased: list[str] = []
        self.unlocked = False
        self.reads = 0
        self.write_protected = False
        self.corrupt_write = False
        self.flaky_reads = 0
        self.change_primary_on_write = False
        self.write_error: Exception | None = None
        self.read_error: Exception | None = None
        self.cks_error: Exception | None = None

    @property
    def primary(self) -> bytes:
        return self.banks["/dev/rflash0.raw"]

    def read_live_login(self, connection, *, log=None) -> bytes:
        return self.live_login

    @property
    def secondary(self) -> bytes:
        return self.banks["/dev/rflash1.raw"]

    def run_write(self, connection, command: str, *, input_bytes: bytes, timeout: int):
        self.commands.append((command, timeout))
        if "unlock" in command:
            self.unlocked = True
        if self.write_error is not None:
            raise self.write_error
        match = self.COMMAND.match(command)
        if match is None:
            raise AssertionError(f"unexpected flash command: {command}")
        erase_device, dd_device = match.groups()
        if self.change_primary_on_write:
            self.banks["/dev/rflash0.raw"] = make_full_bank(b"NetBSD 4.0_STABLE #0: changed")
        if self.write_protected:
            return None
        self.erased.append(erase_device)
        self.banks[erase_device] = b"\xff" * len(self.banks[erase_device])
        data = bytearray(input_bytes[: len(self.banks[dd_device])])
        if self.corrupt_write:
            data[4096] ^= 0x01
        self.banks[dd_device] = bytes(data) + self.banks[dd_device][len(data) :]
        return None

    def dump(self, connection, device: str, log=None) -> bytes:
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        bank = self.banks[device]
        if self.flaky_reads:
            self.flaky_reads -= 1
            return bank[:10] + bytes([bank[10] ^ 0x01]) + bank[11:]
        return bank

    def get_property(self, host: str, password: str, name: str) -> int:
        if self.cks_error is not None:
            raise self.cks_error
        return acpd_checksum(self.primary if name == "cks1" else self.secondary)


# Full banks are built on first use, so importing this module stays cheap.
@functools.cache
def full_primary() -> bytes:
    return make_full_bank()


@functools.cache
def full_old_secondary() -> bytes:
    return make_full_bank(b"NetBSD 4.0_BETA2 #0: old")


@functools.cache
def full_broken_secondary() -> bytes:
    return without_footer(full_old_secondary())


@functools.cache
def newest_firmware_prefix() -> bytes:
    """The newest Apple firmware for the model: at least 3 MiB, as ACPd requires."""
    return make_full_bank(b"NetBSD 4.0_STABLE #0: newest")[:100] + bytes(range(256)) * (13 * 1024)


def newest_firmware_payload() -> AcpFlashPayload:
    prefix = newest_firmware_prefix()
    return AcpFlashPayload(
        data=b"basebinary",
        expected_prefix=prefix,
        expected_login_classification="stock",
        template_source="catalog",
        template_path=Path("/tmp/7.8.1.basebinary"),
        template_product_id="116",
        template_version="7.8.1",
        template_sha256="template-sha",
        payload_sha256="payload-sha",
        key_id="k30a",
        inner_model=116,
        inner_version=0x07818000,
        inner_payload_size=len(prefix),
    )


def inspect_banks(
    primary: bytes | None = None,
    secondary: bytes | None = None,
    *,
    cks1: int | None = None,
    cks2: int | None = None,
    **inspect: object,
) -> FlashInspection:
    """Inspect two banks (by default a valid full primary and a full secondary
    with no footer) with the cks1/cks2 ACPd would report for them, unless
    given. `inspect` goes to inspect_flash_banks (live_login, the footer
    rereads, or an os_release other than 4.0_STABLE)."""
    primary = full_primary() if primary is None else primary
    secondary = full_broken_secondary() if secondary is None else secondary
    return inspect_flash_banks(
        primary_data=primary,
        secondary_data=secondary,
        cks1=acpd_checksum(primary) if cks1 is None else cks1,
        cks2=acpd_checksum(secondary) if cks2 is None else cks2,
        **{"os_release": FULL_BANK_OS_RELEASE, **inspect},
    )


def plan_full_restore(inspection, *, syap: str = "116", firmware_version: str | None = None):
    """plan_restore_apple with the newest-firmware download and the restore payload stubbed."""
    with mock.patch("timecapsulesmb.flash_workflow.build_download_payload_for_syap",
                    return_value=newest_firmware_payload()) as download:
        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank",
                        return_value=newest_firmware_payload()) as restore:
            plan = plan_restore_apple(inspection, syap=syap, firmware_template=None, firmware_version=firmware_version)
    return plan, download, restore


# Made-up analyses, for plan and write tests that do not parse a bank.

def bank_analysis(
    name: str = "primary",
    *,
    classification: str = "stock",
    acp_checksum_matches: bool | None = True,
    data: bytes | None = None,
) -> BankAnalysis:
    """A bank's analysis with made-up contents, for plan and write tests that do not parse a bank."""
    data = data or b"abcdefghABCDEFGH" + b"\xff" * 48
    return BankAnalysis(
        name=name,
        device=f"/dev/{name}",
        data=data,
        sha256=sha256_hex(data),
        size=len(data),
        footer=FooterInfo(offset=12, checksum=0x12345678, end_offset=8),
        acp_checksum=0x12345678,
        acp_checksum_matches=acp_checksum_matches,
        gzip_member=GzipMemberInfo(offset=0, consumed_length=8, decompressed=b"login"),
        decompressed_sha256=sha256_hex(b"login"),
        login=LoginInfo(classification=classification, offset=0, length=5, sha256=sha256_hex(b"login"), match_count=1),
        kernel_identity_match=True,
        kernel_identity_detail="matched",
        bank_check_failures=(),
    )


def make_inspection(
    *,
    primary: BankAnalysis | None = None,
    secondary: BankAnalysis | None = None,
    primary_backup_valid: bool = True,
    secondary_backup_valid: bool = True,
    primary_passes_bank_checks: bool = True,
    secondary_passes_bank_checks: bool = False,
    boot: BootState = BootState.IN_SYNC,
    running_login: str | None | object = ...,
) -> FlashInspection:
    """An inspection in `boot`, running by default the boot script that state
    says the device runs, so the pair is one flash_boot.boot_info can give.

    The footer flags come from the arguments as they are, not from `boot`:
    tests of what the footer reads decide build their banks with
    inspect_flash_banks instead."""
    primary = primary or bank_analysis("primary")
    secondary = secondary or bank_analysis("secondary")
    if running_login is ...:
        running_login = primary.login.classification if boot is BootState.IN_SYNC else _RUNNING.get(boot)

    def inspection(bank: BankAnalysis, valid: bool, candidate: bool) -> BankInspection:
        return BankInspection(
            name=bank.name,
            device=f"/dev/{bank.name}",
            size=bank.size,
            sha256=bank.sha256,
            acp_checksum=bank.acp_checksum,
            analysis=bank,
            backup_valid=valid,
            backup_failures=() if valid else (f"bad {bank.name}",),
            passes_bank_checks=candidate,
            bank_check_failures=() if candidate else ("not active",),
            error=None,
            # A valid bank's footer passes in every read (flash.footer_reads: intact).
            stored_footer_checksum=bank.footer.checksum,
            stored_footer_matches_data=valid,
        )

    return FlashInspection(
        primary=inspection(primary, primary_backup_valid, primary_passes_bank_checks),
        secondary=inspection(secondary, secondary_backup_valid, secondary_passes_bank_checks),
        boot=BootInfo(boot, _STARTS_FROM.get(boot, "primary")),
        os_release="4.0_STABLE",
        running_login=running_login,
    )


# What the device runs in each state where it is not the primary's own script.
_RUNNING = {
    BootState.HOOK_WAITS_FOR_POWER_CYCLE: "stock",
    BootState.UNHOOK_WAITS_FOR_RESTART: "already_patched",
}
# The bank flash_boot says starts in each state where it is not the primary.
_STARTS_FROM = {
    BootState.PRIMARY_DAMAGED: "secondary",
    BootState.NOTHING_BOOTABLE: None,
    BootState.READS_DISAGREE: None,
}


def make_payload(*, expected_prefix: bytes = b"PATCHED!") -> AcpFlashPayload:
    """A patch payload of Apple firmware 7.8.1 whose image is `expected_prefix`."""
    return AcpFlashPayload(
        data=b"payload",
        expected_prefix=expected_prefix,
        expected_login_classification="already_patched",
        template_source="template",
        template_path=Path("/tmp/template.basebinary"),
        template_product_id="116",
        template_version="7.8.1",
        template_sha256=sha256_hex(b"template"),
        payload_sha256=sha256_hex(b"payload"),
        key_id="test-key",
        inner_model=116,
        inner_version=0x00070801,
        inner_payload_size=len(expected_prefix),
    )


# A bank as Apple's current build leaves it, and an older one, for comparisons with Apple's builds.
STOCK = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
OLD = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")


def analysis(data: bytes, name: str = "primary") -> BankAnalysis:
    """The bank's analysis, with the checksum ACPd reports for it."""
    return analyze_bank(name=name, device=f"/dev/{name}", data=data, acp_checksum=bank_checksum(data),
                        os_release="4.0_STABLE")


def build_of(bank: bytes) -> bytes:
    """The decrypted payload of the Apple build this bank was flashed from."""
    return parse_nested_basebinary(firmware_template(bank, product_id=113)).inner.payload


LIVE_LOGIN_PRIMARY = make_bank(login=PATCHED_LOGIN_SCRIPT, release=b"NetBSD 4.0_STABLE #0: current")
LIVE_LOGIN_SECONDARY = make_bank(login=STOCK_LOGIN_NETBSD4_DUMMY, release=b"NetBSD 4.0_STABLE #0: current")


def save_live_login_backup(backup_dir: Path, *, log=None, stage=None):
    """Save a backup of a patched primary the device runs, beside a stock secondary."""
    inputs = flash_inputs(LIVE_LOGIN_PRIMARY, LIVE_LOGIN_SECONDARY, syap="116", live_login=PATCHED_LOGIN_SCRIPT)
    target = SimpleNamespace(acp_host="10.0.0.2", compatibility=SimpleNamespace(os_release="4.0_STABLE"))
    return save_flash_backup(target=target, inputs=inputs, backup_dir=backup_dir, log=log, stage=stage)
