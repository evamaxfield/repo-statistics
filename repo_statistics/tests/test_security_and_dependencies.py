#!/usr/bin/env python

"""Pure-function tests for version inference, OSV matching and the ML pass."""

from datetime import UTC, datetime

from packaging.specifiers import SpecifierSet

from repo_statistics.dependency_versions import (
    ReleaseIndex,
    exact_pin,
    infer_dependency_versions,
    parse_constraint,
)
from repo_statistics.imports import _categorize, import_name_to_package
from repo_statistics.osv import OSVIndex, match_dependency_versions
from repo_statistics.security import find_ml_patterns, secret_family, torch_load_is_unsafe

###############################################################################

REPO = "https://github.com/example/repo"


def _dt(year: int, month: int = 1, day: int = 1) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


def _releases() -> ReleaseIndex:
    return ReleaseIndex.from_rows(
        [
            {"name": "pkg", "version": "1.0", "first_upload": _dt(2019)},
            {"name": "pkg", "version": "1.1", "first_upload": _dt(2020)},
            {"name": "pkg", "version": "2.0rc1", "first_upload": _dt(2020, 6)},
            {"name": "pkg", "version": "2.0", "first_upload": _dt(2021)},
            {"name": "pkg", "version": "2.1", "first_upload": _dt(2022)},
        ]
    )


def _event(sha: str, at: datetime, change: str, requirement: str, kind: str = "manifest"):
    return {
        "repository_url": REPO,
        "commit_sha": sha,
        "committed_at": at.isoformat(),
        "manifest_path": "requirements.txt" if kind == "manifest" else "poetry.lock",
        "manifest_kind": kind,
        "ecosystem": "pypi",
        "name": "pkg",
        "change_type": change,
        "requirement": requirement,
    }


def _dep(year: int, requirement: str, kind: str = "manifest") -> dict:
    return {
        "repository_url": REPO,
        "timepoint_year": year,
        "target_commit_hash": f"t{year}",
        "name": "pkg",
        "ecosystem": "pypi",
        "requirement": requirement,
        "manifest_path": "requirements.txt",
        "manifest_kind": kind,
    }


def _window_ends(*years: int) -> dict:
    return {(REPO, y): _dt(y, 12, 31) for y in years}


def _by_year(rows: list[dict]) -> dict[int, dict]:
    return {r["timepoint_year"]: r for r in rows}


def test_parse_constraint_and_exact_pin() -> None:
    assert exact_pin(SpecifierSet("==1.2.3")) == "1.2.3"
    assert exact_pin(SpecifierSet("==1.*")) is None
    assert exact_pin(SpecifierSet(">=1.0")) is None
    assert str(parse_constraint("1.2")) == "==1.2"
    assert str(parse_constraint(None)) == ""
    assert parse_constraint("^abc") is None


def test_poetry_caret_and_tilde_constraints() -> None:
    cases = {
        "^1.2.3": ">=1.2.3,<2.0.0",
        "^0.2.3": ">=0.2.3,<0.3.0",
        "^0.0.3": ">=0.0.3,<0.0.4",
        "^1.2": ">=1.2,<2.0",
        "^1": ">=1,<2",
        "^0": ">=0,<1",
        "~1.2.3": ">=1.2.3,<1.3.0",
        "~1.2": ">=1.2,<1.3",
        "~1": ">=1,<2",
        "~1.2.*": ">=1.2,<1.3",
        "^1.2, !=1.4.0": ">=1.2,<2.0,!=1.4.0",
        "~=1.2": "~=1.2",
    }
    for poetry, expected in cases.items():
        assert parse_constraint(poetry) == SpecifierSet(expected), poetry
    caret = parse_constraint("^1.2.3")
    assert caret is not None and not caret.contains("2.0.0")


def test_anchor_carries_forward_and_range_grows() -> None:
    events = [_event("a", _dt(2020, 3), "added", "")]
    deps = [_dep(2020, ""), _dep(2022, "")]
    rows = _by_year(
        infer_dependency_versions(deps, _window_ends(2020, 2022), events, _releases())
    )
    assert rows[2020]["version_inferred"] == "1.1"
    assert rows[2020]["version_source"] == "anchor"
    assert rows[2020]["anchor_precision"] == "commit"
    assert rows[2022]["version_inferred"] == "1.1"
    assert rows[2022]["version_upper"] == "2.1"
    assert rows[2022]["versions_in_range"] == 3


def test_dropped_pin_is_carried_and_tightened_spec_reanchors() -> None:
    events = [
        _event("a", _dt(2020, 3), "added", "==1.0"),
        _event("b", _dt(2021, 3), "modified", ""),
        _event("c", _dt(2022, 3), "modified", ">=2.1"),
    ]
    deps = [_dep(2020, "==1.0"), _dep(2021, ""), _dep(2022, ">=2.1")]
    rows = _by_year(
        infer_dependency_versions(deps, _window_ends(2020, 2021, 2022), events, _releases())
    )
    assert rows[2020]["version_source"] == "exact_pin"
    assert rows[2021]["version_source"] == "carried_pin"
    assert rows[2021]["version_inferred"] == "1.0"
    assert rows[2022]["version_source"] == "reanchor"
    assert rows[2022]["version_inferred"] == "2.1"
    assert rows[2022]["anchor_commit"] == "c"


def test_year_precision_fallback_without_history() -> None:
    deps = [_dep(2021, "<2")]
    rows = infer_dependency_versions(deps, _window_ends(2021), [], _releases())
    assert rows[0]["version_inferred"] == "1.1"
    assert rows[0]["anchor_precision"] == "year"


def _osv_index() -> OSVIndex:
    return OSVIndex.from_records(
        [
            {
                "id": "GHSA-xxxx",
                "aliases": ["CVE-2021-1"],
                "published": "2021-06-01T00:00:00Z",
                "database_specific": {"severity": "HIGH"},
                "affected": [
                    {
                        "package": {"ecosystem": "PyPI", "name": "pkg"},
                        "ranges": [
                            {
                                "type": "ECOSYSTEM",
                                "events": [{"introduced": "0"}, {"fixed": "2.0"}],
                            }
                        ],
                    }
                ],
            },
            {
                "id": "PYSEC-2026-1",
                "aliases": ["CVE-2021-1"],
                "published": "2026-07-01T00:00:00Z",
                "affected": [
                    {
                        "package": {"ecosystem": "PyPI", "name": "pkg"},
                        "ranges": [
                            {
                                "type": "ECOSYSTEM",
                                "events": [{"introduced": "0"}, {"fixed": "2.1"}],
                            }
                        ],
                    }
                ],
            },
        ]
    )


def test_osv_alias_groups_and_time_rules() -> None:
    osv = _osv_index()
    assert len(osv.groups) == 1
    group = next(iter(osv.groups.values()))
    assert group.group_id == "CVE-2021-1"
    assert group.known_at == _dt(2021, 6, 1)
    assert group.severity == "high"

    releases = _releases()
    events = [_event("a", _dt(2020, 3), "added", "")]
    deps = [_dep(2020, ""), _dep(2022, "")]
    versions = infer_dependency_versions(deps, _window_ends(2020, 2022), events, releases)
    findings = _by_year(match_dependency_versions(versions, osv, releases))

    assert findings[2020]["t0_at_inferred"] is True
    assert findings[2020]["t1_at_inferred"] is False
    assert findings[2022]["t1_at_inferred"] is True
    assert findings[2022]["t1_possible"] is True
    # 2.0 is affected per PYSEC (fixed 2.1), so only 2.1 in the range is clean.
    assert findings[2022]["t0_certain"] is False
    assert findings[2022]["t3_at_inferred"] is True
    assert findings[2022]["fix_disagreement"] is False


def test_ml_patterns() -> None:
    source = (
        "import torch as th\n"
        "from joblib import load\n"
        "import numpy as np\n"
        "th.load('a')\n"
        "th.load('b', weights_only=True)\n"
        "th.load('c', weights_only=False)\n"
        "load('m.pkl')\n"
        "np.load('x.npy', allow_pickle=True)\n"
        "np.load('y.npy')\n"
        "AutoModel.from_pretrained('m', trust_remote_code=True)\n"
    )
    hits = find_ml_patterns(source)
    assert hits is not None
    assert hits.count("ml-torch-load-weights-only-missing") == 1
    assert hits.count("ml-torch-load-weights-only-true") == 1
    assert hits.count("ml-torch-load-weights-only-false") == 1
    assert hits.count("ml-pickle-load") == 2
    assert hits.count("ml-trust-remote-code") == 1
    assert find_ml_patterns("print 'python 2'\n") is None


def test_torch_load_rule_and_secret_families() -> None:
    assert torch_load_is_unsafe("ml-torch-load-weights-only-missing", "2.5.1")
    assert not torch_load_is_unsafe("ml-torch-load-weights-only-missing", "2.6.0")
    assert torch_load_is_unsafe("ml-torch-load-weights-only-missing", None)
    assert torch_load_is_unsafe("ml-torch-load-weights-only-missing", "not-a-version")
    assert torch_load_is_unsafe("ml-torch-load-weights-only-false", "2.7.0")
    assert torch_load_is_unsafe("ml-torch-load-weights-only-false", None)
    assert not torch_load_is_unsafe("ml-torch-load-weights-only-true", None)
    assert secret_family("openai-api-key") == "ai_provider"
    assert secret_family("aws-access-token") == "cloud"
    assert secret_family("github-pat") == "code_host"
    assert secret_family("generic-api-key") == "generic"
    assert secret_family("slack-bot-token") == "other_service"


def test_import_categories_and_mapping() -> None:
    raw = (frozenset({"os", "json"}), frozenset({"numpy", "mypkg"}), frozenset({"utils"}))
    categories = _categorize(raw, repo_modules={"mypkg", "json"})
    assert categories == {
        "os": "stdlib",
        "json": "first_party",
        "numpy": "third_party",
        "mypkg": "first_party",
        "utils": "first_party",
    }
    alternates = {"sklearn": "scikit-learn", "scikitlearn": "scikit-learn"}
    assert import_name_to_package("sklearn", alternates) == (
        "scikit-learn",
        "rs_graph_alternates",
    )
    assert import_name_to_package("PIL", None, {"PIL": "Pillow"}) == ("pillow", "pipreqs")
    assert import_name_to_package("Foo_Bar") == ("foo-bar", "pep503_identity")
