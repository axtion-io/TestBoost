# SPDX-License-Identifier: Apache-2.0
"""`testboost check`: the measure, scoped to a diff, rendered for a merge request.

The real Maven run is in tests/e2e/test_check_maven.py; here, the rules that
decide the verdict, on fixed data.
"""

import subprocess

import pytest

from src.java.diff import changed_lines, class_name, parse_diff, source_key
from src.lib import equivalents
from src.lib.commands.check_cmd import (
    REPORT_MARKER,
    coverage_summary,
    failing_tests,
    mutation_summary,
    render_report,
)

DIFF = """diff --git a/engine/src/main/java/a/B.java b/engine/src/main/java/a/B.java
index 1..2 100644
--- a/engine/src/main/java/a/B.java
+++ b/engine/src/main/java/a/B.java
@@ -10,0 +11,2 @@ class B {
+  int x;
+  int y;
@@ -20 +22 @@ class B {
-  old
+  new
@@ -30,3 +33,0 @@ class B {
-  removed
diff --git a/README.md b/README.md
deleted file mode 100644
--- a/README.md
+++ /dev/null
@@ -1 +0,0 @@
-x
"""
B = "engine/src/main/java/a/B.java"
COV = {B: {"lines": {11: "covered", 12: "missed", 22: "partial", 40: "missed"}},
       "engine/src/main/java/a/C.java": {"lines": {5: "missed"}}}


class TestDiff:
    def test_added_and_modified_lines_of_the_new_side(self):
        assert parse_diff(DIFF) == {B: {11, 12, 22}}           # pure deletions and deleted files: none

    def test_paths_and_class_names(self):
        assert source_key(B) == "a/B.java" and class_name(B) == "a.B"

    def test_on_a_real_repository_with_an_untracked_file(self, tmp_path):
        def git(*a):
            subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           check=True, capture_output=True)
        src = tmp_path / "src/main/java/a"
        src.mkdir(parents=True)
        (src / "B.java").write_text("class B {\n}\n")
        (tmp_path / "src/test").mkdir(parents=True)
        git("init", "-q"); git("add", "-A"); git("commit", "-qm", "base")   # noqa: E702
        (src / "B.java").write_text("class B {\n  int x;\n}\n")
        (src / "New.java").write_text("class New {\n}\n")
        (tmp_path / "src/test/BTest.java").write_text("class BTest {}\n")     # not main code
        assert changed_lines(str(tmp_path), "HEAD") == {
            "src/main/java/a/B.java": {2}, "src/main/java/a/New.java": {1, 2}}

    def test_unknown_ref_is_an_error(self, tmp_path):
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        with pytest.raises(ValueError, match="rev-parse"):
            changed_lines(str(tmp_path), "origin/nope")


class TestCoverage:
    def test_whole_project(self):
        summary = coverage_summary(COV, None)
        assert (summary["covered"], summary["lines"], summary["pct"]) == (2, 5, 40.0)

    def test_only_the_changed_executable_lines(self):
        summary = coverage_summary(COV, {B: {11, 12, 22, 13}})   # 13: blank or comment, not executable
        assert (summary["covered"], summary["lines"]) == (2, 3)   # partial line 22 counts as covered…
        assert summary["files"][B]["partial"] == [22]             # …and is listed
        assert summary["files"][B]["uncovered"] == [12]
        assert "engine/src/main/java/a/C.java" not in summary["files"]

    def test_nothing_executable_changed(self):
        assert coverage_summary(COV, {B: {1}})["pct"] is None


def _mutant(line, status, source="a/B.java"):
    return {"class": "a.B", "method": "m", "line": line, "mutator": "M", "description": f"d{line}",
            "status": status, "source_file": source}


class TestMutation:
    MUTANTS = [_mutant(11, "KILLED"), _mutant(12, "SURVIVED"), _mutant(22, "TIMED_OUT"),
               _mutant(22, "NO_COVERAGE"), _mutant(40, "SURVIVED")]

    def test_scope_and_pit_convention(self, tmp_path):
        result = mutation_summary(str(tmp_path), self.MUTANTS, {B: {11, 12, 22}})
        assert (result["total"], result["detected"], result["score"]) == (4, 2, 50.0)
        assert [m["line"] for m in result["survivors"]] == [12, 22]   # no-coverage is not detected

    def test_declared_equivalents_leave_the_denominator(self, tmp_path):
        survivor = _mutant(12, "SURVIVED")
        equivalents.declare(str(tmp_path), [survivor], [equivalents.mutant_id(survivor)],
                            "the value is overwritten before use")
        result = mutation_summary(str(tmp_path), self.MUTANTS, {B: {11, 12, 22}})
        assert (result["equivalent"], result["score"]) == (1, round(200 / 3, 1))


class TestReport:
    def _data(self, survivors):
        mutation = {"score": 50.0, "total": 4, "detected": 2, "equivalent": 0,
                    "survivors": equivalents.with_ids(survivors)}
        return {"base": "origin/main", "min_coverage": 80, "min_mutation": 80, "passed": False,
                "coverage": coverage_summary(COV, {B: {11, 12, 22}}), "mutation": mutation}

    def test_mr_comment(self):
        md = render_report(self._data([_mutant(12, "SURVIVED"), _mutant(12, "SURVIVED"),
                                       _mutant(22, "NO_COVERAGE")]))
        assert md.startswith("## TestBoost check — FAILED")
        assert "lines changed since `origin/main`" in md
        assert "| Line coverage | 66.7% (2/3 lines) | ❌ (min 80%) |" in md
        assert "d12 (×2)" in md                                    # identical mutants grouped
        assert "1 more mutant(s) are on lines no test runs" in md
        assert f"testboost equivalent . {equivalents.mutant_id(_mutant(12, 'SURVIVED'))}" in md
        assert md.rstrip().endswith(REPORT_MARKER)                 # the sticky comment's anchor


SUREFIRE = """[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s -- in a.BTest
[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0, Time elapsed: 0.1 s <<< FAILURE! -- in a.CTest
[INFO] Results:
[ERROR] Tests run: 5, Failures: 1, Errors: 0, Skipped: 0
[INFO] Tests run: 4, Failures: 0, Errors: 1, Skipped: 0
"""


def test_failing_tests_are_counted_from_module_totals_only():
    assert failing_tests(SUREFIRE) == 2                            # per-class lines are ignored
    assert failing_tests("[INFO] Tests run: 5, Failures: 0, Errors: 0, Skipped: 1\n") == 0


def test_the_target_branch_moving_on_is_not_this_change(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                       check=True, capture_output=True)
    src = tmp_path / "src/main/java/a"
    src.mkdir(parents=True)
    (src / "A.java").write_text("class A {\n}\n")
    (src / "B.java").write_text("class B {\n}\n")
    git("init", "-q", "-b", "main"); git("add", "-A"); git("commit", "-qm", "base")      # noqa: E702
    git("checkout", "-qb", "feature")
    (src / "B.java").write_text("class B {\n  int mine;\n}\n")
    git("commit", "-qam", "feature")
    git("checkout", "-q", "main")
    (src / "A.java").write_text("class A {\n  int theirs;\n}\n")
    git("commit", "-qam", "main moved on")
    git("checkout", "-q", "feature")
    assert changed_lines(str(tmp_path), "main") == {"src/main/java/a/B.java": {2}}


def test_classes_scope_finds_sources_in_any_module(tmp_path):
    from src.lib.commands.check_cmd import class_scope
    src = tmp_path / "billing/src/main/java/a"
    src.mkdir(parents=True)
    (src / "Invoice.java").write_text("class Invoice {\n  record Line() {}\n}\n")
    assert class_scope(str(tmp_path), ["a.Invoice$Line"]) == {"billing/src/main/java/a/Invoice.java": {1, 2, 3}}
    with pytest.raises(ValueError, match="no source file for class a.Nope"):
        class_scope(str(tmp_path), ["a.Nope"])


class TestRemovedGuards:
    """Seen in the change benchmark: agents deleted early returns to make surviving mutants
    disappear. Behaviour stayed right there, but the reviewer must see each removal."""

    @staticmethod
    def _diff(old_start, removed, added=(), path="src/main/java/a/B.java"):
        body = "".join(f"-{r}\n" for r in removed) + "".join(f"+{a}\n" for a in added)
        return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
                f"@@ -{old_start},{len(removed)} +{old_start},{len(added)} @@ class B {{\n{body}")

    def test_block_guard_with_its_return(self):
        from src.java.diff import find_removed_guards
        diff = self._diff(37, ["        if (au.isBefore(du)) {", "            return resultat;", "        }"])
        assert find_removed_guards(diff) == [
            {"path": "src/main/java/a/B.java", "line": 37, "code": "if (au.isBefore(du)) { return resultat;"}]

    def test_checks_that_throw(self):
        from src.java.diff import find_removed_guards
        diff = self._diff(10, ["    Objects.requireNonNull(du, \"du\");", "    throw new IllegalStateException(x);"])
        assert [g["line"] for g in find_removed_guards(diff)] == [10, 11]

    def test_a_moved_or_reindented_guard_is_not_reported(self):
        from src.java.diff import find_removed_guards
        diff = self._diff(5, ["  if (x < 0) return 0; // old"], ["        if (x < 0) return 0;"])
        assert find_removed_guards(diff) == []

    def test_changed_condition_with_its_unchanged_body(self):
        """`if (jour < 0 || jour > 6) {` → `… > 4`: the throw line is not in the diff."""
        from src.java.diff import find_removed_guards
        diff = self._diff(3, ["    if (jour < 0 || jour > 6) {"], ["    if (jour < 0 || jour > 4) {"])
        old = ["class B {", "  void m() {", "    if (jour < 0 || jour > 6) {",
               "      throw new IllegalArgumentException();", "    }"]
        assert find_removed_guards(diff) == []                          # body unknown without the base
        assert find_removed_guards(diff, lambda path: old)[0]["code"] == \
            "if (jour < 0 || jour > 6) { throw new IllegalArgumentException();"

    def test_not_a_guard(self):
        from src.java.diff import find_removed_guards
        assert find_removed_guards(self._diff(1, ["    if (x) {", "      total++;", "    }"])) == []
        assert find_removed_guards(self._diff(1, ["if (x) return;"], path="src/test/java/a/BTest.java")) == []

    def test_on_a_real_repository(self, tmp_path):
        from src.java.diff import removed_guards

        def git(*a):
            subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           check=True, capture_output=True)
        src = tmp_path / "src/main/java/a"
        src.mkdir(parents=True)
        (src / "B.java").write_text("class B {\n  int f(int x) {\n    if (x < 0) {\n      return 0;\n"
                                    "    }\n    return x;\n  }\n}\n")
        git("init", "-q", "-b", "main"); git("add", "-A"); git("commit", "-qm", "base")   # noqa: E702
        (src / "B.java").write_text("class B {\n  int f(int x) {\n    if (x < -1) {\n      return 0;\n"
                                    "    }\n    return x;\n  }\n}\n")
        assert removed_guards(str(tmp_path), "main") == [
            {"path": "src/main/java/a/B.java", "line": 3, "code": "if (x < 0) { return 0;"}]


def test_report_lists_removed_guards_without_changing_the_verdict():
    data = {"base": "main", "min_coverage": 80, "min_mutation": 80, "passed": True,
            "coverage": coverage_summary(COV, {B: {11}}),
            "removed_guards": [{"path": B, "line": 37, "code": "if (a || b) { return x;"}]}
    md = render_report(data)
    assert md.startswith("## TestBoost check — PASSED")
    assert "### Guards removed or changed — review them" in md
    assert f"| `{B}` | 37 | `if (a \\|\\| b) {{ return x;` |" in md


class TestEquivalentsDeclaredByTheChange:
    """Security audit: a change could commit equivalents for all its survivors and pass.
    They still count (declaring in the MR must work) but each one is shown for review."""

    def test_only_the_declarations_absent_at_the_base(self, tmp_path):
        from src.java.diff import equivalent_ids_at

        def git(*a):
            subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           check=True, capture_output=True)
        (tmp_path / ".testboost").mkdir()
        (tmp_path / ".testboost/equivalents.json").write_text('[{"id": "aaaaaaaaaa"}]')
        git("init", "-q", "-b", "main"); git("add", "-A"); git("commit", "-qm", "base")   # noqa: E702
        (tmp_path / ".testboost/equivalents.json").write_text('[{"id": "aaaaaaaaaa"}, {"id": "bbbbbbbbbb"}]')
        assert equivalent_ids_at(str(tmp_path), "main") == ["aaaaaaaaaa"]

    def test_no_file_at_the_base(self, tmp_path):
        from src.java.diff import equivalent_ids_at
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                        "-q", "--allow-empty", "-m", "base"], check=True)
        assert equivalent_ids_at(str(tmp_path), "HEAD") == []

    def test_report_lists_them_with_their_reason(self):
        data = {"base": "main", "min_coverage": 80, "min_mutation": 80, "passed": True,
                "coverage": coverage_summary(COV, {B: {11}}),
                "new_equivalents": [{"id": "bbbbbbbbbb", "source_file": "a/B.java", "class": "a.B", "line": 12,
                                     "description": "negated conditional", "reason": "unreachable\n/merge"}]}
        md = render_report(data)
        assert "### Equivalent mutants declared by this change — review them" in md
        assert "| `bbbbbbbbbb` | `a/B.java:12` | negated conditional | unreachable /merge |" in md
