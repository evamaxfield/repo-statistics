#!/usr/bin/env python

"""
Build `release-dates.parquet`: the upload date of every PyPI release of every package
the analyzed repos depend on.

Dates come from the PyPI JSON API, with ecosyste.ms for versions PyPI no longer lists
and OSV malicious records for removed malicious versions. Each package is fetched once:
names are deduplicated, and every raw response is cached gzipped under the reference
folder (`pypi-raw/`, `ecosystems-raw/`), so reruns only fetch packages not yet cached.
"""

import gzip
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import polars as pl
import typer
from tqdm import tqdm

from ..dependencies import GIT_PKGS_VERSION
from ..dependency_versions import parse_timestamp
from ..imports import pep503_normalize
from ..osv import iter_osv_zip, malicious_pypi_versions
from .freeze_osv_pypi_dump import MANIFEST_NAME, USER_AGENT, update_manifest

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

PYPI_JSON_URL = "https://pypi.org/pypi/{name}/json"
ECOSYSTEMS_VERSIONS_URL = (
    "https://packages.ecosyste.ms/api/v1/registries/pypi.org/packages/{name}/versions"
    "?per_page=1000&page={page}"
)
_ECOSYSTEMS_PAGE_SIZE = 1000

RELEASE_DATES_SCHEMA = {
    "name": pl.String,
    "version": pl.String,
    "first_upload": pl.Datetime("us", "UTC"),
    "last_upload": pl.Datetime("us", "UTC"),
    "n_files": pl.Int64,
    "yanked": pl.Boolean,
    "requires_python": pl.String,
    "date_source": pl.String,
}


def collect_package_names(dependency_parquets: list[Path]) -> list[str]:
    """Collect unique PEP 503 PyPI names from dependency parquet files."""
    names: set[str] = set()
    for path in dependency_parquets:
        df = pl.read_parquet(path, columns=["name", "ecosystem"])
        pypi = df.filter(pl.col("ecosystem").str.to_lowercase() == "pypi")
        names.update(pep503_normalize(n) for n in pypi["name"].drop_nulls().unique())
    return sorted(names)


def _get_json(url: str, retries: int = 3, timeout_seconds: float = 30) -> object | None:
    """GET a JSON document; None on 404."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
        time.sleep(2**attempt)
    return None


def _cached_fetch(cache_path: Path, fetch: Callable[[], object | None]) -> object | None:
    if cache_path.exists():
        with gzip.open(cache_path, "rt") as f:
            cached = json.load(f)
        return None if cached == {"_missing": True} else cached
    data = fetch()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(cache_path, "wt") as f:
        json.dump({"_missing": True} if data is None else data, f)
    return data


def fetch_pypi_json(name: str, cache_dir: Path, delay_seconds: float) -> dict | None:
    def _fetch() -> object | None:
        time.sleep(delay_seconds)
        return _get_json(PYPI_JSON_URL.format(name=urllib.parse.quote(name)))

    data = _cached_fetch(cache_dir / f"{name}.json.gz", _fetch)
    return data if isinstance(data, dict) else None


def fetch_ecosystems_versions(name: str, cache_dir: Path, delay_seconds: float) -> list[dict]:
    def _fetch() -> object | None:
        versions: list[dict] = []
        page = 1
        while True:
            time.sleep(delay_seconds)
            batch = _get_json(
                ECOSYSTEMS_VERSIONS_URL.format(name=urllib.parse.quote(name), page=page)
            )
            if not isinstance(batch, list):
                break
            versions.extend(batch)
            if len(batch) < _ECOSYSTEMS_PAGE_SIZE:
                break
            page += 1
        return versions or None

    data = _cached_fetch(cache_dir / f"{name}.json.gz", _fetch)
    return data if isinstance(data, list) else []


def pypi_release_rows(name: str, data: dict) -> list[dict]:
    """One row per release with files; the date is the earliest file upload."""
    rows: list[dict] = []
    for version, files in (data.get("releases") or {}).items():
        uploads = [parse_timestamp(f.get("upload_time_iso_8601")) for f in files or []]
        uploads = [u for u in uploads if u is not None]
        if not uploads:
            continue
        requires = Counter(f.get("requires_python") for f in files if f.get("requires_python"))
        rows.append(
            {
                "name": name,
                "version": version,
                "first_upload": min(uploads),
                "last_upload": max(uploads),
                "n_files": len(files),
                "yanked": all(bool(f.get("yanked")) for f in files),
                "requires_python": requires.most_common(1)[0][0] if requires else None,
                "date_source": "pypi",
            }
        )
    return rows


def ecosystems_fallback_rows(
    name: str,
    versions: list[dict],
    pypi_listed: set[str],
) -> list[dict]:
    """Releases PyPI no longer lists, kept only when ecosyste.ms names a real file."""
    rows: list[dict] = []
    for entry in versions:
        version = entry.get("number")
        if not version or version in pypi_listed:
            continue
        download_url = entry.get("download_url") or (entry.get("metadata") or {}).get(
            "download_url"
        )
        published = parse_timestamp(entry.get("published_at"))
        if not download_url or published is None:
            continue
        rows.append(
            {
                "name": name,
                "version": str(version),
                "first_upload": published,
                "last_upload": published,
                "n_files": None,
                "yanked": bool((entry.get("metadata") or {}).get("yanked")),
                "requires_python": None,
                "date_source": "ecosystems",
            }
        )
    return rows


def osv_malicious_rows(osv_zip: Path, existing: set[tuple[str, str]]) -> list[dict]:
    """Malicious versions PyPI removed, dated by their OSV record's `published`."""
    rows: list[dict] = []
    seen = set(existing)
    for name, version, published in malicious_pypi_versions(iter_osv_zip(osv_zip)):
        published_at = parse_timestamp(published)
        if (name, version) in seen or published_at is None:
            continue
        seen.add((name, version))
        rows.append(
            {
                "name": name,
                "version": version,
                "first_upload": published_at,
                "last_upload": published_at,
                "n_files": None,
                "yanked": None,
                "requires_python": None,
                "date_source": "osv_mal",
            }
        )
    return rows


def build_release_dates(
    ref_dir: str | Path,
    dependency_parquets: list[Path],
    delay_seconds: float = 0.25,
    use_ecosystems: bool = True,
) -> Path:
    """
    Build `release-dates.parquet` in a frozen `dependency-reference-<date>/` folder.

    Fetches each unique PyPI name once (raw JSON cached gzipped, so reruns skip
    cached names), falls back to ecosyste.ms for versions PyPI no longer lists, and
    adds versions named in OSV malicious records. Run after the OSV dump is frozen.
    """
    ref_dir = Path(ref_dir)
    manifest = json.loads((ref_dir / MANIFEST_NAME).read_text())
    osv_zip = ref_dir / manifest["osv_zip"]

    names = collect_package_names(dependency_parquets)
    rows: list[dict] = []
    for name in tqdm(names, desc="Fetching release dates"):
        data = fetch_pypi_json(name, ref_dir / "pypi-raw", delay_seconds)
        pypi_rows = pypi_release_rows(name, data) if data is not None else []
        rows.extend(pypi_rows)
        if use_ecosystems:
            pypi_listed = set((data or {}).get("releases") or {})
            versions = fetch_ecosystems_versions(
                name, ref_dir / "ecosystems-raw", delay_seconds
            )
            rows.extend(ecosystems_fallback_rows(name, versions, pypi_listed))

    rows.extend(osv_malicious_rows(osv_zip, {(r["name"], r["version"]) for r in rows}))

    df = pl.DataFrame(rows, schema=RELEASE_DATES_SCHEMA)
    out_path = ref_dir / "release-dates.parquet"
    df.write_parquet(out_path)
    update_manifest(
        ref_dir,
        {
            "release_dates_file": out_path.name,
            "release_dates_rows": df.height,
            "release_dates_packages": len(names),
            "release_dates_built_at": datetime.now(UTC).isoformat(),
            "release_dates_used_ecosystems": use_ecosystems,
            "git_pkgs_version": GIT_PKGS_VERSION,
        },
    )
    return out_path


app = typer.Typer()


@app.command()
def cli(
    ref_dir: Annotated[Path, typer.Argument(help="The dependency-reference-<date> folder.")],
    dependency_parquets: Annotated[
        list[Path],
        typer.Argument(help="Dependency parquet files (with `name` and `ecosystem`)."),
    ],
    delay: Annotated[float, typer.Option(help="Seconds between requests.")] = 0.25,
    ecosystems: Annotated[bool, typer.Option(help="Use the ecosyste.ms fallback.")] = True,
) -> None:
    """Build `release-dates.parquet` in a frozen reference folder."""
    logging.basicConfig(level=logging.INFO)
    build_release_dates(
        ref_dir, dependency_parquets, delay_seconds=delay, use_ecosystems=ecosystems
    )


def main() -> None:
    app()


if __name__ == "__main__":
    app()
