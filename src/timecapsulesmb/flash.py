from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import importlib
import struct
import zlib

from timecapsulesmb.core.error_codes import CodedError
from timecapsulesmb.core.errors import missing_dependency_message, require_python_module
from timecapsulesmb.core.install import tcapsule_command
from timecapsulesmb.flash_boot import BootInfo, boot_info


STOCK_LOGIN_NETBSD4_DUMMY = (
    b"#!/bin/sh\n"
    b"#\n"
    b"# $NetBSD: LOGIN,v 1.7 2002/03/22 04:33:57 thorpej Exp $\n"
    b"#\n"
    b"\n"
    b"# PROVIDE: LOGIN\n"
    b"# REQUIRE: DAEMON\n"
    b"\n"
    b"#\tThis is a dummy dependency to ensure user services such as xdm,\n"
    b"#\tinetd, cron and kerberos are started after everything else, incase\n"
    b"#\tthe administrator has increased the system security level and\n"
    b"#\twants to delay user logins until the system is (almost) fully\n"
    b"#\toperational.\n"
)

PATCHED_LOGIN_SCRIPT = (
    b"#!/bin/sh\n"
    b"#\n"
    b"# $NetBSD: LOGIN,v 1.7 2002/03/22 04:33:57 thorpej Exp $\n"
    b"#\n"
    b"\n"
    b"# PROVIDE: LOGIN\n"
    b"# REQUIRE: DAEMON\n"
    b"\n"
    b'if [ "$1" = start ]; then\n'
    b"    if [ -x /mnt/Flash/rc.local ]; then\n"
    b"        /mnt/Flash/rc.local\n"
    b"    fi\n"
    b"fi\n"
    b"exit 0\n"
)

KNOWN_STOCK_LOGIN_SCRIPTS = (STOCK_LOGIN_NETBSD4_DUMMY,)
GZIP_MAGIC = b"\x1f\x8b\x08"
GZIP_RESERVED_FLAG_BITS = 0xE0
FOOTER_SCAN_BYTES = 4096
MIN_FOOTER_END_OFFSET = 16
# The footer slot at the end of a bank, where ACPd and the bootloader read the
# image checksum and end offset.
FOOTER_SLOT_SIZE = 32


class FlashAnalysisError(CodedError):
    """Raised when a firmware bank cannot be safely classified."""


@dataclass(frozen=True)
class FooterInfo:
    offset: int
    checksum: int
    end_offset: int


@dataclass(frozen=True)
class GzipMemberInfo:
    offset: int
    consumed_length: int
    decompressed: bytes

    @property
    def end_offset(self) -> int:
        return self.offset + self.consumed_length


@dataclass(frozen=True)
class LoginInfo:
    classification: str
    offset: int | None
    length: int | None
    sha256: str | None
    match_count: int

    @property
    def patchable(self) -> bool:
        return self.classification == "stock" and self.offset is not None and self.length is not None


@dataclass(frozen=True)
class CompressionResult:
    method: str
    data: bytes

    @property
    def length(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class PatchBuildInfo:
    target_bank_sha256: str
    patched_image_sha256: str
    patched_gzip_length: int
    compression_method: str
    changed_range_start: int
    changed_range_end: int
    footer_checksum: int
    target_bank: bytes


@dataclass(frozen=True)
class BankAnalysis:
    name: str
    device: str
    data: bytes
    sha256: str
    size: int
    # find_footer only finds a footer whose checksum matches the data before it.
    footer: FooterInfo
    acp_checksum: int | None
    acp_checksum_matches: bool | None
    gzip_member: GzipMemberInfo
    decompressed_sha256: str
    login: LoginInfo
    kernel_identity_match: bool
    kernel_identity_detail: str
    # Why the device could not be running this bank: its checksum, ACPd's,
    # or a kernel other than the running one. Only a bank with none is
    # compared with Apple's firmware.
    bank_check_failures: tuple[str, ...]
    patch: PatchBuildInfo | None
    patch_error: str | None

    @property
    def passes_bank_checks(self) -> bool:
        return not self.bank_check_failures


@dataclass(frozen=True)
class FlashAnalysis:
    primary: BankAnalysis
    secondary: BankAnalysis
    # The bank the bootloader starts (flash_boot), or None.
    active_bank: str | None


@dataclass(frozen=True)
class BankInspection:
    name: str
    device: str
    size: int
    sha256: str
    acp_checksum: int | None
    analysis: BankAnalysis | None
    backup_valid: bool
    backup_failures: tuple[str, ...]
    passes_bank_checks: bool
    bank_check_failures: tuple[str, ...]
    error: str | None
    # The footer slot at bank end - 32, where ACPd and the bootloader read it:
    # its checksum (None when the slot holds no plausible footer) and whether
    # this read of the data matches it. find_footer only accepts a matching
    # footer, so a bank whose data no longer matches has no analysis.
    stored_footer_checksum: int | None = None
    stored_footer_matches_data: bool = False
    # An erased first word: the bootloader will not start this bank.
    first_word_erased: bool = False
    # Whether a second read of the footer slot alone gave the same 32 bytes
    # as the dump; None when the slot was not read twice (older backups).
    footer_reread_agrees: bool | None = None


@dataclass(frozen=True)
class FlashInspection:
    primary: BankInspection
    secondary: BankInspection
    # flash_boot: which bank starts and whether the device runs what it holds.
    boot: BootInfo
    # classify_login of the device's live /etc/rc.d/LOGIN, None when unread.
    running_login: str | None = None

    @property
    def active_bank(self) -> str | None:
        """The bank the bootloader starts; None when no bank passes its checksum or the reads disagree."""
        return self.boot.starts_from

    @property
    def strict_analysis(self) -> FlashAnalysis | None:
        if self.primary.analysis is None or self.secondary.analysis is None:
            return None
        return FlashAnalysis(
            primary=self.primary.analysis,
            secondary=self.secondary.analysis,
            active_bank=self.active_bank,
        )


def write_decision_for_bank(analysis: FlashAnalysis, bank: BankAnalysis) -> str:
    if analysis.active_bank is None:
        return "no bank known to start; no patched output written"
    if bank.name != analysis.active_bank:
        return "inactive bank left unmodified"
    if bank.login.classification == "already_patched":
        return "active bank already patched; no patched output written"
    if bank.patch is not None:
        return "active bank patch candidate"
    if bank.patch_error:
        return f"active bank patch refused: {bank.patch_error}"
    return f"active bank patch refused: LOGIN classification {bank.login.classification}"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_footer(data: bytes) -> FooterInfo:
    if len(data) < 8:
        raise FlashAnalysisError("expected exactly one valid footer, found 0")
    start = max(0, len(data) - FOOTER_SCAN_BYTES)
    matches: list[FooterInfo] = []
    data_view = memoryview(data)
    checksum_cache: dict[int, int] = {}
    for offset in range(start, len(data) - 7):
        checksum, end_offset = struct.unpack_from(">II", data, offset)
        if end_offset < MIN_FOOTER_END_OFFSET:
            continue
        if end_offset > len(data):
            continue
        if end_offset >= offset:
            continue
        if end_offset not in checksum_cache:
            checksum_cache[end_offset] = zlib.adler32(data_view[:end_offset]) & 0xFFFFFFFF
        if checksum_cache[end_offset] == checksum:
            matches.append(FooterInfo(offset, checksum, end_offset))
    if len(matches) != 1:
        raise FlashAnalysisError(f"expected exactly one valid footer, found {len(matches)}")
    return matches[0]


def _decompress_gzip_member(data: bytes, offset: int) -> GzipMemberInfo | None:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    remaining = memoryview(data)[offset:]
    try:
        decompressed = decompressor.decompress(remaining) + decompressor.flush()
    except zlib.error:
        return None
    consumed = len(remaining) - len(decompressor.unused_data)
    if consumed <= 0:
        return None
    return GzipMemberInfo(offset=offset, consumed_length=consumed, decompressed=decompressed)


def _has_valid_gzip_header_flags(data: bytes, offset: int) -> bool:
    flag_offset = offset + len(GZIP_MAGIC)
    if flag_offset >= len(data):
        return False
    return (data[flag_offset] & GZIP_RESERVED_FLAG_BITS) == 0


def find_gzip_member(data: bytes, footer: FooterInfo) -> GzipMemberInfo:
    matches: list[GzipMemberInfo] = []
    offset = data.find(GZIP_MAGIC, 0, footer.end_offset)
    while offset >= 0:
        if not _has_valid_gzip_header_flags(data, offset):
            offset = data.find(GZIP_MAGIC, offset + 1, footer.end_offset)
            continue
        member = _decompress_gzip_member(data, offset)
        if member is not None and member.end_offset <= footer.end_offset:
            matches.append(member)
        offset = data.find(GZIP_MAGIC, offset + 1, footer.end_offset)
    if len(matches) != 1:
        raise FlashAnalysisError(f"expected exactly one valid gzip member, found {len(matches)}")
    return matches[0]


def _image_member(prefix: bytes) -> GzipMemberInfo:
    """The gzip member of a firmware image with no footer: Apple's build as a basebinary carries it."""
    return find_gzip_member(prefix, FooterInfo(offset=len(prefix), checksum=0, end_offset=len(prefix)))


def classify_firmware_prefix_login(data: bytes) -> LoginInfo:
    return classify_login(_image_member(data).decompressed)


def _hooked_decompressed(decompressed: bytes, login: LoginInfo) -> bytes:
    """The decompressed image with the boot hook written over the LOGIN script, padded with NULs to its length."""
    assert login.offset is not None and login.length is not None
    hooked = PATCHED_LOGIN_SCRIPT + b"\x00" * (login.length - len(PATCHED_LOGIN_SCRIPT))
    return decompressed[: login.offset] + hooked + decompressed[login.offset + login.length :]


def bank_is_build_with_boot_hook(bank: BankAnalysis, build: bytes) -> bool:
    """Whether this bank is exactly what build_patch makes from this Apple build.

    The patch changes only the LOGIN script inside the gzip member: it writes
    the boot hook over Apple's script, pads it with NULs to the script's
    length, and recompresses the member, padding the shorter member with
    zeros to its old length. So outside the member the bytes are the build's,
    and inside it the decompressed image is the build's but for the script.
    """
    if bank.login.classification != "already_patched" or len(build) != bank.footer.end_offset:
        return False
    try:
        member = _image_member(build)
    except FlashAnalysisError:
        return False
    login = classify_login(member.decompressed)
    if not login.patchable or member.offset != bank.gzip_member.offset:
        return False
    assert login.offset is not None and login.length is not None
    if bank.gzip_member.end_offset > member.end_offset or len(PATCHED_LOGIN_SCRIPT) > login.length:
        return False
    data = bank.data
    if data[: member.offset] != build[: member.offset] or data[member.end_offset : len(build)] != build[member.end_offset :]:
        return False
    if data[bank.gzip_member.end_offset : member.end_offset].strip(b"\x00"):
        return False
    return bank.gzip_member.decompressed == _hooked_decompressed(member.decompressed, login)


def classify_login(decompressed: bytes) -> LoginInfo:
    stock_matches: list[tuple[int, bytes]] = []
    for script in KNOWN_STOCK_LOGIN_SCRIPTS:
        start = 0
        while True:
            offset = decompressed.find(script, start)
            if offset < 0:
                break
            stock_matches.append((offset, script))
            start = offset + 1

    patched_matches: list[int] = []
    start = 0
    while True:
        offset = decompressed.find(PATCHED_LOGIN_SCRIPT, start)
        if offset < 0:
            break
        patched_matches.append(offset)
        start = offset + 1

    if len(stock_matches) == 1 and not patched_matches:
        offset, script = stock_matches[0]
        return LoginInfo("stock", offset, len(script), sha256_hex(script), 1)
    if len(patched_matches) == 1 and not stock_matches:
        return LoginInfo("already_patched", patched_matches[0], len(PATCHED_LOGIN_SCRIPT), sha256_hex(PATCHED_LOGIN_SCRIPT), 1)
    return LoginInfo("unknown", None, None, None, len(stock_matches) + len(patched_matches))


def _identity_matches(decompressed: bytes, *, os_release: str) -> tuple[bool, str]:
    release = os_release.strip()
    if not release:
        return False, "missing running OS release"
    release_bytes = release.encode("ascii", errors="ignore")
    if release_bytes and release_bytes in decompressed:
        return True, f"running OS release {release!r} found in decompressed image"
    return False, f"running OS release {release!r} not found in decompressed image"


def _checksum_property_for_bank(name: str) -> str:
    if name == "primary":
        return "cks1"
    if name == "secondary":
        return "cks2"
    return "ACP checksum"


def _acp_checksum_failures(name: str, footer_checksum: int, acp_checksum: int | None) -> tuple[str, ...]:
    """Why ACPd's own checksum of the bank (cks1, cks2) does not confirm its footer: what makes a bank a valid backup."""
    checksum_property = _checksum_property_for_bank(name)
    if acp_checksum is None:
        return (f"{checksum_property} missing",)
    if acp_checksum != footer_checksum:
        return (f"{checksum_property} mismatch: acp=0x{acp_checksum:08x} footer=0x{footer_checksum:08x}",)
    return ()


def _load_zopfli_gzip() -> object:
    return importlib.import_module("zopfli.gzip")


def require_zopfli_gzip_available() -> None:
    try:
        require_python_module(
            "zopfli.gzip", missing_dependency_message("zopfli", rerun_command=tcapsule_command("flash"))
        )
    except RuntimeError as exc:
        raise FlashAnalysisError(str(exc)) from exc


def _compress_with_zopfli_gzip(data: bytes) -> CompressionResult:
    try:
        zopfli_gzip = _load_zopfli_gzip()
    except Exception as exc:
        raise FlashAnalysisError(
            missing_dependency_message("zopfli", exc, rerun_command=tcapsule_command("flash"))
        ) from exc
    compressed = zopfli_gzip.compress(
        data,
        numiterations=5,
        blocksplitting=1,
        blocksplittinglast=0,
        blocksplittingmax=15,
    )
    return CompressionResult("zopfli-gzip", compressed)


def _compress_patched_image_with_zopfli(data: bytes, *, max_length: int) -> CompressionResult:
    compression = _compress_with_zopfli_gzip(data)
    if compression.length > max_length:
        raise FlashAnalysisError(
            f"patched gzip member is too large: {compression.method}={compression.length}; limit={max_length}"
        )
    return compression


def build_patch(data: bytes, footer: FooterInfo, gzip_member: GzipMemberInfo, login: LoginInfo) -> PatchBuildInfo | None:
    if not login.patchable:
        return None
    assert login.offset is not None
    assert login.length is not None
    if len(PATCHED_LOGIN_SCRIPT) > login.length:
        raise FlashAnalysisError("patched LOGIN script does not fit in the original script region")

    patched_decompressed = bytearray(gzip_member.decompressed)
    replacement = PATCHED_LOGIN_SCRIPT + (b"\x00" * (login.length - len(PATCHED_LOGIN_SCRIPT)))
    patched_decompressed[login.offset : login.offset + login.length] = replacement

    changed_indexes = [
        idx
        for idx, (old, new) in enumerate(zip(gzip_member.decompressed, patched_decompressed))
        if old != new
    ]
    if not changed_indexes:
        raise FlashAnalysisError("patch did not change the decompressed image")
    changed_start = changed_indexes[0]
    changed_end = changed_indexes[-1] + 1
    if changed_start < login.offset or changed_end > login.offset + login.length:
        raise FlashAnalysisError("decompressed patch changed bytes outside the LOGIN script region")

    compression = _compress_patched_image_with_zopfli(bytes(patched_decompressed), max_length=gzip_member.consumed_length)

    rebuilt = bytearray(data)
    patched_gzip = compression.data
    padded_gzip = patched_gzip + (b"\x00" * (gzip_member.consumed_length - len(patched_gzip)))
    rebuilt[gzip_member.offset : gzip_member.end_offset] = padded_gzip
    checksum = zlib.adler32(memoryview(rebuilt)[: footer.end_offset]) & 0xFFFFFFFF
    rebuilt[footer.offset : footer.offset + 4] = struct.pack(">I", checksum)

    round_trip = _decompress_gzip_member(bytes(rebuilt), gzip_member.offset)
    if round_trip is None or round_trip.decompressed != bytes(patched_decompressed):
        raise FlashAnalysisError("patched gzip member did not round-trip to the expected decompressed image")

    return PatchBuildInfo(
        target_bank_sha256=sha256_hex(bytes(rebuilt)),
        patched_image_sha256=sha256_hex(bytes(patched_decompressed)),
        patched_gzip_length=len(patched_gzip),
        compression_method=compression.method,
        changed_range_start=changed_start,
        changed_range_end=changed_end,
        footer_checksum=checksum,
        target_bank=bytes(rebuilt),
    )


def _with_patch_candidate(bank: BankAnalysis) -> BankAnalysis:
    try:
        patch = build_patch(bank.data, bank.footer, bank.gzip_member, bank.login)
    except FlashAnalysisError as exc:
        return replace(bank, patch=None, patch_error=str(exc))
    return replace(bank, patch=patch, patch_error=None)


def analyze_bank(
    *,
    name: str,
    device: str,
    data: bytes,
    acp_checksum: int | None,
    os_release: str,
    build_patch_candidate: bool = True,
) -> BankAnalysis:
    footer = find_footer(data)
    acp_matches = None if acp_checksum is None else acp_checksum == footer.checksum
    gzip_member = find_gzip_member(data, footer)
    login = classify_login(gzip_member.decompressed)
    identity_match, identity_detail = _identity_matches(gzip_member.decompressed, os_release=os_release)
    check_failures = _acp_checksum_failures(name, footer.checksum, acp_checksum)
    if not identity_match:
        check_failures += (identity_detail,)
    analysis = BankAnalysis(
        name=name,
        device=device,
        data=data,
        sha256=sha256_hex(data),
        size=len(data),
        footer=footer,
        acp_checksum=acp_checksum,
        acp_checksum_matches=acp_matches,
        gzip_member=gzip_member,
        decompressed_sha256=sha256_hex(gzip_member.decompressed),
        login=login,
        kernel_identity_match=identity_match,
        kernel_identity_detail=identity_detail,
        bank_check_failures=check_failures,
        patch=None,
        patch_error=None,
    )
    if build_patch_candidate:
        return _with_patch_candidate(analysis)
    return analysis


def stored_footer(data: bytes) -> tuple[int, bool] | None:
    """The footer slot at bank end - 32: its checksum and whether the data matches it.

    None when the slot holds no plausible end offset (an erased or zeroed slot).
    """
    if len(data) < FOOTER_SLOT_SIZE:
        return None
    checksum, end_offset = struct.unpack_from(">II", data, len(data) - FOOTER_SLOT_SIZE)
    if end_offset == 0 or end_offset > len(data) - FOOTER_SLOT_SIZE:
        return None
    return checksum, (zlib.adler32(memoryview(data)[:end_offset]) & 0xFFFFFFFF) == checksum


def footer_reads(bank: BankInspection) -> tuple[str, str | None]:
    """Judge the bank's footer slot by every read of it: this backup's dump, a
    second read of the slot alone, and ACPd's own read.

    ACPd's cks1/cks2 is the adler32 of its own read of the bank, up to the end
    offset in the footer it reads, and 0 when it finds no footer; both of the
    dump's checks compare against the footer word it read, so the second read
    of the slot is what shows a footer word misread once. Returns "damaged"
    when every read fails the footer at bank end - 32 (where ACPd and the
    bootloader read it), "intact" when all pass, and "mismatch" with the
    disagreement otherwise. Some units' flash reads differently from one read
    to the next, so one failing read alone is not damage.
    """
    if bank.footer_reread_agrees is False:
        return "mismatch", f"two reads of the {bank.name} bank's footer slot returned different bytes"
    name = _checksum_property_for_bank(bank.name)
    cks = bank.acp_checksum
    footer = bank.stored_footer_checksum
    if cks is None:
        return "mismatch", f"this backup has no ACP checksum ({name}) for the {bank.name} bank"
    if footer is None:
        if cks == 0:
            return "damaged", None
        return "mismatch", f"this backup's read found no footer, but ACPd's own read found one ({name} 0x{cks:08x})"
    acpd_intact = cks == footer
    if bank.stored_footer_matches_data == acpd_intact:
        return ("intact" if acpd_intact else "damaged"), None
    if acpd_intact:
        return "mismatch", (
            f"this backup's read does not match the footer checksum 0x{footer:08x}, "
            f"but ACPd's own read does ({name} 0x{cks:08x})"
        )
    return "mismatch", (
        f"this backup's read matches the footer checksum 0x{footer:08x}, "
        f"but ACPd's own read does not ({name} 0x{cks:08x})"
    )


def inspect_bank(
    *,
    name: str,
    device: str,
    data: bytes,
    acp_checksum: int | None,
    os_release: str,
    build_patch_candidate: bool = False,
    footer_slot_reread: bytes | None = None,
) -> BankInspection:
    footer_slot = stored_footer(data)
    footer_fields = {
        "stored_footer_checksum": None if footer_slot is None else footer_slot[0],
        "stored_footer_matches_data": footer_slot is not None and footer_slot[1],
        "first_word_erased": data[:4] == b"\xff\xff\xff\xff",
        "footer_reread_agrees": None if footer_slot_reread is None else footer_slot_reread == data[-FOOTER_SLOT_SIZE:],
    }
    try:
        analysis = analyze_bank(
            name=name,
            device=device,
            data=data,
            acp_checksum=acp_checksum,
            os_release=os_release,
            build_patch_candidate=build_patch_candidate,
        )
    except FlashAnalysisError as exc:
        error = str(exc)
        return BankInspection(
            name=name,
            device=device,
            size=len(data),
            sha256=sha256_hex(data),
            acp_checksum=acp_checksum,
            analysis=None,
            backup_valid=False,
            backup_failures=(error,),
            passes_bank_checks=False,
            bank_check_failures=(error,),
            error=error,
            **footer_fields,
        )
    backup_failures = _acp_checksum_failures(name, analysis.footer.checksum, analysis.acp_checksum)
    check_failures = analysis.bank_check_failures
    return BankInspection(
        name=name,
        device=device,
        size=analysis.size,
        sha256=analysis.sha256,
        acp_checksum=analysis.acp_checksum,
        analysis=analysis,
        backup_valid=not backup_failures,
        backup_failures=backup_failures,
        passes_bank_checks=not check_failures,
        bank_check_failures=check_failures,
        error=None,
        **footer_fields,
    )


def classify_live_login(live_login: bytes | None) -> str | None:
    """The running /etc/rc.d/LOGIN as classify_login names a bank's: None when it was not read."""
    if not live_login:
        return None
    return classify_login(live_login).classification


def inspect_flash_banks(
    *,
    primary_data: bytes,
    secondary_data: bytes,
    cks1: int | None,
    cks2: int | None,
    os_release: str,
    build_primary_patch_candidate: bool = False,
    live_login: bytes | None = None,
    running_login: str | None = None,
    primary_footer_reread: bytes | None = None,
    secondary_footer_reread: bytes | None = None,
) -> FlashInspection:
    """Inspect both banks. The running LOGIN script comes from `live_login`,
    read from the device in this run, or else from `running_login`, the
    classification a saved backup recorded. The footer rereads are a second
    read of each bank's last FOOTER_SLOT_SIZE bytes."""
    primary = inspect_bank(
        name="primary",
        device="/dev/rflash0.raw",
        data=primary_data,
        acp_checksum=cks1,
        os_release=os_release,
        build_patch_candidate=build_primary_patch_candidate,
        footer_slot_reread=primary_footer_reread,
    )
    secondary = inspect_bank(
        name="secondary",
        device="/dev/rflash1.raw",
        data=secondary_data,
        acp_checksum=cks2,
        os_release=os_release,
        build_patch_candidate=False,
        footer_slot_reread=secondary_footer_reread,
    )
    if live_login is not None:
        running_login = classify_live_login(live_login)
    boot = boot_info(
        primary_reads=footer_reads(primary)[0],
        secondary_reads=footer_reads(secondary)[0],
        secondary_erased=secondary.first_word_erased,
        primary_login=None if primary.analysis is None else primary.analysis.login.classification,
        running_login=running_login,
    )
    return FlashInspection(primary=primary, secondary=secondary, boot=boot, running_login=running_login)


def bank_to_jsonable(
    bank: BankAnalysis,
    *,
    include_data: bool = False,
    would_write: bool = False,
    write_decision: str,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": bank.name,
        "device": bank.device,
        "size": bank.size,
        "sha256": bank.sha256,
        "would_write": would_write,
        "write_decision": write_decision,
        "footer": {
            "offset": bank.footer.offset,
            "checksum": f"0x{bank.footer.checksum:08x}",
            "end_offset": bank.footer.end_offset,
        },
        "acp_checksum": None if bank.acp_checksum is None else f"0x{bank.acp_checksum:08x}",
        "acp_checksum_matches": bank.acp_checksum_matches,
        "gzip": {
            "offset": bank.gzip_member.offset,
            "consumed_length": bank.gzip_member.consumed_length,
            "decompressed_size": len(bank.gzip_member.decompressed),
            "decompressed_sha256": bank.decompressed_sha256,
        },
        "login": {
            "classification": bank.login.classification,
            "offset": bank.login.offset,
            "length": bank.login.length,
            "sha256": bank.login.sha256,
            "match_count": bank.login.match_count,
        },
        "kernel_identity_match": bank.kernel_identity_match,
        "kernel_identity_detail": bank.kernel_identity_detail,
        "bank_check_failures": list(bank.bank_check_failures),
        "patch": None if bank.patch is None else {
            "target_bank_sha256": bank.patch.target_bank_sha256,
            "patched_image_sha256": bank.patch.patched_image_sha256,
            "patched_gzip_length": bank.patch.patched_gzip_length,
            "compression_method": bank.patch.compression_method,
            "changed_range_start": bank.patch.changed_range_start,
            "changed_range_end": bank.patch.changed_range_end,
            "footer_checksum": f"0x{bank.patch.footer_checksum:08x}",
        },
        "patch_error": bank.patch_error,
    }
    if include_data:
        payload["data"] = bank.data
    return payload


def bank_inspection_to_jsonable(
    bank: BankInspection,
    *,
    would_write: bool = False,
    write_decision: str = "no firmware write planned",
) -> dict[str, object]:
    if bank.analysis is None:
        return {
            "name": bank.name,
            "device": bank.device,
            "size": bank.size,
            "sha256": bank.sha256,
            "would_write": would_write,
            "write_decision": write_decision,
            "footer": None,
            "acp_checksum": None if bank.acp_checksum is None else f"0x{bank.acp_checksum:08x}",
            "acp_checksum_matches": None,
            "gzip": None,
            "login": None,
            "kernel_identity_match": False,
            "kernel_identity_detail": None,
            "backup_valid": bank.backup_valid,
            "backup_failures": list(bank.backup_failures),
            "passes_bank_checks": bank.passes_bank_checks,
            "bank_check_failures": list(bank.bank_check_failures),
            "analysis_error": bank.error,
            "patch": None,
            "patch_error": None,
        }

    payload = bank_to_jsonable(
        bank.analysis,
        would_write=would_write,
        write_decision=write_decision,
    )
    payload.update({
        "backup_valid": bank.backup_valid,
        "backup_failures": list(bank.backup_failures),
        "passes_bank_checks": bank.passes_bank_checks,
        "bank_check_failures": list(bank.bank_check_failures),
        "analysis_error": bank.error,
    })
    return payload


def inspection_to_jsonable(
    inspection: FlashInspection,
    *,
    write_policy: str = "read_only",
) -> dict[str, object]:
    strict_analysis = inspection.strict_analysis

    def decision(bank: BankInspection) -> str:
        if strict_analysis is not None and bank.analysis is not None:
            return write_decision_for_bank(strict_analysis, bank.analysis)
        if bank.error is not None:
            return f"bank inspection failed: {bank.error}"
        return "no firmware write planned"

    return {
        "active_bank": inspection.active_bank,
        "write_policy": write_policy,
        "boot": inspection.boot.to_jsonable(),
        "running_login": inspection.running_login,
        "banks": [
            bank_inspection_to_jsonable(inspection.primary, write_decision=decision(inspection.primary)),
            bank_inspection_to_jsonable(inspection.secondary, write_decision=decision(inspection.secondary)),
        ],
    }


def bank_checks_error_message(analysis: FlashAnalysis) -> str:
    """Why no bank could be checked, then each bank's result."""
    return "\n".join((
        "No firmware bank passed its checksum and kernel checks",
        _bank_selection_line(analysis.primary),
        _bank_selection_line(analysis.secondary),
    ))


def _bank_selection_line(bank: BankAnalysis) -> str:
    if bank.passes_bank_checks:
        return f"{bank.name} accepted"
    return f"{bank.name} rejected: {', '.join(bank.bank_check_failures)}"


def bank_inspection_status_line(bank: BankInspection) -> str:
    backup_status = "valid" if bank.backup_valid else "invalid"
    checks = "pass" if bank.passes_bank_checks else "fail"
    details = [
        f"{bank.name}: backup={backup_status}",
        f"checks={checks}",
        f"sha256={bank.sha256}",
    ]
    if bank.analysis is None:
        if bank.error is not None:
            details.append(f"error={bank.error}")
        return "; ".join(details)

    footer = bank.analysis.footer
    details.extend((
        f"footer=0x{footer.checksum:08x}",
        f"acp_match={bank.analysis.acp_checksum_matches}",
        f"LOGIN={bank.analysis.login.classification}",
    ))
    if bank.backup_failures:
        details.append(f"backup_failures={', '.join(bank.backup_failures)}")
    if bank.bank_check_failures:
        details.append(f"check_failures={', '.join(bank.bank_check_failures)}")
    return "; ".join(details)
