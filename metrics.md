# Scientific Software Sustainability Metrics

## Metric Family Summary

Many metrics are scoped by **file type** (`{filetype}` = `total`, `programming`, `markup`, `prose`, `data`, `unknown`) and/or by **period span** (`{period}` = e.g., `1_week`, `4_weeks`).

**Contribution types.** Every commit is typed by its author identity as `agent` (an identity matching an AI agent pattern, see section 14), `bot` (name matches `bot_name_indicators`, default `[bot]`, `copybara-service` and `pyup-bot`, or email matches `bot_email_indicators`, default `[bot]`, `action@github.com`, `badger@gitter.im`, `@quantifiedcode.com`, `@waffle.io`, `@pyup.io` and `copybara-worker@google.com`), or `human` (everything else), checked in that order because several agents carry `[bot]`. The committer is ignored, so a person merging on github.com stays `human` and Copybara-style export identities count as one human. Nothing is dropped: code-centric metrics use **overall** work, volume metrics also get per-type sets, and people-centric metrics use **humans only**.

| Column naming | Meaning |
|---|---|
| unprefixed (`total_commit_count`, `1_week_total_churn_lines`, ...) | Overall: commits of every type |
| `human_`, `bot_`, `agent_` prefix | The subset of commits in that set (section 6) |
| `human_agent_coauthored_` prefix | Commits in both the human and agent sets (section 6) |
| `human_` prefix on people-centric metrics (`human_total_contributor_count`, `{period}_human_stable_contributors_count`, ...) | Computed over humans only, after identity de-duplication |

**Co-authored commits are credited to both parties, in full.** A human-authored commit with an agent `Co-authored-by:` trailer or message marker is in the human and agent sets. An agent-authored commit with a human `Co-authored-by:` trailer also credits that human in every people-centric metric, under the trailer's name and email. Each commit counts once in overall, with all of its lines. Human-to-human trailers are not credited.

**Identity de-duplication** (`deduplicate_contributor_identities=True`, default; `False` turns off every rule below) merges the identities of one human over the full history before the date window: `git log` applies `.mailmap` (`%aN`/`%aE`), then a shared non-generic email, then a GitHub noreply login (`123+login@users.noreply.github.com` and `login@users.noreply.github.com`; logins that share the numeric id `123` are one renamed account; a name equal to a login of 3+ characters), then the name-based rules (`fuzzy_identity_threshold=90`, `None` turns all of them off), which run on letter-only keys: equal keys; a lone first name and the one full name that starts with it, unless its own handles spell a different surname; a key that is a prefix of 8+ letters, or a handle that is an initial plus surname (`cgoldberg`); an email local part equal to the other side's GitHub login; an email domain equal to the other side's login; a login that is a first name plus 1-3 initials ending in the surname's initial; and rapidfuzz names at or above the threshold that also have a handle backing one of them. Different GitHub logins never merge on name rules, and placeholder keys (`unknown`, `root`, ...) and keys under 4 letters never merge on name alone. Bot and agent identities are never merged.

**Vendored code** (`exclude_vendor_dirs=True`, default) is skipped by every check that reads file contents: SLOC and the Python docstring/notebook counts (section 6), complexity (12), static analysis (13), code sampling and AI detection (16, 17), SAST and the ML pass (20). A file is vendored when any parent directory is one of `vendor`, `vendored`, `_vendor`, `third_party`, `thirdparty`, `third-party`, `3rdparty`, `external`, `extern`, `site-packages`, `venv`, `.venv` or `node_modules` (case-insensitive; `vendor.VENDOR_DIR_NAMES`). Commit-history metrics (commit counts, lines changed, churn, contributors, timeseries), documentation checks and agent-config checks are not filtered. Import rows (18) flag vendored files with `in_vendor_dir` instead of dropping them, and the gitleaks secret scans (20) and git-pkgs dependency lists (19) cover the whole tree.

| Metric Family | Representative Metrics | Description |
|--------------|---------|-------------|
| [Development Activity Pattern Metrics](#1-development-activity-pattern-metrics) | `{period}_{filetype}_changed_binary_entropy`, `{period}_{filetype}_changed_binary_variation`, `{period}_{filetype}_changed_binary_frac`, `{period}_{filetype}_changed_binary_gini`, `{period}_{filetype}_lines_changed_count_entropy`, `{period}_{filetype}_lines_changed_count_variation`, `{period}_{filetype}_lines_changed_count_gini` | Metrics measuring regularity and consistency of development effort over time, calculated per period span and file type to identify sustained engagement patterns versus bursty development |
| [Development Episode Characteristics](#2-development-episode-characteristics) | `{period}_{filetype}_did_change_median_span`, `{period}_{filetype}_did_change_mean_span`, `{period}_{filetype}_did_change_std_span`, `{period}_{filetype}_did_not_change_median_span`, `{period}_{filetype}_did_not_change_mean_span`, `{period}_{filetype}_did_not_change_std_span` | Metrics describing the temporal structure of active and inactive development periods, characterizing sustained work episodes and dormancy gaps |
| [Contributor Engagement Patterns](#3-contributor-engagement-patterns) | `{period}_human_stable_contributors_count`, `{period}_human_transient_contributors_count`, `{period}_human_median_contribution_span_days`, `{period}_human_mean_contribution_span_days`, `{period}_human_normalized_median_contribution_span`, `{period}_human_normalized_mean_contribution_span` | Metrics characterizing contributor stability and engagement duration, distinguishing between sustained community members and episodic contributors |
| [Contributor Distribution Metrics](#4-contributor-distribution-metrics) | `human_{filetype}_contributor_count`, `human_{filetype}_contributor_absence_factor`, `human_{filetype}_contributors_per_file_entropy`, `human_{filetype}_contributors_per_file_gini`, `human_{filetype}_files_per_contributor_entropy`, `human_{filetype}_files_per_contributor_gini`, `human_{filetype}_simple_threshold_specialist_count`, `human_{filetype}_simple_threshold_generalist_count`, `human_diff_contributor_count`, `human_same_contributor_count` | Metrics examining how development effort and knowledge are distributed among contributors, including bus factor analysis and specialist/generalist patterns |
| [Repository Timeline Metrics](#5-repository-timeline-metrics) | `{filetype}_initial_change_datetime`, `{filetype}_most_recent_change_datetime`, `{filetype}_most_recent_substantial_change_datetime`, `{filetype}_change_duration_days`, `{filetype}_change_duration_to_most_recent_substantial_days`, `{filetype}_change_duration_from_substantial_to_most_recent_days` | Basic temporal metadata for development history analysis, tracking project age, activity status, and lifetime of meaningful development |
| [Development Activity Volume](#6-development-activity-volume) | `{filetype}_commit_count`, `{filetype}_lines_changed`, `{human|bot|agent|human_agent_coauthored}_{filetype}_commit_count`, `{human|bot|agent|human_agent_coauthored}_{filetype}_lines_changed`, `bot_changes_count`, `{filetype}_lines_of_code`, `{filetype}_lines_of_comments`, `{filetype}_code_to_comment_ratio` | Metrics quantifying overall development activity and effort, splitting commits and lines changed into overall, human, bot and agent sets and measuring codebase size |
| [Community Engagement Metrics](#7-community-engagement-metrics) | `stargazers_count`, `forks_count`, `watchers_count`, `open_issues_count`, `primary_programming_language` | Metrics reflecting community interest and participation through GitHub features, indicating broader impact and active engagement |
| [Release Management Metrics](#8-release-management-metrics) | `semver_tags_count`, `non_semver_tags_count`, `total_tags_count` | Metrics related to versioning and release practices, measuring adoption of formal release management conventions |
| [Repository Classification Metadata](#9-repository-classification-metadata) | `project_type_heuristic_classification` | Descriptive metadata for filtering and comparative analysis, characterizing project type |
| [Documentation and Best Practices](#10-documentation-and-best-practices) | `documentation_checks_passed_count`, `license_file_exists`, `readme_file_exists`, `readme_references_license`, `changelog_file_exists`, `contributing_file_exists`, `code_of_conduct_file_exists`, `code_of_conduct_file_contains_email`, `security_file_exists`, `support_file_exists`, `test_directory_exists`, `integrates_with_ci`, `github_issue_template_exists`, `github_pull_request_template_exists`, `binaries_not_present` | Binary indicators of documentation files and development practices supporting sustainability, including core documentation, community guidelines, and development infrastructure |
| [Code Churn Metrics](#11-code-churn-metrics) | `{period}_{filetype}_churn_lines`, `{period}_{filetype}_churn_normalized` | Metrics quantifying code volatility by measuring files with multiple changes within a period, computed per period span and file type |
| [Code Complexity Metrics](#12-code-complexity-metrics) | `complexity_mean`, `complexity_median`, `complexity_max`, `complexity_sum`, `complexity_file_count` | Cyclomatic complexity of Python source files at the analysis end datetime |
| [Static Analysis Metrics](#13-static-analysis-metrics) | `halstead_volume_mean`, `halstead_difficulty_mean`, `halstead_effort_mean`, `halstead_timerequired_mean`, `halstead_bugprop_mean`, `maintainability_index_mean`, `operators_sum_mean`, `operands_sum_mean`, `static_analysis_file_count` | Halstead software science metrics and maintainability index computed across Python source files at the analysis end datetime |
| [AI Commit Author Metrics](#14-ai-commit-author-metrics) | `ai_commit_author_{agent}_commit_count`, `ai_commit_coauthored_{agent}_commit_count`, `ai_commit_total_ai_associated_count`, `ai_commit_ai_associated_proportion`, `ai_commit_any_detected` | Metrics detecting AI agent involvement in commits via author identity, co-authored-by trailers and commit message markers, across agents: devin, sweep, copilot, codeium, claude, cursor, jules, gemini, aider, amp |
| [AI Agent Configuration Metrics](#15-ai-agent-configuration-metrics) | `ai_agent_config_claude_md_exists`, `ai_agent_config_cursor_rules_exists`, `ai_agent_config_copilot_instructions_exists`, `ai_agent_config_aider_exists`, `ai_agent_config_cline_rules_exists`, `ai_agent_config_windsurf_rules_exists`, `ai_agent_config_agents_md_exists`, `ai_agent_config_any_exists` | Binary indicators of AI coding agent configuration files present in the repository at the analysis end datetime |
| [AI Code Detection Metrics](#16-ai-code-detection-metrics) | `ai_detection_unique_files_checked`, `ai_detection_{dataset}_{model}_ai_function_proportion`, `ai_detection_{dataset}_{model}_ai_confidence_mean`, `ai_detection_new_status` | AI authorship classification scores over a fixed-budget random sample of functions and files, for the snapshot and for code added since the previous year-end |
| [Code Sample](#17-code-sample) | per-unit rows: `scope`, `unit_type`, `file_path`, `unit_hash`, `line_count` | The functions and files drawn for AI detection, written as side outputs with or without the models |
| [Imports](#18-imports) | `imports_files_scanned`, `imports_files_failed`, `imports_files_cached`, `imports_timed_out` | Python imports per file, categorized as stdlib, first-party or third-party |
| [Dependencies and Dependency Versions](#19-dependencies-and-dependency-versions) | `sec_dep_list_status`, `sec_dep_declared_count`, `sec_dep_version_source_{source}_count`, `sec_vuln_{rule}_{flag}_count`, `sec_mal_{rule}_{flag}_count` | Declared dependencies, inferred installed versions and known vulnerable or malicious versions |
| [Security Scans](#20-security-scans) | `sec_secret_snapshot_count`, `sec_secret_hist_cumulative_count`, `sec_sast_finding_count`, `sec_ml_torch_load_no_weights_only_count` | Leaked secrets (gitleaks), insecure code patterns (ruff `S`) and unsafe model loading |

---

## 1. Development Activity Pattern Metrics

Metrics measuring regularity and consistency of development effort over time. They use overall work (commits of every type, including bot and agent commits). All metrics are computed per period span (e.g., `1_week`, `4_weeks`) and per file type (`total`, `programming`, `markup`, `prose`, `data`, `unknown`), producing keys like `1_week_total_changed_binary_entropy`.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `{period}_{filetype}_changed_binary_entropy` | Entropy of commit presence (binary) across time periods | Regular patterns indicate sustained engagement; bursty patterns may align with academic calendars | Higher = more predictable | CHAOSS Burstiness; EPJ Data Science; [17], [18], [19], [20] |
| `{period}_{filetype}_changed_binary_variation` | Coefficient of variation (σ/μ) of commit presence | Lower variation suggests consistent development effort | Lower = more consistent | Similar to CHAOSS Burstiness; [17], [18], [19] |
| `{period}_{filetype}_changed_binary_frac` | Fraction of time periods containing ≥1 commit | Indicates sustained development throughout project lifecycle | Higher = more active periods | Adapted from MSR 2024 "consistency" |
| `{period}_{filetype}_changed_binary_gini` | Gini coefficient of commit presence across time periods | Inequality of development activity distribution (0=equal, 1=max inequality) | Lower = more equal | [51], [52] |
| `{period}_{filetype}_lines_changed_count_entropy` | Entropy of lines changed per time period | Regular code changes suggest ongoing maintenance | Higher = more regular intensity | Extension of commit entropy; [17], [18] |
| `{period}_{filetype}_lines_changed_count_variation` | Coefficient of variation of lines changed | Predictable development intensity patterns | Lower = more consistent | Extension of commit variation |
| `{period}_{filetype}_lines_changed_count_gini` | Gini coefficient of lines changed across time periods | Inequality of development intensity distribution | Lower = more equal | [51], [52] |

## 2. Development Episode Characteristics

Metrics describing the temporal structure of active and inactive development periods. They use overall work (commits of every type). All metrics are computed per period span and per file type, producing keys like `1_week_total_did_change_median_span`.

| Metric | Description | Sustainability Relationship | Directionality |
|--------|-------------|---------------------------|----------------|
| `{period}_{filetype}_did_change_median_span` | Median consecutive time periods with commits | Longer spans indicate sustained development episodes | Higher = longer work periods |
| `{period}_{filetype}_did_change_mean_span` | Mean consecutive time periods with commits | Typical sustained development duration | Higher = longer work periods |
| `{period}_{filetype}_did_change_std_span` | Standard deviation of commit span lengths | Variability in sustained development patterns | Context-dependent |
| `{period}_{filetype}_did_not_change_median_span` | Median consecutive time periods without commits | Shorter gaps indicate continuous engagement | Lower = shorter gaps |
| `{period}_{filetype}_did_not_change_mean_span` | Mean consecutive time periods without commits | Typical dormancy between development activities | Lower = shorter gaps |
| `{period}_{filetype}_did_not_change_std_span` | Standard deviation of no-commit span lengths | Variability in dormancy patterns | Context-dependent |

## 3. Contributor Engagement Patterns

Metrics characterizing contributor stability and engagement duration. They count humans only, after identity de-duplication, and carry a `human_` prefix after the period. All metrics are computed per period span (e.g., `1_week`, `4_weeks`), producing keys like `1_week_human_stable_contributors_count`. The period span defines the threshold for classifying a contributor as stable vs. transient.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `{period}_human_stable_contributors_count` | Contributors whose activity spans ≥1 period span | Sustained community engagement and knowledge retention | Higher = more retention | CHAOSS Occasional Contributors (inverse); [1], [2], [3], [4] |
| `{period}_human_transient_contributors_count` | Contributors whose activity spans <1 period span | May indicate good onboarding or poor retention depending on stable contributor presence | Context-dependent | CHAOSS Occasional Contributors; [1], [2], [3] |
| `{period}_human_median_contribution_span_days` | Median individual contributor engagement duration in days | Better contributor retention | Higher = longer engagement | [5], [6], [7] |
| `{period}_human_mean_contribution_span_days` | Mean individual contributor engagement duration in days | Typical contributor involvement | Higher = longer engagement | [5], [6], [7] |
| `{period}_human_normalized_median_contribution_span` | Median contribution span / total analysis window duration | Accounts for project age in assessing engagement | Higher = longer relative engagement | [5], [6] |
| `{period}_human_normalized_mean_contribution_span` | Mean contribution span / total analysis window duration | Project-adjusted engagement duration | Higher = longer relative engagement | [5], [6] |

## 4. Contributor Distribution Metrics

Metrics examining how development effort and knowledge are distributed among contributors. They count humans only, after identity de-duplication, so every key carries a `human_` prefix (`human_total_contributor_count`). Lines credited to a human through a `Co-authored-by:` trailer on an agent commit count toward that human (bus factor, files per contributor). Most metrics are scoped per file type (`total`, `programming`, `markup`, `prose`, `data`, `unknown`). Generalist/specialist counts are computed at three thresholds: `simple` (fixed 3-file cutoff), `median`, and `twenty_fifth_percentile`.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `human_{filetype}_contributor_count` | Total distinct contributors touching this file type | Broader engagement reduces bus factor | Higher = more contributors | [4] and numerous MSR studies |
| `human_{filetype}_contributor_absence_factor` | Contributors needed for 50% of changes to this file type (bus factor) | Concentration risk | Higher = less risk | [8], [9], [10], [11] |
| `human_{filetype}_contributors_per_file_entropy` | Entropy of contributor count distribution across files | Balance between deep expertise and knowledge coverage | Higher = more even distribution | [12], [13], [14] |
| `human_{filetype}_contributors_per_file_gini` | Gini coefficient of contributor count distribution across files | Inequality in how contributors are spread across files | Lower = more equal | [51], [52], [53] |
| `human_{filetype}_files_per_contributor_entropy` | Entropy of file count distribution across contributors | Generalism vs. specialism balance | Higher = more even distribution | [12], [13], [14] |
| `human_{filetype}_files_per_contributor_gini` | Gini coefficient of file count distribution across contributors | Inequality in how much of the codebase each contributor touches | Lower = more equal | [51], [52] |
| `human_{filetype}_simple_threshold_specialist_count` | Contributors touching ≤3 files of this type | Deep expertise in specific areas | Context-dependent | [12], [13], [14] |
| `human_{filetype}_simple_threshold_generalist_count` | Contributors touching >3 files of this type | Broader coverage reduces specialization risks | Higher = more coverage | [12], [13] |
| `human_{filetype}_median_threshold_specialist_count` | Contributors below median files-touched threshold | Relative specialist count | Context-dependent | [12], [13], [14] |
| `human_{filetype}_median_threshold_generalist_count` | Contributors above median files-touched threshold | Relative generalist count | Context-dependent | [12], [13] |
| `human_{filetype}_twenty_fifth_percentile_threshold_specialist_count` | Contributors below 25th percentile files-touched threshold | Narrow specialist count | Context-dependent | [12], [13], [14] |
| `human_{filetype}_twenty_fifth_percentile_threshold_generalist_count` | Contributors above 25th percentile files-touched threshold | Broad generalist count | Context-dependent | [12], [13] |
| `human_diff_contributor_count` | Human contributors in the first 20% of commits that changed at least one line (oldest first) but not the last 20% | Turnover may indicate challenges or natural evolution | Context-dependent | [15], [16], [17], [18] |
| `human_same_contributor_count` | Human contributors present in both the first and last 20% of commits that changed at least one line | Sustained engagement and knowledge retention | Higher = more continuity | [15], [16] |

## 5. Repository Timeline Metrics

Basic temporal metadata for development history analysis. They use overall work (commits of every type). All metrics are scoped per file type (`total`, `programming`, `markup`, `prose`, `data`, `unknown`), producing keys like `total_initial_change_datetime`.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `{filetype}_initial_change_datetime` | First commit timestamp for this file type | Project age calculation; temporal studies | Metadata | [19], [20], [21] |
| `{filetype}_most_recent_change_datetime` | Latest commit timestamp for this file type | Activity status determination | Metadata | [19], [20], [21] |
| `{filetype}_most_recent_substantial_change_datetime` | Latest commit >10th percentile lines changed for this file type | Recent substantial development (excludes trivial changes) | Context-dependent | [22], [23] |
| `{filetype}_change_duration_days` | Days from first to latest commit for this file type | Sustained development over time | Higher = longer active | [19], [20], [21] |
| `{filetype}_change_duration_to_most_recent_substantial_days` | Days from first to latest substantial commit for this file type | Sustained meaningful development | Higher = longer active | [22], [23] |
| `{filetype}_change_duration_from_substantial_to_most_recent_days` | Days from last substantial commit to last commit | Gap between meaningful work and minor activity | Lower = more recent meaningful work | [22], [23] |

## 6. Development Activity Volume

Metrics quantifying overall development activity and effort. Commit counts and lines changed are scoped per file type and come in five sets; SLOC metrics include per-file-type breakdowns.

Sets, as a column prefix: none = overall (every commit once), `human_`, `bot_`, `agent_`, and `human_agent_coauthored_` (commits in both the human and agent sets). A commit with a human and an agent party counts in full, with all of its lines, in both the human and agent sets. Therefore `human_ + bot_ + agent_ - human_agent_coauthored_ = overall` holds for both commit counts and lines changed. Agent counts are lower bounds, because matching is identity-only.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `{filetype}_commit_count` | Overall commits touching at least one file of this type (all commit types) | Activity indicator; quality matters more than quantity | Context-dependent | [24], [26] |
| `{filetype}_lines_changed` | Overall lines changed (additions + deletions) in files of this type, over commits that touch that type | Volume of change | Context-dependent | [24], [26] |
| `{set}_{filetype}_commit_count` | Commits in the `human_`, `bot_`, `agent_` or `human_agent_coauthored_` set that touch at least one file of this type | Who did the work, and how much of it is shared between people and agents | Context-dependent | [25], [26] |
| `{set}_{filetype}_lines_changed` | Lines changed by the commits in that set | Share of change volume by contribution type | Context-dependent | [25], [26] |
| `bot_changes_count` | Commits typed as bot, whatever their size (legacy column; commits are no longer dropped, and `bot_total_commit_count` counts only those that change files) | Proportion of automated development effort | Context-dependent | [25], [26] |
| `{filetype}_lines_of_code` | Source lines of code for this file type at analysis end datetime | Size indicator for sustainability needs | Context-dependent | [27], [28] |
| `{filetype}_lines_of_comments` | Comment lines for this file type at analysis end datetime | Maintainability and documentation | Higher = more documented | [27], [28] |
| `{filetype}_code_to_comment_ratio` | Code lines / comment lines for this file type | Code documentation density | Higher = more comments per line of code | [27], [28] |
| `meta_end_commit_hash` | SHA of the commit the point-in-time metrics were measured at (latest commit of any type in the window) | Lets audits and per-unit outputs key on the exact snapshot | Metadata | |
| `meta_deduplicate_contributor_identities` | Echo of the `deduplicate_contributor_identities` setting | Provenance of the contributor counts | Metadata | |
| `meta_fuzzy_identity_threshold` | Echo of the `fuzzy_identity_threshold` setting (null = name-based rules off) | Provenance of the contributor counts | Metadata | |
| `meta_fuzzy_identity_merge_count` | Number of identity merges made by the name-based rules (0 when de-duplication is off) | Audit of the least certain merge step | Metadata | |
| `python_lines_of_docstrings` | Lines spanned by module, class and function docstrings across all `*.py` files (via `ast`); files that fail to parse are skipped | Separates docstring documentation from `#` comments, which `{filetype}_lines_of_comments` lumps together | Higher = more documented | |
| `python_lines_of_comments` | Full-line `#` comment lines across all `*.py` files (via `tokenize`); a line with code and a trailing comment counts as code | Inline commentary density | Higher = more documented | |
| `notebook_file_count` | `*.ipynb` files in the repository, excluding `.ipynb_checkpoints/` | Sizes notebook-based projects, for which pygount reports no SLOC | Metadata | |
| `notebook_lines_of_code` | Non-blank lines of code-cell source across notebooks (nbformat 4; unparsable or v3 files count as notebooks with 0 lines) | Notebook-aware size | Context-dependent | |

The SLOC and the `python_*`/`notebook_*` counts skip vendored directories when `exclude_vendor_dirs` is on (default). The four `python_*` and `notebook_*` metrics are best-effort: they are all null (never partial) if the analysis is close to its deadline or on any failure, and they are only computed when `compute_sloc_metrics` is on.

## 7. Community Engagement Metrics

Metrics reflecting community interest and participation through GitHub features. These are live API values at time of analysis, not scoped to the analysis datetime window.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `stargazers_count` | GitHub stars | Community interest and broader impact | Higher = more interest | [29], [30], [31] |
| `forks_count` | Repository forks | Community engagement and distributed development potential | Higher = more engagement | [32], [33] |
| `watchers_count` | Active watchers | Community monitoring project | Higher = more active interest | [34], [35] |
| `open_issues_count` | Current open issues | Active engagement or maintenance challenges | Context-dependent | [36] |
| `primary_programming_language` | Primary programming language as reported by GitHub | Affects community size, tooling, long-term support | Metadata | |

## 8. Release Management Metrics

Metrics related to versioning and release practices. Measured at the analysis end datetime.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `semver_tags_count` | Semantic version tags (e.g., v1.2.3) | Formal release management practices | Higher = better management | [37], [38], [39] |
| `non_semver_tags_count` | Non-semantic version tags (e.g., CalVer) | Alternative versioning schemes | Context-dependent | [38] |
| `total_tags_count` | All version tags | Some versioning better than none | Higher = better control | [37], [38], [39] |

## 9. Repository Classification Metadata

Heuristic classification of project type based on human contributor count (`human_total_contributor_count`) and star count (adapted from Eghbal's "Working in Public").

| Metric | Description | Sustainability Relationship | Directionality |
|--------|-------------|---------------------------|----------------|
| `project_type_heuristic_classification` | Project type (federation, club, stadium, toy) | Different types have different sustainability patterns | Type-specific |

## 10. Documentation and Best Practices

Binary indicators of documentation files and development practices supporting sustainability. Measured at the analysis end datetime via git checkout.

### Core Documentation

| Metric | Description | Importance | Related Work |
|--------|-------------|------------|--------------|
| `documentation_checks_passed_count` | Total number of documentation checks that passed | Overall documentation completeness score | |
| `license_file_exists` | LICENSE file present | Legal clarity for reuse | [43] |
| `readme_file_exists` | README file present | Basic project understanding | [44], [45], [46] |
| `readme_references_license` | README mentions license | Improves legal clarity | [44], [45] |
| `changelog_file_exists` | CHANGELOG present | Tracks changes and updates | |

### Community Guidelines

| Metric | Description | Importance | Related Work |
|--------|-------------|------------|--------------|
| `contributing_file_exists` | CONTRIBUTING guidelines present | Facilitates participation | [47], [48] |
| `code_of_conduct_file_exists` | Code of conduct present | Promotes inclusive environment | [47], [48] |
| `code_of_conduct_file_contains_email` | Code of conduct includes contact email | Reporting mechanism | |
| `security_file_exists` | SECURITY policy present | Responsible security handling | [49] |
| `support_file_exists` | SUPPORT info present | Reduces maintainer burden | [47], [48] |

### Development Infrastructure

| Metric | Description | Importance | Related Work |
|--------|-------------|------------|--------------|
| `test_directory_exists` | Test directory present | Testing infrastructure | [50] |
| `integrates_with_ci` | CI integration detected | Automated testing/deployment | [50] |
| `github_issue_template_exists` | Issue templates present | Improves issue quality | |
| `github_pull_request_template_exists` | PR templates present | Facilitates code review | |
| `binaries_not_present` | No binaries in repo | Version control best practices | |

## 11. Code Churn Metrics

Metrics quantifying code volatility by measuring files that are modified more than once within a single period (i.e., files that "churn"). Changes of every commit type count. Computed per period span and per file type, producing keys like `1_week_total_churn_lines`.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `{period}_{filetype}_churn_lines` | Total lines changed in churning files (modified >1× per period) | High churn may indicate instability or active refactoring | Context-dependent | [24], [60], [61], [62] |
| `{period}_{filetype}_churn_normalized` | Churn lines as fraction of total lines changed | Normalized volatility indicator | Lower = more stable | [24], [60], [61], [62] |

## 12. Code Complexity Metrics

Cyclomatic complexity of Python source files, measured at the analysis end datetime with thoughtbot's `complexity` CLI (0.3.0; installed from its x86_64 release when `install_complexity_if_missing` is on). Vendored directories are skipped when `exclude_vendor_dirs` is on (default).

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `complexity_mean` | Mean cyclomatic complexity across all functions | Average maintainability burden | Lower = simpler | [28] |
| `complexity_median` | Median cyclomatic complexity across all functions | Typical complexity per function | Lower = simpler | [28] |
| `complexity_max` | Maximum cyclomatic complexity across all functions | Worst-case complexity hotspot | Lower = simpler | [28] |
| `complexity_sum` | Sum of cyclomatic complexity across all functions | Total complexity burden of the codebase | Lower = simpler | [28] |
| `complexity_file_count` | Number of Python files analyzed for complexity | Coverage of complexity analysis | Metadata | |

## 13. Static Analysis Metrics

Halstead software science metrics and maintainability index, computed across Python source files at the analysis end datetime (vendored directories skipped when `exclude_vendor_dirs` is on, default). All aggregate statistics (`mean`, `median`, `std`, `sum`) are computed over per-file values.

| Metric | Description | Sustainability Relationship | Directionality | Related Work |
|--------|-------------|---------------------------|----------------|--------------|
| `halstead_volume_{mean\|median\|std\|sum}` | Halstead volume (bits to implement the program) | Implementation size and complexity | Lower = simpler | [28] |
| `halstead_difficulty_{mean\|median\|std\|sum}` | Halstead difficulty (effort to understand/write) | Developer comprehension burden | Lower = easier | [28] |
| `halstead_effort_{mean\|median\|std\|sum}` | Halstead effort (volume × difficulty) | Total mental effort to implement | Lower = easier | [28] |
| `halstead_timerequired_{mean\|median\|std\|sum}` | Estimated time to implement (seconds) | Proxy for implementation complexity | Lower = faster | [28] |
| `halstead_bugprop_{mean\|median\|std\|sum}` | Estimated bug proportion (delivered bugs per KLOC) | Predicted defect density | Lower = fewer bugs | [28] |
| `operators_sum_{mean\|median\|std\|sum}` | Total operator tokens per file | Syntactic complexity | Context-dependent | [28] |
| `operators_uniq_{mean\|median\|std\|sum}` | Unique operator tokens per file | Operator vocabulary richness | Context-dependent | [28] |
| `operands_sum_{mean\|median\|std\|sum}` | Total operand tokens per file | Data usage complexity | Context-dependent | [28] |
| `operands_uniq_{mean\|median\|std\|sum}` | Unique operand tokens per file | Operand vocabulary richness | Context-dependent | [28] |
| `maintainability_index_{mean\|median\|std\|sum}` | Maintainability index (0–100 scale) | Overall code maintainability | Higher = more maintainable | [28] |
| `static_analysis_file_count` | Number of Python files analyzed | Coverage of static analysis | Metadata | |

## 14. AI Commit Author Metrics

Metrics detecting AI agent involvement in commits, via direct author/committer identity matching, `Co-authored-by:` trailer scanning, and commit message markers. Covers agents: `devin`, `sweep`, `copilot`, `codeium`, `claude`, `cursor`, `jules`, `gemini`, `aider`, `amp`.

**Identity-only matching.** Each agent is matched by a small set of exact identity substrings (lowercased, literal) checked against the author/committer name and email fields and against each `Co-authored-by:` line: `devin-ai-integration[bot]` (devin), `sweep-ai[bot]` (sweep), `copilot-swe-agent[bot]` (copilot), `claude[bot]` and `noreply@anthropic.com` (claude), `cursor[bot]` and `cursoragent@cursor.com` (cursor), `google-labs-jules[bot]` (jules), `gemini-cli[bot]` (gemini), `(aider)` and `aider@aider.chat` (aider), `amp@ampcode.com` (amp), plus the placeholder identity `bot@example.com`, which is typed `agent` and counts toward the AI-associated total but has no per-agent column. Bare name tokens such as `devin` or `claude` are deliberately not matched, since they hit real people. `codeium` has no known commit identity, so its counts are always 0. Because the matching is identity-only, these counts are lower bounds on AI involvement. Merge commits are excluded from every count in this section.

| Metric | Description | Sustainability Relationship | Directionality |
|--------|-------------|---------------------------|----------------|
| `ai_commit_author_{agent}_commit_count` | Commits where the author/committer identity matches an AI agent identity | Proportion of AI-authored code | Metadata |
| `ai_commit_coauthored_{agent}_commit_count` | Commits with at least one `Co-authored-by:` trailer matching an AI agent identity (a commit counts once per agent, however many trailers match) | AI-assisted (human-initiated) commits | Metadata |
| `ai_commit_marker_claude_code_commit_count` | Commits whose full message (subject and body) contains `Generated with [Claude Code]`, Claude Code's own commit/PR footer | AI-assisted commits that carry no matching identity | Metadata |
| `ai_commit_marker_aider_commit_count` | Commits whose message starts with `aider: `, the prefix aider adds when it authors a commit | AI-assisted commits that carry no matching identity | Metadata |
| `ai_commit_total_ai_associated_count` | Distinct non-merge commits associated with any AI agent (authored, co-authored or marked) | Overall AI involvement in development | Metadata |
| `ai_commit_ai_associated_proportion` | AI-associated commits / overall non-merge commits (bot commits count in the denominator; merge commits count in neither numerator nor denominator) | Fraction of commits with AI involvement | Metadata |
| `ai_commit_any_detected` | Whether any non-merge AI-associated commit was found | Boolean indicator of AI tool usage | Metadata |

## 15. AI Agent Configuration Metrics

Binary indicators of AI coding agent configuration files present in the repository at the analysis end datetime, plus the date each was first added. Existence is checked at the root of the end-datetime checkout.

| Metric | Description |
|--------|-------------|
| `ai_agent_config_claude_md_exists` | `CLAUDE.md` (Claude Code) configuration file present |
| `ai_agent_config_cursor_rules_exists` | `.cursorrules` or `.cursor/rules` (Cursor) present |
| `ai_agent_config_copilot_instructions_exists` | `.github/copilot-instructions.md` (GitHub Copilot) present |
| `ai_agent_config_aider_exists` | `.aider*` or `aider.conf.yml` (Aider) configuration file present |
| `ai_agent_config_cline_rules_exists` | `.clinerules` (Cline) configuration file present |
| `ai_agent_config_windsurf_rules_exists` | `.windsurfrules` (Windsurf) configuration file present |
| `ai_agent_config_agents_md_exists` | `AGENTS.md` (generic agent instructions) present |
| `ai_agent_config_gemini_md_exists` | `GEMINI.md` (Gemini CLI) present |
| `ai_agent_config_claude_dir_exists` | `.claude/` directory present |
| `ai_agent_config_cursor_dir_exists` | `.cursor/` directory present |
| `ai_agent_config_copilot_path_instructions_exists` | `.github/instructions` (GitHub Copilot path-specific instructions) present |
| `ai_agent_config_windsurf_dir_exists` | `.windsurf/` directory present |
| `ai_agent_config_any_exists` | Any of the above present |
| `ai_agent_config_{family}_first_added_datetime` | ISO datetime of the earliest commit (by the analysis datetime column) at or before the analysis end that added a path equal to, under, or matching the family's pattern; null if never added. One column per `{family}` above (`claude_md`, `cursor_rules`, `copilot_instructions`, `aider`, `cline_rules`, `windsurf_rules`, `agents_md`, `gemini_md`, `claude_dir`, `cursor_dir`, `copilot_path_instructions`, `windsurf_dir`) |
| `ai_agent_config_any_first_added_datetime` | Earliest of the family first-added datetimes |

First-added datetimes are read from the unfiltered per-file history, so commits by bot accounts count, and they can be non-null while the file no longer exists at the end datetime.

## 16. AI Code Detection Metrics

AI authorship classification scores using one or more trained classifiers, computed over a **fixed-budget stratified random sample** of the repo's core Python functions/files at the analysis end datetime — not a complexity-percentile file selection (that approach was retired 2026-08-20; see `[[2026-08-20-ai-detection-at-scale-classification-plan]]` for the rationale and `[[2026-08-19-ai-detection-inference-investigation]]` for why the old approach produced an unstable year-over-year trend). No external `complexity` CLI dependency is involved in AI detection.

**Sampling.** For function/script-granularity datasets (`paigsf`, `aigcodeset`, `codet_m4`), a bounded two-stage funnel: randomly sample up to 100 candidate files (`code_sampling.CANDIDATE_FILE_COUNT`, a fixed constant, K) from the repo's core-Python file set, AST-parse only those to pool their functions, then randomly sample up to `ai_detection_function_sample_size` functions from that pool (a caller-configurable parameter on `compute_ai_detection_metrics()` / `analyze_repository()`, default 50). For file-granularity datasets (`codemirage`, `combined`), a single-stage sample of up to `ai_detection_file_sample_size` files directly (same default, 20; no parsing needed — the whole file's text is the classification unit). If a repo-year has fewer available files/functions than the budget, whatever is available is used — no error, no padding. **The same function sample is scored against every requested function-granularity combo, and the same file sample against every requested file-granularity combo**, so results are directly comparable across combos/models for a given repo-year. An exact-text cache (keyed by a hash of the function/file source) can be threaded across repeated calls (e.g. a caller looping over a repo's annual timepoints) so unchanged code isn't reclassified — see `ai_detection_result_cache` on `compute_ai_detection_metrics()` / `analyze_repository()`.

Detection is parameterizable across a `(base_model, dataset)` combo matrix — 3 base models (`modern_bert`, `codebert`, `graphcodebert`) × 5 training datasets (`paigsf`, `aigcodeset`, `codemirage`, `codet_m4`, `combined`). Which combos actually run is controlled by the `ai_detection_model_combos` parameter (`compute_ai_detection_metrics()` / `analyze_repository()`), defaulting to `"ModernBERT"` (that base model across all 5 datasets — the sweep winner on every dataset). Only requested combos produce non-null values; the rest of the (up to 150) generated per-combo fields stay `None`.

Every dataset now produces the same shape of aggregate stats over its N-sample — function-granularity datasets aggregate over sampled functions, file-granularity datasets aggregate over sampled whole files (previously file-granularity datasets reported a single classification/confidence pair per percentile file; now that they classify a sample of N files just like function-granularity datasets classify a sample of N functions, both need the same aggregate stat set).

| Metric | Description |
|--------|-------------|
| `ai_detection_core_files_available_count` | Total core-Python files found in the repo checkout at this datetime |
| `ai_detection_vendored_files_count` | Core-Python files under a vendored directory (`vendor.VENDOR_DIR_NAMES`); they are left out of the sample (and of `ai_detection_core_files_available_count`) unless `exclude_vendor_dirs` is off (default on) |
| `ai_detection_files_sampled_count` | Files actually sampled for file-granularity combos (up to 20) |
| `ai_detection_candidate_files_sampled_count` | Candidate files drawn for the function-sampling funnel (up to 100) |
| `ai_detection_functions_pooled_count` | Functions pooled from AST-parsing the candidate files |
| `ai_detection_functions_sampled_count` | Functions actually sampled for function-granularity combos (up to 50) |
| `ai_detection_unique_files_checked` | Total unique files read for this call (file sample + function-funnel candidate files) |
| `ai_detection_cache_hits` | Exact-text cache hits across all combos for this call |
| `ai_detection_cache_misses` | Exact-text cache misses (fresh classifications) across all combos for this call |
| `ai_detection_{dataset}_{model}_total_{function\|file}_count` | Number of functions/files actually classified for this combo |
| `ai_detection_{dataset}_{model}_ai_{function\|file}_count` | Functions/files classified as AI-generated |
| `ai_detection_{dataset}_{model}_human_{function\|file}_count` | Functions/files classified as human-written |
| `ai_detection_{dataset}_{model}_ai_{function\|file}_proportion` | Fraction classified as AI-generated |
| `ai_detection_{dataset}_{model}_ai_confidence_mean` | Mean classifier confidence for AI-classified items |
| `ai_detection_{dataset}_{model}_ai_confidence_std` | Std dev of classifier confidence for AI-classified items |
| `ai_detection_{dataset}_{model}_ai_confidence_median` | Median classifier confidence for AI-classified items |
| `ai_detection_{dataset}_{model}_human_confidence_mean` | Mean classifier confidence for human-classified items |
| `ai_detection_{dataset}_{model}_human_confidence_std` | Std dev of classifier confidence for human-classified items |
| `ai_detection_{dataset}_{model}_human_confidence_median` | Median classifier confidence for human-classified items |

### New-code scoring (`ai_detection_new_*`)

The same classifiers also score the code added between consecutive year-end snapshots, with the same cache, models and per-combo stat set. It runs after the baseline in its own time budget (`ai_detection_new_code_timeout_seconds`, default 60) and is on by default (`compute_new_code_ai_detection=True`). A failure or timeout nulls only the `ai_detection_new_*` fields and never affects the baseline columns above.

**Base commit.** The base is the latest commit of any type at or before the window start, i.e. the snapshot the previous window's row was built from; the target is `meta_end_commit_hash`. If no commit precedes the window the status is `first_year` and every other new-code field is null: the baseline columns already describe that repo-year, because all of its code is new.

**Changed files.** Two git diffs between base and target (`-M`, `-w`) list added and modified `*.py` and `*.ipynb` files; pure renames, deletions and whitespace-only edits are dropped, and the same test/docs/packaging filters as the baseline apply to repo-relative paths. Modified notebooks are diffed on their converted scripts.

**Units.** File-granularity combos score one pool: whole new files (`scope = new_file`) and, for modified files, the added lines in file order with hunks separated by one blank line (`scope = added_lines`). Units under the 50-line floor are dropped (the same floor as the baseline), and up to `ai_detection_file_sample_size` files are drawn from files with at least 50 added lines (all candidate notebooks, filtered after their diff). Function-granularity combos use the same funnel as the baseline over changed files: pool functions of at least 3 lines whose changed-line fraction is above 0, then sample up to `ai_detection_function_sample_size`. The changed-line fraction is the share of a function's non-blank lines that were added (1.0 in added files); it is stored, not thresholded. File-level `ai_detection_new_*_file_*` stats keep the `file` unit name even though some units are snippets. Known gaps: `-w` does not hide formatter rewraps, `-M` pairs files but not moved functions, and copies count as new code.

| Metric | Description |
|--------|-------------|
| `ai_detection_new_status` | `ok`, `disabled`, `first_year`, `timeout`, `error`, or `repo_budget` (set by the batch pipeline when a repo's new-code budget is spent); null if the baseline found no core files |
| `ai_detection_new_base_commit_hash` | Previous year-end SHA used as the diff base (only set when status is `ok`) |
| `ai_detection_new_added_files_count` | Candidate files added since the base, after filters |
| `ai_detection_new_modified_files_count` | Candidate files that gained non-whitespace lines (notebooks: approximate) |
| `ai_detection_new_added_lines_count` | Sum of whitespace-insensitive added lines over candidate `.py` files (notebooks excluded) |
| `ai_detection_new_file_units_pooled_count` | File-level pool size before sampling |
| `ai_detection_new_whole_file_units_scored_count` | File-level units scored that were whole new files |
| `ai_detection_new_snippet_units_scored_count` | File-level units scored that were added-line snippets |
| `ai_detection_new_candidate_files_sampled_count` | Changed files drawn for the function funnel (up to 100) |
| `ai_detection_new_functions_pooled_count` | Changed functions pooled |
| `ai_detection_new_functions_sampled_count` | Changed functions scored |
| `ai_detection_new_elapsed_seconds` | Wall time spent on new-code scoring for this timepoint (0 when disabled or `first_year`) |
| `ai_detection_new_{dataset}_{model}_{stat}` | Every per-combo stat in the table above, computed over the new-code units (same names, with the `ai_detection_new_` prefix) |

### Per-unit scores

When a caller passes a list as `ai_detection_unit_scores` to `analyze_repository()`, every scored unit is appended to it as one row per unit and model (baseline units, plus new-code units when new-code scoring succeeds). Fields: `model` (combo key), `scope` (`snapshot`, `new_file`, `added_lines`, `changed_function`), `unit_type` (`file`, `snippet`, `function`), `file_path` (repo-relative; the converted `.py` name for notebooks), `from_notebook`, `function_name` (qualified key or null), `unit_hash` (first 16 hex characters of the sha256 of the scored text, the cache key), `line_count`, `changed_line_fraction` (changed functions only), `ai_probability` (`score` if the label is `ai`, else `1 - score`), `label`, `base_commit_hash` (new-code rows only) and `target_commit_hash` (= `meta_end_commit_hash`). The caller adds the repository and year keys.

Calibration (correcting raw scores for the benchmark-to-real-world accuracy gap) is out of scope for this metric family today — raw scores are stored as-is, which keeps the door open for a calibration column to be added later without a rerun.

## 17. Code Sample

The functions and files that AI detection scores are drawn by `code_sampling.py`, which needs no models (`compute_code_sample=True`). With `compute_ai_detection_metrics=True` the models score the sample and fill the section 16 columns; with it off, only the sample-count columns of section 16 are filled and the score columns stay null. AI detection without sampling raises a `ValueError`. The same seed (`ai_detection_sampling_seed`) draws the same units either way. Which unit types are drawn follows `ai_detection_model_combos`: functions for function-granularity combos, files for file-granularity combos.

Two optional side outputs on `analyze_repository()`:

- `code_sample_units` (a list): one row per sampled unit, snapshot units first, then new-code units when the new-code pass succeeds. Fields: `scope` (`snapshot`, `new_file`, `added_lines`, `changed_function`), `unit_type` (`function`, `file`, `snippet`), `file_path` (repo-relative; the converted `.py` name for notebooks), `from_notebook`, `function_name` (qualified key or null), `unit_hash` (first 16 hex characters of the sha256 of the unit text), `line_count` (added lines for snippets), `changed_line_fraction` (changed functions only), `base_commit_hash` (new-code rows only) and `target_commit_hash` (= `meta_end_commit_hash`). These are the per-unit score rows of section 16 without `model`, `ai_probability` and `label`.
- `code_sample_texts` (a dict): `unit_hash` -> unit text, for hashes not already in the dict. Pass the same dict across a repo's years to store each text once.

## 18. Imports

Computed by default (`compute_import_metrics`). pyeil extracts the top-level imports of every `.py` file at the analysis end datetime, notebooks included (read from their converted scripts). A content-hash cache (`import_cache`) can be passed across a repo's years so unchanged files are not re-parsed. Notebooks are only covered when `py-nb-to-src` (the `code-sampling` extra) is installed; otherwise the plain `.py` files are scanned.

| Metric | Description |
|--------|-------------|
| `imports_files_scanned` | `.py` files whose imports were extracted (null on timeout) |
| `imports_files_failed` | `.py` files that could not be read or parsed (null on timeout) |
| `imports_files_cached` | Files whose imports came from the content-hash cache (null on timeout) |
| `imports_timed_out` | True if extraction ran out of time; the counts are then null and no rows are written |
| `imports_elapsed_seconds` | Wall time spent on import extraction |

**Rows** (`imports_sink`): one per (file, import) with `target_commit_hash`, `file_path`, `file_hash` (first 16 hex characters of the content sha256), `from_notebook`, `is_core` (passes the code-sampling core-file filter), `in_vendor_dir`, `category` (`stdlib`, `first_party` or `third_party`) and `import_name`. An import is first-party if it is relative, or if any non-vendored `.py` stem or directory in the repo has that name. Import names are mapped to PyPI package names at analysis time (`imports.import_name_to_package`: rs-graph's alternate-name list, then pipreqs' mapping, then PEP 503 normalization of the name itself).

## 19. Dependencies and Dependency Versions

Computed by default (`compute_dependency_metrics`). git-pkgs (0.22.0) lists the dependencies declared in every manifest and lockfile at the end commit. `analyze_repository()` installs git-pkgs when missing (`install_git_pkgs_if_missing`, default on, like complexity).

| Metric | Description |
|--------|-------------|
| `sec_dep_list_status` | `ok`, `timeout`, `error` or `unavailable` (git-pkgs not installed) |
| `sec_dep_manifest_count` | Manifests (not lockfiles) declaring at least one dependency |
| `sec_dep_lockfile_count` | Lockfiles declaring at least one dependency |
| `sec_dep_declared_count` | Distinct (ecosystem, name) dependencies across all manifests and lockfiles |
| `sec_dep_list_elapsed_seconds` | Wall time spent listing dependencies |

**Rows** (`dependencies_sink`): one per (manifest, dependency) with `target_commit_hash`, `name`, `ecosystem`, `purl`, `requirement`, `dependency_type`, `manifest_path` and `manifest_kind`.

**History**, called once per repo outside `analyze_repository()` (`dependencies.harvest_dependency_history`): `git pkgs init` then `git pkgs history`, giving one row per dependency change event (`commit_sha`, `committed_at`, `manifest_path`, `manifest_kind`, `ecosystem`, `name`, `change_type`, `requirement`, `previous_requirement`; commit messages and authors are dropped) and `dependency_history_status` (`ok`, `init_timeout`, `init_error`, `history_timeout`, `history_error`, `unavailable`), `dependency_history_event_count`, `dependency_history_init_seconds` and `dependency_history_elapsed_seconds`.

**Inferred versions** (`dependency_versions.infer_dependency_versions`, run at analysis time over the rows above and a frozen PyPI release-date table built by `repo-statistics-build-release-dates`): one row per (repo-year, package) with `ecosystem`, `package`, `constraint`, `version_inferred`, `version_lower` and `version_upper` (the range that could have been installed), `versions_in_range`, `version_source`, `inferred_date_source`, `anchor_commit`, `anchor_time` and `anchor_precision` (`commit`, or `year` without a usable change history). `version_source` is, in order of preference: `lockfile`; `exact_pin` (`==`); `carried_pin` (an earlier pin still allowed by a looser constraint); `anchor` (the newest release satisfying the constraint when the package was added, carried forward while still allowed); `reanchor` (the constraint later excluded the anchored version, so the newest release satisfying it at that change); or `unresolved_vcs`, `unresolved_constraint`, `unresolved_no_release`, `unresolved_conda`, `unresolved_ecosystem` (non-PyPI). Poetry `^` and `~` constraints are translated to PEP 440 ranges.

**Vulnerability and malicious-version matching** (`osv.match_dependency_versions`, against a frozen OSV PyPI dump from `repo-statistics-freeze-osv-pypi`). Records that alias each other (CVE, GHSA, PYSEC, MAL) form one alias group, counted once and named by its CVE if any (`finding_id`). Time rules: **T0** known as of the dump; **T1** published before the year's window end and not withdrawn by then; **T3** T1 plus a fixed release uploaded before the window end. Flags: **at_inferred** (the inferred version is affected), **possible** (some release in the possible range is affected), **certain** (every release in the range is affected). A group is malicious if any member is a `MAL-` record, has CWE-506, or is on a short hand list. Finding rows carry `finding_id`, `member_ids`, `family` (`vuln` or `malicious`), `package`, `version`, `severity` (the most severe `database_specific.severity` rating in the group, else `unknown`), `known_at`, `fixed_available_at`, `fix_disagreement` (group members disagree on whether the inferred version is affected) and `t{0,1,3}_{at_inferred,possible,certain}`.

Per repo-year summary columns (`osv.summarize_dependency_security`), each alias group counted once per rule and flag:

| Metric | Description |
|--------|-------------|
| `sec_dep_package_count` | Dependencies with an inferred-version row (all ecosystems) |
| `sec_dep_pypi_package_count` | PyPI dependencies with an inferred-version row |
| `sec_dep_version_source_{lockfile\|exact_pin\|carried_pin\|anchor\|reanchor\|unresolved}_count` | Rows per `version_source` (all `unresolved_*` sources pooled) |
| `sec_dep_anchor_precision_year_count` | Rows anchored at year precision (no usable change history) |
| `sec_vuln_{t0\|t1\|t3}_{at_inferred\|possible\|certain}_count` | Vulnerability alias groups matching under that time rule and flag |
| `sec_vuln_{t0\|t1\|t3}_{at_inferred\|possible\|certain}_{critical\|high\|medium\|low\|unknown}_count` | The same, split by severity |
| `sec_mal_{t0\|t1}_{at_inferred\|possible\|certain}_count` | Malicious-version alias groups under that time rule and flag (no T3: there is no fix) |

## 20. Security Scans

Computed by default, like every other family. Each scan has a status column (`ok`, `timeout`, `error` or `unavailable`) and its counts are null unless the status is `ok`. Findings are appended to `security_findings_sink` as rows with `tool`, `scope` (`snapshot` or `history`), `finding_id`, `family` and `file_ext` (plus `file_path` for ruff and the ML pass).

**Secrets** (`compute_secret_metrics`): gitleaks 8.30.1 over the snapshot tree (`gitleaks dir`), all files; installed when missing (`install_gitleaks_if_missing`, default on, like complexity). Keys are never verified, and secret values, matches, paths and commits are dropped in-process. Without `secret_fingerprint_key`, gitleaks runs with `--redact`; with a key, each secret is kept only as a keyed HMAC-SHA256 fingerprint (`fingerprint_hmac`, first 32 hex characters) so repeated secrets can be counted once. Rule ids map to families: `ai_provider` (OpenAI, Anthropic, Hugging Face, Cohere, Perplexity, Bedrock), `cloud` (AWS, GCP, Azure, Alibaba, DigitalOcean), `code_host` (GitHub, GitLab, Bitbucket, PyPI upload, npm), `private_key`, `generic` (generic API key, JWT, curl auth) and `other_service`. The first four are the high-confidence families.

| Metric | Description |
|--------|-------------|
| `sec_secret_snapshot_status` | Scan status |
| `sec_secret_snapshot_count` | Findings in the snapshot tree |
| `sec_secret_snapshot_distinct_count` | Distinct fingerprints (null without a fingerprint key) |
| `sec_secret_snapshot_high_conf_count` | Findings in the high-confidence families |
| `sec_secret_snapshot_{ai_provider\|cloud\|code_host\|private_key\|other_service\|generic}_count` | Findings per family |
| `sec_secret_snapshot_elapsed_seconds` | Wall time spent on the snapshot scan |

The full history (`gitleaks git`) is scanned once per repo outside `analyze_repository()` (`security.scan_secrets_history`: `sec_secret_hist_status`, `sec_secret_hist_finding_count`, `sec_secret_hist_elapsed_seconds`). History rows carry `commit_year` instead of a commit or path, and `security.summarize_secret_history` turns them into per-year columns:

| Metric | Description |
|--------|-------------|
| `sec_secret_hist_introduced_in_window_count` | History findings committed in this year |
| `sec_secret_hist_cumulative_count` | History findings committed in or before this year |
| `sec_secret_hist_cumulative_high_conf_count` | The same, high-confidence families only |
| `sec_secret_hist_cumulative_distinct_count` | Distinct fingerprints in or before this year (null without a fingerprint key or with none found) |

**SAST** (`compute_sast_metrics`): ruff's bandit (`S`) rules, a curated subset grouped into families, over `.py` and `.ipynb` files (vendored directories skipped when `exclude_vendor_dirs` is on). Ruff runs isolated from the repo's own config and ignores `noqa` comments. Files that fail to parse (e.g. Python 2) are counted separately and their findings dropped.

| Metric | Description |
|--------|-------------|
| `sec_sast_status` | Scan status (`unavailable` if the ruff CLI is not on PATH) |
| `sec_sast_files_scanned` | `.py` and `.ipynb` files passed to ruff |
| `sec_sast_parse_error_files` | Files ruff could not parse |
| `sec_sast_finding_count` | Findings in files that parsed |
| `sec_sast_findings_per_kloc` | Findings per 1,000 lines of parsed files (notebooks: code-cell lines) |
| `sec_sast_deserialization_count` | `S301` pickle, `S506` unsafe YAML load |
| `sec_sast_code_exec_count` | `S102` exec, `S307` eval |
| `sec_sast_shell_count` | `S602`, `S604`, `S605` shell-injection-prone subprocess calls |
| `sec_sast_tls_count` | `S501` requests without certificate check, `S323` unverified SSL context |
| `sec_sast_hardcoded_password_count` | `S105`, `S106`, `S107` hard-coded passwords |
| `sec_sast_weak_hash_count` | `S324` insecure hash functions |
| `sec_sast_sql_count` | `S608` SQL built from strings |
| `sec_sast_archive_count` | `S202` unsafe tarfile extraction |
| `sec_sast_request_timeout_count` | `S113` requests without a timeout |
| `sec_sast_elapsed_seconds` | Wall time spent on the SAST scan |

**ML patterns** (`compute_ml_pattern_metrics`): a stdlib-`ast` pass over `.py` files and converted notebooks (vendored directories skipped when `exclude_vendor_dirs` is on). Calls are resolved through each file's imports, so `import torch as th; th.load(...)` counts. Rules: `ml-torch-load-weights-only-{true,missing,false}` (every `torch.load`, by its `weights_only` argument), `ml-trust-remote-code` (any call with `trust_remote_code=True`) and `ml-pickle-load` (`pickle`/`_pickle`/`dill`/`cloudpickle` `load(s)`, `pickle.Unpickler`, `joblib.load`, `pandas.read_pickle`, `numpy.load(allow_pickle=True)`). Safe `weights_only=True` calls only count toward the total and are not written as findings.

| Metric | Description |
|--------|-------------|
| `sec_ml_status` | Scan status |
| `sec_ml_files_scanned` | `.py` files that parsed |
| `sec_ml_parse_error_files` | `.py` files that could not be read or parsed |
| `sec_ml_torch_load_count` | All `torch.load` calls |
| `sec_ml_torch_load_no_weights_only_count` | `torch.load` calls without `weights_only=True` (missing or `False`) |
| `sec_ml_trust_remote_code_count` | Calls with `trust_remote_code=True` |
| `sec_ml_pickle_load_count` | Pickle-family loads |
| `sec_ml_elapsed_seconds` | Wall time spent on the ML pass |

**The `torch.load` rule** is applied at analysis time with the repo-year's inferred torch version (`security.torch_load_is_unsafe`): an explicit `weights_only=False` is always unsafe; a bare `torch.load` is unsafe unless the inferred torch is 2.6 or later, where `weights_only=True` became the default. An unknown or unparsable torch version counts as unsafe.

**Timers and timeouts.** Imports (section 18), dependencies (19) and every scan above have their own `*_elapsed_seconds` column, timed around the call so timeouts and failures count too. They run under the analysis deadline (`analyze_timeout_seconds`), and the external tools also have their own caps (git-pkgs 90 s, gitleaks 60 s, ruff 60 s). On a timeout they set their status column (`imports_timed_out` for imports) instead of failing the repo-year.

---

## Works Cited 

[1] Barcomb, A., Stol, K.-J., Fitzgerald, B., & Riehle, D. 2016. *Episodic Volunteering in Open Source Communities.* In EASE 2016, 1–10. [PDF](https://barcomb.org/papers/barcomb-2016-episodic.pdf)

[2] Barcomb, A., Stol, K.-J., Riehle, D., & Fitzgerald, B. 2019. *Why Do Episodic Volunteers Stay in FLOSS Communities?* In ICSE 2019, 948–959. [PDF](https://dirkriehle.com/wp-content/uploads/2019/01/Preprint.pdf)

[3] Joblin, M., Apel, S., Hunsen, C., & Mauerer, W. 2017. *Classifying Developers into Core and Peripheral.* In ICSE 2017, 164–174. [DOI](https://doi.org/10.1109/ICSE.2017.23)

[4] Mockus, A., Fielding, R.T., & Herbsleb, J.D. 2002. *Two Case Studies of Open Source Software Development.* TOSEM 11(3), 309–346. [DOI](https://doi.org/10.1145/567793.567795)

[5] Lin, B., Robles, G., & Serebrenik, A. 2017. *Developer Turnover in Global, Industrial Open Source Projects.* ICGSE. [DOI](https://doi.org/10.1109/ICGSE.2017.11)

[6] Constantinou, E., Mens, T., & Goeminne, M. 2017. *Analyzing the Evolution of Developer Retention in Software Ecosystems.* SANER. [arXiv](https://arxiv.org/abs/1708.02618)

[7] Zhou, M., & Mockus, A. 2012. *What Makes Long Term Contributors?* ICSE. [ACM](https://dl.acm.org/doi/10.5555/2337223.2337284)

[8] Avelino, G., Passos, L., Hora, A., & Valente, M.T. 2016. *A Novel Approach for Estimating Truck Factors.* [arXiv](https://arxiv.org/abs/1604.06766)

[9] Ferreira, M., Valente, M.T., & Ferreira, K. 2017. *A Comparison of Three Algorithms for Computing Truck Factors.* ICPC. [IEEE](https://ieeexplore.ieee.org/document/7961518)

[10] Cosentino, V., Izquierdo, J.L.C., & Cabot, J. 2015. *Assessing the Bus Factor of Git Repositories.* SANER. [ResearchGate](https://www.researchgate.net/publication/272794507_Assessing_the_Bus_Factor_of_Git_Repositories)

[11] Jabrayilzade, E., Evtikhiev, M., Kovalenko, V., & Bryksin, T. 2022. *Bus Factor In Practice.* [arXiv](https://arxiv.org/abs/2202.01523)

[12] Fritz, T., Murphy, G.C., Murphy-Hill, E., Ou, J., & Hill, E. 2014. *Degree-of-Knowledge.* TOSEM. [ACM](https://dl.acm.org/doi/10.1145/2786805.2786870)

[13] Von Krogh, G., Spaeth, S., & Lakhani, K.R. 2003. *Community, Joining, and Specialization in Open Source Software Innovation.* Research Policy. [ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S0048733303000860)

[14] Shafiq, S., Mayr-Dorn, C., Mashkoor, A., & Egyed, A. 2024. *Balanced Knowledge Distribution.* JSEP. [Wiley](https://onlinelibrary.wiley.com/doi/full/10.1002/smr.2655)

[15] Foucault, M., Palyart, M., Blanc, X., Murphy, G.C., & Falleri, J.-R. 2015. *Impact of Developer Turnover.* ESEC/FSE. [ACM](https://dl.acm.org/doi/10.1145/2786805.2786870)

[16] Ferreira, F., Silva, L.L., & Valente, M.T. 2020. *Turnover in Open-Source Projects.* SBES. [ACM](https://dl.acm.org/doi/10.1145/3422392.3422433)

[17] Jamieson, H., Frluckaj, H., Dabbish, L., & Herbsleb, J.D. 2024. *Predicting Open Source Contributor Turnover.* ICSE. [DOI](https://doi.org/10.1145/3597503.3623340)

[18] Constantinou, E., & Mens, T. 2017. *An Empirical Comparison of Developer Retention.* Innovations in Systems and Software Engineering. [DOI](https://doi.org/10.1007/s11334-017-0303-4)

[19] Avelino, G., Constantinou, E., Valente, M.T., & Serebrenik, A. 2019. *On the Abandonment and Survival of Open Source Projects.* ESEM. [DOI](https://doi.org/10.1109/ESEM.2019.8870181)

[20] Kalliamvakou, E., et al. 2014. *The Promises and Perils of Mining GitHub.* MSR. [ACM](https://dl.acm.org/doi/10.1145/2597073.2597074)

[21] Spinellis, D., Giannikas, V., & Chatzigeorgiou, A. 2018. *Software Evolution.* EMSE. [PeerJ](https://peerj.com/articles/cs-372/)

[22] Zhou, M., & Mockus, A. 2015. *Why Commit Stops.* MSR. [DOI](https://doi.org/10.1109/MSR.2015.20)

[23] Bird, C., et al. 2009. *The Promises and Perils of Mining Git.* MSR. [IEEE](https://ieeexplore.ieee.org/document/5071336)

[24] Nagappan, N., & Ball, T. 2005. *Use of Relative Code Churn Measures.* ICSE. [DOI](https://doi.org/10.1145/1062455.1062535)

[25] Dey, T., et al. 2020. *Detecting and Characterizing Bots.* MSR. [DOI](https://doi.org/10.1145/3379597.3387474)

[26] Golzadeh, M., et al. 2021. *A Ground-truth Dataset for Bots.* JSS. [ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S016412122100008X)

[27] Park, R.E. 1992. *Software Size Measurement.* CMU SEI. [PDF](https://resources.sei.cmu.edu/asset_files/TechnicalReport/1992_004_001_55405.pdf)

[28] Landman, D., et al. 2016. *CC and SLOC Relationship.* JSEP. [Wiley](https://onlinelibrary.wiley.com/doi/10.1002/smr.1760)

[29] Borges, H., & Valente, M.T. 2018. *GitHub Star.* JSS. [ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S0164121218301961)

[30] Borges, H., Hora, A., & Valente, M.T. 2016. *Factors Impacting Popularity.* ICSME. [IEEE](https://ieeexplore.ieee.org/document/7886993)

[31] Borges, H., Hora, A., & Valente, M.T. 2016. *Predicting Popularity.* PROMISE. [ACM](https://dl.acm.org/doi/10.1145/2915970.2915984)

[32] Jiang, J., et al. 2017. *Why and How Developers Fork.* EMSE. [Springer](https://link.springer.com/article/10.1007/s10664-016-9449-8)

[33] Pietri, A., Rousseau, G., & Zacchiroli, S. 2020. *Forking Without Clicking.* MSR. [DOI](https://doi.org/10.1145/3379597.3387450)

[34] Sheoran, J., et al. 2014. *Understanding Watchers.* MSR. [IEEE](https://ieeexplore.ieee.org/document/6884278)

[35] Kalliamvakou, E., et al. 2016. *An In-Depth Study of Mining GitHub.* EMSE. [Springer](https://link.springer.com/article/10.1007/s10664-015-9402-4)

[36] Bissyandé, T.F., et al. 2013. *Got Issues?* ISSRE. [PDF](https://ink.library.smu.edu.sg/cgi/viewcontent.cgi?article=3086&context=sis_research)

[37] Pinckney, D., et al. 2023. *Semantic Versioning in NPM.* MSR. [Conference site](https://conf.researchr.org/details/msr-2023/msr-2023-technical-papers/42/A-Large-Scale-Analysis-of-Semantic-Versioning-in-NPM)

[38] Dietrich, J., et al. 2019. *Dependency Versioning in the Wild.* MSR. [ACM](https://dl.acm.org/doi/10.1109/MSR.2019.00039)

[39] Raemaekers, S., van Deursen, A., & Visser, J. 2017. *Semantic Versioning.* JSS. [ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S0164121216300243)

[40] Khomh, F., et al. 2012. *Do Faster Releases Improve Software Quality?* MSR. [DOI](https://doi.org/10.1109/MSR.2012.6224304)

[41] McIlwain, S., Ali, N., & Hassan, A.E. 2016. *Fresh Apps.* EMSE. [DOI](https://doi.org/10.1007/s10664-015-9391-0)

[42] CHAOSS Project. 2017–present. *CHAOSS Metrics for Community Health.* [Linux Foundation](https://chaoss.community/metrics/)

[43] Vendome, C., et al. 2017. *License Usage and Changes.* EMSE. [DOI](https://doi.org/10.1007/s10664-016-9471-y)

[44] Prana, G.A., et al. 2019. *Categorizing GitHub README Files.* EMSE. [DOI](https://doi.org/10.1007/s10664-018-9620-1)

[45] Wang, T., Wang, S., & Chen, T.H.P. 2023. *README and Popularity.* JSS. [DOI](https://doi.org/10.1016/j.jss.2023.111806)

[46] Aghaei Chadegani, A., & Sillito, J. 2022. *How ReadMe files are structured.* IST. [DOI](https://doi.org/10.1016/j.infsof.2022.106922)

[47] Goggins, S., Lumbard, K., & Germonprez, M. 2021. *Open Source Community Health.* ICSE-SEIS. [DOI](https://doi.org/10.1109/ICSE-SEIS52602.2021.00009)

[48] CHAOSS Project. 2017–present. *CHAOSS Metrics for Community Health.* [Linux Foundation](https://chaoss.community/metrics/)

[49] Kanaji, R., et al. 2024. *Security-Policy Related Issues.* arXiv:2510.05604. [arXiv](https://arxiv.org/abs/2510.05604)

[50] Trockman, A., Zhou, S., Kästner, C., & Vasilescu, B. 2018. *Repository Badges in npm.* ICSE. [DOI](https://doi.org/10.1145/3180155.3180208)

[51] Vasa, R., Lumpe, M., Branch, P., & Nierstrasz, O. 2009. *Gini Coefficient.* ICSM. [DOI](https://doi.org/10.1109/ICSM.2009.5306317)

[52] Giger, E., Pinzger, M., & Gall, H. 2011. *Using the Gini Coefficient for Bug Prediction.* IWPSE-EVOL. [DOI](https://doi.org/10.1145/2024445.2024457)

[53] Chełkowski, T., Gloor, P., & Jemielniak, D. 2016. *Inequalities in Open Source Software Development.* PLOS ONE. [DOI](https://doi.org/10.1371/journal.pone.0152976)

[54] Arafat, O., & Riehle, D. 2009. *The Commit Size Distribution of Open Source Software.* HICSS. [DOI](https://doi.org/10.1109/HICSS.2009.116)

[55] Kaur, A., Kaur, K., & Pathak, K. 2020. *Entropy Churn Metrics for Fault Prediction.* Entropy 20(12). [MDPI](https://www.mdpi.com/1099-4300/20/12/955)

[56] Hassan, A.E., & Holt, R.C. 2005. *The Top Ten List: Dynamic Fault Prediction.* ICSM. [DOI](https://doi.org/10.1109/ICSM.2005.68)

[57] Bird, C., et al. 2011. *Don't Touch My Code!* ESEC/FSE. [DOI](https://doi.org/10.1145/2025113.2025119)

[58] Greiler, M., Herzig, K., & Czerwonka, J. 2015. *Code Ownership and Software Quality.* MSR. [DOI](https://doi.org/10.1109/MSR.2015.9)

[59] Rahman, F., & Devanbu, P. 2011. *Ownership, Experience and Defects.* ICSE. [DOI](https://doi.org/10.1145/1985793.1985859)

[60] Munson, J.C., & Elbaum, S. 1998. *Code Churn.* ICSM. [DOI](https://doi.org/10.1109/ICSM.1998.738505)

[61] Shin, Y., Meneely, A., Williams, L., & Osborne, J.A. 2011. *Evaluating Complexity, Code Churn, and Developer Activity Metrics.* TSE. [DOI](https://doi.org/10.1109/TSE.2010.68)

[62] Faragó, D., Hegedűs, P., Ferenc, R., & Gyimóthy, T. 2015. *Cumulative Code Churn.* SCAM. [DOI](https://doi.org/10.1109/SCAM.2015.7335404)
