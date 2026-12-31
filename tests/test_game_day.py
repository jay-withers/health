"""The quarterly reminder: it names an exercise the runbook has, and opens one issue."""

from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RUNBOOK = (ROOT / "docs" / "failover-runbook.md").read_text()


def remind(tmp_path: pathlib.Path, month: str, already_open: str = "") -> str:
    """Run it with a stand-in for `gh`, and return what it asked `gh` to create."""
    created = tmp_path / "created"
    gh = tmp_path / "gh"
    gh.write_text(
        f"""#!/bin/sh
case "$2" in
  list) echo "{already_open}" ;;
  create) printf '%s\\n' "$@" >"{created}" ;;
esac
"""
    )
    gh.chmod(0o755)
    subprocess.run(
        ["bash", str(ROOT / "scripts" / "game-day-issue.sh"), month],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "OWNER": "someone"},
        check=True,
        timeout=30,
    )
    return created.read_text() if created.exists() else ""


@pytest.mark.parametrize(
    ("month", "due"),
    [("03", "March"), ("06", "June"), ("09", "September"), ("12", "December"), ("1", "March")],
)
def test_each_quarter_names_its_exercise(tmp_path: pathlib.Path, month: str, due: str) -> None:
    issue = remind(tmp_path, month)
    assert f"health game day, {due}: " in issue
    assert "@someone" in issue
    link = re.search(r"failover-runbook\.md#([\w-]+)", issue)
    headings = re.findall(r"^### (.+)$", RUNBOOK, re.M)
    anchors = {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-") for h in headings}
    assert link and link.group(1) in anchors


def test_an_open_issue_is_not_opened_twice(tmp_path: pathlib.Path) -> None:
    assert remind(tmp_path, "03", already_open="12") == ""
