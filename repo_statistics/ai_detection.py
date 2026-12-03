#!/usr/bin/env python

"""
AI-related metrics for one repo-year.

- AI detection: the sci-soft-models classifiers score the code sample drawn by
  `code_sampling.py`. Scores are aggregated per model into `ai_detection_{dataset}_{model}_*`
  columns (snapshot) and `ai_detection_new_{dataset}_{model}_*` columns (code added since
  the previous year-end), and optionally written as one row per scored unit.
- AI agent config: which agent config files (CLAUDE.md, .cursorrules, ...) exist at the
  target commit and when each was first added.
- AI commit authorship: commits authored, co-authored or marked by AI agents.
"""

import hashlib
import logging
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field, make_dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import numpy as np
import polars as pl
from dataclasses_json import DataClassJsonMixin
from git import Repo

from . import code_sampling
from .contribution_types import AGENT_PATTERNS, COMMIT_MARKERS, CommitTrailerInfo
from .utils import Deadline

if TYPE_CHECKING:
    from datetime import datetime

    from transformers import Pipeline

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

# Caps GPU memory per forward pass when a batch of uncached texts is classified.
_INFERENCE_BATCH_SIZE = 16

# A tuple so it is safe as a default argument; callers convert it to a list.
DEFAULT_AI_DETECTION_MODEL_COMBOS: tuple[str, ...] = (
    "modern-bert-combined",
    "modern-bert-aidev-pop",
)

###############################################################################
# Model registry: which (base model, training dataset) combos exist, and whether each
# dataset's model classifies functions or whole files.

_Granularity = Literal["function", "file"]
try:
    # Read live from sci-soft-models when the `ai` extra is installed.
    from sci_soft_models.ai_detection_clf.constants import (  # type: ignore[import-untyped]
        AI_DETECTION_BASE_MODELS as _AI_DETECTION_BASE_MODELS,
    )
    from sci_soft_models.ai_detection_clf.constants import (  # type: ignore[import-untyped]
        DATASET_CONFIGS as _SCI_SOFT_MODELS_DATASET_CONFIGS,
    )

    _AI_DETECTION_DATASET_GRANULARITY: dict[str, _Granularity] = {
        # "script" (aigcodeset) yields one result per item, like "function".
        dataset: cast(
            "_Granularity",
            "function" if config.granularity in ("function", "script") else "file",
        )
        for dataset, config in _SCI_SOFT_MODELS_DATASET_CONFIGS.items()
        if not config.eval_only
    }
except ImportError:
    # A copy for installs without the `ai` extra (e.g. sampling only), so the result
    # columns below can still be built at import time.
    _AI_DETECTION_BASE_MODELS = ["modern-bert", "codebert", "graphcodebert"]
    _AI_DETECTION_DATASET_GRANULARITY = {
        "paigsf": "function",
        "aigcodeset": "function",
        "codemirage": "file",
        "codet-m4": "function",
        "combined": "file",
        "swe-chat": "function",
        "aidev-pop": "function",
    }


def _all_ai_detection_combo_keys() -> dict[str, tuple[str, str]]:
    """Every combo key (`{base_model}-{dataset}`), mapped to (base_model, dataset)."""
    return {
        f"{base_model}-{dataset}": (base_model, dataset)
        for base_model in _AI_DETECTION_BASE_MODELS
        for dataset in _AI_DETECTION_DATASET_GRANULARITY
    }


def ai_detection_combo_granularities(
    combo_keys: str | Iterable[str] | None = None,
) -> dict[str, str]:
    """Granularity ("function" or "file") of each combo key; no models needed."""
    if combo_keys is None:
        combo_keys = DEFAULT_AI_DETECTION_MODEL_COMBOS
    combo_keys = [combo_keys] if isinstance(combo_keys, str) else list(combo_keys)
    registry = _all_ai_detection_combo_keys()
    unknown = [k for k in combo_keys if k not in registry]
    if unknown:
        raise ValueError(
            f"Unknown AI-detection combo key(s): {unknown}. Available: {sorted(registry)}"
        )
    return {k: _AI_DETECTION_DATASET_GRANULARITY[registry[k][1]] for k in combo_keys}


###############################################################################
# Result columns


def _stat_names(unit: str) -> tuple[str, ...]:
    """Per-combo aggregate stats over the sampled functions or files."""
    return (
        f"total_{unit}_count",
        f"ai_{unit}_count",
        f"human_{unit}_count",
        f"ai_{unit}_proportion",
        "ai_confidence_mean",
        "ai_confidence_std",
        "ai_confidence_median",
        "human_confidence_mean",
        "human_confidence_std",
        "human_confidence_median",
    )


def _combo_column_prefix(prefix: str, combo_key: str) -> str:
    """`{prefix}{dataset}_{model}_`, with hyphens made column-safe."""
    base_model, dataset = _all_ai_detection_combo_keys()[combo_key]
    return f"{prefix}{dataset.replace('-', '_')}_{base_model.replace('-', '_')}_"


def _make_ai_detection_results_dataclass() -> type:
    """
    Build `AIDetectionResults`: sample counts plus one field per combo x stat.

    Generated because every combo in the registry gets ten stat columns, for the
    snapshot (`ai_detection_`) and again for new code (`ai_detection_new_`).
    """
    fields: list[tuple[str, type, Any]] = [
        # Sample counts, so consumers can see when a small repo fell short of the budgets.
        ("ai_detection_unique_files_checked", int, field(default=0)),
        ("ai_detection_core_files_available_count", int, field(default=0)),
        ("ai_detection_vendored_files_count", int, field(default=0)),
        ("ai_detection_files_sampled_count", int, field(default=0)),
        ("ai_detection_candidate_files_sampled_count", int, field(default=0)),
        ("ai_detection_functions_pooled_count", int, field(default=0)),
        ("ai_detection_functions_sampled_count", int, field(default=0)),
        ("ai_detection_cache_hits", int, field(default=0)),
        ("ai_detection_cache_misses", int, field(default=0)),
    ]

    def _combo_fields(prefix: str) -> list[tuple[str, type, Any]]:
        return [
            (
                f"{_combo_column_prefix(prefix, combo_key)}{stat}",
                int | float | None,
                field(default=None),
            )
            for combo_key, (_, dataset) in _all_ai_detection_combo_keys().items()
            for stat in _stat_names(_AI_DETECTION_DATASET_GRANULARITY[dataset])
        ]

    fields.extend(_combo_fields("ai_detection_"))
    fields.append(("ai_detection_new_status", str | None, field(default=None)))
    fields.append(("ai_detection_new_base_commit_hash", str | None, field(default=None)))
    for count_name in (
        "added_files_count",
        "modified_files_count",
        "added_lines_count",
        "file_units_pooled_count",
        "whole_file_units_scored_count",
        "snippet_units_scored_count",
        "candidate_files_sampled_count",
        "functions_pooled_count",
        "functions_sampled_count",
    ):
        fields.append((f"ai_detection_new_{count_name}", int | None, field(default=None)))
    fields.append(("ai_detection_new_elapsed_seconds", float | None, field(default=None)))
    fields.extend(_combo_fields("ai_detection_new_"))

    return make_dataclass("AIDetectionResults", fields, bases=(DataClassJsonMixin,))


AIDetectionResults = _make_ai_detection_results_dataclass()


@dataclass
class AIAgentConfigResults(DataClassJsonMixin):
    ai_agent_config_claude_md_exists: bool
    ai_agent_config_cursor_rules_exists: bool
    ai_agent_config_copilot_instructions_exists: bool
    ai_agent_config_aider_exists: bool
    ai_agent_config_cline_rules_exists: bool
    ai_agent_config_windsurf_rules_exists: bool
    ai_agent_config_agents_md_exists: bool
    ai_agent_config_gemini_md_exists: bool
    ai_agent_config_claude_dir_exists: bool
    ai_agent_config_cursor_dir_exists: bool
    ai_agent_config_copilot_path_instructions_exists: bool
    ai_agent_config_windsurf_dir_exists: bool
    ai_agent_config_any_exists: bool
    # ISO datetime of the earliest commit adding the path; None if never added in history
    ai_agent_config_claude_md_first_added_datetime: str | None
    ai_agent_config_cursor_rules_first_added_datetime: str | None
    ai_agent_config_copilot_instructions_first_added_datetime: str | None
    ai_agent_config_aider_first_added_datetime: str | None
    ai_agent_config_cline_rules_first_added_datetime: str | None
    ai_agent_config_windsurf_rules_first_added_datetime: str | None
    ai_agent_config_agents_md_first_added_datetime: str | None
    ai_agent_config_gemini_md_first_added_datetime: str | None
    ai_agent_config_claude_dir_first_added_datetime: str | None
    ai_agent_config_cursor_dir_first_added_datetime: str | None
    ai_agent_config_copilot_path_instructions_first_added_datetime: str | None
    ai_agent_config_windsurf_dir_first_added_datetime: str | None
    ai_agent_config_any_first_added_datetime: str | None


###############################################################################
# Aggregating scores


def aggregate_ai_detection_units(unit: str, scored: list[dict]) -> dict:
    """
    Aggregate one combo's scores over its sampled functions or files.

    `scored` holds `{"label": "ai" | "human", "score": float}` per unit, where `score` is
    the confidence in the predicted label.
    """

    def _stats(scores: list[float]) -> tuple[float | None, float | None, float | None]:
        if not scores:
            return None, None, None
        arr = np.array(scores)
        return float(np.mean(arr)), float(np.std(arr)), float(np.median(arr))

    total = len(scored)
    ai_scores = [s["score"] for s in scored if s["label"] == "ai"]
    human_scores = [s["score"] for s in scored if s["label"] != "ai"]
    ai_mean, ai_std, ai_median = _stats(ai_scores)
    human_mean, human_std, human_median = _stats(human_scores)
    return {
        f"total_{unit}_count": total,
        # Counts and proportion stay null for an empty sample.
        f"ai_{unit}_count": len(ai_scores) if total else None,
        f"human_{unit}_count": len(human_scores) if total else None,
        f"ai_{unit}_proportion": len(ai_scores) / total if total else None,
        "ai_confidence_mean": ai_mean,
        "ai_confidence_std": ai_std,
        "ai_confidence_median": ai_median,
        "human_confidence_mean": human_mean,
        "human_confidence_std": human_std,
        "human_confidence_median": human_median,
    }


def aggregate_ai_detection_fields(prefix: str, combo_scores: dict[str, list[dict]]) -> dict:
    """Per-combo aggregate columns, named `{prefix}{dataset}_{model}_{stat}`."""
    granularities = ai_detection_combo_granularities(combo_scores)
    return {
        f"{_combo_column_prefix(prefix, combo_key)}{stat}": value
        for combo_key, scored in combo_scores.items()
        for stat, value in aggregate_ai_detection_units(
            granularities[combo_key], scored
        ).items()
    }


###############################################################################
# Scoring


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _classify_batch_cached(
    clf: "Pipeline",
    texts: list[str],
    combo_cache: dict[str, dict],
    deadline: Deadline | None,
) -> tuple[list[dict], int, int]:
    """Classify texts, reusing `combo_cache` hits; returns (results, hits, misses)."""
    results: list[dict | None] = [combo_cache.get(_text_hash(text)) for text in texts]
    # Misses sorted by length to cut padding; predictions don't depend on batch makeup.
    misses = sorted(
        (i for i, result in enumerate(results) if result is None),
        key=lambda i: len(texts[i]),
    )

    # Classified in batches so the deadline is checked between them.
    for start in range(0, len(misses), _INFERENCE_BATCH_SIZE):
        if deadline is not None:
            deadline.check()
        batch = misses[start : start + _INFERENCE_BATCH_SIZE]
        outputs = clf([texts[i] for i in batch], batch_size=_INFERENCE_BATCH_SIZE)
        for i, output in zip(batch, outputs, strict=True):
            scored = {"label": output["label"], "score": output["score"]}
            combo_cache[_text_hash(texts[i])] = scored
            results[i] = scored

    return cast("list[dict]", results), len(texts) - len(misses), len(misses)


def _unit_score_row(
    combo_key: str,
    unit: code_sampling.CodeUnit,
    result: dict,
    base_commit_hash: str | None,
    target_commit_hash: str | None,
) -> dict:
    """One per-unit output row for one model."""
    return {
        "model": combo_key,
        "scope": unit.scope,
        "unit_type": unit.unit_type,
        "file_path": unit.file_path,
        "from_notebook": unit.from_notebook,
        "function_name": unit.function_name,
        "unit_hash": unit.unit_hash,
        "line_count": unit.line_count,
        "changed_line_fraction": unit.changed_line_fraction,
        # The classifier reports its confidence in the predicted label; store P(ai).
        "ai_probability": result["score"] if result["label"] == "ai" else 1 - result["score"],
        "label": result["label"],
        "base_commit_hash": base_commit_hash,
        "target_commit_hash": target_commit_hash,
    }


def compute_ai_detection_metrics(  # noqa: C901
    repo_path: str | Path | Repo,
    ai_detection_model_combos: "str | list[str] | None" = None,
    loaded_ai_detection_clf_models: "dict | None" = None,
    hf_token: str | None = None,
    # Exact-text cache, cache[combo_key][sha256(text)] = {"label", "score"}. Pass the same
    # dict across a repo's years to skip re-scoring unchanged functions and files.
    ai_detection_result_cache: dict[str, dict[str, dict]] | None = None,
    ai_detection_sampling_seed: int | None = None,
    ai_detection_function_sample_size: int = 50,
    ai_detection_file_sample_size: int = 20,
    deadline: Deadline | None = None,
    compute_new_code_ai_detection: bool = True,
    ai_detection_new_code_timeout_seconds: float = 60.0,
    # One row per scored unit and model.
    ai_detection_unit_scores: list[dict] | None = None,
    new_code_base_commit: str | None = None,
    new_code_target_commit: str | None = None,
    exclude_vendor_dirs: bool = True,
    converted_tree: code_sampling.ConvertedPythonTree | None = None,
    code_sample_units: list[dict] | None = None,
    code_sample_texts: dict[str, str] | None = None,
) -> DataClassJsonMixin:
    """Draw the code sample (`code_sampling.sample_code`) and score it with the models."""
    if ai_detection_model_combos is None:
        ai_detection_model_combos = list(DEFAULT_AI_DETECTION_MODEL_COMBOS)

    try:
        from sci_soft_models.ai_detection_clf import (  # type: ignore[import-untyped]
            load_ai_detection_clf_models,  # type: ignore[misc]
            resolve_ai_detection_model_combos,
        )
    except ImportError as e:
        raise ImportError(
            f"Missing required dependency for AI detection: {e.name}. "
            "Please install with 'pip install repo-statistics[ai]' to use this feature."
        ) from e

    # An explicit token wins over the environment; HuggingFace Hub reads it from there.
    resolved_token = hf_token or os.environ.get("HF_TOKEN")
    if resolved_token is not None:
        os.environ["HF_TOKEN"] = resolved_token

    combo_granularity = ai_detection_combo_granularities(
        loaded_ai_detection_clf_models
        if loaded_ai_detection_clf_models is not None
        else resolve_ai_detection_model_combos(ai_detection_model_combos)
    )
    cache = ai_detection_result_cache if ai_detection_result_cache is not None else {}
    clf_models = loaded_ai_detection_clf_models
    # Hits and misses count snapshot scoring only.
    snapshot_cache_counts = {"hits": 0, "misses": 0}

    def _score_units(
        scope: str,
        units_by_granularity: code_sampling.UnitsByGranularity,
        score_deadline: Deadline | None,
    ) -> dict[str, list[dict]]:
        nonlocal clf_models
        if clf_models is None:
            log.info("No pre-loaded AI detection models provided; loading now (may be slow).")
            clf_models = load_ai_detection_clf_models(combos=ai_detection_model_combos)
        scores: dict[str, list[dict]] = {}
        for combo_key, clf in clf_models.items():
            units = units_by_granularity[combo_granularity[combo_key]]
            scores[combo_key], hits, misses = _classify_batch_cached(
                clf,
                [unit.text for unit in units],
                cache.setdefault(combo_key, {}),
                score_deadline,
            )
            if scope == "snapshot":
                snapshot_cache_counts["hits"] += hits
                snapshot_cache_counts["misses"] += misses
        return scores

    sample = code_sampling.sample_code(
        repo_path,
        set(combo_granularity.values()),
        seed=ai_detection_sampling_seed,
        function_sample_size=ai_detection_function_sample_size,
        file_sample_size=ai_detection_file_sample_size,
        deadline=deadline,
        compute_new_code=compute_new_code_ai_detection,
        new_code_timeout_seconds=ai_detection_new_code_timeout_seconds,
        new_code_base_commit=new_code_base_commit,
        new_code_target_commit=new_code_target_commit,
        exclude_vendor_dirs=exclude_vendor_dirs,
        converted_tree=converted_tree,
        code_sample_units=code_sample_units,
        code_sample_texts=code_sample_texts,
        score_units=_score_units,
    )
    if not sample.sampled:
        return AIDetectionResults(**sample.fields)

    fields = {
        **sample.fields,
        **aggregate_ai_detection_fields("ai_detection_", sample.snapshot_scores),
        "ai_detection_cache_hits": snapshot_cache_counts["hits"],
        "ai_detection_cache_misses": snapshot_cache_counts["misses"],
    }
    if fields.get("ai_detection_new_status") == "ok":
        fields.update(
            aggregate_ai_detection_fields("ai_detection_new_", sample.new_code_scores)
        )

    if ai_detection_unit_scores is not None:
        for units_by_granularity, scores, base_commit in (
            (sample.snapshot_units, sample.snapshot_scores, None),
            (sample.new_code_units, sample.new_code_scores, new_code_base_commit),
        ):
            for combo_key, scored in scores.items():
                units = units_by_granularity[combo_granularity[combo_key]]
                ai_detection_unit_scores.extend(
                    _unit_score_row(
                        combo_key, unit, result, base_commit, new_code_target_commit
                    )
                    for unit, result in zip(units, scored, strict=True)
                )

    return AIDetectionResults(**fields)


###############################################################################

_AI_AGENT_CONFIG_GLOBS: list[tuple[str, list[str]]] = [
    ("ai_agent_config_claude_md_exists", ["CLAUDE.md", "CLAUDE.MD"]),
    ("ai_agent_config_cursor_rules_exists", [".cursorrules", ".cursor/rules"]),
    ("ai_agent_config_copilot_instructions_exists", [".github/copilot-instructions.md"]),
    ("ai_agent_config_aider_exists", [".aider*", "aider.conf.yml"]),
    ("ai_agent_config_cline_rules_exists", [".clinerules"]),
    ("ai_agent_config_windsurf_rules_exists", [".windsurfrules"]),
    ("ai_agent_config_agents_md_exists", ["AGENTS.md", "AGENTS.MD"]),
    ("ai_agent_config_gemini_md_exists", ["GEMINI.md"]),
    ("ai_agent_config_claude_dir_exists", [".claude"]),
    ("ai_agent_config_cursor_dir_exists", [".cursor"]),
    ("ai_agent_config_copilot_path_instructions_exists", [".github/instructions"]),
    ("ai_agent_config_windsurf_dir_exists", [".windsurf"]),
]


def _first_added_datetime(
    per_file_commit_deltas_df: pl.DataFrame,
    patterns: list[str],
    end_datetime: "datetime | None",
    datetime_col: str,
) -> str | None:
    """Earliest commit adding a path equal to, under, or matching one of `patterns`."""
    deltas = per_file_commit_deltas_df
    if deltas.is_empty():
        return None
    if end_datetime is not None:
        deltas = deltas.filter(pl.col(datetime_col) <= end_datetime)
    # Cheap literal-prefix prefilter so fnmatch only runs on plausible paths.
    prefix_expr = pl.lit(False)
    for pattern in patterns:
        prefix_expr = prefix_expr | pl.col("filename").str.starts_with(pattern.split("*")[0])
    matched = [
        added_at
        for filename, added_at in deltas.filter(prefix_expr)
        .select("filename", datetime_col)
        .iter_rows()
        if any(
            filename == p or filename.startswith(p + "/") or fnmatch(filename, p)
            for p in patterns
        )
    ]
    return min(matched).isoformat() if matched else None


def compute_ai_agent_config_metrics(
    repo_path: str | Path | Repo,
    per_file_commit_deltas_df: pl.DataFrame | None = None,
    end_datetime: "datetime | None" = None,
    datetime_col: str = "authored_datetime",
) -> AIAgentConfigResults:
    if isinstance(repo_path, Repo):
        repo = repo_path
    else:
        repo = Repo(repo_path)

    repo_dir = Path(repo.working_dir)

    field_values: dict[str, Any] = {}
    first_added_datetimes: list[str] = []
    for field_name, patterns in _AI_AGENT_CONFIG_GLOBS:
        found = any(list(repo_dir.glob(pattern)) for pattern in patterns)
        field_values[field_name] = found
        first_added = (
            _first_added_datetime(
                per_file_commit_deltas_df, patterns, end_datetime, datetime_col
            )
            if per_file_commit_deltas_df is not None
            else None
        )
        field_values[field_name.replace("_exists", "_first_added_datetime")] = first_added
        if first_added is not None:
            first_added_datetimes.append(first_added)

    return AIAgentConfigResults(
        **field_values,
        ai_agent_config_any_exists=any(
            value for key, value in field_values.items() if key.endswith("_exists")
        ),
        ai_agent_config_any_first_added_datetime=(
            min(first_added_datetimes) if first_added_datetimes else None
        ),
    )


###############################################################################

_NAME_COLS = ("author_name", "committer_name")
_EMAIL_COLS = ("author_email", "committer_email")


@dataclass
class AICommitAuthorResults(DataClassJsonMixin):
    # Direct author/committer identity
    ai_commit_author_devin_commit_count: int
    ai_commit_author_sweep_commit_count: int
    ai_commit_author_copilot_commit_count: int
    ai_commit_author_codeium_commit_count: int
    ai_commit_author_claude_commit_count: int
    ai_commit_author_cursor_commit_count: int
    ai_commit_author_jules_commit_count: int
    ai_commit_author_gemini_commit_count: int
    ai_commit_author_aider_commit_count: int
    ai_commit_author_amp_commit_count: int
    # Co-authored-by trailer
    ai_commit_coauthored_devin_commit_count: int
    ai_commit_coauthored_sweep_commit_count: int
    ai_commit_coauthored_copilot_commit_count: int
    ai_commit_coauthored_codeium_commit_count: int
    ai_commit_coauthored_claude_commit_count: int
    ai_commit_coauthored_cursor_commit_count: int
    ai_commit_coauthored_jules_commit_count: int
    ai_commit_coauthored_gemini_commit_count: int
    ai_commit_coauthored_aider_commit_count: int
    ai_commit_coauthored_amp_commit_count: int
    # Commit message markers
    ai_commit_marker_claude_code_commit_count: int
    ai_commit_marker_aider_commit_count: int
    # Aggregates (union of all signals)
    ai_commit_total_ai_associated_count: int
    ai_commit_ai_associated_proportion: float | None
    ai_commit_any_detected: bool


_CO_AUTHORED_BY_RE = re.compile(
    r"^co-authored-by:\s*(?P<name>[^<]*?)\s*(?:<(?P<email>[^>]*)>)?\s*$"
)


def _parse_commit_trailer_info(git_log_output: str) -> dict[str, CommitTrailerInfo]:
    trailer_info: dict[str, CommitTrailerInfo] = {}
    chunks = git_log_output.split("\x00")
    for i in range(0, len(chunks) - 2, 3):
        commit_hash = chunks[i].strip()
        message = chunks[i + 2].lower()
        info = CommitTrailerInfo(is_merge=len(chunks[i + 1].split()) > 1)
        trailers = [line for line in message.splitlines() if line.startswith("co-authored-by:")]
        for agent, identities in AGENT_PATTERNS.items():
            if any(s in line for line in trailers for s in identities):
                info.coauthor_agents.add(agent)
        for marker, matches in COMMIT_MARKERS.items():
            if matches(message):
                info.markers.add(marker)
        for line in trailers:
            if any(s in line for identities in AGENT_PATTERNS.values() for s in identities):
                continue
            trailer_match = _CO_AUTHORED_BY_RE.match(line.strip())
            if trailer_match is not None and trailer_match.group("name"):
                info.other_trailers.append(
                    (trailer_match.group("name"), trailer_match.group("email") or None)
                )
        trailer_info[commit_hash] = info
    return trailer_info


def get_commit_trailer_info(repo_path: str | Path | Repo) -> dict[str, CommitTrailerInfo]:
    if isinstance(repo_path, Repo):
        repo = repo_path
    else:
        repo = Repo(repo_path)

    result = subprocess.run(
        ["git", "log", "--format=%H%x00%P%x00%B%x00", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=repo.working_dir,
    )
    if result.returncode != 0:
        return {}
    return _parse_commit_trailer_info(result.stdout)


def compute_ai_commit_author_metrics(
    commits_df: pl.DataFrame,
    trailer_info: dict[str, CommitTrailerInfo],
) -> AICommitAuthorResults:
    # Merge commits are excluded from every count
    valid_hashes: set[str] = set(commits_df["commit_hash"].to_list())
    non_merge_hashes = {
        commit_hash
        for commit_hash in valid_hashes
        if commit_hash not in trailer_info or not trailer_info[commit_hash].is_merge
    }

    # Part A: direct author/committer identity (DataFrame scan)
    author_counts: dict[str, int] = {}
    ai_associated_hashes: set[str] = set()
    for agent, identities in AGENT_PATTERNS.items():
        expr = pl.lit(False)
        for col in (*_NAME_COLS, *_EMAIL_COLS):
            for s in identities:
                expr = expr | pl.col(col).str.to_lowercase().str.contains(s, literal=True)
        matched_hashes = (
            set(commits_df.filter(expr)["commit_hash"].to_list()) & non_merge_hashes
        )
        author_counts[agent] = len(matched_hashes)
        ai_associated_hashes.update(matched_hashes)

    # Part B: Co-authored-by trailer and message markers
    coauthor_counts: dict[str, int] = dict.fromkeys(AGENT_PATTERNS, 0)
    marker_counts: dict[str, int] = dict.fromkeys(COMMIT_MARKERS, 0)
    for commit_hash in non_merge_hashes:
        info = trailer_info.get(commit_hash)
        if info is None:
            continue
        for agent in info.coauthor_agents:
            coauthor_counts[agent] += 1
        for marker in info.markers:
            marker_counts[marker] += 1
        if info.agent_associated:
            ai_associated_hashes.add(commit_hash)

    total_commits = len(non_merge_hashes)
    total_ai = len(ai_associated_hashes)
    proportion = total_ai / total_commits if total_commits > 0 else None

    return AICommitAuthorResults(
        ai_commit_author_devin_commit_count=author_counts["devin"],
        ai_commit_author_sweep_commit_count=author_counts["sweep"],
        ai_commit_author_copilot_commit_count=author_counts["copilot"],
        ai_commit_author_codeium_commit_count=author_counts["codeium"],
        ai_commit_author_claude_commit_count=author_counts["claude"],
        ai_commit_author_cursor_commit_count=author_counts["cursor"],
        ai_commit_author_jules_commit_count=author_counts["jules"],
        ai_commit_author_gemini_commit_count=author_counts["gemini"],
        ai_commit_author_aider_commit_count=author_counts["aider"],
        ai_commit_author_amp_commit_count=author_counts["amp"],
        ai_commit_coauthored_devin_commit_count=coauthor_counts["devin"],
        ai_commit_coauthored_sweep_commit_count=coauthor_counts["sweep"],
        ai_commit_coauthored_copilot_commit_count=coauthor_counts["copilot"],
        ai_commit_coauthored_codeium_commit_count=coauthor_counts["codeium"],
        ai_commit_coauthored_claude_commit_count=coauthor_counts["claude"],
        ai_commit_coauthored_cursor_commit_count=coauthor_counts["cursor"],
        ai_commit_coauthored_jules_commit_count=coauthor_counts["jules"],
        ai_commit_coauthored_gemini_commit_count=coauthor_counts["gemini"],
        ai_commit_coauthored_aider_commit_count=coauthor_counts["aider"],
        ai_commit_coauthored_amp_commit_count=coauthor_counts["amp"],
        ai_commit_marker_claude_code_commit_count=marker_counts["claude_code"],
        ai_commit_marker_aider_commit_count=marker_counts["aider"],
        ai_commit_total_ai_associated_count=total_ai,
        ai_commit_ai_associated_proportion=proportion,
        ai_commit_any_detected=total_ai > 0,
    )
