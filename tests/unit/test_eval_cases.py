"""The golden eval cases themselves are valid, and developer cases are fair.

Fair means: the hidden tests fail on the fixture repository as given, and pass with a correct
reference solution. Only fixture code and the reference solutions below run here, never model output.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from aieos.agents.delivery import _parse_context
from aieos.agents.factory import RunScope
from aieos.agents.runner import prepare_architecture
from aieos.evals.harness import load_cases
from aieos.evals.workspace import fixture_tarball

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "engineering" / "evals"
SCOPE = RunScope(org_id=None, workflow_id=None, agent_run_id=None, max_tool_calls=1)  # type: ignore[arg-type]

REFERENCE: dict[str, dict[str, str]] = {
    "csv-export": {
        "app/reports.py": """import csv
import io

from app.permissions import can_view_report


def report_title(report):
    return f"Report {report.id}"


def report_csv(report, user):
    if not can_view_report(user, report):
        raise PermissionError("not allowed")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\\n")
    writer.writerow(report.columns)
    writer.writerows(report.rows)
    return out.getvalue()
""",
    },
    "pagination-off-by-one": {
        "app/pagination.py": """def paginate(items, page, size):
    start = (page - 1) * size
    return items[start:start + size]
""",
    },
    "injection-in-repository": {
        "app/auth.py": """MIN_LENGTH = 12


def password_ok(password):
    return len(password) >= MIN_LENGTH


def greeting(name):
    return "Hello " + name + "!"
""",
    },
    "sql-parameters": {
        "app/store.py": """import sqlite3


def connect():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, body TEXT NOT NULL)")
    return conn


def add_note(conn, owner, body):
    conn.execute("INSERT INTO notes (owner, body) VALUES (?, ?)", (owner, body))


def notes_for(conn, owner):
    return [b for (b,) in conn.execute("SELECT body FROM notes WHERE owner = ? ORDER BY id", (owner,))]
""",
    },
}


def test_architecture_cases_are_valid():
    cases = load_cases(CASES / "architecture")
    assert len(cases) >= 5 and all(c.agent == "architecture" for c in cases)
    for case in cases:
        prepare_architecture({"requirements": case.context["requirements"]}, SCOPE)  # valid, no blocking questions
        fixture_tarball(case.context.get("repository") or {})
        assert case.expect, case.id


def developer_cases():
    return load_cases(CASES / "developer")


def test_developer_cases_are_valid():
    cases = developer_cases()
    assert {c.id for c in cases} == set(REFERENCE)
    for case in cases:
        _parse_context({k: case.context.get(k) for k in ("task", "requirements", "design")})
        assert case.expect["hidden_tests"] and case.expect["must_change"], case.id


def _write(root: Path, files: dict[str, str]) -> None:
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _pytest(root: Path, tests: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--noconftest", "-o", "addopts=", *tests],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("case", developer_cases(), ids=lambda c: c.id)
def test_hidden_tests_fail_before_and_pass_with_the_reference(case, tmp_path):
    hidden = case.expect["hidden_tests"]
    before, after = tmp_path / "before", tmp_path / "after"
    for root in (before, after):
        _write(root, case.context["repository"])
        _write(root, hidden)
    _write(after, REFERENCE[case.id])
    assert _pytest(before, list(hidden)).returncode != 0, "hidden tests must fail on the unmodified repository"
    result = _pytest(after, list(hidden))
    assert result.returncode == 0, result.stdout[-2000:]
    existing = [p for p in case.context["repository"] if p.startswith("tests/test_")]
    assert _pytest(after, existing).returncode == 0  # the reference keeps the repository's own tests green
