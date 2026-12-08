from __future__ import annotations

from collections.abc import Iterable
import contextlib
from dataclasses import dataclass, field
import os
import plistlib
import re
import tempfile
import urllib.error
from pathlib import Path
from urllib.parse import urlparse

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.paths import default_user_data_dir, safe_path_part
from timecapsulesmb.flash import FlashAnalysisError, sha256_hex
from timecapsulesmb.transport.http import http_get


APPLE_FIRMWARE_CATALOG_URL = "https://apsu.apple.com/version.xml"
# Far above what Apple serves: the catalog is about 40 KB, an AirPort
# firmware 6 to 8 MB.
APPLE_FIRMWARE_CATALOG_MAX_BYTES = 4 * 1024 * 1024
APPLE_FIRMWARE_TEMPLATE_MAX_BYTES = 64 * 1024 * 1024
FIRMWARE_KEY_ISSUE_URL = "https://github.com/jamesyc/TimeCapsuleSMB/issues"
UNSUPPORTED_FIRMWARE_KEY_MESSAGE = (
    "We do not have firmware encryption keys for this AirPort firmware product yet. "
    f"Please file an issue at {FIRMWARE_KEY_ISSUE_URL} so the key can be added."
)


class TemplateDownloadError(FlashAnalysisError):
    """A build could not be downloaded; trying again may work.

    `unreachable` says the connection to Apple's server failed (no connection,
    a timeout, a reset, a TLS failure), unlike an error status or a file that
    arrived short: the run then downloads nothing more, since each download
    would fail or wait out the same timeout.
    """

    def __init__(self, message: str, *, unreachable: bool = False) -> None:
        super().__init__(message)
        self.unreachable = unreachable


def _connection_failed(exc: BaseException) -> bool:
    """Whether a failed http_get failed on the connection itself: it keeps the
    socket's error as the cause, and an error status is an HTTPError."""
    cause = exc.__cause__
    return isinstance(cause, OSError) and not isinstance(cause, urllib.error.HTTPError)


class CatalogEntryError(FlashAnalysisError):
    """Apple's catalog entry for a build names no file to download; trying again does not help."""


@dataclass
class FirmwareDownloads:
    """One run's downloads from Apple's server, shared by every bank it checks.

    The catalog is downloaded once (`catalog`). Once the connection to the
    server has failed, for the catalog or a build, nothing more is downloaded:
    each download would fail the same way or wait out the same timeout. The
    catalog and builds already cached are still used.
    """

    unreachable: TemplateDownloadError | None = None
    catalog: list[dict[str, object]] | None = field(default=None, repr=False)

    def get(self, url: str) -> bytes:
        """A build's file, over HTTPS (secure_url)."""
        if self.unreachable is not None:
            raise TemplateDownloadError(
                f"not downloaded: the connection to Apple's server failed for an earlier download ({self.unreachable})",
                unreachable=True,
            )
        try:
            return http_get(secure_url(url), timeout=120, max_bytes=APPLE_FIRMWARE_TEMPLATE_MAX_BYTES)
        except Exception as exc:
            error = TemplateDownloadError(
                f"failed to download Apple firmware template: {exc}", unreachable=_connection_failed(exc),
            )
            if error.unreachable:
                self.unreachable = error
            raise error from exc


def secure_url(url: str) -> str:
    """Apple's catalog names each build by an http URL, and Apple serves the same
    path over HTTPS. Nothing else checks a build before patch writes it to the
    bank, and the bootloader checks no signature, so only TLS keeps a build from
    being swapped on the way."""
    return "https://" + url[len("http://"):] if url[: len("http://")].lower() == "http://" else url


@dataclass(frozen=True)
class FirmwareTemplateCandidate:
    data: bytes
    source: str
    path: Path | None
    product_id: str | None
    version: str | None
    expected_size: int | None = None
    from_cache: bool = False
    # Why this catalog build could not be had (TemplateDownloadError or
    # CatalogEntryError); `data` is then empty. The search goes on to the
    # next build instead of stopping.
    error: FlashAnalysisError | None = None
    # The search's downloads, for downloading a cached build again.
    downloads: FirmwareDownloads | None = field(default=None, compare=False, repr=False)


def firmware_source_field(source: str) -> str:
    """A firmware source for errors and telemetry: Apple's URL, or only the name of a file on this Mac."""
    return source if source.startswith(("http://", "https://")) else Path(source).name


def default_firmware_template_cache_root() -> Path:
    return default_user_data_dir() / "firmware-templates"


def normalize_syap(value: str | int | None) -> str:
    if value is None:
        raise FlashAnalysisError("Cannot select firmware template because syAP is missing")
    text = str(value).strip()
    if not text:
        raise FlashAnalysisError("Cannot select firmware template because syAP is empty")
    try:
        return str(int(text, 0))
    except ValueError as exc:
        raise FlashAnalysisError(f"Cannot select firmware template because syAP is invalid: {text!r}") from exc


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass


def _parse_firmware_catalog(data: bytes) -> list[dict[str, object]]:
    try:
        catalog = plistlib.loads(data)
    except Exception as exc:
        raise FlashAnalysisError("Failed to parse Apple firmware catalog") from exc
    updates = catalog.get("firmwareUpdates") if isinstance(catalog, dict) else None
    if not isinstance(updates, list):
        raise FlashAnalysisError("Apple firmware catalog did not contain firmwareUpdates")
    return [entry for entry in updates if isinstance(entry, dict)]


def load_apple_firmware_catalog(*, cache_dir: Path, downloads: FirmwareDownloads | None = None) -> list[dict[str, object]]:
    """Apple's catalog, downloaded once per `downloads`, or else the copy cached by an earlier run.

    When the connection to the server failed, `downloads` downloads no build either.
    """
    if downloads is not None and downloads.catalog is not None:
        return downloads.catalog
    entries = _download_or_cached_catalog(cache_dir=cache_dir, downloads=downloads)
    if downloads is not None:
        downloads.catalog = entries
    return entries


def _download_or_cached_catalog(*, cache_dir: Path, downloads: FirmwareDownloads | None) -> list[dict[str, object]]:
    catalog_path = cache_dir / "version.xml"
    try:
        catalog_data = http_get(APPLE_FIRMWARE_CATALOG_URL, timeout=60, max_bytes=APPLE_FIRMWARE_CATALOG_MAX_BYTES)
        # Never replace a usable cache with an incomplete or invalid catalog.
        entries = _parse_firmware_catalog(catalog_data)
    except Exception as exc:
        cached = _read_cached_catalog(catalog_path)
        if cached is None:
            # No usable copy to fall back on: trying again may work, as for a build.
            raise FlashAnalysisError(
                f"Failed to download Apple firmware catalog: {exc}", code=ErrorCode.FLASH_FIRMWARE_UNCHECKED,
            ) from exc
        if downloads is not None and _connection_failed(exc):
            downloads.unreachable = TemplateDownloadError(
                f"failed to download Apple firmware catalog: {exc}", unreachable=True,
            )
        return cached
    try:
        _atomic_write_bytes(catalog_path, catalog_data)
    except OSError:
        # The cache only spares a later run the download: the catalog just
        # downloaded is still the newest one.
        pass
    return entries


def _read_cached_catalog(path: Path) -> list[dict[str, object]] | None:
    try:
        return _parse_firmware_catalog(path.read_bytes())
    except (OSError, FlashAnalysisError):
        return None


def firmware_template_cache_path(*, cache_dir: Path, product_id: str, version: str, url: str) -> Path:
    """Where the build at the catalog's `url` is cached, named after the HTTPS
    URL it is downloaded from (secure_url). A copy cached under the catalog's
    http URL is never read, and is deleted once the build is downloaded over
    HTTPS."""
    return _template_cache_path(cache_dir=cache_dir, product_id=product_id, version=version, url=url,
                                key=secure_url(url))


def _template_cache_path(*, cache_dir: Path, product_id: str, version: str, url: str, key: str) -> Path:
    suffix = sha256_hex(key.encode("utf-8"))[:12]
    parsed_name = Path(urlparse(url).path).name or "firmware.basebinary"
    if not parsed_name.endswith(".basebinary"):
        parsed_name = f"{parsed_name}.basebinary"
    filename = f"{safe_path_part(version)}-{suffix}-{safe_path_part(parsed_name)}"
    return cache_dir / safe_path_part(product_id) / filename


def read_cached_or_download_template(
    entry: dict[str, object], *, cache_dir: Path, downloads: FirmwareDownloads | None = None,
) -> FirmwareTemplateCandidate:
    """The build `entry` names, from the cache or else downloaded through `downloads`."""
    product_id = str(entry.get("productID") or "")
    version = str(entry.get("version") or "")
    url = str(entry.get("location") or "")
    if not product_id or not version or not url:
        raise CatalogEntryError("Apple firmware catalog entry is missing productID, version, or location")
    expected_size_raw = entry.get("sizeInBytes")
    expected_size = expected_size_raw if isinstance(expected_size_raw, int) else None
    path = firmware_template_cache_path(cache_dir=cache_dir, product_id=product_id, version=version, url=url)
    try:
        data: bytes | None = path.read_bytes()
    except OSError:
        # Not cached, or a copy this user cannot read: download it.
        data = None
    if data is not None and (expected_size is None or len(data) == expected_size):
        return FirmwareTemplateCandidate(
            data=data,
            source=url,
            path=path,
            product_id=product_id,
            version=version,
            expected_size=expected_size,
            from_cache=True,
            downloads=downloads,
        )
    candidate = download_firmware_template_to_cache(
        url=url,
        path=path,
        product_id=product_id,
        version=version,
        expected_size=expected_size,
        downloads=downloads,
    )
    if candidate.path is not None:
        # The copy an older release cached under the http URL is never read again.
        old_path = _template_cache_path(cache_dir=cache_dir, product_id=product_id, version=version, url=url, key=url)
        if old_path != path:
            with contextlib.suppress(OSError):
                old_path.unlink()
    return candidate


def download_firmware_template_to_cache(
    *,
    url: str,
    path: Path,
    product_id: str,
    version: str,
    expected_size: int | None,
    downloads: FirmwareDownloads | None = None,
) -> FirmwareTemplateCandidate:
    """Download the build at `url` and cache it at `path`; `source` stays the catalog's URL."""
    data = (downloads or FirmwareDownloads()).get(url)
    # A short or long file is a download cut off or garbled on the way.
    if expected_size is not None and len(data) != expected_size:
        raise TemplateDownloadError(
            f"downloaded Apple firmware template size mismatch for {url}: "
            f"got {len(data)}, expected {expected_size}"
        )
    cached_path: Path | None = path
    try:
        _atomic_write_bytes(path, data)
    except OSError:
        # The cache only spares a later run the download: the build
        # downloaded whole is still the one to use.
        cached_path = None
    return FirmwareTemplateCandidate(
        data=data,
        source=url,
        path=cached_path,
        product_id=product_id,
        version=version,
        expected_size=expected_size,
        from_cache=False,
        downloads=downloads,
    )


def refresh_cached_firmware_template_candidate(candidate: FirmwareTemplateCandidate) -> FirmwareTemplateCandidate | None:
    if not candidate.from_cache or candidate.path is None or candidate.product_id is None or candidate.version is None:
        return None
    return download_firmware_template_to_cache(
        url=candidate.source,
        path=candidate.path,
        product_id=candidate.product_id,
        version=candidate.version,
        expected_size=candidate.expected_size,
        downloads=candidate.downloads,
    )


def _version_key(version: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", version)
    return tuple(int(part) for part in parts)


def _sorted_firmware_entries(entries: list[dict[str, object]]) -> list[dict[str, object]]:
    return sorted(
        entries,
        key=lambda entry: (
            bool(entry.get("newest")),
            _version_key(str(entry.get("version") or "")),
            str(entry.get("version") or ""),
        ),
        reverse=True,
    )


def resolve_firmware_template_candidates(
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
    downloads: FirmwareDownloads | None = None,
) -> Iterable[FirmwareTemplateCandidate]:
    """The builds to try, newest first. `downloads` is the run's, when one run checks several banks."""
    normalized_syap = normalize_syap(syap)
    if firmware_template is not None:
        path = firmware_template.expanduser().resolve()
        try:
            data = path.read_bytes()
        except OSError as exc:
            # The file's name only: errors reach telemetry.
            raise FlashAnalysisError(
                f"failed to read firmware template {path.name}: {exc.strerror or exc}",
                code=ErrorCode.FLASH_FIRMWARE_UNUSABLE,
            ) from exc
        yield FirmwareTemplateCandidate(
            data=data,
            source=str(path),
            path=path,
            product_id=None,
            version=None,
            expected_size=None,
            from_cache=False,
        )
        return

    resolved_cache_dir = (cache_dir or default_firmware_template_cache_root()).expanduser().resolve()
    downloads = FirmwareDownloads() if downloads is None else downloads
    catalog = load_apple_firmware_catalog(cache_dir=resolved_cache_dir, downloads=downloads)
    entries = [entry for entry in catalog if str(entry.get("productID") or "") == normalized_syap]
    if firmware_version is not None:
        listed = sorted({str(entry.get("version") or "") for entry in entries} - {""}, key=_version_key)
        entries = [entry for entry in entries if str(entry.get("version") or "") == firmware_version]
        if not entries:
            raise FlashAnalysisError(
                f"Apple's catalog has no firmware {firmware_version} for syAP {normalized_syap}",
                code=ErrorCode.FLASH_FIRMWARE_VERSION_UNLISTED,
                detail=f"Versions listed for syAP {normalized_syap}: {', '.join(listed) or 'none'}",
            )
    if not entries:
        raise FlashAnalysisError(f"Apple firmware catalog has no basebinary templates for syAP {normalized_syap}")
    for entry in _sorted_firmware_entries(entries):
        try:
            candidate = read_cached_or_download_template(entry, cache_dir=resolved_cache_dir, downloads=downloads)
        except (TemplateDownloadError, CatalogEntryError) as exc:
            candidate = FirmwareTemplateCandidate(
                data=b"",
                source=str(entry.get("location") or ""),
                path=None,
                product_id=str(entry.get("productID") or "") or None,
                version=str(entry.get("version") or "") or None,
                error=exc,
            )
        yield candidate


def firmware_template_scope(*, firmware_template: Path | None, firmware_version: str | None) -> str:
    """Which builds a search covers: one template file, one named version, or the model's whole catalog.

    A file is the build it holds, so a version cannot name it as well.
    """
    if firmware_template is not None:
        if firmware_version is not None:
            raise FlashAnalysisError(
                "A firmware file and a firmware version cannot both be given: the file is the build",
                code=ErrorCode.VALIDATION_FAILED,
            )
        return "file"
    if firmware_version is not None:
        return "version"
    return "catalog"
