#!/usr/bin/env python

"""
Infer which version of each PyPI dependency a repo had installed at each year-end.

Input: the per-year dependency lists and the dependency change events from
`dependencies.py`, plus a frozen table of PyPI release dates (`ReleaseIndex`).
Output: one row per (repo-year, package) with the inferred version, the range of versions
that could have been installed, and how the version was found (`version_source`):

1. a lockfile version, then an exact `==` pin;
2. a pin that was later loosened is carried forward while the new constraint allows it;
3. otherwise the newest release satisfying the constraint when the package was added
   (the "anchor"), carried forward the same way;
4. if the constraint later excludes the anchored version, the newest satisfying release
   at that change (a "reanchor").

Without a usable change history, the package is anchored at the first year-end it appears
(`anchor_precision="year"`). Non-PyPI dependencies get an unresolved row so coverage stays
visible.

This runs after `analyze_repository()`, over a batch of repos, rather than inside it:
- every repo is inferred against the same frozen release-date table, so results don't
  depend on when a repo was processed;
- each package is fetched from PyPI once per batch (`repo-statistics-build-release-dates`),
  not once per repo;
- changing an inference rule only means rerunning this step, not reprocessing the repos;
- the set of packages to fetch is only known once every repo has been processed.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import polars as pl
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .imports import pep503_normalize

###############################################################################

VersionSource = Literal[
    "lockfile",
    "exact_pin",
    "carried_pin",
    "anchor",
    "reanchor",
    "unresolved_conda",
    "unresolved_ecosystem",
    "unresolved_vcs",
    "unresolved_constraint",
    "unresolved_no_release",
]
AnchorPrecision = Literal["commit", "year"]

_PIN_SOURCES = ("lockfile", "exact_pin", "carried_pin")

###############################################################################
# Release table


@dataclass(frozen=True)
class Release:
    version: Version
    version_str: str
    first_upload: datetime
    date_source: str


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_timestamp(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    try:
        return _as_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


class ReleaseIndex:
    """PyPI releases per PEP 503 name, from the frozen `release-dates.parquet`."""

    def __init__(self, releases: Mapping[str, list[Release]]) -> None:
        self._releases = {
            name: sorted(rels, key=lambda r: r.version) for name, rels in releases.items()
        }
        self._by_version = {
            name: {r.version: r for r in rels} for name, rels in self._releases.items()
        }

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping]) -> "ReleaseIndex":
        """Build from `release-dates.parquet` rows."""
        releases: dict[str, list[Release]] = defaultdict(list)
        for row in rows:
            first_upload = parse_timestamp(row.get("first_upload"))
            if first_upload is None:
                continue
            try:
                version = Version(str(row["version"]))
            except InvalidVersion:
                continue
            releases[pep503_normalize(str(row["name"]))].append(
                Release(
                    version=version,
                    version_str=str(row["version"]),
                    first_upload=first_upload,
                    date_source=str(row.get("date_source") or "pypi"),
                )
            )
        return cls(releases)

    @classmethod
    def from_parquet(cls, path: str | Path) -> "ReleaseIndex":
        """Load `release-dates.parquet`."""
        return cls.from_rows(pl.read_parquet(path).iter_rows(named=True))

    def has_package(self, name: str) -> bool:
        """Whether the table has any release for this PEP 503 name."""
        return name in self._releases

    def get(self, name: str, version: Version) -> Release | None:
        """Look up one release."""
        return self._by_version.get(name, {}).get(version)

    def satisfying(self, name: str, before: datetime, spec: SpecifierSet) -> list[Release]:
        """Releases uploaded before `before` that satisfy `spec`, oldest version first."""
        # Prereleases only when the spec names one, as pip does by default.
        allow_pre = bool(spec.prereleases)
        return [
            r
            for r in self._releases.get(name, [])
            if r.first_upload < before and spec.contains(r.version, prereleases=allow_pre)
        ]

    def newest(self, name: str, before: datetime, spec: SpecifierSet) -> Release | None:
        """Newest satisfying release uploaded before `before`."""
        candidates = self.satisfying(name, before, spec)
        return candidates[-1] if candidates else None


###############################################################################
# Requirement parsing


def _is_vcs_or_path(requirement: str) -> bool:
    req = requirement.strip()
    return "://" in req or req.startswith(("git+", "file:", "./", "../", "/", "-e", "@"))


def _poetry_range(operand: str, caret: bool) -> str | None:
    """PEP 440 range for a Poetry `^`/`~` operand; None if it is not a version."""
    try:
        version = Version(operand.strip().removesuffix(".*"))
    except InvalidVersion:
        return None
    release = version.release
    if caret:
        nonzero = [i for i, part in enumerate(release) if part != 0]
        bump = nonzero[0] if nonzero else len(release) - 1
    else:
        bump = 0 if len(release) == 1 else 1
    upper = [*release[:bump], release[bump] + 1] + [0] * (len(release) - bump - 1)
    return f">={version},<{'.'.join(map(str, upper))}"


def _is_poetry_clause(clause: str) -> bool:
    # `~=` is PEP 440's compatible-release operator, not Poetry's tilde.
    return clause.startswith("^") or (clause.startswith("~") and clause[1:2] != "=")


def _translate_poetry(req: str) -> str | None:
    """Rewrite Poetry `^`/`~` clauses as PEP 440 ranges; None if one is malformed."""
    clauses = [clause.strip() for clause in req.split(",")]
    if not any(_is_poetry_clause(c) for c in clauses):
        return req
    out: list[str] = []
    for clause in clauses:
        if _is_poetry_clause(clause):
            translated = _poetry_range(clause[1:], caret=clause.startswith("^"))
            if translated is None:
                return None
            clause = translated
        out.append(clause)
    return ",".join(out)


def parse_constraint(requirement: str | None) -> SpecifierSet | None:
    """Parse a git-pkgs requirement string into a specifier set; None if unparsable."""
    if requirement is None:
        return SpecifierSet()
    req = requirement.split(";", 1)[0].strip().strip("()").strip()
    if req in ("", "*", "any", "latest"):
        return SpecifierSet()
    translated = _translate_poetry(req)
    if translated is None:
        return None
    req = translated
    try:
        return SpecifierSet(req)
    except InvalidSpecifier:
        pass
    try:
        # A bare version (conda-style or lockfile) means exactly that version.
        Version(req)
        return SpecifierSet(f"=={req}")
    except InvalidVersion:
        pass
    try:
        return Requirement(req).specifier
    except InvalidRequirement:
        return None


def exact_pin(spec: SpecifierSet) -> str | None:
    specs = list(spec)
    if len(specs) != 1:
        return None
    only = specs[0]
    if only.operator not in ("==", "===") or "*" in only.version:
        return None
    try:
        Version(only.version)
    except InvalidVersion:
        return None
    return only.version


def parse_locked_version(requirement: str | None) -> str | None:
    if requirement is None:
        return None
    req = requirement.strip().removeprefix("===").removeprefix("==").strip()
    try:
        Version(req)
    except InvalidVersion:
        return None
    return req


###############################################################################
# Per-package state over time


@dataclass
class _PackageState:
    """Dependency state of one package at one point in the timeline."""

    time: datetime
    sha: str | None
    locked: str | None
    spec: SpecifierSet | None
    unresolved: VersionSource | None


@dataclass
class _Episode:
    start_time: datetime
    start_sha: str | None
    precision: AnchorPrecision
    states: list[_PackageState] = field(default_factory=list)
    end_time: datetime | None = None


def _state_from_entries(
    entries: Iterable[tuple[str | None, str | None]],
    time: datetime,
    sha: str | None,
) -> _PackageState:
    """Build a state from (manifest_kind, requirement) entries present at one point."""
    locked_versions: list[Version] = []
    spec = SpecifierSet()
    unresolved: VersionSource | None = None
    for kind, requirement in entries:
        if kind == "lockfile":
            locked = parse_locked_version(requirement)
            if locked is not None:
                locked_versions.append(Version(locked))
            continue
        if requirement is not None and _is_vcs_or_path(requirement):
            unresolved = "unresolved_vcs"
            continue
        parsed = parse_constraint(requirement)
        if parsed is None:
            unresolved = unresolved or "unresolved_constraint"
            continue
        # Several manifests declaring the package are intersected.
        spec &= parsed
    return _PackageState(
        time=time,
        sha=sha,
        locked=str(max(locked_versions)) if locked_versions else None,
        spec=None if unresolved else spec,
        unresolved=unresolved,
    )


def _pypi_events_by_commit(events: list[dict]) -> list[tuple[datetime, str, list[dict]]]:
    """PyPI change events grouped per commit, in commit-time order."""
    by_commit: dict[str, list[dict]] = defaultdict(list)
    commit_order: list[tuple[datetime, int, str]] = []
    for i, event in enumerate(events):
        if str(event.get("ecosystem") or "").lower() != "pypi":
            continue
        committed_at = parse_timestamp(event.get("committed_at"))
        sha = event.get("commit_sha")
        if committed_at is None or sha is None:
            continue
        if sha not in by_commit:
            commit_order.append((committed_at, i, sha))
        by_commit[sha].append(event)
    return [(at, sha, by_commit[sha]) for at, _, sha in sorted(commit_order)]


def _episodes_from_events(events: list[dict]) -> dict[str, list[_Episode]]:
    """Presence episodes per PyPI package, from one repo's git-pkgs change log."""
    present: dict[str, dict[str, tuple[str | None, str | None]]] = defaultdict(dict)
    episodes: dict[str, list[_Episode]] = defaultdict(list)
    for committed_at, sha, commit_events in _pypi_events_by_commit(events):
        touched: set[str] = set()
        was_present: dict[str, bool] = {}
        for event in commit_events:
            name = pep503_normalize(str(event["name"]))
            if name not in was_present:
                was_present[name] = bool(present[name])
            touched.add(name)
            key = str(event.get("manifest_path"))
            if event.get("change_type") == "removed":
                present[name].pop(key, None)
            else:
                present[name][key] = (event.get("manifest_kind"), event.get("requirement"))

        for name in touched:
            is_present = bool(present[name])
            if not is_present:
                if was_present[name] and episodes[name]:
                    episodes[name][-1].end_time = committed_at
                continue
            if not was_present[name]:
                episodes[name].append(
                    _Episode(start_time=committed_at, start_sha=sha, precision="commit")
                )
            episodes[name][-1].states.append(
                _state_from_entries(present[name].values(), committed_at, sha)
            )
    return episodes


def _episodes_from_snapshots(
    snapshots: list[tuple[datetime, dict[str, list[dict]]]],
) -> dict[str, list[_Episode]]:
    """Year-precision episodes from the per-year lists, for repos without history."""
    episodes: dict[str, list[_Episode]] = defaultdict(list)
    previous: set[str] = set()
    for window_end, packages in snapshots:
        for name, rows in packages.items():
            if name not in previous:
                episodes[name].append(
                    _Episode(start_time=window_end, start_sha=None, precision="year")
                )
            episodes[name][-1].states.append(
                _state_from_entries(
                    ((r.get("manifest_kind"), r.get("requirement")) for r in rows),
                    window_end,
                    None,
                )
            )
        for name in previous - set(packages):
            episodes[name][-1].end_time = window_end
        previous = set(packages)
    return episodes


def _episode_at(episodes: list[_Episode], at: datetime) -> _Episode | None:
    for episode in reversed(episodes):
        if episode.start_time <= at and (episode.end_time is None or episode.end_time > at):
            return episode
    return None


###############################################################################
# The version rule


@dataclass
class _Inference:
    version: str | None
    source: VersionSource
    anchor_time: datetime | None
    anchor_sha: str | None


def _simulate_episode(
    name: str,
    episode: _Episode,
    until: datetime,
    releases: ReleaseIndex,
) -> _Inference | None:
    """Walk an episode's states up to `until`, carrying the installed version forward."""
    current: _Inference | None = None
    for state in episode.states:
        if state.time > until:
            break
        current = _apply_rule(name, episode, state, current, releases)
    return current


def _apply_rule(
    name: str,
    episode: _Episode,
    state: _PackageState,
    previous: _Inference | None,
    releases: ReleaseIndex,
) -> _Inference:
    """One step of the rule: lockfile > exact pin > carried pin > anchor > re-anchor."""
    if state.locked is not None:
        return _Inference(state.locked, "lockfile", state.time, state.sha)
    if state.spec is None:
        return _Inference(None, state.unresolved or "unresolved_constraint", None, None)

    pinned = exact_pin(state.spec)
    if pinned is not None:
        return _Inference(pinned, "exact_pin", state.time, state.sha)

    if previous is not None and previous.version is not None:
        still_ok = state.spec.contains(Version(previous.version), prereleases=True)
        if still_ok:
            source: VersionSource = (
                "carried_pin" if previous.source in _PIN_SOURCES else previous.source
            )
            return _Inference(
                previous.version, source, previous.anchor_time, previous.anchor_sha
            )

    anchored = releases.newest(name, episode.start_time, state.spec)
    if anchored is not None:
        return _Inference(anchored.version_str, "anchor", episode.start_time, episode.start_sha)

    # The spec excludes everything that existed at the anchor, so the env was rebuilt.
    reanchored = releases.newest(name, state.time, state.spec)
    if reanchored is not None:
        return _Inference(reanchored.version_str, "reanchor", state.time, state.sha)

    return _Inference(None, "unresolved_no_release", None, None)


def releases_in_range(
    name: str,
    constraint: str | None,
    lower: str | None,
    upper: str | None,
    window_end: datetime,
    releases: ReleaseIndex,
) -> list[Release]:
    """Satisfying releases uploaded before `window_end` between the two bounds."""
    if lower is None or upper is None:
        return []
    spec = SpecifierSet(constraint or "")
    lo, hi = Version(lower), Version(upper)
    if lo == hi:
        release = releases.get(name, lo)
        return [release] if release is not None else []
    return [r for r in releases.satisfying(name, window_end, spec) if lo <= r.version <= hi]


def infer_dependency_versions(  # noqa: C901
    dependency_rows: Iterable[Mapping],
    window_ends: Mapping[tuple[str, int], datetime],
    event_rows: Iterable[Mapping],
    releases: ReleaseIndex,
) -> list[dict]:
    """
    Infer an installed version per repo-year and package.

    `dependency_rows` are `list_dependencies_at_commit` rows and `event_rows` are
    `harvest_dependency_history` rows, both with a `repository_url` column (dependency
    rows also with `timepoint_year`). `window_ends` maps (repository_url,
    timepoint_year) to the year's window end. Packages with a commit-precise episode in
    the change history anchor there; the rest fall back to year-precision anchors from
    the per-year lists.
    """
    deps_by_repo: dict[str, dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for row in dependency_rows:
        deps_by_repo[str(row["repository_url"])][int(row["timepoint_year"])].append(dict(row))

    events_by_repo: dict[str, list[dict]] = defaultdict(list)
    for row in event_rows:
        events_by_repo[str(row["repository_url"])].append(dict(row))

    out: list[dict] = []
    for repo_url, years in deps_by_repo.items():
        commit_episodes = _episodes_from_events(events_by_repo.get(repo_url, []))

        snapshots: list[tuple[int, datetime, dict[str, list[dict]], list[dict]]] = []
        for year in sorted(years):
            window_end = _as_utc(window_ends[(repo_url, year)])
            pypi_packages: dict[str, list[dict]] = defaultdict(list)
            for row in years[year]:
                if str(row.get("ecosystem") or "").lower() == "pypi":
                    pypi_packages[pep503_normalize(str(row["name"]))].append(row)
            snapshots.append((year, window_end, pypi_packages, years[year]))
        year_episodes = _episodes_from_snapshots([(s[1], s[2]) for s in snapshots])

        for year, window_end, pypi_packages, rows in snapshots:
            target_commit_hash = rows[0].get("target_commit_hash") if rows else None
            base = {
                "repository_url": repo_url,
                "timepoint_year": year,
                "target_commit_hash": target_commit_hash,
                "window_end": window_end,
            }

            # Non-PyPI dependencies get a row so coverage stays visible.
            other = {
                (str(r.get("ecosystem") or "").lower(), str(r["name"]))
                for r in rows
                if str(r.get("ecosystem") or "").lower() != "pypi"
            }
            for ecosystem, name in sorted(other):
                out.append(
                    {
                        **base,
                        "ecosystem": ecosystem,
                        "package": name,
                        "constraint": None,
                        "version_inferred": None,
                        "version_lower": None,
                        "version_upper": None,
                        "versions_in_range": None,
                        "version_source": (
                            "unresolved_conda"
                            if ecosystem == "conda"
                            else "unresolved_ecosystem"
                        ),
                        "inferred_date_source": None,
                        "anchor_commit": None,
                        "anchor_time": None,
                        "anchor_precision": None,
                    }
                )

            for name, package_rows in sorted(pypi_packages.items()):
                snapshot_state = _state_from_entries(
                    ((r.get("manifest_kind"), r.get("requirement")) for r in package_rows),
                    window_end,
                    target_commit_hash,
                )
                episode = _episode_at(commit_episodes.get(name, []), window_end)
                if episode is None:
                    episode = _episode_at(year_episodes.get(name, []), window_end)
                if episode is None:
                    continue

                carried = _simulate_episode(name, episode, window_end, releases)
                # The snapshot's own list is authoritative for the constraint in force.
                inference = _apply_rule(name, episode, snapshot_state, carried, releases)
                if inference.source == "reanchor":
                    anchor_time, anchor_commit = inference.anchor_time, inference.anchor_sha
                else:
                    anchor_time, anchor_commit = episode.start_time, episode.start_sha

                constraint = (
                    str(snapshot_state.spec) if snapshot_state.spec is not None else None
                )
                lower = inference.version
                upper: str | None = lower
                if inference.source in ("carried_pin", "anchor", "reanchor") and lower:
                    newest = releases.newest(
                        name, window_end, snapshot_state.spec or SpecifierSet()
                    )
                    if newest is not None and newest.version > Version(lower):
                        upper = newest.version_str

                in_range = releases_in_range(
                    name, constraint, lower, upper, window_end, releases
                )
                inferred_release = releases.get(name, Version(lower)) if lower else None
                out.append(
                    {
                        **base,
                        "ecosystem": "pypi",
                        "package": name,
                        "constraint": constraint,
                        "version_inferred": lower,
                        "version_lower": lower,
                        "version_upper": upper,
                        "versions_in_range": len(in_range) if lower else None,
                        "version_source": inference.source,
                        "inferred_date_source": (
                            inferred_release.date_source if inferred_release else None
                        ),
                        "anchor_commit": anchor_commit,
                        "anchor_time": anchor_time,
                        "anchor_precision": episode.precision,
                    }
                )
    return out
