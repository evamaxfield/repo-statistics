#!/usr/bin/env python

"""
Python imports per file, and import-name to PyPI-package mapping.

`compute_import_metrics` runs pyeil over every `.py` file of a checkout (pass the
converted copy from `code_sampling` to cover notebooks). It writes one row per
(file, import) with the import's category (stdlib, first-party or third-party) and the
file's `is_core` and `in_vendor_dir` flags, so vendored files are flagged, not dropped.
It returns per-repo-year file counts (`imports_*` columns).

The mapping helpers turn import names (`sklearn`) into PEP 503 package names
(`scikit-learn`) at analysis time.
"""

import hashlib
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from dataclasses_json import DataClassJsonMixin
from git import Repo

from .code_sampling import is_core_python_file
from .utils import AnalysisTimeoutError, Deadline
from .vendor import in_vendor_dir

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

ImportCategory = Literal["stdlib", "first_party", "third_party"]
MappingSource = Literal["rs_graph_alternates", "pipreqs", "pep503_identity"]

# Raw pyeil output for one file text, before repo-dependent first-party resolution:
# (stdlib, third_party, relative-import first_party).
_RawImports = tuple[frozenset[str], frozenset[str], frozenset[str]]


@dataclass
class ImportsResults(DataClassJsonMixin):
    imports_files_scanned: int | None = None
    imports_files_failed: int | None = None
    imports_files_cached: int | None = None
    imports_timed_out: bool = False


###############################################################################

_EXTRACTOR_LOCAL = threading.local()


def _get_extractor() -> Any:
    # tree-sitter parsers are not thread-safe, so keep one extractor per thread.
    extractor = getattr(_EXTRACTOR_LOCAL, "extractor", None)
    if extractor is None:
        try:
            from eil import Extractor
        except ImportError as e:
            raise ImportError(
                "Missing required dependency for import extraction: pyeil. "
                "Please reinstall repo-statistics."
            ) from e
        extractor = Extractor()
        _EXTRACTOR_LOCAL.extractor = extractor
    return extractor


def _extract_raw_imports(text: str) -> _RawImports:
    libs = _get_extractor().extract_python_libraries(text, repo_files=None)
    return (
        frozenset(libs.stdlib),
        frozenset(libs.third_party),
        frozenset(libs.first_party),
    )


def _repo_module_names(rel_paths: list[PurePosixPath]) -> set[str]:
    """Names pyeil would treat as first-party: `.py` stems and dirs that hold `.py` files."""
    names: set[str] = set()
    for rel in rel_paths:
        if in_vendor_dir(rel):
            continue
        names.add(rel.stem)
        names.update(rel.parts[:-1])
    return names


def _categorize(raw: _RawImports, repo_modules: set[str]) -> dict[str, ImportCategory]:
    # Same precedence as pyeil: relative imports, then repo modules, then stdlib.
    stdlib, third_party, relative = raw
    categories: dict[str, ImportCategory] = dict.fromkeys(relative, "first_party")
    for name in stdlib | third_party:
        if name in categories:
            continue
        if name in repo_modules:
            categories[name] = "first_party"
        elif name in stdlib:
            categories[name] = "stdlib"
        else:
            categories[name] = "third_party"
    return categories


def compute_import_metrics(  # noqa: C901
    repo_path: str | Path | Repo,
    target_commit_hash: str | None = None,
    notebook_script_paths: set[str] | None = None,
    import_cache: dict[str, _RawImports] | None = None,
    imports_sink: list[dict] | None = None,
    deadline: Deadline | None = None,
) -> ImportsResults:
    """
    Extract imports from every `.py` file under `repo_path` with pyeil.

    To cover notebooks, pass the converted copy and its `notebook_script_paths`.
    `import_cache` maps a file-content sha256 to pyeil's raw output; pass the same dict
    across a repo's years. One row per (file, import) is appended to `imports_sink`; on
    timeout nothing is appended and the counts are null.
    """
    if isinstance(repo_path, Repo):
        root = Path(repo_path.working_dir)
    else:
        root = Path(repo_path)

    notebook_script_paths = notebook_script_paths or set()
    cache = import_cache if import_cache is not None else {}
    rows: list[dict] = []
    files_scanned = 0
    files_failed = 0
    files_cached = 0

    try:
        files = sorted(
            (f for f in root.rglob("*.py") if f.is_file() and ".git" not in f.parts),
            key=lambda f: f.relative_to(root).as_posix(),
        )
        rel_paths = [PurePosixPath(f.relative_to(root).as_posix()) for f in files]
        repo_modules = _repo_module_names(rel_paths)

        for fp, rel in zip(files, rel_paths, strict=True):
            if deadline is not None:
                deadline.check()

            try:
                text = fp.read_text()
            except (UnicodeDecodeError, OSError):
                files_failed += 1
                continue

            content_hash = hashlib.sha256(text.encode()).hexdigest()
            raw = cache.get(content_hash)
            if raw is None:
                try:
                    raw = _extract_raw_imports(text)
                except ImportError:
                    raise
                except Exception as e:
                    log.debug(f"pyeil failed on {rel}: {e}")
                    files_failed += 1
                    continue
                cache[content_hash] = raw
            else:
                files_cached += 1

            files_scanned += 1
            rel_str = rel.as_posix()
            is_core = is_core_python_file(rel)
            vendored = in_vendor_dir(rel)
            from_notebook = rel_str in notebook_script_paths
            for import_name, category in sorted(_categorize(raw, repo_modules).items()):
                rows.append(
                    {
                        "target_commit_hash": target_commit_hash,
                        "file_path": rel_str,
                        "file_hash": content_hash[:16],
                        "from_notebook": from_notebook,
                        "is_core": is_core,
                        "in_vendor_dir": vendored,
                        "category": category,
                        "import_name": import_name,
                    }
                )

    except AnalysisTimeoutError:
        log.warning(f"Import extraction timed out for {root}.")
        return ImportsResults(imports_timed_out=True)

    if imports_sink is not None:
        imports_sink.extend(rows)

    return ImportsResults(
        imports_files_scanned=files_scanned,
        imports_files_failed=files_failed,
        imports_files_cached=files_cached,
    )


###############################################################################
# Import-name -> package-name mapping (applied at analysis time, not in the pipeline)


def pep503_normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def rs_graph_normalize_name(name: str) -> str:
    """rs-graph's `normalize_name`: lowercase, strip hyphens, underscores and whitespace."""
    return (
        name.lower()
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
        .replace("\n", "")
        .replace("\r", "")
        .strip()
    )


def load_alternates_mapping(path: str | Path) -> dict[str, str]:
    """
    Load rs-graph's `software-name-alternates.yaml` (install name -> alternates).

    Returns rs-graph-normalized name -> install name, covering the install name itself.
    """
    with open(path) as f:
        raw: dict[str, list[str] | None] = yaml.safe_load(f) or {}

    mapping: dict[str, str] = {}
    for install_name, alternates in raw.items():
        for name in [install_name, *(alternates or [])]:
            mapping[rs_graph_normalize_name(name)] = install_name
    return mapping


def load_pipreqs_mapping(path: str | Path) -> dict[str, str]:
    """Load pipreqs' `mapping` file (`import_name:package_name` per line)."""
    mapping: dict[str, str] = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        import_name, package_name = line.split(":", 1)
        mapping[import_name.strip()] = package_name.strip()
    return mapping


def import_name_to_package(
    import_name: str,
    alternates: dict[str, str] | None = None,
    pipreqs: dict[str, str] | None = None,
) -> tuple[str, MappingSource]:
    """Map an import name to a PEP 503 package name, recording which layer matched."""
    if alternates is not None:
        install_name = alternates.get(rs_graph_normalize_name(import_name))
        if install_name is not None:
            return pep503_normalize(install_name), "rs_graph_alternates"

    if pipreqs is not None:
        package_name = pipreqs.get(import_name)
        if package_name is not None:
            return pep503_normalize(package_name), "pipreqs"

    return pep503_normalize(import_name), "pep503_identity"
