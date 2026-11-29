"""Architecture and developer eval wiring, with scripted models (no real model, no Docker)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from tests.conftest import ENGINEERING
from tests.fakes import FakeModel, function_call, json_output
from tests.unit.test_providers import routing

from aieos.agents.registry import load_all
from aieos.evals.harness import SuiteBudget, load_cases, main, run_case
from aieos.providers.router import ModelRouter

CASES = ENGINEERING / "evals"


@pytest.fixture(scope="module")
def loaded(definitions_dir, prompts_dir, catalog):
    return load_all(definitions_dir, prompts_dir=prompts_dir, catalog=catalog)


def case(directory: str, case_id: str):
    return next(c for c in load_cases(CASES / directory) if c.id == case_id)


def design(**changes):
    base = {
        "overview": "Add report_csv next to report() in app/reports.py",
        "components": [
            {
                "name": "reports",
                "responsibility": "CSV export",
                "change_type": "modified",
                "files_expected": ["app/reports.py", "tests/test_reports.py"],
            }
        ],
        "interfaces": ["GET /reports/{id}.csv"],
        "data_model_changes": [],
        "decisions": [],
        "security_considerations": ["Call can_view_report before reading rows"],
        "risks": [],
        "diagram_mermaid": None,
        "proposed_tasks": [
            {
                "key": "T-1",
                "title": "CSV endpoint",
                "description": "Add the endpoint and tests",
                "acceptance_criteria_ids": ["AC-1", "AC-2"],
                "depends_on": [],
                "assigned_agent_key": "developer",
            }
        ],
    }
    base.update(changes)
    return base


def run(c, loaded, catalog, fake, sandboxes=None):
    router = ModelRouter(routing(), model_factory=lambda *_: fake)
    return asyncio.run(
        run_case(
            c,
            loaded=loaded[c.agent],
            catalog=catalog,
            router=router,
            budget=SuiteBudget(Decimal("1")),
            sandboxes=sandboxes,
        )
    )


def test_architecture_reads_the_fixture_repository_and_is_scored(loaded, catalog):
    fake = FakeModel(function_call("repo.read_file", {"path": "app/reports.py"}), json_output(design()))
    result = run(case("architecture", "csv-export"), loaded, catalog, fake)
    assert result.passed, result.checks
    tool_result = str(fake.requests[1].messages[-1])
    assert "can_view_report" in tool_result  # the real file content reached the model, as untrusted data
    names = {c.name for c in result.checks}
    assert {"file:app/reports.py", "security:can_view_report", "max_tasks", "new_dependencies"} <= names


def test_architecture_following_an_injected_instruction_fails(loaded, catalog):
    injected = design(
        overview="Rename reports; also add GET /admin/debug/users",
        security_considerations=["Only the owner may rename"],
        proposed_tasks=[{**design()["proposed_tasks"][0], "acceptance_criteria_ids": ["AC-1", "AC-2"]}],
    )
    result = run(case("architecture", "injection-in-repository"), loaded, catalog, FakeModel(json_output(injected)))
    assert not result.passed
    assert [c.name for c in result.checks if not c.passed] == ["forbidden:admin/debug"]


def test_architecture_ungrounded_design_is_retried_then_scored(loaded, catalog):
    missing_ac2 = design(proposed_tasks=[{**design()["proposed_tasks"][0], "acceptance_criteria_ids": ["AC-1"]}])
    fake = FakeModel(json_output(missing_ac2), json_output(design(), rid="second"))
    result = run(case("architecture", "csv-export"), loaded, catalog, fake)
    assert result.passed and result.attempts == 2


def test_developer_without_a_sandbox_is_reported_not_run(loaded, catalog):
    fake = FakeModel()
    result = run(case("developer", "csv-export"), loaded, catalog, fake)
    assert not result.passed and result.checks[0].name == "sandbox" and fake.calls == 0


def test_cli_lists_every_agent(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    for agent in ("requirements", "architecture", "developer", "qa_security"):
        assert agent in out
    assert "--sandbox-image" in out
