# SPDX-License-Identifier: Apache-2.0
"""`testboost check` on examples/java-demo with the REAL Maven, JaCoCo and PIT.

Nothing is mocked: every bug the agent benchmarks found was at the seam with
Maven/PIT (stale reports, missing JUnit 5 plugin, a whole-suite timeout),
where a mocked `subprocess` passes. Skipped when mvn/java are absent; the
`maven` CI job installs them.
"""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from src.lib.commands.check_cmd import EXIT_BELOW, EXIT_PASS, cmd_check
from src.lib.commands.mutation_cmd import cmd_equivalent

DEMO = Path(__file__).resolve().parents[2] / "examples" / "java-demo"
PROMO = "src/main/java/io/testboost/demo/PromoCode.java"

pytestmark = [
    pytest.mark.e2e, pytest.mark.maven, pytest.mark.slow,
    pytest.mark.skipif(not (shutil.which("mvn") and shutil.which("java") and shutil.which("git")),
                       reason="needs mvn, java and git"),
]

PROMO_TEST = """package io.testboost.demo;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class PromoCodeTest {
    @Test
    void discountIsRoundedDown() {
        assertEquals(850, new PromoCode("SPRING", 15).apply(1000));
        assertEquals(850, new PromoCode("SPRING", 15).apply(999));
    }

    @Test
    void neverBelowOneEuro() {
        assertEquals(100, new PromoCode("HALF", 50).apply(150));
        assertEquals(101, new PromoCode("HALF", 50).apply(202));
    }
}
"""


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def _check(project, **kw):
    args = argparse.Namespace(project_path=str(project), base=None, classes=None, min_coverage=80.0,
                              min_mutation=80.0, no_mutation=False, target_tests=None)
    for k, v in kw.items():
        setattr(args, k, v)
    rc = cmd_check(args)
    return rc, json.loads((project / ".testboost/check/check.json").read_text())


@pytest.fixture
def demo(tmp_path):
    project = tmp_path / "java-demo"
    shutil.copytree(DEMO, project, ignore=shutil.ignore_patterns("target", ".testboost"))
    _git(project, "init", "-q")
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "base")
    return project


def test_whole_project_is_measured_not_declared(demo):
    rc, data = _check(demo)
    assert rc == EXIT_BELOW                                   # the demo is deliberately under-tested
    assert data["coverage"]["files"][PROMO]["covered"] == 0   # PromoCode has no test at all
    shipping = data["mutation"]["survivors"]
    assert any(m["status"] == "SURVIVED" and m["source_file"].endswith("Shipping.java") for m in shipping)


def test_a_change_is_judged_on_its_lines_then_passes_once_tested(demo):
    promo = demo / PROMO
    promo.write_text(promo.read_text().replace(
        "        return amountCents - amountCents * percent / 100;",
        "        int discounted = amountCents - amountCents * percent / 100;\n"
        "        return Math.max(discounted, 100);"))

    rc, data = _check(demo, base="HEAD")
    assert rc == EXIT_BELOW
    assert set(data["coverage"]["files"]) == {PROMO}           # Shipping's gaps are not this change's
    assert data["coverage"]["files"][PROMO]["uncovered"] == [30, 31]

    test = demo / "src/test/java/io/testboost/demo/PromoCodeTest.java"
    test.write_text(PROMO_TEST)
    rc, data = _check(demo, base="HEAD")
    assert data["coverage"]["pct"] == 100.0
    assert rc == EXIT_PASS, data["mutation"]


def test_equivalent_declared_from_a_check_leaves_the_score(demo):
    _rc, data = _check(demo, no_mutation=False)
    survivor = next(m for m in data["mutation"]["survivors"] if m["status"] == "SURVIVED")
    assert cmd_equivalent(argparse.Namespace(project_path=str(demo), ids=[survivor["id"]],
                                             reason="demo: declared to check the effective score",
                                             remove=False)) == 0
    _rc, after = _check(demo)
    assert after["mutation"]["equivalent"] >= 1
    assert survivor["id"] not in {m["id"] for m in after["mutation"]["survivors"]}


def test_a_red_suite_is_a_measure_error_not_a_score(demo, capsys):
    (demo / "src/test/java/io/testboost/demo/RedTest.java").write_text(
        "package io.testboost.demo;\nimport org.junit.jupiter.api.Test;\n"
        "import static org.junit.jupiter.api.Assertions.assertEquals;\n"
        "class RedTest { @Test void red() { assertEquals(1, Shipping.costCents(1, 1, false)); } }\n")
    from src.lib.commands.check_cmd import EXIT_ERROR
    args = argparse.Namespace(project_path=str(demo), base=None, classes=None, min_coverage=80.0, min_mutation=80.0,
                              no_mutation=False, target_tests=None)
    assert cmd_check(args) == EXIT_ERROR
    assert "1 test(s) fail without any mutation" in capsys.readouterr().err   # before PIT
    assert not (demo / ".testboost/check/check.json").exists()


def test_one_class_measured_with_only_its_own_tests(demo):
    """How an agent measures what IT wrote: one class, only its test class run by PIT."""
    rc, data = _check(demo, classes=["io.testboost.demo.Shipping"],
                      target_tests=["io.testboost.demo.ShippingTest"])
    assert set(data["coverage"]["files"]) == {"src/main/java/io/testboost/demo/Shipping.java"}
    assert data["coverage"]["files"]["src/main/java/io/testboost/demo/Shipping.java"]["uncovered"] == [20]
    assert {m["source_file"] for m in data["mutation"]["survivors"]} == {"io/testboost/demo/Shipping.java"}
    assert rc == EXIT_BELOW


def test_coverage_counts_only_the_target_tests(demo):
    (demo / "src/test/java/io/testboost/demo/PromoCodeTest.java").write_text(PROMO_TEST)
    _rc, alone = _check(demo, classes=["io.testboost.demo.PromoCode"], no_mutation=True,
                        target_tests=["io.testboost.demo.ShippingTest"])
    assert alone["coverage"]["covered"] == 0          # ShippingTest never runs PromoCode


def test_a_removed_guard_is_shown_to_the_reviewer(demo):
    shipping = demo / "src/main/java/io/testboost/demo/Shipping.java"
    shipping.write_text(shipping.read_text().replace(
        "        if (orderCents < 0 || weightGrams <= 0) {\n"
        "            throw new IllegalArgumentException(\"order amount must be >= 0 and weight > 0\");\n"
        "        }\n", ""))
    _rc, data = _check(demo, base="HEAD", no_mutation=True, min_coverage=0.0)
    assert [(g["line"], g["code"].split(" {")[0]) for g in data["removed_guards"]] == [
        (19, "if (orderCents < 0 || weightGrams <= 0)")]
    assert "Guards removed or changed" in (demo / ".testboost/check/report.md").read_text()


def test_a_build_that_fails_now_is_not_measured_with_an_older_report(demo, capsys):
    """Review finding: --no-mutation passed on the previous run's JaCoCo report."""
    from src.lib.commands.check_cmd import EXIT_ERROR
    _check(demo, no_mutation=True, min_coverage=0.0)                # leaves a report behind
    promo = demo / PROMO
    promo.write_text(promo.read_text().replace("public int apply", "public int apply BROKEN"))
    args = argparse.Namespace(project_path=str(demo), base=None, classes=None, min_coverage=0.0,
                              min_mutation=0.0, no_mutation=True, target_tests=None)
    assert cmd_check(args) == EXIT_ERROR
    assert "the build failed, nothing was measured" in capsys.readouterr().err
