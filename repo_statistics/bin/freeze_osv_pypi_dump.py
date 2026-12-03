#!/usr/bin/env python

"""
Freeze today's OSV PyPI vulnerability dump into a dated reference folder.

Writes `<output_root>/dependency-reference-<date>/osv-pypi-<date>.zip` and records its
provenance (sha256, size, GCS generation, last-modified) in that folder's `manifest.json`.
"""

import hashlib
import json
import logging
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

OSV_PYPI_URL = "https://osv-vulnerabilities.storage.googleapis.com/PyPI/all.zip"
USER_AGENT = "repo-statistics-reference-data"
MANIFEST_NAME = "manifest.json"


def reference_dir(output_root: str | Path, snapshot_date: str) -> Path:
    return Path(output_root) / f"dependency-reference-{snapshot_date}"


def update_manifest(ref_dir: Path, updates: dict) -> dict:
    """Merge `updates` into the folder's `manifest.json` and write it back."""
    manifest_path = ref_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    manifest.update(updates)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def freeze_osv_pypi_dump(
    output_root: str | Path,
    snapshot_date: str | None = None,
    force: bool = False,
    timeout_seconds: float = 300,
) -> Path:
    """
    Download the OSV PyPI dump into `dependency-reference-<date>/osv-pypi-<date>.zip`.

    Records the zip's sha256, GCS generation, md5 header and `last-modified` in
    `manifest.json`. The bucket is rebuilt continuously, so the zip itself is kept.
    """
    snapshot_date = snapshot_date or datetime.now(UTC).date().isoformat()
    ref_dir = reference_dir(output_root, snapshot_date)
    ref_dir.mkdir(parents=True, exist_ok=True)
    zip_path = ref_dir / f"osv-pypi-{snapshot_date}.zip"
    if zip_path.exists() and not force:
        raise FileExistsError(f"{zip_path} already exists; pass --force to replace it.")

    partial = zip_path.with_suffix(".zip.partial")
    sha256 = hashlib.sha256()
    size = 0
    request = urllib.request.Request(OSV_PYPI_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        headers = response.headers
        with partial.open("wb") as f:
            while chunk := response.read(1 << 20):
                f.write(chunk)
                sha256.update(chunk)
                size += len(chunk)
    partial.replace(zip_path)

    update_manifest(
        ref_dir,
        {
            "snapshot_date": snapshot_date,
            "osv_zip": zip_path.name,
            "osv_source_url": OSV_PYPI_URL,
            "osv_sha256": sha256.hexdigest(),
            "osv_size_bytes": size,
            "osv_gcs_generation": headers.get("x-goog-generation"),
            "osv_gcs_hash": headers.get_all("x-goog-hash"),
            "osv_last_modified": headers.get("last-modified"),
            "osv_downloaded_at": datetime.now(UTC).isoformat(),
        },
    )
    log.info(f"Froze OSV PyPI dump to {zip_path} (sha256 {sha256.hexdigest()}).")
    return zip_path


app = typer.Typer()


@app.command()
def cli(
    output_root: Annotated[Path, typer.Argument(help="Folder for the dated reference dir.")],
    date: Annotated[
        str | None, typer.Option(help="Snapshot date (YYYY-MM-DD), default today UTC.")
    ] = None,
    force: Annotated[bool, typer.Option(help="Replace an existing zip.")] = False,
) -> None:
    """Download the OSV PyPI dump into `dependency-reference-<date>/`."""
    logging.basicConfig(level=logging.INFO)
    freeze_osv_pypi_dump(output_root, snapshot_date=date, force=force)


def main() -> None:
    app()


if __name__ == "__main__":
    app()
