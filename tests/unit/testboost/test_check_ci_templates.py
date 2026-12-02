# SPDX-License-Identifier: Apache-2.0
"""The CI templates consumers copy call real commands with real options: a template
that drifts from the CLI only fails in someone else's pipeline."""

import re
import shlex
from pathlib import Path

import pytest
import yaml

from src.lib.cli import main

ROOT = Path(__file__).resolve().parents[3]
TEMPLATES = ["templates/gitlab/testboost-check.yml", "templates/github/testboost-check.yml"]


def _commands(text):
    for line in re.findall(r"testboost (?:check|gitlab|github)[^\n|;]*", text):
        yield shlex.split(re.sub(r'"[^"]*\$[^"]*"', "X", line.replace("||", "")).split(" rc=")[0])


@pytest.mark.parametrize("template", TEMPLATES)
def test_template_commands_parse(template, monkeypatch, tmp_path):
    text = (ROOT / template).read_text()
    yaml.safe_load(text)
    commands = list(_commands(text))
    assert {c[1] for c in commands} >= {"check"}
    for argv in commands:
        argv = [a if a != "." else str(tmp_path) for a in argv]
        monkeypatch.setattr("sys.argv", [*argv, "--help"])
        with pytest.raises(SystemExit) as done:           # argparse accepts every option, then prints help
            main()
        assert done.value.code == 0, argv


def test_gitlab_token_never_shares_a_job_with_the_mr_build():
    """Security audit: the MR's tests could read GITLAB_TOKEN (scope api) in the check job."""
    jobs = yaml.safe_load((ROOT / "templates/gitlab/testboost-check.yml").read_text())
    check, report = jobs["testboost:check"], jobs["testboost:report"]
    assert "unset GITLAB_TOKEN" in check["before_script"][0]
    assert not any("post-report" in line for line in check["script"])
    assert report["variables"]["GIT_STRATEGY"] == "none"                  # no MR code in the token's job
    assert any("post-report" in line for line in report["script"])
    assert report["needs"][0]["job"] == "testboost:check"


def test_every_action_is_pinned_to_a_commit_sha():
    """Security audit: actions pinned by tag (or `@main`) run whatever the tag points to next."""
    files = [*(ROOT / ".github/workflows").glob("*.yml"), *(ROOT / "templates/github").glob("*.yml")]
    for f in files:
        for ref in re.findall(r"uses:\s*([^\s#]+)", f.read_text()):
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{f.name}: {ref}"
