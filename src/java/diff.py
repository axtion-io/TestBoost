# SPDX-License-Identifier: Apache-2.0
"""Lines changed since a git ref, for `check --base`.

Judging a merge request means judging the code it changes: coverage and
mutation score are computed on those lines only, so legacy code does not
drown the signal and PIT only mutates the changed classes.
"""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

MAIN_JAVA = "src/main/java/"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _git(project_path: str, *args: str) -> str:
    result = subprocess.run(["git", "-C", project_path, *args], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def parse_diff(diff: str) -> dict[str, set[int]]:
    """`git diff --unified=0` output → {path: added/modified line numbers (new side)}."""
    changed: dict[str, set[int]] = {}
    for chunk in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
        target = re.search(r"^\+\+\+ (?:b/)?(.+)$", chunk, re.MULTILINE)
        if not target or target.group(1) == "/dev/null":
            continue                                    # deleted file
        lines = changed.setdefault(target.group(1).strip(), set())
        for m in _HUNK.finditer(chunk):
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            lines.update(range(start, start + count))
    return {path: lines for path, lines in changed.items() if lines}


def _fork_point(project_path: str, base: str) -> str:
    _git(project_path, "rev-parse", "--verify", f"{base}^{{commit}}")
    try:
        return _git(project_path, "merge-base", base, "HEAD").strip()
    except ValueError:                                   # unrelated histories: compare with base
        return base


def _diff(project_path: str, base: str) -> str:
    """`git diff --unified=0` from the merge base with `base` to the working tree."""
    fork_point = _fork_point(project_path, base)
    return _git(project_path, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--relative",
                fork_point, "--", ".")


# A guard: a condition that leaves (if … return/throw/continue/break) or a check that throws.
_IF = re.compile(r"^(?:\}\s*)?(?:else\s+)?if\s*\(")
_EXIT = re.compile(r"\b(?:return|throw|continue|break)\b")
_CHECK = re.compile(r"^(?:throw\s+new\b|Objects\.requireNonNull\s*\(|Preconditions\.check\w*\s*\(|"
                    r"Validate\.\w+\s*\(|Assert\.\w+\s*\(|assert\s)")
_LINE_COMMENT = re.compile(r"//.*$")


def _code(line: str) -> str:
    """A source line without its comment, whitespace collapsed (for comparing moved lines)."""
    return " ".join(_LINE_COMMENT.sub("", line).split())


def find_removed_guards(diff: str, old_source: Callable[[str], list[str]] | None = None) -> list[dict[str, Any]]:
    """Guards of main Java code that the diff removes or changes (old-side line numbers).

    Removing a guard is sometimes right (dead code) and sometimes a behaviour change
    that also makes a mutant disappear — a better-looking score for less checking.
    A guard whose exact code reappears in the same file (moved, re-indented) is not
    reported; one whose condition changed is (it reads as removed + added).
    `old_source(path)`: the file's lines at the base, to see the body of an `if` whose
    condition changed while its `return`/`throw` line stayed (not in the diff).
    """
    found: list[dict[str, Any]] = []
    for chunk in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
        source = re.search(r"^--- (?:a/)?(.+)$", chunk, re.MULTILINE)
        target = re.search(r"^\+\+\+ (?:b/)?(.+)$", chunk, re.MULTILINE)
        if not source or source.group(1) == "/dev/null" or not target or target.group(1) == "/dev/null":
            continue                                     # new or deleted file: nothing "removed" inside
        path, old_path = target.group(1).strip(), source.group(1).strip()
        if not (path.endswith(".java") and _is_main(path)):
            continue
        removed: list[tuple[int, str]] = []
        added: set[str] = set()
        for hunk in re.finditer(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@[^\n]*\n((?:[-+\\ ][^\n]*\n?)*)",
                                chunk, re.MULTILINE):
            old = int(hunk.group(1))
            for line in hunk.group(2).splitlines():
                if line.startswith("-"):
                    removed.append((old, line[1:]))
                    old += 1
                elif line.startswith("+"):
                    added.add(_code(line[1:]))
        i = 0
        while i < len(removed):
            number, text = removed[i]
            code = _code(text)
            if _IF.match(code) and code not in added:
                body = [code]
                j = i + 1           # the exit may be on the following removed lines (block body)
                while not _EXIT.search(" ".join(body)) and j < len(removed) and j <= i + 3 \
                        and removed[j][0] == removed[j - 1][0] + 1:
                    body.append(_code(removed[j][1]))
                    j += 1
                if not _EXIT.search(" ".join(body)) and old_source is not None:
                    following = old_source(old_path)[number:number + 3]   # lines after the `if`
                    for line in following:
                        body.append(_code(line))
                        if _EXIT.search(body[-1]) or body[-1].startswith("}"):
                            break
                if _EXIT.search(" ".join(body)):
                    found.append({"path": path, "line": number, "code": " ".join(b for b in body if b)})
                    i = j if j > i + 1 else i + 1
                    continue
            elif _CHECK.match(code) and code not in added:
                found.append({"path": path, "line": number, "code": code})
            i += 1
    return found


def equivalent_ids_at(project_path: str, base: str) -> list[str]:
    """Ids of the equivalent mutants already declared at the merge base (a change can
    declare more: `check` shows those for review)."""
    import json
    try:
        text = _git(project_path, "show", f"{_fork_point(project_path, base)}:./.testboost/equivalents.json")
        return [e["id"] for e in json.loads(text)]
    except (ValueError, KeyError, TypeError):
        return []


def removed_guards(project_path: str, base: str) -> list[dict[str, Any]]:
    fork_point = _fork_point(project_path, base)

    def old_source(path: str) -> list[str]:
        try:
            return _git(project_path, "show", f"{fork_point}:./{path}").splitlines()
        except ValueError:
            return []
    return find_removed_guards(_diff(project_path, base), old_source)


def changed_lines(project_path: str, base: str) -> dict[str, set[int]]:
    """Main Java source lines changed since the merge base with `base`, working tree
    included (paths relative to the project; untracked new files count entirely).

    The merge base, not `base` itself: when the target branch moved on, its new
    commits are not this change's lines (what `git diff base...HEAD` shows).
    """
    changed = parse_diff(_diff(project_path, base))
    for rel in _git(project_path, "ls-files", "--others", "--exclude-standard").splitlines():
        path = Path(project_path) / rel
        if rel.endswith(".java") and path.is_file():
            changed[rel] = set(range(1, len(path.read_text(encoding="utf-8", errors="replace").splitlines()) + 1))
    return {p: lines for p, lines in changed.items() if p.endswith(".java") and _is_main(p)}


def _is_main(path: str) -> bool:
    return path.startswith(MAIN_JAVA) or f"/{MAIN_JAVA}" in path


def source_key(path: str) -> str:
    """'engine/src/main/java/a/b/C.java' → 'a/b/C.java' (how PIT names a source)."""
    return path.split(MAIN_JAVA, 1)[1]


def class_name(path: str) -> str:
    """'engine/src/main/java/a/b/C.java' → 'a.b.C'."""
    return source_key(path)[: -len(".java")].replace("/", ".")
