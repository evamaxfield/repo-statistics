#!/usr/bin/env python

"""
Match inferred dependency versions against a frozen OSV PyPI dump.

`OSVIndex` loads the dump and collapses alias groups (records describing the same
vulnerability, e.g. a CVE, its GHSA and its PYSEC) into one finding id each.
`match_dependency_versions` turns the rows from `dependency_versions` into one finding
row per (repo-year, package, alias group), and `summarize_dependency_security` counts
them per repo-year into `sec_dep_*`, `sec_vuln_*` and `sec_mal_*` columns.

Three time rules say what could have been known: T0 known as of the dump, T1 published
before the year's window end, T3 published and a fixed release out before the window
end. Three flags say how sure the match is: affected at the inferred version, possibly
affected (some release in the possible range), certainly affected (every release).
"""

import json
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from packaging.version import InvalidVersion, Version

from .dependency_versions import ReleaseIndex, parse_timestamp, releases_in_range
from .imports import pep503_normalize

###############################################################################

Severity = Literal["critical", "high", "medium", "low", "unknown"]
TimeRule = Literal["t0", "t1", "t3"]
Flag = Literal["at_inferred", "possible", "certain"]

SEVERITIES: tuple[Severity, ...] = ("critical", "high", "medium", "low", "unknown")
TIME_RULES: tuple[TimeRule, ...] = ("t0", "t1", "t3")
FLAGS: tuple[Flag, ...] = ("at_inferred", "possible", "certain")

# Malicious releases filed without a MAL id or CWE-506 (e.g. the ultralytics miner).
MALICIOUS_HAND_LIST = frozenset({"PYSEC-2024-154"})

_GHSA_SEVERITY: dict[str, Severity] = {
    "CRITICAL": "critical",
    "HIGH": "high",
    "MODERATE": "medium",
    "MEDIUM": "medium",
    "LOW": "low",
}
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}

###############################################################################


@dataclass(frozen=True)
class OSVAffected:
    """One PyPI `affected[]` entry of one OSV record."""

    record_id: str
    group_id: str
    package: str
    published: datetime | None
    withdrawn: datetime | None
    versions: frozenset[str]
    # Each range is a list of (event kind, version or None for introduced "0").
    ranges: tuple[tuple[tuple[str, Version | None], ...], ...]
    fixed: tuple[str, ...]

    def affects(self, version: str) -> bool:
        """Whether this entry marks `version` as affected."""
        if version in self.versions:
            return True
        try:
            v = Version(version)
        except InvalidVersion:
            return False
        if any(_same_version(v, listed) for listed in self.versions):
            return True
        return any(_range_affects(events, v) for events in self.ranges)

    def live_at(self, at: datetime | None) -> bool:
        """Not withdrawn as of `at` (None means as of the dump)."""
        if self.withdrawn is None:
            return True
        return at is not None and self.withdrawn > at


@dataclass(frozen=True)
class OSVGroup:
    """An alias group: records describing the same vulnerability, counted once."""

    group_id: str
    member_ids: tuple[str, ...]
    known_at: datetime | None
    severity: Severity
    malicious: bool


def _same_version(v: Version, listed: str) -> bool:
    try:
        return Version(listed) == v
    except InvalidVersion:
        return False


def _range_affects(events: tuple[tuple[str, Version | None], ...], v: Version) -> bool:
    affected = False
    for kind, at in events:
        if kind == "introduced" and (at is None or at <= v):
            affected = True
        elif kind == "fixed" and at is not None and at <= v:
            affected = False
        elif kind == "last_affected" and at is not None and at < v:
            affected = False
    return affected


def _parse_range_events(
    raw_events: list[dict],
) -> tuple[tuple[str, Version | None], ...] | None:
    events: list[tuple[str, Version | None]] = []
    for event in raw_events:
        for kind in ("introduced", "fixed", "last_affected"):
            if kind not in event:
                continue
            value = str(event[kind])
            if kind == "introduced" and value == "0":
                events.append((kind, None))
                continue
            try:
                events.append((kind, Version(value)))
            except InvalidVersion:
                return None
    # Sorted ascending, with introduced "0" first.
    return tuple(sorted(events, key=lambda e: (e[1] is not None, e[1] or Version("0"))))


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _canonical_id(ids: Iterable[str]) -> str:
    def _rank(record_id: str) -> tuple[int, str]:
        for i, prefix in enumerate(("CVE-", "GHSA-", "PYSEC-", "MAL-")):
            if record_id.startswith(prefix):
                return i, record_id
        return 4, record_id

    return min(ids, key=_rank)


def _is_malicious_record(record: dict) -> bool:
    record_id = str(record.get("id", ""))
    if record_id.startswith("MAL-") or record_id in MALICIOUS_HAND_LIST:
        return True
    if any(str(a).startswith("MAL-") for a in record.get("aliases") or []):
        return True
    cwe_ids = (record.get("database_specific") or {}).get("cwe_ids") or []
    return "CWE-506" in cwe_ids


def malicious_pypi_versions(records: Iterable[dict]) -> list[tuple[str, str, str | None]]:
    """(package, version, published) for every explicit version in a malicious record."""
    out: list[tuple[str, str, str | None]] = []
    for record in records:
        if not _is_malicious_record(record):
            continue
        for affected in record.get("affected") or []:
            package = affected.get("package") or {}
            if package.get("ecosystem") != "PyPI":
                continue
            for version in affected.get("versions") or []:
                out.append(
                    (
                        pep503_normalize(str(package["name"])),
                        str(version),
                        record.get("published"),
                    )
                )
    return out


def iter_osv_zip(zip_path: str | Path) -> Iterable[dict]:
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            if name.endswith(".json"):
                yield json.loads(zf.read(name))


class OSVIndex:
    """The frozen OSV PyPI dump, indexed by package with alias groups collapsed."""

    def __init__(self, groups: dict[str, OSVGroup], by_package: dict[str, list[OSVAffected]]):
        self.groups = groups
        self.by_package = by_package

    @classmethod
    def from_zip(cls, zip_path: str | Path) -> "OSVIndex":
        """Load the frozen `osv-pypi-<date>.zip`."""
        return cls.from_records(iter_osv_zip(zip_path))

    @classmethod
    def from_records(cls, records: Iterable[dict]) -> "OSVIndex":  # noqa: C901
        """Build from parsed OSV records, collapsing alias groups."""
        records = list(records)
        uf = _UnionFind()
        for record in records:
            record_id = str(record["id"])
            uf.find(record_id)
            for alias in record.get("aliases") or []:
                uf.union(record_id, str(alias))

        members: dict[str, set[str]] = defaultdict(set)
        for node in list(uf.parent):
            members[uf.find(node)].add(node)

        record_by_id = {str(r["id"]): r for r in records}
        groups: dict[str, OSVGroup] = {}
        root_to_group: dict[str, str] = {}
        for root, ids in members.items():
            present = [record_by_id[i] for i in ids if i in record_by_id]
            if not present:
                continue
            group_id = _canonical_id(ids)
            root_to_group[root] = group_id

            dates = [parse_timestamp(r.get("published")) for r in present]
            dates += [
                parse_timestamp((r.get("database_specific") or {}).get("nvd_published_at"))
                for r in present
            ]
            known = [d for d in dates if d is not None]

            severity: Severity = "unknown"
            for r in present:
                raw = str((r.get("database_specific") or {}).get("severity") or "").upper()
                candidate = _GHSA_SEVERITY.get(raw)
                if candidate and _SEVERITY_RANK[candidate] < _SEVERITY_RANK[severity]:
                    severity = candidate

            groups[group_id] = OSVGroup(
                group_id=group_id,
                member_ids=tuple(sorted(str(r["id"]) for r in present)),
                known_at=min(known) if known else None,
                severity=severity,
                malicious=any(_is_malicious_record(r) for r in present),
            )

        by_package: dict[str, list[OSVAffected]] = defaultdict(list)
        for record in records:
            record_id = str(record["id"])
            group_id = root_to_group[uf.find(record_id)]
            for affected in record.get("affected") or []:
                package = affected.get("package") or {}
                if package.get("ecosystem") != "PyPI":
                    continue
                ranges = []
                fixed: list[str] = []
                for rng in affected.get("ranges") or []:
                    if rng.get("type") not in ("ECOSYSTEM", "SEMVER"):
                        continue
                    parsed = _parse_range_events(rng.get("events") or [])
                    if parsed is not None:
                        ranges.append(parsed)
                    fixed += [str(e["fixed"]) for e in rng.get("events") or [] if "fixed" in e]
                name = pep503_normalize(str(package["name"]))
                by_package[name].append(
                    OSVAffected(
                        record_id=record_id,
                        group_id=group_id,
                        package=name,
                        published=parse_timestamp(record.get("published")),
                        withdrawn=parse_timestamp(record.get("withdrawn")),
                        versions=frozenset(str(v) for v in affected.get("versions") or []),
                        ranges=tuple(ranges),
                        fixed=tuple(fixed),
                    )
                )
        return cls(groups, dict(by_package))


###############################################################################
# Matching


def _flags(
    entries: list[OSVAffected], inferred: str, candidates: list[str]
) -> dict[Flag, bool]:
    if not entries:
        return {"at_inferred": False, "possible": False, "certain": False}
    # A version counts as affected if any member of the alias group says so.
    hits = [any(e.affects(v) for e in entries) for v in candidates]
    return {
        "at_inferred": any(e.affects(inferred) for e in entries),
        "possible": any(hits),
        "certain": bool(hits) and all(hits),
    }


def match_dependency_versions(  # noqa: C901
    version_rows: Iterable[Mapping],
    osv: OSVIndex,
    releases: ReleaseIndex,
) -> list[dict]:
    """
    Match inferred dependency versions against the frozen OSV dump.

    One row per (repo-year, package, alias group) with any T0 flag set. Time rules:
    T0 known today, T1 known before the window end, T3 known and a fix released
    before the window end. Flags: vulnerable at the inferred version, possibly
    vulnerable (some release in the range), certainly vulnerable (every release).
    """
    out: list[dict] = []
    for row in version_rows:
        if row.get("ecosystem") != "pypi" or row.get("version_inferred") is None:
            continue
        package = str(row["package"])
        entries = osv.by_package.get(package)
        if not entries:
            continue

        inferred = str(row["version_inferred"])
        window_end: datetime = row["window_end"]
        in_range = releases_in_range(
            package,
            row.get("constraint"),
            row.get("version_lower"),
            row.get("version_upper"),
            window_end,
            releases,
        )
        candidates = [r.version_str for r in in_range] or [inferred]

        by_group: dict[str, list[OSVAffected]] = defaultdict(list)
        for entry in entries:
            by_group[entry.group_id].append(entry)

        for group_id, group_entries in by_group.items():
            group = osv.groups[group_id]
            t0_entries = [e for e in group_entries if e.live_at(None)]
            t0 = _flags(t0_entries, inferred, candidates)
            if not any(t0.values()):
                continue

            known_at_snapshot = group.known_at is not None and group.known_at < window_end
            t1_entries = (
                [e for e in group_entries if e.live_at(window_end)] if known_at_snapshot else []
            )
            t1 = _flags(t1_entries, inferred, candidates)

            fix_dates = []
            for fixed in {f for e in group_entries for f in e.fixed}:
                try:
                    fixed_version = Version(fixed)
                except InvalidVersion:
                    continue
                release = releases.get(package, fixed_version)
                if release is not None and fixed_version > Version(inferred):
                    fix_dates.append(release.first_upload)
            fixed_available_at = min(fix_dates) if fix_dates else None
            fixable = fixed_available_at is not None and fixed_available_at < window_end
            t3 = {k: v and fixable for k, v in t1.items()}

            member_votes = {e.affects(inferred) for e in t0_entries}
            finding = {
                "repository_url": row["repository_url"],
                "timepoint_year": row["timepoint_year"],
                "target_commit_hash": row.get("target_commit_hash"),
                "tool": "osv-match",
                "scope": "dependency",
                "finding_id": group_id,
                "member_ids": ";".join(group.member_ids),
                "family": "malicious" if group.malicious else "vuln",
                "package": package,
                "version": inferred,
                "version_source": row.get("version_source"),
                "inferred_date_source": row.get("inferred_date_source"),
                "severity": group.severity,
                "known_at": group.known_at,
                "fixed_available_at": fixed_available_at,
                "fix_disagreement": len(member_votes) > 1,
            }
            for rule, flags in (("t0", t0), ("t1", t1), ("t3", t3)):
                for flag, value in flags.items():
                    finding[f"{rule}_{flag}"] = value
            out.append(finding)
    return out


def _empty_summary() -> dict:
    summary: dict = {
        "sec_dep_package_count": 0,
        "sec_dep_pypi_package_count": 0,
        "sec_dep_anchor_precision_year_count": 0,
    }
    for source in ("lockfile", "exact_pin", "carried_pin", "anchor", "reanchor", "unresolved"):
        summary[f"sec_dep_version_source_{source}_count"] = 0
    for rule in TIME_RULES:
        for flag in FLAGS:
            summary[f"sec_vuln_{rule}_{flag}_count"] = 0
            for severity in SEVERITIES:
                summary[f"sec_vuln_{rule}_{flag}_{severity}_count"] = 0
    for rule in ("t0", "t1"):
        for flag in FLAGS:
            summary[f"sec_mal_{rule}_{flag}_count"] = 0
    return summary


def _count_finding(summary: dict, finding: Mapping, rule: str, flag: str) -> None:
    if finding["family"] == "malicious":
        if rule != "t3":
            summary[f"sec_mal_{rule}_{flag}_count"] += 1
        return
    summary[f"sec_vuln_{rule}_{flag}_count"] += 1
    summary[f"sec_vuln_{rule}_{flag}_{finding['severity']}_count"] += 1


def summarize_dependency_security(
    version_rows: Iterable[Mapping],
    findings: Iterable[Mapping],
) -> list[dict]:
    """Per repo-year `sec_dep_*`, `sec_vuln_*` and `sec_mal_*` columns."""
    summaries: dict[tuple[str, int], dict] = {}

    for row in version_rows:
        key = (str(row["repository_url"]), int(row["timepoint_year"]))
        summary = summaries.setdefault(key, _empty_summary())
        summary["sec_dep_package_count"] += 1
        if row.get("ecosystem") == "pypi":
            summary["sec_dep_pypi_package_count"] += 1
        source = str(row.get("version_source"))
        bucket = "unresolved" if source.startswith("unresolved") else source
        summary[f"sec_dep_version_source_{bucket}_count"] += 1
        if row.get("anchor_precision") == "year":
            summary["sec_dep_anchor_precision_year_count"] += 1

    # Count each alias group once per repo-year, rule and flag.
    seen: set[tuple] = set()
    for finding in findings:
        key = (str(finding["repository_url"]), int(finding["timepoint_year"]))
        summary = summaries.setdefault(key, _empty_summary())
        for rule in TIME_RULES:
            for flag in FLAGS:
                dedupe = (key, finding["finding_id"], rule, flag)
                if finding.get(f"{rule}_{flag}") and dedupe not in seen:
                    seen.add(dedupe)
                    _count_finding(summary, finding, rule, flag)

    return [
        {"repository_url": url, "timepoint_year": year, **summary}
        for (url, year), summary in summaries.items()
    ]
