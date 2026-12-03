#!/usr/bin/env python

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from dataclasses_json import DataClassJsonMixin
from git import Repo

from .binaries import check_and_install_release_binary
from .utils import (
    Deadline,
    checked_subprocess_timeout,
    get_linguist_file_type,
)
from .vendor import in_vendor_dir

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

# thoughtbot/complexity 0.3.0 ships x86_64 binaries only.
_COMPLEXITY_RELEASE_URL = (
    "https://github.com/thoughtbot/complexity/releases/download/0.3.0/"
    "complexity-0.3.0-x86_64-{target}.tar.gz"
)
_COMPLEXITY_RELEASE_ASSETS = {
    ("linux", "amd64"): (
        _COMPLEXITY_RELEASE_URL.format(target="unknown-linux-musl"),
        "6e80ed3f528949d907b757ea6b284d4623266ff5ade5fee2cd8e4cdab492b502",
    ),
    ("darwin", "amd64"): (
        _COMPLEXITY_RELEASE_URL.format(target="apple-darwin"),
        "50521f0d9a7906c74701d7c0f5b56513ad7656f9b129ee1cff909b9899658034",
    ),
}


@dataclass
class ComplexityResults(DataClassJsonMixin):
    complexity_mean: float | None
    complexity_median: float | None
    complexity_max: float | None
    complexity_sum: float | None
    complexity_file_count: int


def _empty_results() -> ComplexityResults:
    return ComplexityResults(
        complexity_mean=None,
        complexity_median=None,
        complexity_max=None,
        complexity_sum=None,
        complexity_file_count=0,
    )


def _check_and_install_complexity_cli(install_if_missing: bool) -> bool:
    # `install-configuration` writes complexity's default file-type config.
    return check_and_install_release_binary(
        "complexity",
        install_if_missing=install_if_missing,
        release_assets=_COMPLEXITY_RELEASE_ASSETS,
        post_install_args=["complexity", "install-configuration"],
    )


def compute_complexity_metrics(
    repo_path: str | Path | Repo,
    install_complexity_if_missing: bool = False,
    deadline: Deadline | None = None,
    exclude_vendor_dirs: bool = True,
) -> ComplexityResults:
    if not _check_and_install_complexity_cli(install_complexity_if_missing):
        return _empty_results()

    repo = repo_path if isinstance(repo_path, Repo) else Repo(repo_path)
    repo_dir = repo.working_dir

    # Like pygount, complexity scans every file and can be pathologically slow on very
    # large repos, so bound it rather than let it eat the outer analyze deadline.
    timeout_seconds = checked_subprocess_timeout(deadline, 90)
    try:
        result = subprocess.run(
            ["complexity"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        log.warning(f"complexity CLI exceeded {timeout_seconds}s timeout for {repo_dir}.")
        return _empty_results()

    if result.returncode != 0:
        log.warning(
            f"complexity CLI failed with return code {result.returncode}. "
            f"stderr: {result.stderr.strip()}"
        )
        return _empty_results()

    # Each output line is "score filepath", the path relative to the repo.
    scores: list[float] = []
    for line in result.stdout.strip().splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        score, filepath = parts
        try:
            value = float(score)
        except ValueError:
            continue
        if exclude_vendor_dirs and in_vendor_dir(filepath):
            continue
        if get_linguist_file_type(filepath) == "programming":
            scores.append(value)

    if not scores:
        return _empty_results()

    arr = np.array(scores)
    return ComplexityResults(
        complexity_mean=float(np.mean(arr)),
        complexity_median=float(np.median(arr)),
        complexity_max=float(np.max(arr)),
        complexity_sum=float(np.sum(arr)),
        complexity_file_count=len(scores),
    )
