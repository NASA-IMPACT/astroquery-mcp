"""Turn astroquery results into JSON-compatible data.

Tables go through `table_to_dict()` with the call's `Limits`. Science products (FITS, lazy
FileContainers, binary blobs, large arrays, downloaded files) are stored as artifacts and
replaced by references. New product types: extend `_store_product()`.
"""

import io
from pathlib import Path
from typing import Any

import numpy as np
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.table import Table

from artifacts import COMPRESSION_EXTENSIONS, ArtifactCall, filename_from_url, get_store
from limits import Limits
from utils.table_utils import table_to_dict

# Table columns that pair a downloaded file with its source URL (e.g. MAST download_products)
LOCAL_PATH_COLUMNS = ("Local Path", "local_path", "LocalPath")
URL_COLUMNS = ("URL", "url", "access_url")
# Results this small stay inline; anything bigger is stored as an artifact
MAX_INLINE_BYTES = 4096
MAX_INLINE_ARRAY_SIZE = 1000


def _is_file_container(value: Any) -> bool:
    return type(value).__name__ == "FileContainer" and hasattr(value, "get_string")


def _existing_file(value: str, artifacts: ArtifactCall) -> Path | None:
    """Return the file a returned string points at (absolute, or relative to the call dir)."""
    if not artifacts.accept_paths or not value or len(value) > 1024 or "\n" in value or "\x00" in value:
        return None
    candidates = [Path(value)]
    if artifacts.has_dir and not Path(value).is_absolute():
        candidates.insert(0, artifacts.dir / value)
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def note_table_urls(result: Any, artifacts: ArtifactCall) -> None:
    """Remember source URLs listed next to local paths in result tables."""
    tables = result if isinstance(result, list) else [result]
    for table in tables:
        if not isinstance(table, Table):
            continue
        path_col = next((c for c in LOCAL_PATH_COLUMNS if c in table.colnames), None)
        url_col = next((c for c in URL_COLUMNS if c in table.colnames), None)
        if not (path_col and url_col):
            continue
        for row in table:
            path, url = row[path_col], row[url_col]
            if isinstance(path, str) and isinstance(url, str) and path and url:
                artifacts.note_url(path, url)


def _artifact_ref(descriptor: dict[str, Any]) -> dict[str, Any]:
    return {"artifact_id": descriptor["artifact_id"], "filename": descriptor["filename"]}


def _store_product(result: Any, artifacts: ArtifactCall) -> dict[str, Any] | None:
    """Store a science product as an artifact; return a reference, or None if not a product."""
    archive = artifacts.archive
    if _is_file_container(result):
        url = str(result._target)
        data = result.get_string()
        filename = filename_from_url(url, f"{archive}_product")
        # get_readable_fileobj decompresses, so the stored file is not compressed
        for ext in COMPRESSION_EXTENSIONS:
            if filename.lower().endswith(ext):
                filename = filename[: -len(ext)]
        data = data if isinstance(data, bytes) else data.encode()
        return _artifact_ref(artifacts.add_bytes(data, filename, url))
    if isinstance(result, fits.HDUList):
        return _artifact_ref(artifacts.add_hdulist(result, f"{archive}_product.fits"))
    if isinstance(result, fits.PrimaryHDU):
        return _artifact_ref(artifacts.add_hdulist(fits.HDUList([result]), f"{archive}_product.fits"))
    if isinstance(result, fits.hdu.base.ExtensionHDU):
        return _artifact_ref(artifacts.add_hdulist(fits.HDUList([fits.PrimaryHDU(), result]), f"{archive}_product.fits"))
    if isinstance(result, (bytes, bytearray)):
        data = bytes(result)
        filename = f"{archive}_product" if data[:9] == b"SIMPLE  =" else f"{archive}_product.bin"
        return _artifact_ref(artifacts.add_bytes(data, filename))
    if isinstance(result, np.ndarray) and result.size > MAX_INLINE_ARRAY_SIZE:
        buffer = io.BytesIO()
        np.save(buffer, result, allow_pickle=False)
        descriptor = artifacts.add_bytes(buffer.getvalue(), f"{archive}_array.npy")
        return {**_artifact_ref(descriptor), "shape": list(result.shape), "dtype": str(result.dtype)}
    return None


def serialize_result(
    result: Any,
    artifacts: ArtifactCall | None = None,
    limits: Limits | None = None,
    fetch_rows: int | None = None,
) -> Any:
    """Serialize astroquery results to JSON-compatible format.

    Handles Astropy Tables, SkyCoords, Quantities, etc. Science products (FITS HDULists, lazy
    FileContainers, binary blobs, large arrays, paths to downloaded files) are never inlined:
    they are stored in the artifact store and replaced by {"artifact_id", "filename"} references.
    Every table, at any nesting level, is cut to `limits` (None = no limits). `fetch_rows` is
    the row limit that was put into the query itself, if any (see `table_to_dict`).
    """
    if result is None:
        return None

    if artifacts is None:
        artifacts = ArtifactCall(get_store(), "unknown")

    # Short text responses stay inline; binary or large payloads become artifacts
    if isinstance(result, (bytes, bytearray)) and len(result) <= MAX_INLINE_BYTES and b"\x00" not in result:
        try:
            return bytes(result).decode("utf-8")
        except UnicodeDecodeError:
            pass

    product = _store_product(result, artifacts)
    if product is not None:
        return product

    # Path to a file the library downloaded
    if isinstance(result, str) and (path := _existing_file(result, artifacts)):
        return _artifact_ref(artifacts.add_file(path))

    # Astropy Table
    if isinstance(result, Table):
        return table_to_dict(result, limits, fetch_rows)

    # List of Tables
    if isinstance(result, list) and result and all(isinstance(t, Table) for t in result):
        return [table_to_dict(t, limits, fetch_rows) for t in result]

    # SkyCoord - provide rich output with multiple formats
    if isinstance(result, SkyCoord):
        # Handle both single coordinates and arrays
        if result.isscalar:
            return {
                "ra_deg": float(result.ra.deg),
                "dec_deg": float(result.dec.deg),
                "ra_hms": result.ra.to_string(unit=u.hour, sep="hms", precision=2),
                "dec_dms": result.dec.to_string(unit=u.deg, sep="dms", precision=1),
                "frame": result.frame.name,
                "galactic": {
                    "l": float(result.galactic.l.deg),
                    "b": float(result.galactic.b.deg),
                },
                "hmsdms": result.to_string("hmsdms"),
                "decimal": result.to_string("decimal", precision=4),
            }
        else:
            # Array of coordinates
            return {
                "count": len(result),
                "ra_deg": result.ra.deg.tolist(),
                "dec_deg": result.dec.deg.tolist(),
                "frame": result.frame.name,
            }

    # Astropy Quantity
    if hasattr(result, "value") and hasattr(result, "unit"):
        if np.ndim(result.value) == 0:
            return {"value": float(result.value), "unit": str(result.unit)}
        return {"value": serialize_result(np.asarray(result.value), artifacts, limits, fetch_rows), "unit": str(result.unit)}

    # Small numpy arrays inline (large ones were stored above)
    if isinstance(result, np.ndarray):
        return result.tolist()

    # Dict - recursively serialize
    if isinstance(result, dict):
        return {k: serialize_result(v, artifacts, limits, fetch_rows) for k, v in result.items()}

    # List/tuple - recursively serialize
    if isinstance(result, (list, tuple)):
        return [serialize_result(item, artifacts, limits, fetch_rows) for item in result]

    # Numpy types
    if hasattr(result, "item"):
        return result.item()

    return result
