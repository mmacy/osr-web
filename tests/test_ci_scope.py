"""The CI scope map (`.github/ci-scope.toml`) agrees with the tests, the checks, and the workflow.

The map says which checks each prose file needs. These tests keep it honest in four ways:

- A test file that reads a mapped prose file is listed in that file's rule, and a listed test file still reads
  it. A read is detected from the test's string constants, leaving out docstrings: a constant equal to a
  mapped file's name (or ending in `/` and that name), or, for a rule over a whole directory such as `docs/**`,
  a constant equal to that directory or starting with it. This sees path constants such as
  `REPO / "README.md"` and `_REPO / "docs" / "guides"`. It cannot see a path built from pieces that are not
  themselves the file's name, a read inside a helper module that the test imports, or a read by a non-Python
  check; the `[[script]]` entries name the Python checks that CI runs outside the suite, and they are scanned
  the same way. A constant that names a file without reading it is listed in a `[[mention]]` entry.
- The workflow's `paths-ignore` list is exactly the prose that nothing reads, and no tracked file it ignores
  is read by anything.
- Every job in the map is gated in the workflow on its own output.
- The classifier sorts representative changes the way the map intends.
"""

import ast
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CI = REPO / ".github" / "workflows" / "ci.yml"
THIS_FILE = "tests/test_ci_scope.py"

_spec = importlib.util.spec_from_file_location("ci_scope", REPO / ".github" / "ci_scope.py")
assert _spec and _spec.loader
ci_scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_scope)

SCOPE = ci_scope.load_scope()
RULES: list[dict] = SCOPE["prose"]


def _constants(path: Path) -> set[str]:
    """Every string constant in a Python file except docstrings."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    }


def _tokens(rule: dict) -> list[str]:
    """The names whose appearance in a test means it reads a file of this rule."""
    tokens = list(rule.get("also_detect", []))
    for pattern in rule["paths"]:
        if pattern.startswith("!"):
            continue
        if pattern.endswith("/**") and "*" not in pattern[:-3]:
            tokens.append(pattern[:-2])
        else:
            tokens.append(pattern.rsplit("/", 1)[-1])
    return tokens


def _reads(constants: set[str], token: str) -> bool:
    if token.endswith("/"):
        return any(value == token[:-1] or value.startswith(token) for value in constants)
    return any(ci_scope.matches(value.rsplit("/", 1)[-1], [token]) for value in constants if "\n" not in value)


def _scanned() -> dict[str, set[str]]:
    """The constants of every test source and every mapped script, keyed by repository path."""
    files = [path for path in sorted((REPO / "tests").rglob("*.py"))]
    files += [REPO / script["path"] for script in SCOPE.get("script", [])]
    return {str(path.relative_to(REPO)): _constants(path) for path in files if str(path.relative_to(REPO)) != THIS_FILE}


def _mentioned(file: str, token: str) -> bool:
    return any(entry["file"] == file and entry["token"] == token for entry in SCOPE.get("mention", []))


def _script_jobs(file: str) -> list[str] | None:
    for script in SCOPE.get("script", []):
        if script["path"] == file:
            return script["jobs"]
    return None


def _listed_elsewhere_under(file: str, token: str, rule: dict) -> bool:
    """Whether `file` is listed in a narrower rule whose every path sits inside the directory `token`."""
    for other in RULES:
        if other is rule or file not in other.get("tests", []):
            continue
        positive = [pattern for pattern in other["paths"] if not pattern.startswith("!")]
        if positive and all(pattern.startswith(token) for pattern in positive):
            return True
    return False


def test_every_mapped_test_file_and_script_exists():
    listed = {test for rule in RULES for test in rule.get("tests", [])}
    listed |= {script["path"] for script in SCOPE.get("script", [])}
    missing = sorted(path for path in listed if not (REPO / path).is_file())
    assert missing == []


def test_every_reader_of_a_mapped_file_is_in_its_rule():
    unlisted = []
    for file, constants in _scanned().items():
        jobs = _script_jobs(file)
        for rule in RULES:
            for token in _tokens(rule):
                if not _reads(constants, token) or _mentioned(file, token):
                    continue
                if jobs is not None:
                    if not set(jobs) <= set(rule.get("jobs", [])):
                        unlisted.append(f"{file} reads {token}; that rule needs jobs {jobs}")
                elif file not in rule.get("tests", []) and not (
                    token.endswith("/") and _listed_elsewhere_under(file, token, rule)
                ):
                    unlisted.append(f"{file} reads {token} but is not in the rule for {rule['paths']}")
    assert unlisted == []


def test_every_listed_test_still_reads_its_file():
    scanned = _scanned()
    stale = [
        f"{test} is listed for {rule['paths']} but reads none of {_tokens(rule)}"
        for rule in RULES
        for test in rule.get("tests", [])
        if test != THIS_FILE and not any(_reads(scanned.get(test, set()), token) for token in _tokens(rule))
    ]
    assert stale == []


def _unread_rules() -> list[dict]:
    return [rule for rule in RULES if not rule.get("tests") and not rule.get("jobs")]


def _paths_ignore() -> list[str]:
    lines = CI.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if "paths-ignore: &unpublished-docs" in line)
    paths = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if not stripped.startswith("- "):
            break
        paths.append(stripped[2:].strip('"'))
    return paths


def test_paths_ignore_is_the_prose_nothing_reads():
    unread = [pattern for rule in _unread_rules() for pattern in rule["paths"]]
    assert not any(pattern.startswith("!") for pattern in unread), "paths-ignore cannot take a ! pattern"
    assert _paths_ignore() == unread
    assert CI.read_text(encoding="utf-8").count("paths-ignore: *unpublished-docs") == 1


def test_no_ignored_file_is_read_by_anything():
    tracked = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    ignored = _paths_ignore()
    read = [rule for rule in RULES if rule.get("tests") or rule.get("jobs")]
    overlap = [
        path
        for path in tracked.splitlines()
        if ci_scope.matches(path, ignored) and any(ci_scope.matches(path, rule["paths"]) for rule in read)
    ]
    assert overlap == []


def _job_block(job: str) -> str:
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", CI.read_text(encoding="utf-8"), re.M | re.S)
    assert match, f"no job {job} in ci.yml"
    return match.group(1)


def test_every_mapped_job_is_gated_on_its_own_output():
    changes = _job_block("changes")
    for job in SCOPE["jobs"]:
        name = ci_scope.output_name(job)
        assert f"{name}: ${{{{ steps.classify.outputs.{name} }}}}" in changes, job
        block = _job_block(job)
        assert "needs: changes" in block, job
        assert f"if: ${{{{ !cancelled() && needs.changes.outputs.{name} != 'false' }}}}" in block, job
    assert "tests: ${{ steps.classify.outputs.tests }}" in changes
    assert "if: needs.changes.outputs.tests != ''" in _job_block("scoped-tests")


def test_unknown_files_are_code():
    outputs = ci_scope.classify(["a-file-the-map-has-never-seen.txt"], SCOPE)
    assert outputs == ci_scope.run_everything(SCOPE)


def test_an_empty_change_runs_everything():
    assert ci_scope.classify([], SCOPE) == ci_scope.run_everything(SCOPE)


@pytest.mark.skipif(not (REPO / "mkdocs.yml").is_file(), reason="this project publishes no site")
def test_the_site_rule_excludes_what_mkdocs_excludes():
    import yaml

    excluded = yaml.safe_load((REPO / "mkdocs.yml").read_text(encoding="utf-8"))["exclude_docs"].split()
    (site,) = [rule for rule in RULES if "docs/**" in rule["paths"]]
    assert [pattern for pattern in site["paths"] if pattern.startswith("!")] == [f"!docs/**/{p}" for p in excluded]


def _verdict(paths: list[str]) -> dict[str, str]:
    return ci_scope.classify(paths, SCOPE)


def _run(*jobs: str, tests: str = "") -> dict[str, str]:
    verdict = {ci_scope.output_name(job): "true" if job in jobs else "false" for job in SCOPE["jobs"]}
    verdict["tests"] = tests
    return verdict


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["server/app.py"], _run("tests", "screenshots")),
        (["static/app.js"], _run("tests", "screenshots")),
        (["content/cold-vein.json"], _run("tests", "screenshots")),
        (["docs/images/automap.png"], _run("tests", "screenshots")),
        (["tests/test_party.py"], _run("tests")),
        (["scripts/check_app_version.py"], _run("tests")),
        (["tests/screenshots/drive.py"], _run("tests", "screenshots")),
        (["scripts/check_screenshots.py"], _run("tests", "screenshots")),
        (["README.md"], _run("screenshots")),
        (["AGENTS.md"], _run(tests="tests/test_gates.py")),
        ([".claude/rules/client.md", "specs/passages/spec.md"], _run(tests="tests/test_gates.py")),
        (["README.md", "AGENTS.md"], _run("screenshots", tests="tests/test_gates.py")),
        (["AGENTS.md", "server/app.py"], _run("tests", "screenshots")),
        ([".claude/rules/new-rule.md"], _run("tests", "screenshots")),
        (["CLAUDE.md", "SECURITY.md", ".claude/skills/verify/SKILL.md"], _run()),
    ],
)
def test_representative_changes(paths: list[str], expected: dict[str, str]):
    assert _verdict(paths) == expected


# The boundary tests. Each job's `skip_for` list claims that no file the job runs or builds from can reach
# a skipped path. `roots` in the map names those files. The tests follow every import from the roots into
# the repository, transitively, and fail when an import resolves to a skipped path or when a reached file
# holds a string constant that names a skipped path (detected the way the reader scan above detects reads).
# `ts_roots` does the same for TypeScript, from relative and `@/` import specifiers alone, and `ts_within`
# lists the only places those imports may lead. An `[[jobs.<id>.allow]]` entry
# records a reached file whose constants name a skipped path without making the job depend on it.

# Test helpers import one another bare (`from test_documents import ...`), so tests/ is a source root too.
_SOURCE_DIRS = [REPO, REPO / "src", REPO / "tests"]

_TS_IMPORT = re.compile(
    r"""(?:^|[\s;])(?:import|export)\s+(?:type\s+)?(?:[^'"]*?\sfrom\s+)?['"]([^'"]+)['"]"""
    r"""|\bimport\(\s*['"]([^'"]+)['"]\s*\)|\brequire\(\s*['"]([^'"]+)['"]\s*\)""",
    re.MULTILINE,
)


def _tracked(patterns: list[str], suffixes: tuple[str, ...]) -> list[str]:
    files = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [path for path in files.splitlines() if path.endswith(suffixes) and ci_scope.matches(path, patterns)]


def _resolve_module(name: str) -> str | None:
    """The repository file that an absolute module name imports, or None for a module from outside."""
    parts = name.split(".")
    for base in _SOURCE_DIRS:
        for candidate in (base.joinpath(*parts).with_suffix(".py"), base.joinpath(*parts, "__init__.py")):
            if candidate.is_file():
                return str(candidate.relative_to(REPO))
    return None


def _package_of(path: str) -> list[str]:
    """The dotted package that a repository file belongs to, as import statements inside it see it."""
    parts = Path(path).with_suffix("").parts
    if parts and parts[0] == "src":
        parts = parts[1:]
    return list(parts[:-1])


def _python_imports(path: str) -> set[str]:
    """Every repository file that one Python file imports, including each package `__init__` on the way."""
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = _package_of(path)
                base = package[: len(package) - node.level + 1] if node.level > 1 else package
                prefix = ".".join([*base, node.module] if node.module else base)
            else:
                prefix = node.module or ""
            names.add(prefix)
            names.update(f"{prefix}.{alias.name}" for alias in node.names)
    resolved = set()
    for name in names:
        parts = name.split(".")
        for end in range(1, len(parts) + 1):
            target = _resolve_module(".".join(parts[:end]))
            if target:
                resolved.add(target)
    # A module run as a script sees its own directory first, so a bare import may name a sibling file.
    for name in names:
        sibling = (REPO / path).parent / f"{name.split('.')[0]}.py"
        if sibling.is_file():
            resolved.add(str(sibling.relative_to(REPO)))
    return resolved


def _ts_imports(path: str) -> set[str]:
    """The repository paths that one TypeScript file's relative and `@/` import specifiers point to."""
    text = (REPO / path).read_text(encoding="utf-8")
    targets = set()
    for match in _TS_IMPORT.finditer(text):
        spec = next(group for group in match.groups() if group)
        if spec.startswith("@/"):
            base = REPO / "frontend" / "src" / spec[2:]
        elif spec.startswith("."):
            base = (REPO / path).parent / spec
        else:
            continue
        targets.add(os.path.relpath(base.resolve(), REPO))
    return targets


def _reached(roots: list[str]) -> set[str]:
    seen: set[str] = set()
    queue = _tracked(roots, (".py",))
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        queue.extend(_python_imports(path) - seen)
    return seen


def _skip_tokens(skip_for: list[str]) -> list[str]:
    return _tokens({"paths": [pattern for pattern in skip_for if not pattern.startswith("!")]})


def _allowed(job: str, file: str) -> bool:
    return any(entry["file"] == file for entry in SCOPE["jobs"][job].get("allow", []))


GATED = [job for job, settings in SCOPE["jobs"].items() if settings.get("skip_for")]


def test_every_gated_job_names_its_roots():
    missing = [job for job in GATED if not SCOPE["jobs"][job].get("roots") and not SCOPE["jobs"][job].get("ts_roots")]
    assert missing == []


@pytest.mark.parametrize("job", GATED)
def test_no_import_from_a_job_reaches_a_skipped_path(job: str):
    settings = SCOPE["jobs"][job]
    crossings = sorted(
        path for path in _reached(settings.get("roots", [])) if ci_scope.matches(path, settings["skip_for"])
    )
    assert crossings == []


@pytest.mark.parametrize("job", GATED)
def test_no_file_a_job_reaches_names_a_skipped_path(job: str):
    settings = SCOPE["jobs"][job]
    tokens = _skip_tokens(settings["skip_for"])
    named = sorted(
        f"{path} names {token}"
        for path in _reached(settings.get("roots", []))
        if path != THIS_FILE and not _allowed(job, path)
        for token in tokens
        if _reads(_constants(REPO / path), token)
    )
    assert named == []


@pytest.mark.parametrize("job", GATED)
def test_no_typescript_import_from_a_job_reaches_a_skipped_path(job: str):
    settings = SCOPE["jobs"][job]
    crossings = sorted(
        f"{path} imports {target}"
        for path in _tracked(settings.get("ts_roots", []), (".ts", ".tsx", ".js", ".mjs"))
        for target in _ts_imports(path)
        if ci_scope.matches(target, settings["skip_for"])
        or any(ci_scope.matches(candidate, settings["skip_for"]) for candidate in _candidates(target))
        or (settings.get("ts_within") and not ci_scope.matches(target, settings["ts_within"]))
    )
    assert crossings == []


def _candidates(target: str) -> list[str]:
    return [target + suffix for suffix in (".ts", ".tsx", "/index.ts", "/index.tsx")]


_SNIPPET = re.compile(r"""--8<--\s+["']([^"':]+)""")


@pytest.mark.skipif("docs" not in GATED, reason="this project does not gate a docs job")
def test_no_snippet_in_the_site_reaches_a_path_the_docs_job_skips():
    skip_for = SCOPE["jobs"]["docs"]["skip_for"]
    pages = [path for path in _tracked(["docs/**"], (".md",))]
    crossings = sorted(
        f"{page} excerpts {target}"
        for page in pages
        for target in _SNIPPET.findall((REPO / page).read_text(encoding="utf-8"))
        if ci_scope.matches(target, skip_for)
    )
    assert crossings == []
