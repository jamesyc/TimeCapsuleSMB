from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import importlib
import struct
from typing import Mapping
import zlib

from timecapsulesmb.core.error_codes import CodedError
from timecapsulesmb.core.errors import missing_dependency_message, require_python_module
from timecapsulesmb.core.install import tcapsule_command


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
    footer: FooterInfo
    footer_valid: bool
    acp_checksum: int | None
    acp_checksum_matches: bool | None
    gzip_member: GzipMemberInfo
    decompressed_sha256: str
    login: LoginInfo
    kernel_identity_match: bool
    kernel_identity_detail: str
    active_selection_failures: tuple[str, ...]
    patch: PatchBuildInfo | None
    patch_error: str | None

    @property
    def valid_for_active_selection(self) -> bool:
        return not self.active_selection_failures


@dataclass(frozen=True)
class ActiveSelectionInfo:
    status: str
    candidates: tuple[str, ...]
    selected_by: str | None


@dataclass(frozen=True)
class FlashAnalysis:
    primary: BankAnalysis
    secondary: BankAnalysis
    active_bank: str | None
    active_selection: ActiveSelectionInfo

    @property
    def active(self) -> BankAnalysis | None:
        if self.active_bank == self.primary.name:
            return self.primary
        if self.active_bank == self.secondary.name:
            return self.secondary
        return None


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
    active_candidate: bool
    active_failures: tuple[str, ...]
    live_login_match: bool | None
    error: str | None
    # The footer slot at bank end - 32, where ACPd and the bootloader read it:
    # its checksum (None when the slot holds no plausible footer) and whether
    # this read of the data matches it. find_footer only accepts a matching
    # footer, so a bank whose data no longer matches has no analysis.
    stored_footer_checksum: int | None = None
    stored_footer_matches_data: bool = False


@dataclass(frozen=True)
class FlashInspection:
    primary: BankInspection
    secondary: BankInspection
    active_selection: ActiveSelectionInfo

    @property
    def active_bank(self) -> str | None:
        candidates = self.active_selection.candidates
        return candidates[0] if len(candidates) == 1 else None

    @property
    def strict_analysis(self) -> FlashAnalysis | None:
        if self.primary.analysis is None or self.secondary.analysis is None:
            return None
        return FlashAnalysis(
            primary=self.primary.analysis,
            secondary=self.secondary.analysis,
            active_bank=self.active_bank,
            active_selection=self.active_selection,
        )


def write_decision_for_bank(analysis: FlashAnalysis, bank: BankAnalysis) -> str:
    if analysis.active_bank is None:
        if analysis.active_selection.status == "no_candidates":
            return "active bank selection failed: no candidates passed; no patched output written"
        if analysis.active_selection.status == "multiple_candidates":
            return "active bank selection failed: multiple candidates passed; no patched output written"
        return "active bank selection failed; no patched output written"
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


def _active_selection_failures(
    *,
    name: str,
    footer_valid: bool,
    footer_checksum: int,
    acp_checksum: int | None,
    acp_checksum_matches: bool | None,
    kernel_identity_match: bool,
    kernel_identity_detail: str,
) -> tuple[str, ...]:
    failures: list[str] = []
    if not footer_valid:
        failures.append("footer checksum invalid")
    checksum_property = _checksum_property_for_bank(name)
    if acp_checksum_matches is None:
        failures.append(f"{checksum_property} missing")
    elif not acp_checksum_matches:
        detail = "unknown" if acp_checksum is None else f"0x{acp_checksum:08x}"
        failures.append(
            f"{checksum_property} mismatch: acp={detail} footer=0x{footer_checksum:08x}"
        )
    if not kernel_identity_match:
        failures.append(kernel_identity_detail)
    return tuple(failures)


def _backup_validation_failures(bank: BankAnalysis) -> tuple[str, ...]:
    failures: list[str] = []
    if not bank.footer_valid:
        failures.append("footer checksum invalid")
    checksum_property = _checksum_property_for_bank(bank.name)
    if bank.acp_checksum_matches is None:
        failures.append(f"{checksum_property} missing")
    elif not bank.acp_checksum_matches:
        detail = "unknown" if bank.acp_checksum is None else f"0x{bank.acp_checksum:08x}"
        failures.append(
            f"{checksum_property} mismatch: acp={detail} footer=0x{bank.footer.checksum:08x}"
        )
    return tuple(failures)


def _live_login_match(
    analysis: BankAnalysis,
    *,
    live_login: bytes | None,
    saved_live_login_match: bool | None,
) -> bool | None:
    if live_login is None:
        return saved_live_login_match
    if not live_login:
        return None
    return live_login in analysis.gzip_member.decompressed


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
    data_view = memoryview(data)
    footer_valid = (zlib.adler32(data_view[: footer.end_offset]) & 0xFFFFFFFF) == footer.checksum
    acp_matches = None if acp_checksum is None else acp_checksum == footer.checksum
    gzip_member = find_gzip_member(data, footer)
    login = classify_login(gzip_member.decompressed)
    identity_match, identity_detail = _identity_matches(gzip_member.decompressed, os_release=os_release)
    selection_failures = _active_selection_failures(
        name=name,
        footer_valid=footer_valid,
        footer_checksum=footer.checksum,
        acp_checksum=acp_checksum,
        acp_checksum_matches=acp_matches,
        kernel_identity_match=identity_match,
        kernel_identity_detail=identity_detail,
    )
    analysis = BankAnalysis(
        name=name,
        device=device,
        data=data,
        sha256=sha256_hex(data),
        size=len(data),
        footer=footer,
        footer_valid=footer_valid,
        acp_checksum=acp_checksum,
        acp_checksum_matches=acp_matches,
        gzip_member=gzip_member,
        decompressed_sha256=sha256_hex(gzip_member.decompressed),
        login=login,
        kernel_identity_match=identity_match,
        kernel_identity_detail=identity_detail,
        active_selection_failures=selection_failures,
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
    if len(data) < 32:
        return None
    checksum, end_offset = struct.unpack_from(">II", data, len(data) - 32)
    if end_offset == 0 or end_offset > len(data) - 32:
        return None
    return checksum, (zlib.adler32(memoryview(data)[:end_offset]) & 0xFFFFFFFF) == checksum


def inspect_bank(
    *,
    name: str,
    device: str,
    data: bytes,
    acp_checksum: int | None,
    os_release: str,
    build_patch_candidate: bool = False,
    live_login: bytes | None = None,
    saved_live_login_match: bool | None = None,
) -> BankInspection:
    footer_slot = stored_footer(data)
    footer_fields = {
        "stored_footer_checksum": None if footer_slot is None else footer_slot[0],
        "stored_footer_matches_data": footer_slot is not None and footer_slot[1],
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
            active_candidate=False,
            active_failures=(error,),
            live_login_match=None,
            error=error,
            **footer_fields,
        )
    backup_failures = _backup_validation_failures(analysis)
    active_failures = backup_failures
    if not analysis.kernel_identity_match:
        active_failures = active_failures + (analysis.kernel_identity_detail,)
    live_login_match = _live_login_match(
        analysis,
        live_login=live_login,
        saved_live_login_match=saved_live_login_match,
    )
    return BankInspection(
        name=name,
        device=device,
        size=analysis.size,
        sha256=analysis.sha256,
        acp_checksum=analysis.acp_checksum,
        analysis=analysis,
        backup_valid=not backup_failures,
        backup_failures=backup_failures,
        active_candidate=not active_failures,
        active_failures=active_failures,
        live_login_match=live_login_match,
        error=None,
        **footer_fields,
    )


def inspect_flash_banks(
    *,
    primary_data: bytes,
    secondary_data: bytes,
    cks1: int | None,
    cks2: int | None,
    os_release: str,
    build_primary_patch_candidate: bool = False,
    live_login: bytes | None = None,
    saved_live_login_matches: Mapping[str, bool | None] | None = None,
) -> FlashInspection:
    def saved_match(name: str) -> bool | None:
        if saved_live_login_matches is None:
            return None
        return saved_live_login_matches.get(name)

    primary = inspect_bank(
        name="primary",
        device="/dev/rflash0.raw",
        data=primary_data,
        acp_checksum=cks1,
        os_release=os_release,
        build_patch_candidate=build_primary_patch_candidate,
        live_login=live_login,
        saved_live_login_match=saved_match("primary"),
    )
    secondary = inspect_bank(
        name="secondary",
        device="/dev/rflash1.raw",
        data=secondary_data,
        acp_checksum=cks2,
        os_release=os_release,
        build_patch_candidate=False,
        live_login=live_login,
        saved_live_login_match=saved_match("secondary"),
    )
    candidate_banks = tuple(bank for bank in (primary, secondary) if bank.active_candidate)
    active_candidates = tuple(bank.name for bank in candidate_banks)
    if len(active_candidates) == 1:
        active_selection = ActiveSelectionInfo(
            status="selected",
            candidates=active_candidates,
            selected_by="automatic",
        )
    elif not active_candidates:
        active_selection = ActiveSelectionInfo(
            status="no_candidates",
            candidates=active_candidates,
            selected_by=None,
        )
    else:
        live_login_candidates = tuple(bank.name for bank in candidate_banks if bank.live_login_match is True)
        if len(live_login_candidates) == 1:
            active_selection = ActiveSelectionInfo(
                status="selected",
                candidates=live_login_candidates,
                selected_by="live_login",
            )
        else:
            active_selection = ActiveSelectionInfo(
                status="multiple_candidates",
                candidates=active_candidates,
                selected_by=None,
            )
    return FlashInspection(primary=primary, secondary=secondary, active_selection=active_selection)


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
            "valid": bank.footer_valid,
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
        "active_selection_failures": list(bank.active_selection_failures),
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
            "active_selection_failures": list(bank.active_failures),
            "backup_valid": bank.backup_valid,
            "backup_failures": list(bank.backup_failures),
            "active_candidate": bank.active_candidate,
            "active_failures": list(bank.active_failures),
            "live_login_match": bank.live_login_match,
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
        "active_candidate": bank.active_candidate,
        "active_failures": list(bank.active_failures),
        "live_login_match": bank.live_login_match,
        "analysis_error": bank.error,
    })
    return payload


def inspection_to_jsonable(
    inspection: FlashInspection,
    *,
    write_policy: str = "active_bank_only",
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
        "active_selection": {
            "status": inspection.active_selection.status,
            "candidates": list(inspection.active_selection.candidates),
            "selected_by": inspection.active_selection.selected_by,
        },
        "banks": [
            bank_inspection_to_jsonable(inspection.primary, write_decision=decision(inspection.primary)),
            bank_inspection_to_jsonable(inspection.secondary, write_decision=decision(inspection.secondary)),
        ],
    }


def active_selection_error_message(analysis: FlashAnalysis, *, write: bool) -> str:
    """Why no bank was chosen, as a sentence: an error's message starts it."""
    text = _active_selection_error_text(analysis, write=write)
    return text[:1].upper() + text[1:]


def _active_selection_error_text(analysis: FlashAnalysis, *, write: bool) -> str:
    prefix = "refusing to write because " if write else ""
    selection = analysis.active_selection
    if selection.status == "no_candidates":
        return "\n".join((
            f"{prefix}no firmware bank passed active selection checks",
            _bank_selection_line(analysis.primary),
            _bank_selection_line(analysis.secondary),
        ))
    if selection.status == "multiple_candidates":
        candidates = ", ".join(selection.candidates)
        return "\n".join((
            f"{prefix}multiple firmware banks passed active selection checks: {candidates}",
            _bank_selection_line(analysis.primary),
            _bank_selection_line(analysis.secondary),
        ))
    return f"{prefix}active firmware bank selection failed"


def _bank_selection_line(bank: BankAnalysis) -> str:
    if bank.valid_for_active_selection:
        return f"{bank.name} accepted"
    return f"{bank.name} rejected: {', '.join(bank.active_selection_failures)}"


def bank_inspection_status_line(bank: BankInspection) -> str:
    backup_status = "valid" if bank.backup_valid else "invalid"
    active_status = "candidate" if bank.active_candidate else "not_candidate"
    details = [
        f"{bank.name}: backup={backup_status}",
        f"active={active_status}",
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
    if bank.active_failures:
        details.append(f"active_failures={', '.join(bank.active_failures)}")
    return "; ".join(details)
