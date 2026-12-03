#!/usr/bin/env python

"""The function parser copied from sci-soft-models must match the original."""

from pathlib import Path

import pytest

from repo_statistics.code_sampling import (
    parse_python_functions_from_source,
    parse_python_source_file,
)

###############################################################################

FIXTURE_SOURCE = '''\
import functools


def top_level(a, b):
    """Docstring."""
    return a + b


async def fetch(url):
    await something(url)
    return url


@functools.cache
def decorated(x):
    def inner(y):
        return y * 2

    return inner(x)


class Model:
    def __init__(self):
        self.x = 1

    @property
    def value(self):
        return self.x

    class Nested:
        def deep(self):
            pass


if True:
    def conditional():
        return 1

try:
    def in_try():
        return 2
except Exception:
    pass

lam = lambda z: z
'''


def test_parser_matches_sci_soft_models(tmp_path: Path) -> None:
    ssm = pytest.importorskip("sci_soft_models.ai_detection_clf.main")
    fixture = tmp_path / "fixture_module.py"
    fixture.write_text(FIXTURE_SOURCE)

    ours = parse_python_source_file(fixture)
    assert ours == ssm.parse_python_source_file(fixture)
    assert "fixture_module.Model.Nested.deep" in ours

    for source in (FIXTURE_SOURCE, "def broken(:\n    pass\n", ""):
        assert parse_python_functions_from_source(
            source, "m"
        ) == ssm.parse_python_functions_from_source(source, "m")
