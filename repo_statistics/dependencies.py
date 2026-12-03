#!/usr/bin/env python

"""
Declared dependencies from manifests and lockfiles, via the git-pkgs CLI.

- `list_dependencies_at_commit`: one row per (manifest, dependency) at one commit, plus
  per-repo-year counts (`sec_dep_list_status`, `sec_dep_*_count`).
- `harvest_dependency_history`: once per repo, one row per dependency change event over
  the whole history (`dependency_history_*`). `dependency_versions.py` uses these events
  to infer which version was installed each year.
"""

import json
import logging
import os
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from dataclasses_json import DataClassJsonMixin
from git import Repo

from .binaries import check_and_install_release_binary
from .utils import AnalysisTimeoutError, Deadline, checked_subprocess_timeout

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

GIT_PKGS_VERSION = "0.22.0"
_GIT_PKGS_RELEASE_URL = (
    "https://github.com/git-pkgs/git-pkgs/releases/download/"
    f"v{GIT_PKGS_VERSION}/git-pkgs_{GIT_PKGS_VERSION}_{{os}}_{{arch}}.tar.gz"
)
# From the release's checksums.txt.
_GIT_PKGS_SHA256 = {
    ("darwin", "amd64"): "694cce3dede7d7dfe737d1088e79c13ad8663f84238d0afb011a9395d3e8162a",
    ("darwin", "arm64"): "cec5b34d19d878a833a9a17724050f8e58ca8bce2b909d4d930f370d3ac946cf",
    ("linux", "amd64"): "7f65d7e9b3ca1f07c249e79c4e1283fdea9c16b6b10022b4b546292e96dcb08e",
    ("linux", "arm64"): "e2becc54d52ac031cb109020d916797a08fff739914d993fd91004c241096e7a",
}
_GIT_PKGS_RELEASE_ASSETS = {
    key: (_GIT_PKGS_RELEASE_URL.format(os=key[0], arch=key[1]), sha)
    for key, sha in _GIT_PKGS_SHA256.items()
}

_LIST_TIMEOUT_CAP_SECONDS = 90
_INIT_TIMEOUT_SECONDS = 120
_HISTORY_TIMEOUT_SECONDS = 60

DependencyListStatus = Literal["ok", "timeout", "error", "unavailable"]
DependencyHistoryStatus = Literal[
    "ok", "init_timeout", "init_error", "history_timeout", "history_error", "unavailable"
]


@dataclass
class DependencyListResults(DataClassJsonMixin):
    sec_dep_list_status: DependencyListStatus
    sec_dep_manifest_count: int | None = None
    sec_dep_lockfile_count: int | None = None
    sec_dep_declared_count: int | None = None


@dataclass
class DependencyHistoryResults(DataClassJsonMixin):
    dependency_history_status: DependencyHistoryStatus
    dependency_history_event_count: int | None = None
    dependency_history_init_seconds: float | None = None
    dependency_history_elapsed_seconds: float | None = None


###############################################################################


def _check_and_install_git_pkgs_cli(install_if_missing: bool) -> bool:
    return check_and_install_release_binary(
        "git-pkgs",
        install_if_missing=install_if_missing,
        release_assets=_GIT_PKGS_RELEASE_ASSETS,
    )


def _main_clone_dir(repo_path: str | Path | Repo) -> Path:
    """Resolve a worktree (or clone) to the main clone's working directory."""
    repo = repo_path if isinstance(repo_path, Repo) else Repo(repo_path)
    return Path(repo.common_dir).resolve().parent


@contextmanager
def _db_path_or_temp(db_path: str | Path | None) -> Generator[Path]:
    if db_path is not None:
        yield Path(db_path)
        return
    with TemporaryDirectory(prefix="git-pkgs-db-") as tmpdir:
        yield Path(tmpdir) / "pkgs.sqlite3"


def _run_git_pkgs(
    args: list[str],
    cwd: Path,
    db_path: Path,
    timeout_seconds: float,
) -> subprocess.CompletedProcess:
    # GIT_PKGS_DB keeps the database out of the clone's .git.
    env = {**os.environ, "GIT_PKGS_DB": str(db_path)}
    return subprocess.run(
        ["git-pkgs", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def _delete_db(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


###############################################################################


def list_dependencies_at_commit(
    repo_path: str | Path | Repo,
    commit_hash: str,
    install_git_pkgs_if_missing: bool = False,
    db_path: str | Path | None = None,
    deadline: Deadline | None = None,
    dependencies_sink: list[dict] | None = None,
) -> DependencyListResults:
    """
    Run `git pkgs list --commit=<sha> -f json`, which needs no `init`.

    Appends one row per (manifest, dependency) to `dependencies_sink`. Pass the same
    `db_path` used by `harvest_dependency_history` to reuse its index.
    """
    if not _check_and_install_git_pkgs_cli(install_git_pkgs_if_missing):
        return DependencyListResults(sec_dep_list_status="unavailable")

    clone_dir = _main_clone_dir(repo_path)
    try:
        timeout_seconds = checked_subprocess_timeout(deadline, _LIST_TIMEOUT_CAP_SECONDS)
    except AnalysisTimeoutError:
        return DependencyListResults(sec_dep_list_status="timeout")

    with _db_path_or_temp(db_path) as db:
        try:
            result = _run_git_pkgs(
                ["list", f"--commit={commit_hash}", "-f", "json", "-q"],
                cwd=clone_dir,
                db_path=db,
                timeout_seconds=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            log.warning(f"git-pkgs list exceeded {timeout_seconds}s for {clone_dir}.")
            return DependencyListResults(sec_dep_list_status="timeout")
        except OSError as e:
            log.warning(f"git-pkgs list could not start for {clone_dir}: {e}")
            return DependencyListResults(sec_dep_list_status="error")

    if result.returncode != 0:
        log.warning(
            f"git-pkgs list failed with return code {result.returncode}. "
            f"stderr: {result.stderr.strip()}"
        )
        return DependencyListResults(sec_dep_list_status="error")

    try:
        raw: list[dict] = json.loads(result.stdout or "[]") or []
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse git-pkgs list JSON output: {e}")
        return DependencyListResults(sec_dep_list_status="error")

    rows = [
        {
            "target_commit_hash": commit_hash,
            "name": dep.get("name"),
            "ecosystem": dep.get("ecosystem"),
            "purl": dep.get("purl"),
            "requirement": dep.get("requirement"),
            "dependency_type": dep.get("dependency_type"),
            "manifest_path": dep.get("manifest_path"),
            "manifest_kind": dep.get("manifest_kind"),
        }
        for dep in raw
        if dep.get("name")
    ]
    if dependencies_sink is not None:
        dependencies_sink.extend(rows)

    manifests = {(r["manifest_path"], r["manifest_kind"]) for r in rows if r["manifest_path"]}
    return DependencyListResults(
        sec_dep_list_status="ok",
        sec_dep_manifest_count=sum(1 for _, kind in manifests if kind != "lockfile"),
        sec_dep_lockfile_count=sum(1 for _, kind in manifests if kind == "lockfile"),
        sec_dep_declared_count=len({(r["ecosystem"], r["name"]) for r in rows}),
    )


def harvest_dependency_history(
    repo_path: str | Path | Repo,
    db_path: str | Path,
    install_git_pkgs_if_missing: bool = False,
    init_timeout_seconds: float = _INIT_TIMEOUT_SECONDS,
    history_timeout_seconds: float = _HISTORY_TIMEOUT_SECONDS,
    events_sink: list[dict] | None = None,
) -> DependencyHistoryResults:
    """
    Once per repo: `git pkgs init` (capped) then `git pkgs history -f json`.

    Appends one row per dependency change event to `events_sink`. On an `init`
    timeout the partial database is deleted so later `list` calls index on demand.
    """
    if not _check_and_install_git_pkgs_cli(install_git_pkgs_if_missing):
        return DependencyHistoryResults(dependency_history_status="unavailable")

    start = time.monotonic()
    clone_dir = _main_clone_dir(repo_path)
    db = Path(db_path)
    db.parent.mkdir(parents=True, exist_ok=True)

    try:
        init_result = _run_git_pkgs(
            ["init", "--no-hooks", "-q"],
            cwd=clone_dir,
            db_path=db,
            timeout_seconds=init_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        log.warning(f"git-pkgs init exceeded {init_timeout_seconds}s for {clone_dir}.")
        _delete_db(db)
        return DependencyHistoryResults(
            dependency_history_status="init_timeout",
            dependency_history_elapsed_seconds=time.monotonic() - start,
        )
    except OSError as e:
        log.warning(f"git-pkgs init could not start for {clone_dir}: {e}")
        _delete_db(db)
        return DependencyHistoryResults(dependency_history_status="init_error")

    init_seconds = time.monotonic() - start
    if init_result.returncode != 0:
        log.warning(
            f"git-pkgs init failed with return code {init_result.returncode}. "
            f"stderr: {init_result.stderr.strip()}"
        )
        _delete_db(db)
        return DependencyHistoryResults(
            dependency_history_status="init_error",
            dependency_history_init_seconds=init_seconds,
        )

    try:
        history_result = _run_git_pkgs(
            ["history", "-f", "json", "-q"],
            cwd=clone_dir,
            db_path=db,
            timeout_seconds=history_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        log.warning(f"git-pkgs history exceeded {history_timeout_seconds}s for {clone_dir}.")
        return DependencyHistoryResults(
            dependency_history_status="history_timeout",
            dependency_history_init_seconds=init_seconds,
        )
    except OSError as e:
        log.warning(f"git-pkgs history could not start for {clone_dir}: {e}")
        return DependencyHistoryResults(
            dependency_history_status="history_error",
            dependency_history_init_seconds=init_seconds,
        )

    if history_result.returncode != 0:
        log.warning(
            f"git-pkgs history failed with return code {history_result.returncode}. "
            f"stderr: {history_result.stderr.strip()}"
        )
        return DependencyHistoryResults(
            dependency_history_status="history_error",
            dependency_history_init_seconds=init_seconds,
        )

    try:
        raw: list[dict] = json.loads(history_result.stdout or "[]") or []
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse git-pkgs history JSON output: {e}")
        return DependencyHistoryResults(
            dependency_history_status="history_error",
            dependency_history_init_seconds=init_seconds,
        )

    # Commit message and author fields are dropped on purpose.
    rows = [
        {
            "commit_sha": entry.get("sha"),
            "committed_at": entry.get("committed_at"),
            "manifest_path": entry.get("manifest_path"),
            "manifest_kind": entry.get("manifest_kind"),
            "ecosystem": entry.get("ecosystem"),
            "name": entry.get("name"),
            "change_type": entry.get("change_type"),
            "requirement": entry.get("requirement"),
            "previous_requirement": entry.get("previous_requirement"),
        }
        for entry in raw
        if entry.get("name")
    ]
    if events_sink is not None:
        events_sink.extend(rows)

    return DependencyHistoryResults(
        dependency_history_status="ok",
        dependency_history_event_count=len(rows),
        dependency_history_init_seconds=init_seconds,
        dependency_history_elapsed_seconds=time.monotonic() - start,
    )
