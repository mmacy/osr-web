"""Decide which CI jobs and which scoped tests a change needs, from the map in `ci-scope.toml`.

The `changes` job in `ci.yml` runs this script with the standard library alone. It diffs the change, sorts
each changed file with the map, and writes one output per job (`true` or `false`) and a `tests` output that
lists the test files to run on their own. Every failure fails safe: when the base cannot be resolved or the
diff cannot be computed, every job runs.

The map's rules:

- A `[[prose]]` rule names files that are not code, and the checks that read them: test files (`tests`)
  and whole jobs (`jobs`). A file that matches one or more prose rules needs the union of their checks.
- A file that matches no prose rule is code. Code runs every job, except that a job with a `skip_for`
  list skips when every code file in the change matches that list.
- The suite job (`suite`) runs the whole test suite, so when it runs, no test file runs on its own.

Patterns use GitHub's filter syntax: `*` matches within one path segment, `**` matches across segments, and
a pattern that starts with `!` takes back the files that the patterns before it matched.
"""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

SCOPE_FILE = Path(__file__).resolve().parent / "ci-scope.toml"


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/|\*\*|\*)", pattern)
    wildcards = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    return re.compile("".join(wildcards.get(part, re.escape(part)) for part in parts) + r"\Z")


def matches(path: str, patterns: list[str]) -> bool:
    """Return whether `path` matches `patterns`, where a later `!pattern` takes back an earlier match."""
    matched = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        if _pattern_regex(pattern.removeprefix("!")).match(path):
            matched = not negated
    return matched


def load_scope(path: Path = SCOPE_FILE) -> dict:
    """Read the map."""
    with path.open("rb") as handle:
        return tomllib.load(handle)


def output_name(job: str) -> str:
    """Return the step output that carries a job's verdict: `run_` and the job id, hyphens as underscores."""
    return "run_" + job.replace("-", "_")


def run_everything(scope: dict) -> dict[str, str]:
    """Return the outputs that run every job and no scoped tests."""
    outputs = {output_name(job): "true" for job in scope["jobs"]}
    outputs["tests"] = ""
    return outputs


def classify(paths: list[str], scope: dict) -> dict[str, str]:
    """Return the outputs for a change that touches `paths`."""
    if not paths:
        return run_everything(scope)
    code: list[str] = []
    jobs: set[str] = set()
    tests: set[str] = set()
    for path in paths:
        rules = [rule for rule in scope["prose"] if matches(path, rule["paths"])]
        if not rules:
            code.append(path)
        for rule in rules:
            jobs.update(rule.get("jobs", []))
            tests.update(rule.get("tests", []))
    outputs: dict[str, str] = {}
    for job, settings in scope["jobs"].items():
        skip_for = settings.get("skip_for", [])
        needed = job in jobs or any(not matches(path, skip_for) for path in code)
        outputs[output_name(job)] = "true" if needed else "false"
    suite_runs = outputs[output_name(scope["suite"])] == "true"
    outputs["tests"] = "" if suite_runs else " ".join(sorted(tests))
    return outputs


def _changed_paths(event: str, base: str, head: str) -> list[str] | None:
    """Return the paths the change touches, or None when the base cannot be trusted."""
    if not re.fullmatch(r"[0-9a-f]{40}", base) or set(base) == {"0"}:
        print(f"No base commit to compare against ({base!r}).")
        return None

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], capture_output=True, check=False)

    if git("cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
        print(f"The base commit {base} is not in the clone.")
        return None
    if event == "push" and git("merge-base", "--is-ancestor", base, head).returncode != 0:
        print("The push rewrote history.")
        return None
    diff = git("diff", "--no-renames", "--name-only", "-z", f"{base}...{head}")
    if diff.returncode != 0:
        print(f"git diff failed: {diff.stderr.decode(errors='replace').strip()}")
        return None
    return [path for path in diff.stdout.decode("utf-8", errors="surrogateescape").split("\0") if path]


def main() -> None:
    """Classify the change named by the EVENT, BASE, and HEAD environment variables."""
    scope = load_scope()
    outputs = run_everything(scope)
    try:
        paths = _changed_paths(os.environ.get("EVENT", ""), os.environ.get("BASE", ""), os.environ.get("HEAD", ""))
        if paths is None:
            print("Every job runs.")
        else:
            for path in paths:
                print(f"changed: {path}")
            outputs = classify(paths, scope)
    # Any failure here must run everything, never skip a check.
    except Exception as error:
        print(f"Classification failed ({error!r}), so every job runs.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
        for name, value in outputs.items():
            print(f"{name}={value}")
            handle.write(f"{name}={value}\n")


if __name__ == "__main__":
    sys.exit(main())
