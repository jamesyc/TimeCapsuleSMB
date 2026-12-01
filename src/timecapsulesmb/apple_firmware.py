from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import os
import plistlib
import re
import tempfile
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
    """A build could not be downloaded or saved to the cache; trying again may work."""


class CatalogEntryError(FlashAnalysisError):
    """Apple's catalog entry for a build names no file to download; trying again does not help."""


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


def load_apple_firmware_catalog(*, cache_dir: Path) -> list[dict[str, object]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = cache_dir / "version.xml"
    try:
        catalog_data = http_get(APPLE_FIRMWARE_CATALOG_URL, timeout=60, max_bytes=APPLE_FIRMWARE_CATALOG_MAX_BYTES)
        # Never replace a usable cache with an incomplete or invalid catalog.
        entries = _parse_firmware_catalog(catalog_data)
        _atomic_write_bytes(catalog_path, catalog_data)
        return entries
    except Exception as exc:
        if not catalog_path.exists():
            if isinstance(exc, FlashAnalysisError):
                raise
            raise FlashAnalysisError(f"Failed to download Apple firmware catalog: {exc}") from exc
        return _parse_firmware_catalog(catalog_path.read_bytes())


def firmware_template_cache_path(*, cache_dir: Path, product_id: str, version: str, url: str) -> Path:
    suffix = sha256_hex(url.encode("utf-8"))[:12]
    parsed_name = Path(urlparse(url).path).name or "firmware.basebinary"
    if not parsed_name.endswith(".basebinary"):
        parsed_name = f"{parsed_name}.basebinary"
    filename = f"{safe_path_part(version)}-{suffix}-{safe_path_part(parsed_name)}"
    return cache_dir / safe_path_part(product_id) / filename


def read_cached_or_download_template(entry: dict[str, object], *, cache_dir: Path) -> FirmwareTemplateCandidate:
    product_id = str(entry.get("productID") or "")
    version = str(entry.get("version") or "")
    url = str(entry.get("location") or "")
    if not product_id or not version or not url:
        raise CatalogEntryError("Apple firmware catalog entry is missing productID, version, or location")
    expected_size_raw = entry.get("sizeInBytes")
    expected_size = expected_size_raw if isinstance(expected_size_raw, int) else None
    path = firmware_template_cache_path(cache_dir=cache_dir, product_id=product_id, version=version, url=url)
    if path.exists():
        data = path.read_bytes()
        if expected_size is None or len(data) == expected_size:
            return FirmwareTemplateCandidate(
                data=data,
                source=url,
                path=path,
                product_id=product_id,
                version=version,
                expected_size=expected_size,
                from_cache=True,
            )

    return download_firmware_template_to_cache(
        url=url,
        path=path,
        product_id=product_id,
        version=version,
        expected_size=expected_size,
    )


def download_firmware_template_to_cache(
    *,
    url: str,
    path: Path,
    product_id: str,
    version: str,
    expected_size: int | None,
) -> FirmwareTemplateCandidate:
    try:
        data = http_get(url, timeout=120, max_bytes=APPLE_FIRMWARE_TEMPLATE_MAX_BYTES)
    except Exception as exc:
        raise TemplateDownloadError(f"failed to download Apple firmware template: {exc}") from exc
    # A short or long file is a download cut off or garbled on the way.
    if expected_size is not None and len(data) != expected_size:
        raise TemplateDownloadError(
            f"downloaded Apple firmware template size mismatch for {url}: "
            f"got {len(data)}, expected {expected_size}"
        )
    try:
        _atomic_write_bytes(path, data)
    except OSError as exc:
        raise TemplateDownloadError(f"failed to write Apple firmware template cache {path}: {exc}") from exc
    return FirmwareTemplateCandidate(
        data=data,
        source=url,
        path=path,
        product_id=product_id,
        version=version,
        expected_size=expected_size,
        from_cache=False,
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
) -> Iterable[FirmwareTemplateCandidate]:
    normalized_syap = normalize_syap(syap)
    if firmware_template is not None:
        path = firmware_template.expanduser().resolve()
        try:
            data = path.read_bytes()
        except OSError as exc:
            # The file's name only: errors reach telemetry.
            raise FlashAnalysisError(f"failed to read firmware template {path.name}: {exc.strerror or exc}") from exc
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
    catalog = load_apple_firmware_catalog(cache_dir=resolved_cache_dir)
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
            yield read_cached_or_download_template(entry, cache_dir=resolved_cache_dir)
        except (TemplateDownloadError, CatalogEntryError) as exc:
            yield FirmwareTemplateCandidate(
                data=b"",
                source=str(entry.get("location") or ""),
                path=None,
                product_id=str(entry.get("productID") or "") or None,
                version=str(entry.get("version") or "") or None,
                error=exc,
            )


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
