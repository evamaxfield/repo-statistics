#!/usr/bin/env python

"""
Vendored-code directories.

Code under one of these directory names (matched case-insensitively on any parent
directory) was copied in from another project. Every check that reads file contents
(SLOC, complexity, static analysis, code sampling, imports and the security scans)
skips it when `exclude_vendor_dirs` is on. Commit-history metrics are not filtered.
"""

from pathlib import Path, PurePath

###############################################################################

VENDOR_DIR_NAMES = frozenset(
    {
        "vendor",
        "vendored",
        "_vendor",
        "third_party",
        "thirdparty",
        "third-party",
        "3rdparty",
        "external",
        "extern",
        "site-packages",
        "venv",
        ".venv",
        "node_modules",
    }
)


def in_vendor_dir(rel_path: str | PurePath) -> bool:
    """Whether any parent directory of a repo-relative path is a vendor directory."""
    parts = PurePath(rel_path).parts[:-1]
    return any(part.lower() in VENDOR_DIR_NAMES for part in parts)


def is_vendored(path: str | Path, repo_dir: str | Path) -> bool:
    """`in_vendor_dir` for a path under `repo_dir`; False for paths outside it."""
    try:
        return in_vendor_dir(Path(path).relative_to(repo_dir))
    except ValueError:
        return False
