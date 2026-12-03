#!/usr/bin/env python

import logging
import os
import signal
import subprocess
import tempfile
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime
from itertools import cycle
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import polars as pl
from dataclasses_json import DataClassJsonMixin
from gh_tokens_loader import GitHubTokensCycler
from git import GitCommandError, Repo
from tqdm import tqdm

from . import (
    ai_detection,
    churn,
    classification,
    commits,
    complexity,
    contribution_types,
    contributors,
    dependencies,
    documentation,
    identities,
    imports,
    platform,
    security,
    source,
    static_analysis,
    timeseries,
    utils,
)

###############################################################################

log = logging.getLogger(__name__)

###############################################################################


@dataclass
class CoiledConfig(DataClassJsonMixin):
    keepalive: str = "5m"
    cpu: tuple[int, int] = (2, 8)
    memory: tuple[str, str] = ("4GiB", "12GiB")
    disk_size: int = 24
    n_workers: tuple[int, int] = (1, 8)
    threads_per_worker: int = 1
    spot_policy: str = "spot_with_fallback"
    extra_kwargs: dict | None = None


DEFAULT_COILED_KWARGS = CoiledConfig(
    extra_kwargs={"package_sync_conda_extras": ["git"]}
).to_dict()

###############################################################################


@dataclass
class TrackedErrorResult(DataClassJsonMixin):
    repo_path: str | Path
    err: str
    tb: str


def _human_prefixed(metrics: dict[str, Any]) -> dict[str, Any]:
    return {f"human_{key}": value for key, value in metrics.items()}


def _open_converted_tree(
    stack: ExitStack, worktree_repo: Repo
) -> "ai_detection.ConvertedPythonTree | None":
    """Enter a converted copy of the worktree, or None (notebooks then go unscanned)."""
    try:
        return stack.enter_context(
            ai_detection.converted_python_tree(Path(worktree_repo.working_dir))
        )
    except Exception as e:
        log.warning(f"Notebook conversion failed; scanning the worktree instead: {e}")
        return None


def _compute_extra_arms(
    worktree_repo: Repo,
    target_hex: str,
    converted_tree: "ai_detection.ConvertedPythonTree | None",
    deadline: utils.Deadline | None,
    timeout_seconds: float,
    compute_import_metrics: bool,
    compute_dependency_metrics: bool,
    compute_secret_metrics: bool,
    compute_sast_metrics: bool,
    compute_ml_pattern_metrics: bool,
    import_cache: dict | None,
    imports_sink: list[dict] | None,
    dependencies_sink: list[dict] | None,
    dependencies_db_path: str | Path | None,
    security_findings_sink: list[dict] | None,
    secret_fingerprint_key: bytes | None,
    install_git_pkgs_if_missing: bool,
    install_gitleaks_if_missing: bool,
) -> dict[str, Any]:
    """Run imports, dependency list, secrets, SAST and ML pass on one shared budget.

    Each arm reports a timeout status rather than raising, and each gets its own
    `*_elapsed_seconds` column, timed here so timeouts and failures count too.
    """
    budget = timeout_seconds
    if deadline is not None:
        # Stop before the outer deadline can fire on a finished baseline.
        budget = min(budget, deadline.remaining() - 5)
    arms_deadline = utils.Deadline(max(budget, 0))
    started = time.monotonic()
    scan_root: Repo | Path = converted_tree.path if converted_tree else worktree_repo
    notebook_script_paths = converted_tree.notebook_script_paths if converted_tree else None

    metrics: dict[str, Any] = {}

    def _timed(elapsed_key: str, compute: Callable[[], DataClassJsonMixin]) -> None:
        arm_started = time.monotonic()
        metrics.update(compute().to_dict())
        metrics[elapsed_key] = time.monotonic() - arm_started

    if compute_import_metrics:
        _timed(
            "imports_elapsed_seconds",
            lambda: imports.compute_import_metrics(
                scan_root,
                target_commit_hash=target_hex,
                notebook_script_paths=notebook_script_paths,
                import_cache=import_cache,
                imports_sink=imports_sink,
                deadline=arms_deadline,
            ),
        )
    if compute_dependency_metrics:
        _timed(
            "sec_dep_list_elapsed_seconds",
            lambda: dependencies.list_dependencies_at_commit(
                worktree_repo,
                target_hex,
                install_git_pkgs_if_missing=install_git_pkgs_if_missing,
                db_path=dependencies_db_path,
                deadline=arms_deadline,
                dependencies_sink=dependencies_sink,
            ),
        )
    if compute_secret_metrics:
        _timed(
            "sec_secret_snapshot_elapsed_seconds",
            lambda: security.scan_secrets_snapshot(
                worktree_repo,
                fingerprint_key=secret_fingerprint_key,
                install_gitleaks_if_missing=install_gitleaks_if_missing,
                deadline=arms_deadline,
                findings_sink=security_findings_sink,
            ),
        )
    if compute_sast_metrics:
        _timed(
            "sec_sast_elapsed_seconds",
            lambda: security.scan_sast_ruff(
                worktree_repo, deadline=arms_deadline, findings_sink=security_findings_sink
            ),
        )
    if compute_ml_pattern_metrics:
        _timed(
            "sec_ml_elapsed_seconds",
            lambda: security.scan_ml_patterns(
                scan_root,
                notebook_script_paths=notebook_script_paths,
                deadline=arms_deadline,
                findings_sink=security_findings_sink,
            ),
        )

    metrics["extra_arms_elapsed_seconds"] = time.monotonic() - started
    return metrics


def _analyze_repository(  # noqa: C901
    repo_path: str | Path | Repo,
    github_token: str | None = None,
    start_datetime: str | date | datetime | None = None,
    end_datetime: str | date | datetime | None = None,
    contributor_name_col: Literal["author_name", "committer_name"] = "author_name",
    contributor_email_col: Literal["author_email", "committer_email"] = "author_email",
    datetime_col: Literal["authored_datetime", "committed_datetime"] = "authored_datetime",
    period_spans: tuple[str, ...] | list[str] = ("1 week", "4 weeks"),
    bot_name_indicators: tuple[str, ...]
    | None = contribution_types.DEFAULT_BOT_NAME_INDICATORS,
    bot_email_indicators: tuple[str, ...] | None = (
        contribution_types.DEFAULT_BOT_EMAIL_INDICATORS
    ),
    deduplicate_contributor_identities: bool = True,
    fuzzy_identity_threshold: float | None = 90,
    substantial_change_threshold_quantile: float = 0.1,
    compute_timeseries_metrics: bool = True,
    compute_contributor_stability_metrics: bool = True,
    compute_contributor_absence_factor: bool = True,
    compute_contributor_distribution_metrics: bool = True,
    compute_repo_linter_metrics: bool = True,
    compute_sloc_metrics: bool = True,
    compute_tag_metrics: bool = True,
    compute_platform_metrics: bool = True,
    compute_churn_metrics: bool = True,
    compute_complexity_metrics: bool = True,
    compute_static_analysis_metrics: bool = True,
    compute_ai_detection_metrics: bool = False,
    ai_detection_model_combos: "str | list[str] | None" = None,
    loaded_ai_detection_clf_models: "dict | None" = None,
    ai_detection_result_cache: dict[str, dict[str, dict]] | None = None,
    # Same seed + same candidate file/function population at call time -> same sample.
    # A different population (e.g. a later timepoint whose files changed) can still
    # yield a different sample with the same seed -- expected, not a bug. Default None
    # preserves nondeterministic (fresh-entropy-per-call) sampling.
    ai_detection_sampling_seed: int | None = None,
    ai_detection_function_sample_size: int = 50,
    ai_detection_file_sample_size: int = 20,
    compute_new_code_ai_detection: bool = True,
    ai_detection_new_code_timeout_seconds: float = 60.0,
    ai_detection_unit_scores: list[dict] | None = None,
    # "sample_only" draws the same units without models: `ai_detection_unit_scores` gets
    # unit rows without model or score, `ai_detection_unit_texts` gets the texts.
    ai_detection_mode: Literal["inline", "sample_only"] = "inline",
    ai_detection_unit_texts: dict[str, str] | None = None,
    ai_detection_exclude_vendor_dirs: bool = True,
    # Opt-in arms, run after every other family on one shared budget (see _compute_extra_arms).
    compute_import_metrics: bool = False,
    compute_dependency_metrics: bool = False,
    compute_secret_metrics: bool = False,
    compute_sast_metrics: bool = False,
    compute_ml_pattern_metrics: bool = False,
    extra_arms_timeout_seconds: float = 120.0,
    # Content-hash cache of raw imports; pass the same dict across a repo's years.
    import_cache: dict | None = None,
    imports_sink: list[dict] | None = None,
    dependencies_sink: list[dict] | None = None,
    # git-pkgs database shared with `dependencies.harvest_dependency_history`.
    dependencies_db_path: str | Path | None = None,
    security_findings_sink: list[dict] | None = None,
    # None keeps gitleaks output redacted and the fingerprint column null.
    secret_fingerprint_key: bytes | None = None,
    install_git_pkgs_if_missing: bool = False,
    install_gitleaks_if_missing: bool = False,
    hf_token: str | None = None,
    install_complexity_if_missing: bool = False,
    deadline: utils.Deadline | None = None,
) -> dict:
    def _check_deadline() -> None:
        if deadline is not None:
            deadline.check()

    # Get processed at datetime
    processed_at_dt = datetime.now()

    # Parse repo
    parsed_repo = utils.parse_repo_from_path_or_url(repo_path=repo_path)

    # Parse commits
    parsed_commit_results = commits.parse_commits(repo_path=parsed_repo.repo, deadline=deadline)
    commits_df = parsed_commit_results.commit_summaries
    per_file_commit_deltas_df = parsed_commit_results.per_file_commit_deltas

    # A repo needs at least one commit to exist at all
    if len(commits_df) == 0:
        raise ValueError(f"Repository {parsed_repo.owner}/{parsed_repo.name} has no commits.")

    # Type every commit as human, bot, or agent work
    commits_df = commits.normalize_identity_columns(commits_df)
    per_file_commit_deltas_df = commits.normalize_identity_columns(per_file_commit_deltas_df)
    commits_df = contribution_types.add_contribution_type(
        commits_df,
        contributor_name_col,
        contributor_email_col,
        bot_name_indicators=bot_name_indicators,
        bot_email_indicators=bot_email_indicators,
    )
    per_file_commit_deltas_df = per_file_commit_deltas_df.join(
        commits_df.select("commit_hash", "contribution_type"),
        on="commit_hash",
        how="left",
    )

    # Credit humans named on agent commits, then merge identities over the full history
    log.debug("Parsing commit trailers")
    _check_deadline()
    commit_trailer_info = ai_detection.get_commit_trailer_info(parsed_repo.repo)
    commits_df, per_file_commit_deltas_df = contribution_types.add_human_credit_rows(
        commits_df,
        per_file_commit_deltas_df,
        commit_trailer_info,
        contributor_name_col,
        contributor_email_col,
        bot_name_indicators=bot_name_indicators,
        bot_email_indicators=bot_email_indicators,
    )
    fuzzy_identity_merge_count = 0
    if deduplicate_contributor_identities:
        log.debug("Resolving contributor identities")
        commits_df, per_file_commit_deltas_df, fuzzy_identity_merge_count = (
            identities.resolve_contributor_identities(
                commits_df,
                per_file_commit_deltas_df,
                contributor_name_col,
                contributor_email_col,
                fuzzy_identity_threshold,
            )
        )

    # Parse and filter changes to datetime range
    commits_df, start_datetime_dt, end_datetime_dt = utils.filter_changes_to_dt_range(
        changes_df=commits_df,
        start_datetime=start_datetime,
        end_datetime=end_datetime,
        datetime_col=datetime_col,
    )
    per_file_commit_deltas_df, _, _ = utils.filter_changes_to_dt_range(
        changes_df=per_file_commit_deltas_df,
        start_datetime=start_datetime,
        end_datetime=end_datetime,
        datetime_col=datetime_col,
    )

    # Post-filter minimum commits check
    if len(commits_df) == 0:
        raise ValueError(
            f"Repository {parsed_repo.owner}/{parsed_repo.name} has no commits "
            f"in the specified datetime range ({start_datetime_dt} to {end_datetime_dt})."
        )

    # Storage for all metrics (use Any for values since to_dict() returns mixed types)
    all_metrics: dict[str, Any] = {
        "meta_repo_owner_and_name": f"{parsed_repo.owner}/{parsed_repo.name}".lower(),
        "meta_start_datetime": start_datetime_dt.isoformat(),
        "meta_end_datetime": end_datetime_dt.isoformat(),
        "meta_contributor_name_column": contributor_name_col,
        "meta_datetime_column": datetime_col,
        "meta_processed_at": processed_at_dt.isoformat(),
        "meta_bot_name_indicators": (
            "---".join(bot_name_indicators) if bot_name_indicators is not None else None
        ),
        "meta_bot_email_indicators": (
            "---".join(bot_email_indicators) if bot_email_indicators is not None else None
        ),
        "meta_deduplicate_contributor_identities": deduplicate_contributor_identities,
        "meta_fuzzy_identity_threshold": fuzzy_identity_threshold,
        "meta_fuzzy_identity_merge_count": fuzzy_identity_merge_count,
    }

    # Overall work is one row per real commit of any type. Human-credit rows only
    # exist so people-centric metrics see every human, so they are held out here.
    overall_commits_df = commits_df.filter(~pl.col("is_credit_row"))
    overall_deltas_df = per_file_commit_deltas_df.filter(~pl.col("is_credit_row"))
    human_commits_df = commits_df.filter(pl.col("contribution_type") == "human")
    human_deltas_df = per_file_commit_deltas_df.filter(pl.col("contribution_type") == "human")
    all_metrics["bot_changes_count"] = len(
        overall_commits_df.filter(pl.col("contribution_type") == "bot")
    )

    # Compute AI commit author metrics (identity matching on author and committer)
    log.debug("Computing AI commit author metrics")
    _check_deadline()
    ai_commit_author_results = ai_detection.compute_ai_commit_author_metrics(
        commits_df=overall_commits_df,
        trailer_info=commit_trailer_info,
    )
    all_metrics.update(ai_commit_author_results.to_dict())

    # Compute commit counts and the human / bot / agent sets
    log.debug("Computing commit counts")
    commit_count_results = commits.compute_commit_counts(
        commits_df=overall_commits_df,
        datetime_col=datetime_col,
    )
    all_metrics.update(commit_count_results.to_dict())
    credited_hashes = set(commits_df.filter(pl.col("is_credit_row"))["commit_hash"])
    agent_associated_hashes = {
        commit_hash
        for commit_hash, info in commit_trailer_info.items()
        if info.agent_associated
    }
    all_metrics.update(
        commits.compute_contribution_set_counts(
            contribution_types.add_contribution_set_flags(
                overall_commits_df,
                credited_hashes=credited_hashes,
                agent_associated_hashes=agent_associated_hashes,
            )
        )
    )

    # Get important change dates
    log.debug("Computing important change dates")
    important_change_date_results = commits.compute_important_change_dates(
        commits_df=overall_commits_df,
        datetime_col=datetime_col,
        substantial_change_threshold_quantile=substantial_change_threshold_quantile,
    )
    all_metrics.update(important_change_date_results.to_dict())

    # Compute contributor counts (humans only)
    log.debug("Computing contributor counts")
    contributor_count_results = contributors.compute_contributor_counts(
        commits_df=human_commits_df,
        contributor_name_col=contributor_name_col,
        datetime_col=datetime_col,
    )
    all_metrics.update(_human_prefixed(contributor_count_results.to_dict()))

    # Compute how many early contributors are still present late (humans only)
    contributor_change_results = contributors.compute_contributor_change_metrics(
        commits_df=human_commits_df.sort(datetime_col),
        datetime_col=datetime_col,
        contributor_name_col=contributor_name_col,
    )
    all_metrics.update(_human_prefixed(contributor_change_results.to_dict()))

    # Compute timeseries and contributor stability metrics
    _check_deadline()
    for period_span in period_spans:
        period_span_key = period_span.replace(" ", "_")

        if compute_timeseries_metrics:
            log.debug(f"Computing timeseries metrics for period span: {period_span}")
            timeseries_metrics = timeseries.compute_timeseries_metrics(
                commits_df=overall_commits_df,
                period_span=period_span,
                start_datetime=start_datetime_dt,
                end_datetime=end_datetime_dt,
                datetime_col=datetime_col,
            )

            for key, value in timeseries_metrics.to_dict().items():
                all_metrics[f"{period_span_key}_{key}"] = value

        if compute_contributor_stability_metrics:
            log.debug(f"Computing contributor stability metrics for period span: {period_span}")
            contributor_stability_metrics = contributors.compute_contributor_stability_metrics(
                commits_df=human_commits_df,
                period_span=period_span,
                start_datetime=start_datetime_dt,
                end_datetime=end_datetime_dt,
                contributor_name_col=contributor_name_col,
                datetime_col=datetime_col,
            )

            for key, value in contributor_stability_metrics.to_dict().items():
                all_metrics[f"{period_span_key}_human_{key}"] = value

        if compute_churn_metrics:
            log.debug(f"Computing code churn metrics for period span: {period_span}")
            churn_results = churn.compute_code_churn(
                per_file_commit_deltas_df=overall_deltas_df,
                period_span=period_span,
                start_datetime=start_datetime_dt,
                datetime_col=datetime_col,
            )

            for key, value in churn_results.to_dict().items():
                all_metrics[f"{period_span_key}_{key}"] = value

    # Compute other contributor metrics (humans only)
    if compute_contributor_absence_factor:
        log.debug("Computing contributor absence factor metrics")
        contributor_absence_factor_metrics = contributors.compute_contributor_absence_factor(
            commits_df=human_commits_df,
            contributor_name_col=contributor_name_col,
            datetime_col=datetime_col,
        )

        all_metrics.update(_human_prefixed(contributor_absence_factor_metrics.to_dict()))

    # Compute contributor distribution metrics (humans only)
    if compute_contributor_distribution_metrics:
        log.debug("Computing contributor distribution metrics")
        contributor_distribution_metrics = (
            contributors.compute_contributor_distribution_metrics(
                per_file_commit_deltas_df=human_deltas_df,
                contributor_name_col=contributor_name_col,
                datetime_col=datetime_col,
            )
        )

        all_metrics.update(_human_prefixed(contributor_distribution_metrics.to_dict()))

    # Every point-in-time metric family below reads the repository's file tree at the
    # target commit. Give this call its own detached worktree rather than checking that
    # commit out in the shared clone, so concurrent calls against the same clone can
    # never observe or clobber each other's working tree.
    target_hex = utils.get_commit_hash_for_target_datetime(
        commits_df=overall_commits_df,
        target_datetime=end_datetime,
        datetime_col=datetime_col,
    )
    all_metrics["meta_end_commit_hash"] = target_hex

    # Previous year-end snapshot: the latest commit of any type at or before this
    # window's start, which is exactly what the previous window's row was built from.
    new_code_base_commit: str | None = None
    if compute_ai_detection_metrics and compute_new_code_ai_detection and start_datetime:
        prior_commits_df = parsed_commit_results.commit_summaries.filter(
            pl.col(datetime_col) <= start_datetime_dt
        )
        if len(prior_commits_df) > 0:
            new_code_base_commit = utils.get_commit_hash_for_target_datetime(
                commits_df=prior_commits_df,
                target_datetime=None,
                datetime_col=datetime_col,
            )

    any_extra_arm = (
        compute_import_metrics
        or compute_dependency_metrics
        or compute_secret_metrics
        or compute_sast_metrics
        or compute_ml_pattern_metrics
    )

    _check_deadline()
    with (
        utils.worktree_at_commit(parsed_repo.repo, target_hex) as worktree_repo,
        ExitStack() as tree_stack,
    ):
        # Compute repo linter metrics
        if compute_repo_linter_metrics:
            log.debug("Computing repo linter metrics")
            repo_linter_results = documentation.process_with_repo_linter(
                repo_path=worktree_repo,
            )

            all_metrics.update(repo_linter_results.to_dict())

        # Compute SLOC metrics
        if compute_sloc_metrics:
            log.debug("Computing SLOC metrics")
            _check_deadline()
            sloc_results = source.compute_sloc_metrics(
                repo_path=worktree_repo,
                deadline=deadline,
            )

            all_metrics.update(sloc_results.to_dict())

        # Compute tag metrics
        if compute_tag_metrics:
            log.debug("Computing tag metrics")
            _check_deadline()
            tag_metrics = source.compute_tag_metrics(
                repo_path=worktree_repo,
            )

            all_metrics.update(tag_metrics.to_dict())

        # Compute complexity metrics
        if compute_complexity_metrics:
            log.debug("Computing complexity metrics")
            _check_deadline()
            complexity_results = complexity.compute_complexity_metrics(
                repo_path=worktree_repo,
                install_complexity_if_missing=install_complexity_if_missing,
                deadline=deadline,
            )

            all_metrics.update(complexity_results.to_dict())

        # Compute static analysis metrics
        if compute_static_analysis_metrics:
            log.debug("Computing static analysis metrics")
            _check_deadline()
            static_analysis_results = static_analysis.compute_static_analysis_metrics(
                repo_path=worktree_repo,
                deadline=deadline,
            )

            all_metrics.update(static_analysis_results.to_dict())

        # Imports and the ML pass share AI detection's converted copy, so notebooks count.
        converted_tree = None
        if compute_import_metrics or compute_ml_pattern_metrics:
            _check_deadline()
            converted_tree = _open_converted_tree(tree_stack, worktree_repo)

        # Compute AI detection metrics
        if compute_ai_detection_metrics:
            log.debug("Computing AI detection metrics")
            _check_deadline()
            if ai_detection_mode == "sample_only":
                ai_detection_results = ai_detection.sample_ai_detection_metrics(
                    repo_path=worktree_repo,
                    ai_detection_model_combos=ai_detection_model_combos,
                    ai_detection_sampling_seed=ai_detection_sampling_seed,
                    ai_detection_function_sample_size=ai_detection_function_sample_size,
                    ai_detection_file_sample_size=ai_detection_file_sample_size,
                    deadline=deadline,
                    compute_new_code_ai_detection=compute_new_code_ai_detection,
                    ai_detection_new_code_timeout_seconds=ai_detection_new_code_timeout_seconds,
                    ai_detection_unit_manifest=ai_detection_unit_scores,
                    ai_detection_unit_texts=ai_detection_unit_texts,
                    new_code_base_commit=new_code_base_commit,
                    new_code_target_commit=target_hex,
                    exclude_vendor_dirs=ai_detection_exclude_vendor_dirs,
                    converted_tree=converted_tree,
                )
            else:
                ai_detection_results = ai_detection.compute_ai_detection_metrics(
                    repo_path=worktree_repo,
                    ai_detection_model_combos=ai_detection_model_combos,
                    loaded_ai_detection_clf_models=loaded_ai_detection_clf_models,
                    ai_detection_result_cache=ai_detection_result_cache,
                    ai_detection_sampling_seed=ai_detection_sampling_seed,
                    ai_detection_function_sample_size=ai_detection_function_sample_size,
                    ai_detection_file_sample_size=ai_detection_file_sample_size,
                    hf_token=hf_token,
                    deadline=deadline,
                    compute_new_code_ai_detection=compute_new_code_ai_detection,
                    ai_detection_new_code_timeout_seconds=ai_detection_new_code_timeout_seconds,
                    ai_detection_unit_scores=ai_detection_unit_scores,
                    new_code_base_commit=new_code_base_commit,
                    new_code_target_commit=target_hex,
                    exclude_vendor_dirs=ai_detection_exclude_vendor_dirs,
                    converted_tree=converted_tree,
                )

            all_metrics.update(ai_detection_results.to_dict())

        # Compute AI agent config metrics
        log.debug("Computing AI agent config metrics")
        _check_deadline()
        ai_agent_config_results = ai_detection.compute_ai_agent_config_metrics(
            repo_path=worktree_repo,
            per_file_commit_deltas_df=parsed_commit_results.per_file_commit_deltas,
            end_datetime=end_datetime_dt,
            datetime_col=datetime_col,
        )
        all_metrics.update(ai_agent_config_results.to_dict())

        # Best-effort: returns all-None rather than raising or running past the budget
        if compute_sloc_metrics:
            log.debug("Computing Python docstring/comment and notebook metrics")
            python_doc_results = source.compute_python_doc_and_notebook_metrics(
                repo_path=worktree_repo,
                deadline=deadline,
            )
            all_metrics.update(python_doc_results.to_dict())

        if any_extra_arm:
            log.debug("Computing import, dependency and security metrics")
            _check_deadline()
            all_metrics.update(
                _compute_extra_arms(
                    worktree_repo=worktree_repo,
                    target_hex=target_hex,
                    converted_tree=converted_tree,
                    deadline=deadline,
                    timeout_seconds=extra_arms_timeout_seconds,
                    compute_import_metrics=compute_import_metrics,
                    compute_dependency_metrics=compute_dependency_metrics,
                    compute_secret_metrics=compute_secret_metrics,
                    compute_sast_metrics=compute_sast_metrics,
                    compute_ml_pattern_metrics=compute_ml_pattern_metrics,
                    import_cache=import_cache,
                    imports_sink=imports_sink,
                    dependencies_sink=dependencies_sink,
                    dependencies_db_path=dependencies_db_path,
                    security_findings_sink=security_findings_sink,
                    secret_fingerprint_key=secret_fingerprint_key,
                    install_git_pkgs_if_missing=install_git_pkgs_if_missing,
                    install_gitleaks_if_missing=install_gitleaks_if_missing,
                )
            )

    # Compute platform metrics
    if compute_platform_metrics:
        log.debug("Computing platform metrics")
        platform_metrics = platform.compute_platform_metrics(
            repo_path=repo_path,
            github_token=github_token,
        )

        all_metrics.update(platform_metrics.to_dict())

        # Also get classification of project type
        project_type_classification = classification.get_heuristic_project_type(
            stargazers_count=platform_metrics.stargazers_count,
            total_contributors_count=contributor_count_results.total_contributor_count,
        )
        all_metrics["project_type_heuristic_classification"] = project_type_classification

    return all_metrics


@dataclass
class CloneRepositoryParams:
    repo_path: str | Path
    to_path: str | Path


def get_clone_repository_with_timeout_func(
    timeout_seconds: int,
) -> Callable[[CloneRepositoryParams], Repo]:
    def clone_repository_with_timeout(
        params: CloneRepositoryParams,
    ) -> Repo:
        # GitPython ignores kill_after_timeout for clone (it runs as_process), so
        # run git directly in its own session and SIGKILL the whole group on timeout.
        cmd = ["git", "clone", "--quiet", str(params.repo_path), str(params.to_path)]
        with tempfile.TemporaryFile() as stderr_file:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=stderr_file, start_new_session=True
            )
            try:
                proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as e:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise GitCommandError(
                    cmd, f"killed after {timeout_seconds}s clone timeout"
                ) from e
            if proc.returncode != 0:
                stderr_file.seek(0)
                raise GitCommandError(
                    cmd, proc.returncode, stderr_file.read().decode(errors="replace")
                )

        repo = Repo(params.to_path)

        return repo

    return clone_repository_with_timeout


def analyze_repository(
    repo_path: str | Path,
    github_token: str | None = None,
    start_datetime: str | date | datetime | None = None,
    end_datetime: str | date | datetime | None = None,
    contributor_name_col: Literal["author_name", "committer_name"] = "author_name",
    datetime_col: Literal["authored_datetime", "committed_datetime"] = "authored_datetime",
    period_spans: Iterable[str] = ("1 week", "4 weeks"),
    bot_name_indicators: Iterable[str] | None = (
        contribution_types.DEFAULT_BOT_NAME_INDICATORS
    ),
    bot_email_indicators: Iterable[str] | None = (
        contribution_types.DEFAULT_BOT_EMAIL_INDICATORS
    ),
    deduplicate_contributor_identities: bool = True,
    fuzzy_identity_threshold: float | None = 90,
    substantial_change_threshold_quantile: float = 0.1,
    compute_timeseries_metrics: bool = True,
    compute_contributor_stability_metrics: bool = True,
    compute_contributor_absence_factor: bool = True,
    compute_contributor_distribution_metrics: bool = True,
    compute_repo_linter_metrics: bool = True,
    compute_sloc_metrics: bool = True,
    compute_tag_metrics: bool = True,
    compute_platform_metrics: bool = True,
    compute_churn_metrics: bool = True,
    compute_complexity_metrics: bool = True,
    compute_static_analysis_metrics: bool = True,
    compute_ai_detection_metrics: bool = False,
    ai_detection_model_combos: "str | list[str] | None" = None,
    loaded_ai_detection_clf_models: "dict | None" = None,
    ai_detection_result_cache: dict[str, dict[str, dict]] | None = None,
    # Same seed + same candidate file/function population at call time -> same sample.
    # A different population (e.g. a later timepoint whose files changed) can still
    # yield a different sample with the same seed -- expected, not a bug. Default None
    # preserves nondeterministic (fresh-entropy-per-call) sampling.
    ai_detection_sampling_seed: int | None = None,
    ai_detection_function_sample_size: int = 50,
    ai_detection_file_sample_size: int = 20,
    compute_new_code_ai_detection: bool = True,
    ai_detection_new_code_timeout_seconds: float = 60.0,
    ai_detection_unit_scores: list[dict] | None = None,
    # "sample_only" draws the same units without models: `ai_detection_unit_scores` gets
    # unit rows without model or score, `ai_detection_unit_texts` gets the texts.
    ai_detection_mode: Literal["inline", "sample_only"] = "inline",
    ai_detection_unit_texts: dict[str, str] | None = None,
    ai_detection_exclude_vendor_dirs: bool = True,
    # Opt-in arms, run after every other family on one shared budget (see _compute_extra_arms).
    compute_import_metrics: bool = False,
    compute_dependency_metrics: bool = False,
    compute_secret_metrics: bool = False,
    compute_sast_metrics: bool = False,
    compute_ml_pattern_metrics: bool = False,
    extra_arms_timeout_seconds: float = 120.0,
    # Content-hash cache of raw imports; pass the same dict across a repo's years.
    import_cache: dict | None = None,
    imports_sink: list[dict] | None = None,
    dependencies_sink: list[dict] | None = None,
    # git-pkgs database shared with `dependencies.harvest_dependency_history`.
    dependencies_db_path: str | Path | None = None,
    security_findings_sink: list[dict] | None = None,
    # None keeps gitleaks output redacted and the fingerprint column null.
    secret_fingerprint_key: bytes | None = None,
    install_git_pkgs_if_missing: bool = False,
    install_gitleaks_if_missing: bool = False,
    hf_token: str | None = None,
    clone_timeout_seconds: int = 60,
    analyze_timeout_seconds: int = 600,
    install_complexity_if_missing: bool = True,
) -> dict | TrackedErrorResult:
    # Cooperative deadline rather than a thread-based timeout decorator: the decorator
    # ran the analysis on a daemon thread and, on expiry, only stopped waiting for it --
    # the work kept running, and its `finally` blocks fired later against shared state.
    # A deadline checked between metric families raises on the calling thread instead,
    # so unwinding completes before `analyze_repository` returns and no orphan survives.
    deadline = utils.Deadline(analyze_timeout_seconds)

    def _analyze_repository_with_timeout(
        **kwargs: Any,
    ) -> dict:
        return _analyze_repository(
            deadline=deadline,
            **kwargs,
        )

    # Determine clone or path
    if isinstance(repo_path, str) and any(
        repo_path.startswith(remote_repo_prefix)
        for remote_repo_prefix in [
            "http://",
            "https://",
            "git@",
            "ssh://",
            "ftp://",
        ]
    ):
        with TemporaryDirectory() as tmpdir:
            try:
                clone_repo_with_timeout = get_clone_repository_with_timeout_func(
                    timeout_seconds=clone_timeout_seconds,
                )
                repo = clone_repo_with_timeout(
                    CloneRepositoryParams(
                        repo_path=repo_path,
                        to_path=tmpdir,
                    ),
                )
            except Exception as e:
                return TrackedErrorResult(
                    repo_path=repo_path,
                    err=str(e),
                    tb=traceback.format_exc(),
                )

            try:
                metrics = _analyze_repository_with_timeout(
                    repo_path=repo,
                    github_token=github_token,
                    start_datetime=start_datetime,
                    end_datetime=end_datetime,
                    contributor_name_col=contributor_name_col,
                    datetime_col=datetime_col,
                    period_spans=period_spans,
                    bot_name_indicators=bot_name_indicators,
                    bot_email_indicators=bot_email_indicators,
                    deduplicate_contributor_identities=deduplicate_contributor_identities,
                    fuzzy_identity_threshold=fuzzy_identity_threshold,
                    substantial_change_threshold_quantile=substantial_change_threshold_quantile,
                    compute_timeseries_metrics=compute_timeseries_metrics,
                    compute_contributor_stability_metrics=compute_contributor_stability_metrics,
                    compute_contributor_absence_factor=compute_contributor_absence_factor,
                    compute_contributor_distribution_metrics=compute_contributor_distribution_metrics,
                    compute_repo_linter_metrics=compute_repo_linter_metrics,
                    compute_sloc_metrics=compute_sloc_metrics,
                    compute_tag_metrics=compute_tag_metrics,
                    compute_platform_metrics=compute_platform_metrics,
                    compute_churn_metrics=compute_churn_metrics,
                    compute_complexity_metrics=compute_complexity_metrics,
                    compute_static_analysis_metrics=compute_static_analysis_metrics,
                    compute_ai_detection_metrics=compute_ai_detection_metrics,
                    ai_detection_model_combos=ai_detection_model_combos,
                    loaded_ai_detection_clf_models=loaded_ai_detection_clf_models,
                    ai_detection_result_cache=ai_detection_result_cache,
                    ai_detection_sampling_seed=ai_detection_sampling_seed,
                    ai_detection_function_sample_size=ai_detection_function_sample_size,
                    ai_detection_file_sample_size=ai_detection_file_sample_size,
                    compute_new_code_ai_detection=compute_new_code_ai_detection,
                    ai_detection_new_code_timeout_seconds=ai_detection_new_code_timeout_seconds,
                    ai_detection_unit_scores=ai_detection_unit_scores,
                    ai_detection_mode=ai_detection_mode,
                    ai_detection_unit_texts=ai_detection_unit_texts,
                    ai_detection_exclude_vendor_dirs=ai_detection_exclude_vendor_dirs,
                    compute_import_metrics=compute_import_metrics,
                    compute_dependency_metrics=compute_dependency_metrics,
                    compute_secret_metrics=compute_secret_metrics,
                    compute_sast_metrics=compute_sast_metrics,
                    compute_ml_pattern_metrics=compute_ml_pattern_metrics,
                    extra_arms_timeout_seconds=extra_arms_timeout_seconds,
                    import_cache=import_cache,
                    imports_sink=imports_sink,
                    dependencies_sink=dependencies_sink,
                    dependencies_db_path=dependencies_db_path,
                    security_findings_sink=security_findings_sink,
                    secret_fingerprint_key=secret_fingerprint_key,
                    install_git_pkgs_if_missing=install_git_pkgs_if_missing,
                    install_gitleaks_if_missing=install_gitleaks_if_missing,
                    hf_token=hf_token,
                    install_complexity_if_missing=install_complexity_if_missing,
                )
            except Exception as e:
                return TrackedErrorResult(
                    repo_path=repo_path,
                    err=str(e),
                    tb=traceback.format_exc(),
                )

    # Repo is already local path, analyze directly
    else:
        try:
            metrics = _analyze_repository_with_timeout(
                repo_path=repo_path,
                github_token=github_token,
                start_datetime=start_datetime,
                end_datetime=end_datetime,
                contributor_name_col=contributor_name_col,
                datetime_col=datetime_col,
                period_spans=period_spans,
                bot_name_indicators=bot_name_indicators,
                bot_email_indicators=bot_email_indicators,
                deduplicate_contributor_identities=deduplicate_contributor_identities,
                fuzzy_identity_threshold=fuzzy_identity_threshold,
                substantial_change_threshold_quantile=substantial_change_threshold_quantile,
                compute_timeseries_metrics=compute_timeseries_metrics,
                compute_contributor_stability_metrics=compute_contributor_stability_metrics,
                compute_contributor_absence_factor=compute_contributor_absence_factor,
                compute_contributor_distribution_metrics=compute_contributor_distribution_metrics,
                compute_repo_linter_metrics=compute_repo_linter_metrics,
                compute_sloc_metrics=compute_sloc_metrics,
                compute_tag_metrics=compute_tag_metrics,
                compute_platform_metrics=compute_platform_metrics,
                compute_churn_metrics=compute_churn_metrics,
                compute_complexity_metrics=compute_complexity_metrics,
                compute_static_analysis_metrics=compute_static_analysis_metrics,
                compute_ai_detection_metrics=compute_ai_detection_metrics,
                ai_detection_model_combos=ai_detection_model_combos,
                loaded_ai_detection_clf_models=loaded_ai_detection_clf_models,
                ai_detection_result_cache=ai_detection_result_cache,
                ai_detection_sampling_seed=ai_detection_sampling_seed,
                ai_detection_function_sample_size=ai_detection_function_sample_size,
                ai_detection_file_sample_size=ai_detection_file_sample_size,
                compute_new_code_ai_detection=compute_new_code_ai_detection,
                ai_detection_new_code_timeout_seconds=ai_detection_new_code_timeout_seconds,
                ai_detection_unit_scores=ai_detection_unit_scores,
                ai_detection_mode=ai_detection_mode,
                ai_detection_unit_texts=ai_detection_unit_texts,
                ai_detection_exclude_vendor_dirs=ai_detection_exclude_vendor_dirs,
                compute_import_metrics=compute_import_metrics,
                compute_dependency_metrics=compute_dependency_metrics,
                compute_secret_metrics=compute_secret_metrics,
                compute_sast_metrics=compute_sast_metrics,
                compute_ml_pattern_metrics=compute_ml_pattern_metrics,
                extra_arms_timeout_seconds=extra_arms_timeout_seconds,
                import_cache=import_cache,
                imports_sink=imports_sink,
                dependencies_sink=dependencies_sink,
                dependencies_db_path=dependencies_db_path,
                security_findings_sink=security_findings_sink,
                secret_fingerprint_key=secret_fingerprint_key,
                install_git_pkgs_if_missing=install_git_pkgs_if_missing,
                install_gitleaks_if_missing=install_gitleaks_if_missing,
                install_complexity_if_missing=install_complexity_if_missing,
            )
        except Exception as e:
            return TrackedErrorResult(
                repo_path=repo_path,
                err=str(e),
                tb=traceback.format_exc(),
            )

    # Store the original path of the repo
    if isinstance(metrics, dict):
        metrics["repo_path"] = str(repo_path)

    return metrics


@dataclass
class AnalyzeRepositoriesResults:
    metrics_df: pl.DataFrame
    errors_df: pl.DataFrame


def _one_by_one_processing(
    batch_repo_paths: list[str | Path],
    github_token_cycler: Iterator[str | None],
    **analyze_repository_kwargs: Any,
) -> tuple[list[dict], list[dict]]:
    batch_results = []
    batch_errors = []

    # Analyze batch
    for repo_path in tqdm(
        batch_repo_paths,
        desc="Analyzing repositories",
        unit="repo",
        leave=False,
    ):
        result = analyze_repository(
            repo_path=repo_path,
            github_token=next(github_token_cycler),
            **analyze_repository_kwargs,
        )

        if isinstance(result, TrackedErrorResult):
            batch_errors.append(result.to_dict())
        else:
            batch_results.append(result)

    return batch_results, batch_errors


def _multiple_threads_processing(
    batch_repo_paths: list[str | Path],
    github_token_cycler: Iterator[str | None],
    n_threads: int | None = None,
    **analyze_repository_kwargs: Any,
) -> tuple[list[dict], list[dict]]:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    batch_results = []
    batch_errors = []

    with ThreadPoolExecutor(max_workers=n_threads) as executor:
        future_to_repo_path = {
            executor.submit(
                analyze_repository,
                repo_path=repo_path,
                github_token=next(github_token_cycler),
                **analyze_repository_kwargs,
            ): repo_path
            for repo_path in batch_repo_paths
        }

        for future in tqdm(
            as_completed(future_to_repo_path),
            total=len(batch_repo_paths),
            desc="Analyzing repositories (multi-threaded)",
            unit="repo",
            leave=False,
        ):
            repo_path = future_to_repo_path[future]
            try:
                result = future.result()
                if isinstance(result, TrackedErrorResult):
                    batch_errors.append(result.to_dict())
                else:
                    batch_results.append(result)

            except Exception as e:
                batch_errors.append(
                    TrackedErrorResult(
                        repo_path=repo_path,
                        err=str(e),
                        tb=traceback.format_exc(),
                    ).to_dict()
                )

    return batch_results, batch_errors


def _coiled_processing(
    batch_repo_paths: list[str | Path],
    github_token_cycler: Iterator[str | None],
    coiled_kwargs: dict | None = None,
    **analyze_repository_kwargs: Any,
) -> tuple[list[dict], list[dict]]:
    try:
        import coiled
    except ImportError as e:
        raise ImportError(
            "Coiled is not installed. Please install coiled to use this feature."
        ) from e

    batch_results = []
    batch_errors = []

    # Always add git to coiled kwargs
    prepped_coiled_kwargs: dict[str, Any]
    if coiled_kwargs is None:
        prepped_coiled_kwargs = {
            "extra_kwargs": {"package_sync_conda_extras": ["git"]},
        }
    else:
        prepped_coiled_kwargs = coiled_kwargs
        if "extra_kwargs" in prepped_coiled_kwargs:
            if "package_sync_conda_extras" in prepped_coiled_kwargs["extra_kwargs"]:
                if (
                    "git"
                    not in prepped_coiled_kwargs["extra_kwargs"]["package_sync_conda_extras"]
                ):
                    prepped_coiled_kwargs["extra_kwargs"]["package_sync_conda_extras"].append(
                        "git"
                    )
            else:
                prepped_coiled_kwargs["extra_kwargs"]["package_sync_conda_extras"] = ["git"]
        else:
            prepped_coiled_kwargs["extra_kwargs"] = {"package_sync_conda_extras": ["git"]}

    # Create coiled function
    @coiled.function(**prepped_coiled_kwargs)  # type: ignore
    def _analyze_repository_coiled(
        repo_path: str | Path,
        github_token: str | None = None,
        **analyze_repository_kwargs: Any,
    ) -> dict | TrackedErrorResult:
        return analyze_repository(
            repo_path=repo_path,
            github_token=github_token,
            **analyze_repository_kwargs,
        )

    # Typing needs to confirm that the wrapped function has a submit function
    assert hasattr(_analyze_repository_coiled, "submit")

    # Submit coiled jobs
    futures = {
        _analyze_repository_coiled.submit(
            repo_path=repo_path,
            github_token=next(github_token_cycler),
            **analyze_repository_kwargs,
        ): repo_path
        for repo_path in batch_repo_paths
    }

    for future in tqdm(
        futures,
        total=len(batch_repo_paths),
        desc="Analyzing repositories (coiled)",
        unit="repo",
        leave=False,
    ):
        repo_path = futures[future]
        try:
            result = future.result()
            if isinstance(result, TrackedErrorResult):
                batch_errors.append(result.to_dict())
            else:
                batch_results.append(result)

        except Exception as e:
            batch_errors.append(
                TrackedErrorResult(
                    repo_path=repo_path,
                    err=str(e),
                    tb=traceback.format_exc(),
                ).to_dict()
            )

    return batch_results, batch_errors


def analyze_repositories(  # noqa: C901
    repo_paths: list[str | Path],
    github_tokens: list[str | None] | str | Path | None = None,
    cache_results_path: str | Path | None = None,
    cache_errors_path: str | Path | None = None,
    ignore_cached_results: bool = False,
    ignore_cached_errors: bool = False,
    batch_size: int | float = 10,
    use_multithreading: bool = False,
    n_threads: int | None = None,
    use_coiled: bool = False,
    coiled_kwargs: dict | None = None,
    **analyze_repository_kwargs: Any,
) -> AnalyzeRepositoriesResults:
    # Cannot use multiple processes and coiled at the same time
    if use_multithreading and use_coiled:
        raise ValueError("Cannot use multiple processes and coiled at the same time.")

    # Lowercase all repo paths for consistency
    repo_paths = [str(rp).lower().strip() for rp in repo_paths]

    # Check for prior cached results
    if (
        not ignore_cached_results
        and cache_results_path is not None
        and Path(cache_results_path).exists()
    ):
        log.info(f"Loading cached results from {cache_results_path}")
        previously_processed_repo_metrics = pl.read_parquet(cache_results_path)
        previously_processed_repo_paths = previously_processed_repo_metrics[
            "repo_path"
        ].to_list()
        results = previously_processed_repo_metrics.to_dicts()
    else:
        previously_processed_repo_paths = []
        results = []

    # Check for prior errored results
    if (
        not ignore_cached_errors
        and cache_errors_path is not None
        and Path(cache_errors_path).exists()
    ):
        log.info(f"Loading cached errors from {cache_errors_path}")
        previously_errored_repos = pl.read_parquet(cache_errors_path)
        previously_processed_errors_repo_paths = previously_errored_repos["repo_path"].to_list()
        errors = previously_errored_repos.to_dicts()
    else:
        previously_processed_errors_repo_paths = []
        errors = []

    # Combine previously processed repo paths and error repo paths
    all_previously_processed_or_errored_repo_paths = {
        *previously_processed_repo_paths,
        *previously_processed_errors_repo_paths,
    }

    # Log the count of previously processed repos we are skipping
    log.info(
        f"Skipping {len(all_previously_processed_or_errored_repo_paths)} "
        f"previously processed or errored repositories."
    )

    # Remove previously processed repos from repo_paths
    to_process_repo_paths = [
        rp for rp in repo_paths if rp not in all_previously_processed_or_errored_repo_paths
    ]

    # Prepare GitHub tokens
    if github_tokens is None:
        github_tokens = [None]
    if isinstance(github_tokens, str):
        # Doesn't look like a file path
        # User provided a single token
        if not Path(github_tokens).exists():
            github_tokens = [github_tokens]

    # Check for GitHub tokens file
    if isinstance(github_tokens, str | Path):
        # Read with gh tokens loader
        gh_tokens_cycler = GitHubTokensCycler(github_tokens)
    elif isinstance(github_tokens, list):
        # Convert to token cycler
        gh_tokens_cycler = cycle(github_tokens)
    else:
        raise ValueError(
            "github_tokens must be None, a single str token,"
            "a list of str tokens, or a str or path to a tokens file. "
            f"Got: {type(github_tokens)}"
        )

    # Nothing left to process (e.g. re-running a fully cached batch) --
    # return early to avoid a divide-by-zero when computing batch size below.
    if len(to_process_repo_paths) == 0:
        return AnalyzeRepositoriesResults(
            metrics_df=pl.DataFrame(results),
            errors_df=pl.DataFrame(errors),
        )

    # Determine batch size
    if isinstance(batch_size, float):
        # Round to nearest int, but never less than 1 repo per batch
        int_batch_size = max(1, round(len(to_process_repo_paths) * batch_size))
    else:
        int_batch_size = batch_size

    # Calculate total number of batches
    total_batches = (len(to_process_repo_paths) + int_batch_size - 1) // int_batch_size

    # Do not ask for credentials interactively
    os.environ["GIT_TERMINAL_PROMPT"] = "0"

    # Process in batches
    for batch_start_idx in tqdm(
        range(0, len(to_process_repo_paths), int_batch_size),
        total=total_batches,
        desc="Processing repositories in batches",
        unit="batch",
    ):
        # Get batch repo paths
        batch_repo_paths = to_process_repo_paths[
            batch_start_idx : batch_start_idx + int_batch_size
        ]

        # Use multiple threads
        if use_multithreading:
            batch_results, batch_errors = _multiple_threads_processing(
                batch_repo_paths=batch_repo_paths,
                github_token_cycler=gh_tokens_cycler,
                n_threads=n_threads,
                **analyze_repository_kwargs,
            )

        # Use coiled
        elif use_coiled:
            batch_results, batch_errors = _coiled_processing(
                batch_repo_paths=batch_repo_paths,
                github_token_cycler=gh_tokens_cycler,
                coiled_kwargs=coiled_kwargs,
                **analyze_repository_kwargs,
            )

        # Single process
        else:
            batch_results, batch_errors = _one_by_one_processing(
                batch_repo_paths=batch_repo_paths,
                github_token_cycler=gh_tokens_cycler,
                **analyze_repository_kwargs,
            )

        results.extend(batch_results)
        errors.extend(batch_errors)

        # Cache intermediate results
        if cache_results_path is not None and len(results) > 0:
            pl.DataFrame(results).write_parquet(cache_results_path)
        if cache_errors_path is not None and len(errors) > 0:
            pl.DataFrame(errors).write_parquet(cache_errors_path)

    # Unset the env var
    if "GIT_TERMINAL_PROMPT" in os.environ:
        del os.environ["GIT_TERMINAL_PROMPT"]

    return AnalyzeRepositoriesResults(
        metrics_df=pl.DataFrame(results),
        errors_df=pl.DataFrame(errors),
    )
