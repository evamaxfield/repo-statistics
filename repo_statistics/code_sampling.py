#!/usr/bin/env python

"""
Code sampling: pick the Python code units a repo-year is judged on, without any models.

Input is a checkout at the target commit and, for new code, the previous year-end
commit. The checkout is copied with notebooks converted to `.py` scripts, and only
"core" files are eligible (not tests, docs, examples, data, packaging or vendored code).

Output is a `CodeSample`:

- snapshot units: N functions (drawn from K randomly chosen candidate files) and N whole
  files from the core files at the target commit;
- new-code units: whole new files, the added lines of modified files, and functions with
  at least one added line, all from the code added since the base commit;
- the `ai_detection_*` sample-count columns.

`ai_detection.py` scores these units with the classifiers. Nothing here reads a score,
so the same seed draws the same units with or without the models.
"""

import ast
import hashlib
import logging
import random
import re
import shutil
import subprocess
import textwrap
import time
from collections.abc import Callable, Collection, Generator, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from fnmatch import fnmatch
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from git import Repo

from .utils import AnalysisTimeoutError, Deadline, checked_subprocess_timeout
from .vendor import in_vendor_dir

###############################################################################

log = logging.getLogger(__name__)

###############################################################################
# Which files are "core" source code

_NON_CORE_DIR_NAMES = frozenset(
    {
        "tests",
        "test",
        "tutorial",
        "tutorials",
        "example",
        "examples",
        "docs",
        "doc",
        "vignettes",
        "data",
    }
)
_PACKAGING_FILENAMES = frozenset(
    {
        "setup.py",
        "setup.cfg",
        "conftest.py",
        "_version.py",
        "pyproject.toml",
        "MANIFEST.in",
        "__init__.py",
        "__version__.py",
    }
)
_TEST_FILENAME_PATTERNS = ("test_*", "*_test", "test-*")

# K: candidate files parsed per repo-year to pool functions for the function sample.
CANDIDATE_FILE_COUNT = 100
# Units shorter than these are dropped before sampling: the 5th percentile of line counts
# in the training data (paigsf/codet-m4 functions, codemirage files).
MIN_FUNCTION_LINE_COUNT = 3
MIN_FILE_LINE_COUNT = 50


def is_core_python_file(rel: PurePosixPath, exclude_vendor_dirs: bool = True) -> bool:
    """Whether a repo-relative `.py` path is core source code."""
    if any(part.lower() in _NON_CORE_DIR_NAMES for part in rel.parts[:-1]):
        return False
    if exclude_vendor_dirs and in_vendor_dir(rel):
        return False
    if rel.name in _PACKAGING_FILENAMES:
        return False
    return not any(fnmatch(rel.name.lower(), pattern) for pattern in _TEST_FILENAME_PATTERNS)


def _relpath(path: Path, root: Path) -> PurePosixPath:
    return PurePosixPath(path.relative_to(root).as_posix())


def _core_python_files(root: Path) -> list[Path]:
    """Core `.py` files under `root`, vendored ones included, sorted by relative path."""
    files = [
        f
        for f in root.rglob("*.py")
        if f.is_file() and is_core_python_file(_relpath(f, root), exclude_vendor_dirs=False)
    ]
    # rglob order depends on the filesystem; sorting makes a seed reproduce the sample.
    return sorted(files, key=lambda f: f.relative_to(root).as_posix())


###############################################################################
# Function parser, copied from sci_soft_models.ai_detection_clf so sampling never
# imports torch. tests/test_parser_parity.py checks the two agree.


def _iter_functions(
    tree: ast.Module, name_prefix: str
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Yield (`prefix.Class.func` key, node) per function; never descends into functions."""

    def _walk(
        nodes: list[ast.AST], path: list[str]
    ) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
        for node in nodes:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                yield f"{name_prefix}.{'.'.join([*path, node.name])}", node
            elif isinstance(node, ast.ClassDef):
                yield from _walk(list(ast.iter_child_nodes(node)), [*path, node.name])
            else:
                yield from _walk(list(ast.iter_child_nodes(node)), path)

    yield from _walk(list(ast.iter_child_nodes(tree)), [])


def parse_python_functions_from_source(source_text: str, name_prefix: str) -> dict[str, str]:
    """Map each function's key to its dedented source; empty on a syntax error."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return {}
    lines = source_text.splitlines(keepends=True)
    return {
        key: textwrap.dedent("".join(lines[node.lineno - 1 : node.end_lineno]))
        for key, node in _iter_functions(tree, name_prefix)
    }


def parse_python_source_file(filepath: Path | str) -> dict[str, str]:
    """Extract every function definition from a Python file, keyed by file stem."""
    filepath = Path(filepath)
    return parse_python_functions_from_source(filepath.read_text(), name_prefix=filepath.stem)


def _function_line_spans(text: str, name_prefix: str) -> dict[str, tuple[int, int]]:
    """(first, last) line of each function, keyed like `parse_python_functions_from_source`."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    return {
        key: (node.lineno, node.end_lineno or node.lineno)
        for key, node in _iter_functions(tree, name_prefix)
    }


###############################################################################
# Converted copy of the checkout


@dataclass
class ConvertedPythonTree:
    """A `.git`-free copy of a checkout with notebooks converted to `.py` scripts."""

    path: Path
    # Repo-relative notebook path -> its converted script.
    notebook_scripts: dict[str, Path]
    # Repo-relative posix paths of the converted scripts.
    notebook_script_paths: set[str]


@contextmanager
def converted_python_tree(repo_dir: Path) -> Generator[ConvertedPythonTree]:
    """Yield a temporary converted copy of `repo_dir`; removed on exit."""
    try:
        from nb_to_src import convert_directory
    except ImportError as e:
        raise ImportError(
            f"Missing required dependency for notebook conversion: {e.name}. "
            "Please install with 'pip install repo-statistics[code-sampling]'."
        ) from e

    with TemporaryDirectory() as tmpdir:
        temp_dir = Path(tmpdir) / "repo"
        shutil.copytree(repo_dir, temp_dir, ignore=shutil.ignore_patterns(".git"))
        conversion = convert_directory(temp_dir, recursive=True, show_progress=False)
        resolved = temp_dir.resolve()
        notebook_scripts = {
            src.relative_to(resolved).as_posix(): script
            for src, script in conversion.converted.items()
            if src.suffix == ".ipynb"
        }
        yield ConvertedPythonTree(
            path=temp_dir,
            notebook_scripts=notebook_scripts,
            notebook_script_paths={
                script.relative_to(resolved).as_posix() for script in notebook_scripts.values()
            },
        )


###############################################################################
# Code units


@dataclass
class CodeUnit:
    """One sampled piece of code: a function, a whole file, or a file's added lines."""

    text: str
    # "snapshot", or for new code "new_file", "added_lines" or "changed_function".
    scope: str
    # "function", "file" or "snippet".
    unit_type: str
    # Repo-relative; a notebook's path is its converted script's (`a/b.py`).
    file_path: str
    from_notebook: bool
    function_name: str | None = None
    # Defaults to the text's line count; a snippet passes its added-line count.
    line_count: int | None = None
    # Share of a changed function's non-blank lines that were added.
    changed_line_fraction: float | None = None
    unit_hash: str = field(init=False)

    def __post_init__(self) -> None:
        """Hash the text and default the line count."""
        self.unit_hash = hashlib.sha256(self.text.encode()).hexdigest()[:16]
        if self.line_count is None:
            self.line_count = len(self.text.splitlines())

    def manifest_row(
        self, base_commit_hash: str | None, target_commit_hash: str | None
    ) -> dict:
        """Return the unit's metadata row (everything but the text)."""
        return {
            "scope": self.scope,
            "unit_type": self.unit_type,
            "file_path": self.file_path,
            "from_notebook": self.from_notebook,
            "function_name": self.function_name,
            "unit_hash": self.unit_hash,
            "line_count": self.line_count,
            "changed_line_fraction": self.changed_line_fraction,
            "base_commit_hash": base_commit_hash,
            "target_commit_hash": target_commit_hash,
        }


# Units keyed by granularity: "function" or "file" (whole files and added-line snippets).
UnitsByGranularity = dict[str, list[CodeUnit]]

# Optional hook that scores one scope's units ("snapshot" or "new_code") under a deadline
# and returns {combo_key: [{"label", "score"}, ...]} aligned with that combo's units.
UnitScorer = Callable[[str, UnitsByGranularity, Deadline | None], dict[str, list[dict]]]


###############################################################################
# Snapshot sampling


def _sample_snapshot_files(
    rng: random.Random,
    core_files: list[Path],
    sample_size: int,
    tree: ConvertedPythonTree,
) -> list[CodeUnit]:
    """Draw N files and keep those above the file line floor."""
    units: list[CodeUnit] = []
    for f in rng.sample(core_files, min(sample_size, len(core_files))):
        try:
            text = f.read_text()
        except (OSError, UnicodeDecodeError) as e:
            log.debug(f"Failed to read {f} for code sampling: {e}")
            continue
        if len(text.splitlines()) < MIN_FILE_LINE_COUNT:
            continue
        rel = f.relative_to(tree.path).as_posix()
        units.append(CodeUnit(text, "snapshot", "file", rel, rel in tree.notebook_script_paths))
    return units


def _sample_snapshot_functions(
    rng: random.Random,
    core_files: list[Path],
    sample_size: int,
    tree: ConvertedPythonTree,
    deadline: Deadline | None,
) -> tuple[list[CodeUnit], int, int]:
    """
    Draw K candidate files, pool their functions above the line floor, then draw N.

    Parsing only K files bounds the cost regardless of repo size. Returns the sampled
    units, the candidate file count and the pooled function count.
    """
    candidate_files = rng.sample(core_files, min(CANDIDATE_FILE_COUNT, len(core_files)))
    pooled: list[CodeUnit] = []
    for f in candidate_files:
        if deadline is not None:
            deadline.check()
        try:
            functions = parse_python_source_file(f)
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as e:
            log.debug(f"Failed to parse {f} for code sampling: {e}")
            continue
        rel = f.relative_to(tree.path).as_posix()
        from_notebook = rel in tree.notebook_script_paths
        pooled.extend(
            CodeUnit(text, "snapshot", "function", rel, from_notebook, name)
            for name, text in functions.items()
            if len(text.splitlines()) >= MIN_FUNCTION_LINE_COUNT
        )
    sampled = rng.sample(pooled, min(sample_size, len(pooled)))
    return sampled, len(candidate_files), len(pooled)


###############################################################################
# New-code sampling: the code added between the base commit (previous year-end) and the
# target commit.


class _ChangedFile(NamedTuple):
    """One `git diff --name-status` entry, keyed elsewhere by its new path."""

    # First letter of git's status: "A" added, "M" modified, "R" renamed.
    status: str
    old_path: str

    @property
    def is_added(self) -> bool:
        return self.status == "A"


def _is_notebook(rel: str) -> bool:
    return rel.endswith(".ipynb")


def _as_script_relpath(rel: str) -> str:
    """Map a notebook path to its converted script (`a/b.ipynb` -> `a/b.py`)."""
    return rel[: -len(".ipynb")] + ".py" if _is_notebook(rel) else rel


def _split_lines(text: str) -> list[str]:
    """Split on newlines only, so line numbers match git's."""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def _run_git(args: list[str], cwd: Path, deadline: Deadline) -> str:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        check=True,
        timeout=checked_subprocess_timeout(deadline, 60),
    ).stdout


def _parse_name_status(output: str) -> dict[str, _ChangedFile]:
    """Parse `git diff --name-status -z` into {new_path: _ChangedFile}."""
    tokens = output.split("\0")
    parsed: dict[str, _ChangedFile] = {}
    i = 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        # Renames and copies carry two paths (old, then new); everything else carries one.
        if status[0] in "RC":
            parsed[tokens[i + 2]] = _ChangedFile(status[0], tokens[i + 1])
            i += 3
        else:
            parsed[tokens[i + 1]] = _ChangedFile(status[0], tokens[i + 1])
            i += 2
    return parsed


def _parse_numstat(output: str) -> dict[str, int]:
    """Parse `git diff --numstat -z` into {new_path: added line count}."""
    tokens = output.split("\0")
    parsed: dict[str, int] = {}
    i = 0
    while i < len(tokens) and tokens[i]:
        added, _, path = tokens[i].split("\t", 2)
        # A rename leaves the path empty and puts the old and new paths in the next tokens.
        if path:
            i += 1
        else:
            path = tokens[i + 2]
            i += 3
        # Binary files report "-" instead of a count.
        parsed[path] = int(added) if added.isdigit() else 0
    return parsed


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _added_lines_by_file(diff_output: str) -> dict[str, set[int]]:
    """Collect added line numbers (in the new file) per path from a `git diff -U0` patch."""
    added_by_file: dict[str, set[int]] = {}
    # Added-line set of the file being read; None while skipping a file.
    current: set[int] | None = None
    # Lines still to read in the current hunk, and the new-file number of the next added line.
    old_left = new_left = next_new = 0
    for line in diff_output.split("\n"):
        if old_left > 0 and line.startswith("-"):
            old_left -= 1
        elif new_left > 0 and line.startswith("+"):
            if current is not None:
                current.add(next_new)
            next_new += 1
            new_left -= 1
        elif line.startswith("\\"):
            # "\ No newline at end of file"
            continue
        elif line.startswith("+++ "):
            # Git tab-terminates header names that contain spaces.
            name = line[4:].rstrip("\t")
            # Quoted paths (tabs, quotes, newlines in the name) are skipped.
            current = (
                added_by_file.setdefault(name[2:], set()) if name.startswith("b/") else None
            )
        elif match := _HUNK_HEADER_RE.match(line):
            # "@@ -a[,b] +c[,d] @@": b lines removed, d lines added from line c; counts
            # default to 1.
            old_left = int(match[1]) if match[1] is not None else 1
            next_new = int(match[2])
            new_left = int(match[3]) if match[3] is not None else 1
    return added_by_file


def _whitespace_insensitive_added_lines(old_text: str, new_text: str) -> set[int]:
    """Lines of `new_text` inserted or replaced relative to `old_text`, like `git diff -w`."""

    def _strip(text: str) -> list[str]:
        return ["".join(line.split()) for line in _split_lines(text)]

    matcher = SequenceMatcher(None, _strip(old_text), _strip(new_text), autojunk=False)
    added: set[int] = set()
    for tag, _, _, new_start, new_end in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            added.update(range(new_start + 1, new_end + 1))
    return added


def _notebook_added_lines(
    notebooks: dict[str, tuple[str, str]],
    base_commit: str,
    repo_dir: Path,
    deadline: Deadline,
) -> dict[str, set[int]]:
    """
    Return added lines of modified notebooks, from {rel: (old path, new script text)}.

    Git's own diff is over notebook JSON, so each base-commit notebook is converted and
    its script diffed against the new script instead.
    """
    added_by_file: dict[str, set[int]] = {}
    with TemporaryDirectory() as tmpdir:
        tmp_dir = Path(tmpdir)
        out_dir = tmp_dir / "out"

        # Write each notebook's base-commit JSON under a unique temp name.
        old_notebook_files: dict[str, Path] = {}
        for i, (rel, (old_path, _)) in enumerate(notebooks.items()):
            old_file = tmp_dir / f"nb{i}.ipynb"
            old_file.write_text(
                _run_git(["show", f"{base_commit}:{old_path}"], repo_dir, deadline),
                encoding="utf-8",
            )
            old_notebook_files[rel] = old_file

        # One nbconvert call for all of them; nb_to_src uses the same exporter, so the old
        # and new scripts are formatted alike.
        subprocess.run(
            [
                "jupyter",
                "nbconvert",
                "--to",
                "script",
                "--output-dir",
                str(out_dir),
                *map(str, old_notebook_files.values()),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=checked_subprocess_timeout(deadline, 120),
        )

        for rel, old_file in old_notebook_files.items():
            old_script = out_dir / f"{old_file.stem}.py"
            # No .py output: the old version failed to convert or isn't a Python notebook.
            if old_script.exists():
                added_by_file[rel] = _whitespace_insensitive_added_lines(
                    old_script.read_text(), notebooks[rel][1]
                )
    return added_by_file


def _added_lines_text(lines: list[str], added: set[int]) -> tuple[str, int]:
    """
    Join the added lines in file order, with one blank line between separate hunks.

    Returns the snippet and its added-line count (separators not counted).
    """
    added_in_file = sorted(n for n in added if 1 <= n <= len(lines))
    out: list[str] = []
    previous: int | None = None
    for number in added_in_file:
        if previous is not None and number != previous + 1:
            out.append("")
        out.append(lines[number - 1])
        previous = number
    return "\n".join(out) + "\n", len(added_in_file)


def _changed_line_fraction(lines: list[str], added: set[int], start: int, end: int) -> float:
    """Share of a span's non-blank lines that were added."""
    nonblank = [n for n in range(start, min(end, len(lines)) + 1) if lines[n - 1].strip()]
    if not nonblank:
        return 0.0
    return sum(1 for n in nonblank if n in added) / len(nonblank)


def _find_changed_core_files(
    base_commit: str,
    target_commit: str,
    repo_dir: Path,
    deadline: Deadline,
    exclude_vendor_dirs: bool,
) -> tuple[dict[str, _ChangedFile], dict[str, int]]:
    """Core .py/.ipynb files that gained code since the base, plus every file's numstat."""
    pathspec = ["--", "*.py", "*.ipynb"]
    # Added, modified and renamed files, with each one's path at the base commit.
    name_status = _parse_name_status(
        _run_git(
            [
                *["diff", "--name-status", "-z", "-M", "--diff-filter=AMR"],
                *[base_commit, target_commit, *pathspec],
            ],
            repo_dir,
            deadline,
        )
    )
    # Added-line counts that ignore whitespace; whitespace-only edits are left out entirely.
    added_line_counts = _parse_numstat(
        _run_git(
            ["diff", "--numstat", "-z", "-M", "-w", base_commit, target_commit, *pathspec],
            repo_dir,
            deadline,
        )
    )

    changed: dict[str, _ChangedFile] = {}
    for rel, change in name_status.items():
        added = added_line_counts.get(rel)
        # Whitespace-only edits (no numstat entry) and pure renames (0 added) drop out.
        if added is None or (not change.is_added and added == 0):
            continue
        if is_core_python_file(PurePosixPath(_as_script_relpath(rel)), exclude_vendor_dirs):
            changed[rel] = change
    return changed, added_line_counts


def _read_target_texts(
    rels: list[str],
    tree: ConvertedPythonTree,
    deadline: Deadline,
) -> tuple[dict[str, str], dict[str, Path]]:
    """
    Each file's target-commit text from the converted copy (a notebook's script).

    Returns {rel: text} and {rel: script path}, skipping unreadable files.
    """
    texts: dict[str, str] = {}
    script_paths: dict[str, Path] = {}
    for rel in rels:
        deadline.check()
        script = tree.notebook_scripts.get(rel) if _is_notebook(rel) else tree.path / rel
        # Notebooks that failed to convert or aren't Python have no .py script.
        if script is None or script.suffix != ".py":
            continue
        try:
            texts[rel] = script.read_text()
        except (OSError, UnicodeDecodeError) as e:
            log.debug(f"Failed to read {script} for new-code sampling: {e}")
            continue
        script_paths[rel] = script
    return texts, script_paths


def _find_added_lines(
    texts: dict[str, str],
    changed: dict[str, _ChangedFile],
    base_commit: str,
    target_commit: str,
    repo_dir: Path,
    deadline: Deadline,
) -> dict[str, set[int]]:
    """Return added line numbers (in the target text) per file; skip unrecoverable files."""
    modified_py = [rel for rel in texts if not changed[rel].is_added and not _is_notebook(rel)]
    modified_notebooks = {
        rel: (changed[rel].old_path, texts[rel])
        for rel in texts
        if not changed[rel].is_added and _is_notebook(rel)
    }

    modified_added: dict[str, set[int]] = {}
    # Modified .py files: one zero-context, whitespace-insensitive diff covering all of
    # them; old paths are included so renames still pair up.
    if modified_py:
        diff_paths = sorted({*modified_py, *(changed[rel].old_path for rel in modified_py)})
        modified_added = _added_lines_by_file(
            _run_git(
                [
                    *["--literal-pathspecs", "-c", "core.quotePath=false", "diff"],
                    *["-M", "-w", "-U0", "--no-color", "--no-ext-diff"],
                    *["--src-prefix=a/", "--dst-prefix=b/", base_commit, target_commit],
                    *["--", *diff_paths],
                ],
                repo_dir,
                deadline,
            )
        )
    if modified_notebooks:
        modified_added.update(
            _notebook_added_lines(modified_notebooks, base_commit, repo_dir, deadline)
        )

    added_by_rel: dict[str, set[int]] = {}
    for rel, text in texts.items():
        # Every line of a new file is an added line.
        if changed[rel].is_added:
            added_by_rel[rel] = set(range(1, len(_split_lines(text)) + 1))
        elif rel in modified_added:
            added_by_rel[rel] = modified_added[rel]
    return added_by_rel


def _new_code_file_units(
    file_sample: list[str],
    texts: dict[str, str],
    changed: dict[str, _ChangedFile],
    added_by_rel: dict[str, set[int]],
) -> list[CodeUnit]:
    """Return a new file's whole text, or a modified file's added lines as one snippet."""
    units: list[CodeUnit] = []
    for rel in file_sample:
        if rel not in added_by_rel:
            continue
        text = texts[rel]
        if changed[rel].is_added:
            unit_text, line_count = text, len(text.splitlines())
            scope, unit_type = "new_file", "file"
        else:
            unit_text, line_count = _added_lines_text(_split_lines(text), added_by_rel[rel])
            scope, unit_type = "added_lines", "snippet"
        if line_count < MIN_FILE_LINE_COUNT:
            continue
        units.append(
            CodeUnit(
                unit_text,
                scope,
                unit_type,
                _as_script_relpath(rel),
                _is_notebook(rel),
                line_count=line_count,
            )
        )
    return units


def _changed_function_units(
    funnel_sample: list[str],
    texts: dict[str, str],
    script_paths: dict[str, Path],
    added_by_rel: dict[str, set[int]],
    deadline: Deadline,
) -> list[CodeUnit]:
    """Every function in the funnel files with at least one added non-blank line."""
    units: list[CodeUnit] = []
    for rel in funnel_sample:
        deadline.check()
        if rel not in added_by_rel:
            continue
        script = script_paths[rel]
        try:
            functions = parse_python_source_file(script)
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as e:
            log.debug(f"Failed to parse {script} for new-code sampling: {e}")
            continue
        lines = _split_lines(texts[rel])
        spans = _function_line_spans(texts[rel], script.stem)
        for name, function_text in functions.items():
            span = spans.get(name)
            if span is None or len(function_text.splitlines()) < MIN_FUNCTION_LINE_COUNT:
                continue
            # Untouched functions stay out; the fraction is stored, not thresholded.
            fraction = _changed_line_fraction(lines, added_by_rel[rel], *span)
            if fraction > 0:
                units.append(
                    CodeUnit(
                        function_text,
                        "changed_function",
                        "function",
                        _as_script_relpath(rel),
                        _is_notebook(rel),
                        name,
                        changed_line_fraction=fraction,
                    )
                )
    return units


def _sample_new_code(
    rng: random.Random,
    base_commit: str,
    target_commit: str,
    repo_dir: Path,
    tree: ConvertedPythonTree,
    sample_functions: bool,
    sample_files: bool,
    function_sample_size: int,
    file_sample_size: int,
    exclude_vendor_dirs: bool,
    deadline: Deadline,
) -> tuple[dict[str, Any], UnitsByGranularity]:
    """Sample the code added between the base and target commits."""
    # 1. Core .py/.ipynb files that gained code since the base.
    changed, added_line_counts = _find_changed_core_files(
        base_commit, target_commit, repo_dir, deadline, exclude_vendor_dirs
    )
    changed_rels = sorted(changed)
    added_files_count = sum(1 for change in changed.values() if change.is_added)

    # 2. Two draws, in this order so a seed reproduces them.
    # File sample: .py files whose numstat clears the line floor, plus every notebook
    # (its numstat counts JSON lines, so the floor is applied to its unit instead).
    file_pool = [
        rel
        for rel in changed_rels
        if _is_notebook(rel) or added_line_counts[rel] >= MIN_FILE_LINE_COUNT
    ]
    file_sample = (
        rng.sample(file_pool, min(file_sample_size, len(file_pool))) if sample_files else []
    )
    # Funnel sample: up to K changed files to parse for changed functions.
    funnel_sample = (
        rng.sample(changed_rels, min(CANDIDATE_FILE_COUNT, len(changed_rels)))
        if sample_functions
        else []
    )

    # 3. Read each drawn file once, then find its added lines.
    texts, script_paths = _read_target_texts(
        list(dict.fromkeys([*file_sample, *funnel_sample])), tree, deadline
    )
    added_by_rel = _find_added_lines(
        texts, changed, base_commit, target_commit, repo_dir, deadline
    )

    # 4. Build the units, then draw N changed functions.
    file_units = _new_code_file_units(file_sample, texts, changed, added_by_rel)
    pooled_functions = _changed_function_units(
        funnel_sample, texts, script_paths, added_by_rel, deadline
    )
    function_units = rng.sample(
        pooled_functions, min(function_sample_size, len(pooled_functions))
    )

    fields: dict[str, Any] = {
        "ai_detection_new_added_files_count": added_files_count,
        "ai_detection_new_modified_files_count": len(changed) - added_files_count,
        # Notebook numstat counts JSON lines, so notebooks are left out of the line total.
        "ai_detection_new_added_lines_count": sum(
            added_line_counts[rel] for rel in changed_rels if not _is_notebook(rel)
        ),
        "ai_detection_new_file_units_pooled_count": len(file_pool),
        "ai_detection_new_whole_file_units_scored_count": sum(
            1 for u in file_units if u.scope == "new_file"
        ),
        "ai_detection_new_snippet_units_scored_count": sum(
            1 for u in file_units if u.scope == "added_lines"
        ),
        "ai_detection_new_candidate_files_sampled_count": len(funnel_sample),
        "ai_detection_new_functions_pooled_count": len(pooled_functions),
        "ai_detection_new_functions_sampled_count": len(function_units),
    }
    return fields, {"function": function_units, "file": file_units}


###############################################################################
# One repo-year's sample


@dataclass
class CodeSample:
    """One repo-year's sampled units and their `ai_detection_*` sample-count columns."""

    fields: dict[str, Any]
    # False when there were no core files or sampling failed; `fields` is then minimal.
    sampled: bool = False
    snapshot_units: UnitsByGranularity = field(default_factory=dict)
    new_code_units: UnitsByGranularity = field(default_factory=dict)
    # Only filled when a `score_units` hook was given.
    snapshot_scores: dict[str, list[dict]] = field(default_factory=dict)
    new_code_scores: dict[str, list[dict]] = field(default_factory=dict)


def _new_code_deadline(timeout_seconds: float, deadline: Deadline | None) -> Deadline:
    # Stop before the outer deadline can fire on a finished snapshot.
    if deadline is not None:
        timeout_seconds = min(timeout_seconds, deadline.remaining() - 5)
    return Deadline(max(timeout_seconds, 0))


def sample_code(  # noqa: C901
    repo_path: str | Path | Repo,
    granularities: Collection[str],
    # Same seed and same file/function population -> same sample. None draws fresh
    # entropy per call.
    seed: int | None = None,
    function_sample_size: int = 50,
    file_sample_size: int = 20,
    deadline: Deadline | None = None,
    compute_new_code: bool = True,
    new_code_timeout_seconds: float = 60.0,
    new_code_base_commit: str | None = None,
    new_code_target_commit: str | None = None,
    exclude_vendor_dirs: bool = True,
    # A caller-owned converted copy to reuse; one is made per call otherwise.
    converted_tree: ConvertedPythonTree | None = None,
    # One metadata row per unit (`CodeUnit.manifest_row`).
    code_sample_units: list[dict] | None = None,
    # unit_hash -> text, for units not already present.
    code_sample_texts: dict[str, str] | None = None,
    score_units: UnitScorer | None = None,
) -> CodeSample:
    """
    Draw the snapshot and new-code samples for one repo-year.

    `granularities` ("function", "file") says which unit types to draw. AI detection
    passes `score_units` so each scope is scored right after it is drawn, inside the same
    deadline: the snapshot under `deadline`, new code under its own budget.
    """
    if find_spec("nb_to_src") is None:
        raise ImportError(
            "Missing required dependency for code sampling: nb_to_src. "
            "Please install with 'pip install repo-statistics[code-sampling]'."
        )

    # A local RNG: this runs concurrently across threads, and global state would leak.
    rng = random.Random(seed)
    sample_functions = "function" in granularities
    sample_files = "file" in granularities
    repo = repo_path if isinstance(repo_path, Repo) else Repo(repo_path)
    repo_dir = Path(repo.working_dir)

    try:
        with (
            nullcontext(converted_tree) if converted_tree else converted_python_tree(repo_dir)
        ) as tree:
            all_core_files = _core_python_files(tree.path)
            vendored = [f for f in all_core_files if in_vendor_dir(f.relative_to(tree.path))]
            core_files = (
                [f for f in all_core_files if f not in vendored]
                if exclude_vendor_dirs
                else all_core_files
            )
            if not core_files:
                return CodeSample(fields={"ai_detection_vendored_files_count": len(vendored)})

            # Files are drawn before functions so a seed reproduces both draws.
            file_units = (
                _sample_snapshot_files(rng, core_files, file_sample_size, tree)
                if sample_files
                else []
            )
            function_units: list[CodeUnit] = []
            candidate_count = pooled_count = 0
            if sample_functions:
                function_units, candidate_count, pooled_count = _sample_snapshot_functions(
                    rng, core_files, function_sample_size, tree, deadline
                )
            log.debug(
                f"Sampled {len(file_units)} files and {len(function_units)} functions "
                f"from {len(core_files)} core files."
            )

            fields: dict[str, Any] = {
                "ai_detection_unique_files_checked": len(file_units) + candidate_count,
                "ai_detection_core_files_available_count": len(core_files),
                "ai_detection_vendored_files_count": len(vendored),
                "ai_detection_files_sampled_count": len(file_units),
                "ai_detection_candidate_files_sampled_count": candidate_count,
                "ai_detection_functions_pooled_count": pooled_count,
                "ai_detection_functions_sampled_count": len(function_units),
            }
            sample = CodeSample(
                fields=fields,
                sampled=True,
                snapshot_units={"function": function_units, "file": file_units},
            )
            if score_units is not None:
                sample.snapshot_scores = score_units(
                    "snapshot", sample.snapshot_units, deadline
                )

            # New code runs after the snapshot is complete, so a failure here only nulls
            # the new-code columns.
            if not compute_new_code:
                fields["ai_detection_new_status"] = "disabled"
                fields["ai_detection_new_elapsed_seconds"] = 0.0
            elif new_code_base_commit is None:
                # No earlier year-end: all code is new, so the snapshot covers it.
                fields["ai_detection_new_status"] = "first_year"
                fields["ai_detection_new_elapsed_seconds"] = 0.0
            else:
                started = time.monotonic()
                new_code_deadline = _new_code_deadline(new_code_timeout_seconds, deadline)
                try:
                    new_code_fields, new_code_units = _sample_new_code(
                        rng,
                        new_code_base_commit,
                        new_code_target_commit or "HEAD",
                        repo_dir,
                        tree,
                        sample_functions,
                        sample_files,
                        function_sample_size,
                        file_sample_size,
                        exclude_vendor_dirs,
                        new_code_deadline,
                    )
                    new_code_scores = (
                        score_units("new_code", new_code_units, new_code_deadline)
                        if score_units is not None
                        else {}
                    )
                    # Merged in only once the whole new-code pass succeeds.
                    fields.update(new_code_fields)
                    fields["ai_detection_new_status"] = "ok"
                    fields["ai_detection_new_base_commit_hash"] = new_code_base_commit
                    sample.new_code_units = new_code_units
                    sample.new_code_scores = new_code_scores
                except (AnalysisTimeoutError, subprocess.TimeoutExpired):
                    fields["ai_detection_new_status"] = "timeout"
                except Exception:
                    log.exception("New-code sampling failed.")
                    fields["ai_detection_new_status"] = "error"
                fields["ai_detection_new_elapsed_seconds"] = time.monotonic() - started

    except AnalysisTimeoutError:
        raise
    except Exception:
        log.exception("Code sampling failed.")
        return CodeSample(fields={})

    for base_commit, units_by_granularity in (
        (None, sample.snapshot_units),
        (new_code_base_commit, sample.new_code_units),
    ):
        for units in units_by_granularity.values():
            for unit in units:
                if code_sample_units is not None:
                    code_sample_units.append(
                        unit.manifest_row(base_commit, new_code_target_commit)
                    )
                if code_sample_texts is not None:
                    code_sample_texts.setdefault(unit.unit_hash, unit.text)
    return sample
