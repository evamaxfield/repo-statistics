#!/usr/bin/env python

"""
Security scans of one checkout.

- Secrets: gitleaks over the snapshot (`sec_secret_snapshot_*`) or the full history
  (`sec_secret_hist_*`). Secret values are never kept: findings are redacted, or reduced
  to a keyed HMAC fingerprint when a key is given. Keys are never verified.
- SAST: ruff's `S` (bandit) rules over `.py` and `.ipynb` files (`sec_sast_*`).
- ML patterns: a stdlib-`ast` pass for unsafe model loading (`torch.load` without
  `weights_only=True`, pickle-family loads, `trust_remote_code=True`) (`sec_ml_*`).

Each scan returns per-repo-year counts and appends one row per finding to a sink.
"""

import ast
import hashlib
import hmac
import json
import logging
import shutil
import subprocess
import time
import warnings
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from dataclasses_json import DataClassJsonMixin
from git import Repo
from packaging.version import InvalidVersion, Version

from .binaries import check_and_install_release_binary
from .utils import AnalysisTimeoutError, Deadline, checked_subprocess_timeout
from .vendor import VENDOR_DIR_NAMES, in_vendor_dir

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

ScanStatus = Literal["ok", "timeout", "error", "unavailable"]


def _repo_dir(repo_path: str | Path | Repo) -> Path:
    if isinstance(repo_path, Repo):
        return Path(repo_path.working_dir)
    return Path(repo_path)


###############################################################################
# Secrets (gitleaks)

GITLEAKS_VERSION = "8.30.1"
_GITLEAKS_RELEASE_URL = (
    "https://github.com/gitleaks/gitleaks/releases/download/"
    f"v{GITLEAKS_VERSION}/gitleaks_{GITLEAKS_VERSION}_{{os}}_{{arch}}.tar.gz"
)
# From the release's gitleaks_<v>_checksums.txt; gitleaks names amd64 "x64".
_GITLEAKS_SHA256 = {
    ("darwin", "amd64"): (
        "x64",
        "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    ),
    ("darwin", "arm64"): (
        "arm64",
        "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    ),
    ("linux", "amd64"): (
        "x64",
        "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    ),
    ("linux", "arm64"): (
        "arm64",
        "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
    ),
}
_GITLEAKS_RELEASE_ASSETS = {
    key: (_GITLEAKS_RELEASE_URL.format(os=key[0], arch=arch), sha)
    for key, (arch, sha) in _GITLEAKS_SHA256.items()
}

SecretFamily = Literal[
    "ai_provider", "cloud", "code_host", "private_key", "other_service", "generic"
]
SECRET_FAMILIES: tuple[SecretFamily, ...] = (
    "ai_provider",
    "cloud",
    "code_host",
    "private_key",
    "other_service",
    "generic",
)
# Distinct-format families used for headline counts.
HIGH_CONFIDENCE_SECRET_FAMILIES = frozenset(
    {"ai_provider", "cloud", "code_host", "private_key"}
)

_AI_PROVIDER_RULES = frozenset(
    {
        "openai-api-key",
        "anthropic-api-key",
        "anthropic-admin-api-key",
        "huggingface-access-token",
        "huggingface-organization-api-token",
        "cohere-api-token",
        "perplexity-api-key",
        "aws-amazon-bedrock-api-key-long-lived",
        "aws-amazon-bedrock-api-key-short-lived",
    }
)
_CLOUD_RULE_PREFIXES = ("aws-", "gcp-", "azure-", "alibaba-", "digitalocean-")
_CODE_HOST_RULE_PREFIXES = ("github-", "gitlab-", "bitbucket-")
_CODE_HOST_RULES = frozenset({"pypi-upload-token", "npm-access-token"})
_PRIVATE_KEY_RULES = frozenset({"private-key", "pkcs12-file"})
_GENERIC_RULES = frozenset(
    {"generic-api-key", "jwt", "jwt-base64", "curl-auth-header", "curl-auth-user"}
)

_GITLEAKS_DIR_TIMEOUT_CAP_SECONDS = 60
_GITLEAKS_GIT_TIMEOUT_SECONDS = 120


def secret_family(rule_id: str) -> SecretFamily:
    if rule_id in _AI_PROVIDER_RULES:
        return "ai_provider"
    if rule_id.startswith(_CLOUD_RULE_PREFIXES):
        return "cloud"
    if rule_id in _CODE_HOST_RULES or rule_id.startswith(_CODE_HOST_RULE_PREFIXES):
        return "code_host"
    if rule_id in _PRIVATE_KEY_RULES:
        return "private_key"
    if rule_id in _GENERIC_RULES:
        return "generic"
    return "other_service"


@dataclass
class SecretsSnapshotResults(DataClassJsonMixin):
    sec_secret_snapshot_status: ScanStatus
    sec_secret_snapshot_count: int | None = None
    sec_secret_snapshot_distinct_count: int | None = None
    sec_secret_snapshot_high_conf_count: int | None = None
    sec_secret_snapshot_ai_provider_count: int | None = None
    sec_secret_snapshot_cloud_count: int | None = None
    sec_secret_snapshot_code_host_count: int | None = None
    sec_secret_snapshot_private_key_count: int | None = None
    sec_secret_snapshot_other_service_count: int | None = None
    sec_secret_snapshot_generic_count: int | None = None


@dataclass
class SecretsHistoryResults(DataClassJsonMixin):
    sec_secret_hist_status: ScanStatus
    sec_secret_hist_finding_count: int | None = None
    sec_secret_hist_elapsed_seconds: float | None = None


def _check_and_install_gitleaks_cli(install_if_missing: bool) -> bool:
    return check_and_install_release_binary(
        "gitleaks",
        install_if_missing=install_if_missing,
        release_assets=_GITLEAKS_RELEASE_ASSETS,
    )


def _fingerprint(secret: str, key: bytes) -> str:
    return hmac.new(key, secret.encode(), hashlib.sha256).hexdigest()[:32]


def _run_gitleaks(
    mode: Literal["dir", "git"],
    target: Path,
    timeout_seconds: float,
    fingerprint_key: bytes | None,
) -> list[dict] | None:
    """Run gitleaks and reduce findings to rule, file extension, year and fingerprint."""
    args = [
        "gitleaks",
        mode,
        str(target),
        "--report-format",
        "json",
        "--report-path",
        "-",
        "--no-banner",
        "--log-level",
        "error",
        "--exit-code",
        "0",
    ]
    # Without a key there is nothing to fingerprint, so redact at the source.
    if fingerprint_key is None:
        args.append("--redact")

    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout_seconds)
    if result.returncode != 0:
        log.warning(
            f"gitleaks {mode} failed with return code {result.returncode}. "
            f"stderr: {result.stderr.strip()}"
        )
        return None
    try:
        raw: list[dict] = json.loads(result.stdout or "[]") or []
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse gitleaks JSON output: {e}")
        return None

    findings: list[dict] = []
    for item in raw:
        rule_id = str(item.get("RuleID") or "")
        date = str(item.get("Date") or "")
        secret = item.get("Secret")
        findings.append(
            {
                "finding_id": rule_id,
                "family": secret_family(rule_id),
                "file_ext": PurePosixPath(str(item.get("File") or "")).suffix.lower() or None,
                "commit_year": int(date[:4]) if date[:4].isdigit() else None,
                "fingerprint_hmac": (
                    _fingerprint(str(secret), fingerprint_key)
                    if fingerprint_key is not None and secret
                    else None
                ),
            }
        )
    return findings


def scan_secrets_snapshot(
    repo_path: str | Path | Repo,
    fingerprint_key: bytes | None = None,
    install_gitleaks_if_missing: bool = False,
    deadline: Deadline | None = None,
    findings_sink: list[dict] | None = None,
) -> SecretsSnapshotResults:
    """
    `gitleaks dir` over the snapshot tree. Never verifies a key.

    Only rule id, family, file extension and (with `fingerprint_key`) a keyed HMAC
    fingerprint are kept; values, matches, paths and commits are dropped in-process.
    """
    if not _check_and_install_gitleaks_cli(install_gitleaks_if_missing):
        return SecretsSnapshotResults(sec_secret_snapshot_status="unavailable")

    repo_dir = _repo_dir(repo_path)
    try:
        timeout_seconds = checked_subprocess_timeout(
            deadline, _GITLEAKS_DIR_TIMEOUT_CAP_SECONDS
        )
        findings = _run_gitleaks("dir", repo_dir, timeout_seconds, fingerprint_key)
    except (subprocess.TimeoutExpired, AnalysisTimeoutError):
        log.warning(f"gitleaks dir timed out for {repo_dir}.")
        return SecretsSnapshotResults(sec_secret_snapshot_status="timeout")
    except OSError as e:
        log.warning(f"gitleaks dir could not start for {repo_dir}: {e}")
        return SecretsSnapshotResults(sec_secret_snapshot_status="error")
    if findings is None:
        return SecretsSnapshotResults(sec_secret_snapshot_status="error")

    rows = [
        {"tool": "gitleaks", "scope": "snapshot", **{**f, "commit_year": None}}
        for f in findings
    ]
    if findings_sink is not None:
        findings_sink.extend(rows)

    families = Counter(f["family"] for f in findings)
    fingerprints = {f["fingerprint_hmac"] for f in findings if f["fingerprint_hmac"]}
    return SecretsSnapshotResults(
        sec_secret_snapshot_status="ok",
        sec_secret_snapshot_count=len(findings),
        sec_secret_snapshot_distinct_count=(
            len(fingerprints) if fingerprint_key is not None else None
        ),
        sec_secret_snapshot_high_conf_count=sum(
            n for fam, n in families.items() if fam in HIGH_CONFIDENCE_SECRET_FAMILIES
        ),
        sec_secret_snapshot_ai_provider_count=families["ai_provider"],
        sec_secret_snapshot_cloud_count=families["cloud"],
        sec_secret_snapshot_code_host_count=families["code_host"],
        sec_secret_snapshot_private_key_count=families["private_key"],
        sec_secret_snapshot_other_service_count=families["other_service"],
        sec_secret_snapshot_generic_count=families["generic"],
    )


def scan_secrets_history(
    repo_path: str | Path | Repo,
    fingerprint_key: bytes | None = None,
    install_gitleaks_if_missing: bool = False,
    timeout_seconds: float = _GITLEAKS_GIT_TIMEOUT_SECONDS,
    findings_sink: list[dict] | None = None,
) -> SecretsHistoryResults:
    """
    `gitleaks git` over the full history, once per repo.

    Rows carry `commit_year` (from the commit date) instead of a SHA or path; use
    `summarize_secret_history` to bucket them per repo-year.
    """
    if not _check_and_install_gitleaks_cli(install_gitleaks_if_missing):
        return SecretsHistoryResults(sec_secret_hist_status="unavailable")

    start = time.monotonic()
    repo_dir = _repo_dir(repo_path)
    try:
        findings = _run_gitleaks("git", repo_dir, timeout_seconds, fingerprint_key)
    except subprocess.TimeoutExpired:
        log.warning(f"gitleaks git exceeded {timeout_seconds}s for {repo_dir}.")
        return SecretsHistoryResults(sec_secret_hist_status="timeout")
    except OSError as e:
        log.warning(f"gitleaks git could not start for {repo_dir}: {e}")
        return SecretsHistoryResults(sec_secret_hist_status="error")
    if findings is None:
        return SecretsHistoryResults(sec_secret_hist_status="error")

    if findings_sink is not None:
        findings_sink.extend({"tool": "gitleaks", "scope": "history", **f} for f in findings)

    return SecretsHistoryResults(
        sec_secret_hist_status="ok",
        sec_secret_hist_finding_count=len(findings),
        sec_secret_hist_elapsed_seconds=time.monotonic() - start,
    )


def summarize_secret_history(history_rows: Iterable[Mapping], timepoint_year: int) -> dict:
    """Per repo-year counts from one repo's history findings."""
    introduced = 0
    cumulative = 0
    cumulative_high_conf = 0
    fingerprints: set[str] = set()
    for row in history_rows:
        year = row.get("commit_year")
        if year is None or year > timepoint_year:
            continue
        cumulative += 1
        if row.get("family") in HIGH_CONFIDENCE_SECRET_FAMILIES:
            cumulative_high_conf += 1
        if year == timepoint_year:
            introduced += 1
        if row.get("fingerprint_hmac"):
            fingerprints.add(str(row["fingerprint_hmac"]))
    return {
        "sec_secret_hist_introduced_in_window_count": introduced,
        "sec_secret_hist_cumulative_count": cumulative,
        "sec_secret_hist_cumulative_high_conf_count": cumulative_high_conf,
        "sec_secret_hist_cumulative_distinct_count": len(fingerprints) or None,
    }


###############################################################################
# SAST (ruff S subset)

SastFamily = Literal[
    "deserialization",
    "code_exec",
    "shell",
    "tls",
    "hardcoded_password",
    "weak_hash",
    "sql",
    "archive",
    "request_timeout",
]
SAST_RULE_FAMILIES: dict[str, SastFamily] = {
    "S301": "deserialization",
    "S506": "deserialization",
    "S102": "code_exec",
    "S307": "code_exec",
    "S602": "shell",
    "S604": "shell",
    "S605": "shell",
    "S501": "tls",
    "S323": "tls",
    "S105": "hardcoded_password",
    "S106": "hardcoded_password",
    "S107": "hardcoded_password",
    "S324": "weak_hash",
    "S608": "sql",
    "S202": "archive",
    "S113": "request_timeout",
}

_RUFF_TIMEOUT_CAP_SECONDS = 60


@dataclass
class SastResults(DataClassJsonMixin):
    sec_sast_status: ScanStatus
    sec_sast_files_scanned: int | None = None
    sec_sast_parse_error_files: int | None = None
    sec_sast_finding_count: int | None = None
    sec_sast_findings_per_kloc: float | None = None
    sec_sast_deserialization_count: int | None = None
    sec_sast_code_exec_count: int | None = None
    sec_sast_shell_count: int | None = None
    sec_sast_tls_count: int | None = None
    sec_sast_hardcoded_password_count: int | None = None
    sec_sast_weak_hash_count: int | None = None
    sec_sast_sql_count: int | None = None
    sec_sast_archive_count: int | None = None
    sec_sast_request_timeout_count: int | None = None


def _python_and_notebook_files(repo_dir: Path, exclude_vendor_dirs: bool) -> list[Path]:
    return sorted(
        f
        for f in repo_dir.rglob("*")
        if f.suffix in (".py", ".ipynb")
        and f.is_file()
        and ".git" not in f.relative_to(repo_dir).parts
        and not (exclude_vendor_dirs and in_vendor_dir(f.relative_to(repo_dir)))
    )


def _code_line_count(fp: Path) -> int:
    try:
        if fp.suffix == ".ipynb":
            cells = json.loads(fp.read_text()).get("cells") or []
            lines = 0
            for cell in cells:
                if cell.get("cell_type") == "code":
                    source = cell.get("source") or []
                    lines += len(source) if isinstance(source, list) else source.count("\n") + 1
            return lines
        return len(fp.read_text().splitlines())
    except (UnicodeDecodeError, OSError, json.JSONDecodeError, AttributeError):
        return 0


def scan_sast_ruff(  # noqa: C901
    repo_path: str | Path | Repo,
    deadline: Deadline | None = None,
    findings_sink: list[dict] | None = None,
    exclude_vendor_dirs: bool = True,
) -> SastResults:
    """
    Ruff's curated `S` subset over `.py` and `.ipynb` files (vendor dirs optionally skipped).

    Runs isolated from the repo's own config and ignores `noqa` comments. Findings
    count over files that parsed; files with syntax errors are counted separately.
    """
    if shutil.which("ruff") is None:
        log.warning(
            "ruff CLI not found; it is a repo-statistics dependency. Returning empty results."
        )
        return SastResults(sec_sast_status="unavailable")

    repo_dir = _repo_dir(repo_path).resolve()
    files = _python_and_notebook_files(repo_dir, exclude_vendor_dirs)
    excluded_dirs = [*VENDOR_DIR_NAMES, ".git"] if exclude_vendor_dirs else [".git"]
    if not files:
        return SastResults(
            sec_sast_status="ok",
            sec_sast_files_scanned=0,
            sec_sast_parse_error_files=0,
            sec_sast_finding_count=0,
        )

    try:
        timeout_seconds = checked_subprocess_timeout(deadline, _RUFF_TIMEOUT_CAP_SECONDS)
        result = subprocess.run(
            [
                "ruff",
                "check",
                "--isolated",
                "--no-cache",
                "--ignore-noqa",
                "--exit-zero",
                "--output-format",
                "json",
                "--select",
                ",".join(sorted(SAST_RULE_FAMILIES)),
                # Case-sensitive here; the case-insensitive filter is applied below.
                "--exclude",
                ",".join(sorted(excluded_dirs)),
                str(repo_dir),
            ],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (subprocess.TimeoutExpired, AnalysisTimeoutError):
        log.warning(f"ruff timed out for {repo_dir}.")
        return SastResults(sec_sast_status="timeout")
    except OSError as e:
        log.warning(f"ruff could not start for {repo_dir}: {e}")
        return SastResults(sec_sast_status="error")

    if result.returncode != 0:
        log.warning(
            f"ruff failed with return code {result.returncode}. stderr: {result.stderr.strip()}"
        )
        return SastResults(sec_sast_status="error")

    try:
        diagnostics: list[dict] = json.loads(result.stdout or "[]") or []
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse ruff JSON output: {e}")
        return SastResults(sec_sast_status="error")

    scanned = {f.relative_to(repo_dir).as_posix() for f in files}
    parse_error_files: set[str] = set()
    hits: list[tuple[str, str]] = []
    for diag in diagnostics:
        try:
            rel = Path(diag["filename"]).resolve().relative_to(repo_dir).as_posix()
        except (KeyError, ValueError):
            continue
        if rel not in scanned:
            continue
        code = diag.get("code")
        if (
            code is None
            or code == "E999"
            or str(diag.get("message", "")).startswith("SyntaxError")
        ):
            parse_error_files.add(rel)
        elif code in SAST_RULE_FAMILIES:
            hits.append((rel, code))

    hits = [(rel, code) for rel, code in hits if rel not in parse_error_files]
    rows = [
        {
            "tool": "ruff",
            "scope": "snapshot",
            "finding_id": code,
            "family": SAST_RULE_FAMILIES[code],
            "file_path": rel,
            "file_ext": PurePosixPath(rel).suffix,
        }
        for rel, code in hits
    ]
    if findings_sink is not None:
        findings_sink.extend(rows)

    parsed_lines = sum(
        _code_line_count(f)
        for f in files
        if f.relative_to(repo_dir).as_posix() not in parse_error_files
    )
    families = Counter(SAST_RULE_FAMILIES[code] for _, code in hits)
    return SastResults(
        sec_sast_status="ok",
        sec_sast_files_scanned=len(files),
        sec_sast_parse_error_files=len(parse_error_files),
        sec_sast_finding_count=len(hits),
        sec_sast_findings_per_kloc=(
            len(hits) / (parsed_lines / 1000) if parsed_lines > 0 else None
        ),
        sec_sast_deserialization_count=families["deserialization"],
        sec_sast_code_exec_count=families["code_exec"],
        sec_sast_shell_count=families["shell"],
        sec_sast_tls_count=families["tls"],
        sec_sast_hardcoded_password_count=families["hardcoded_password"],
        sec_sast_weak_hash_count=families["weak_hash"],
        sec_sast_sql_count=families["sql"],
        sec_sast_archive_count=families["archive"],
        sec_sast_request_timeout_count=families["request_timeout"],
    )


###############################################################################
# ML-specific AST pass

MLRule = Literal[
    "ml-torch-load-weights-only-true",
    "ml-torch-load-weights-only-missing",
    "ml-torch-load-weights-only-false",
    "ml-trust-remote-code",
    "ml-pickle-load",
]

_PICKLE_LOAD_CALLS = frozenset(
    {
        "pickle.load",
        "pickle.loads",
        "pickle.Unpickler",
        "_pickle.load",
        "_pickle.loads",
        "dill.load",
        "dill.loads",
        "cloudpickle.load",
        "cloudpickle.loads",
        "joblib.load",
        "pandas.read_pickle",
    }
)

# torch.load defaults to weights_only=True from this release on.
TORCH_WEIGHTS_ONLY_DEFAULT_VERSION = Version("2.6")


@dataclass
class MLPatternResults(DataClassJsonMixin):
    sec_ml_status: ScanStatus
    sec_ml_files_scanned: int | None = None
    sec_ml_parse_error_files: int | None = None
    sec_ml_torch_load_count: int | None = None
    sec_ml_torch_load_no_weights_only_count: int | None = None
    sec_ml_trust_remote_code_count: int | None = None
    sec_ml_pickle_load_count: int | None = None


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> dotted origin, from every import in the file."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    aliases[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _dotted_call_name(func: ast.expr, aliases: dict[str, str]) -> str | None:
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if not isinstance(func, ast.Name):
        return None
    base = aliases.get(func.id)
    if base is None:
        return None
    return ".".join([base, *reversed(parts)])


def _keyword_value(call: ast.Call, name: str) -> object:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value.value if isinstance(kw.value, ast.Constant) else ...
    return None


def find_ml_patterns(source: str) -> list[MLRule] | None:
    """
    ML-specific patterns in one Python source; None if it does not parse.

    Safe `torch.load(..., weights_only=True)` calls are returned too, for the total.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None

    aliases = _import_aliases(tree)
    hits: list[MLRule] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _keyword_value(node, "trust_remote_code") is True:
            hits.append("ml-trust-remote-code")

        name = _dotted_call_name(node.func, aliases)
        if name is None:
            continue
        if name == "torch.load":
            weights_only = _keyword_value(node, "weights_only")
            if weights_only is True:
                hits.append("ml-torch-load-weights-only-true")
            elif weights_only is False:
                hits.append("ml-torch-load-weights-only-false")
            else:
                hits.append("ml-torch-load-weights-only-missing")
        elif name in _PICKLE_LOAD_CALLS or (
            name == "numpy.load" and _keyword_value(node, "allow_pickle") is True
        ):
            hits.append("ml-pickle-load")
    return hits


def scan_ml_patterns(
    repo_path: str | Path | Repo,
    notebook_script_paths: set[str] | None = None,
    deadline: Deadline | None = None,
    findings_sink: list[dict] | None = None,
    exclude_vendor_dirs: bool = True,
) -> MLPatternResults:
    """
    stdlib-`ast` pass over `.py` files (vendor dirs optionally skipped).

    To cover notebooks, pass the converted copy from `code_sampling` and its
    `notebook_script_paths`.
    """
    repo_dir = _repo_dir(repo_path)
    notebook_script_paths = notebook_script_paths or set()
    files_scanned = 0
    parse_errors = 0
    torch_load_safe = 0
    rows: list[dict] = []
    try:
        for fp in sorted(repo_dir.rglob("*.py")):
            rel = fp.relative_to(repo_dir)
            if (
                not fp.is_file()
                or ".git" in rel.parts
                or (exclude_vendor_dirs and in_vendor_dir(rel))
            ):
                continue
            if deadline is not None:
                deadline.check()
            try:
                source = fp.read_text()
            except (UnicodeDecodeError, OSError):
                parse_errors += 1
                continue
            hits = find_ml_patterns(source)
            if hits is None:
                parse_errors += 1
                continue
            files_scanned += 1
            torch_load_safe += hits.count("ml-torch-load-weights-only-true")
            rel_str = rel.as_posix()
            rows.extend(
                {
                    "tool": "ml-ast",
                    "scope": "snapshot",
                    "finding_id": rule,
                    "family": "ml",
                    "file_path": rel_str,
                    "file_ext": ".ipynb" if rel_str in notebook_script_paths else ".py",
                }
                for rule in hits
                if rule != "ml-torch-load-weights-only-true"
            )
    except AnalysisTimeoutError:
        log.warning(f"ML pattern pass timed out for {repo_dir}.")
        return MLPatternResults(sec_ml_status="timeout")

    if findings_sink is not None:
        findings_sink.extend(rows)

    counts = Counter(r["finding_id"] for r in rows)
    torch_missing = counts["ml-torch-load-weights-only-missing"]
    torch_false = counts["ml-torch-load-weights-only-false"]
    return MLPatternResults(
        sec_ml_status="ok",
        sec_ml_files_scanned=files_scanned,
        sec_ml_parse_error_files=parse_errors,
        sec_ml_torch_load_count=torch_missing + torch_false + torch_load_safe,
        sec_ml_torch_load_no_weights_only_count=torch_missing + torch_false,
        sec_ml_trust_remote_code_count=counts["ml-trust-remote-code"],
        sec_ml_pickle_load_count=counts["ml-pickle-load"],
    )


def torch_load_is_unsafe(rule_id: str, inferred_torch_version: str | None) -> bool:
    """
    Whether one `torch.load` finding is unsafe, given the repo-year's inferred torch.

    An explicit `weights_only=False` is always unsafe. A bare `torch.load` is unsafe
    unless the inferred torch is >= 2.6, where `weights_only=True` became the default;
    an unknown or unparsable version counts as unsafe.
    """
    if rule_id == "ml-torch-load-weights-only-false":
        return True
    if rule_id != "ml-torch-load-weights-only-missing":
        return False
    if inferred_torch_version is None:
        return True
    try:
        return Version(inferred_torch_version) < TORCH_WEIGHTS_ONLY_DEFAULT_VERSION
    except InvalidVersion:
        return True
