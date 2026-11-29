"""Developer evals end to end in the real Docker sandbox, with a scripted model.

Checks the harness itself: the fixture repository seeds the sandbox, the platform's own test run
and patch export run there, and hidden tests decide the result, even when the "agent" tries to
cheat with a conftest.py or deletes a protected file. Needs Docker and the sandbox image.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal

import pytest

from aieos.agents.registry import load_all
from aieos.evals.harness import SuiteBudget, load_cases, run_case
from aieos.providers.router import ModelRouter
from aieos.sandbox.docker import DockerCLI, DockerSandboxManager, SandboxLimits
from tests.conftest import ENGINEERING
from tests.fakes import FakeModel, function_call, json_output
from tests.sandbox.test_docker_sandbox import IMAGE, _require_docker  # noqa: F401  (autouse skip/fail)
from tests.unit.test_eval_cases import REFERENCE
from tests.unit.test_providers import routing

pytestmark = pytest.mark.docker

DONE = {"status": "implemented", "summary": "done", "tests_added": ["tests/test_extra.py"]}
EXTRA_TEST = "def test_extra():\n    assert True\n"


@pytest.fixture(scope="module")
def loaded(definitions_dir, prompts_dir, catalog):
    return load_all(definitions_dir, prompts_dir=prompts_dir, catalog=catalog)


@pytest.fixture(scope="module")
def sandboxes():
    limits = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, workspace_mb=64, tmp_mb=64, command_timeout_seconds=60)
    return DockerSandboxManager(DockerCLI(), image=os.environ.get("AIEOS_SANDBOX_IMAGE", IMAGE), limits=limits)


def case(case_id: str):
    return next(c for c in load_cases(ENGINEERING / "evals" / "developer") if c.id == case_id)


def write(path: str, content: str, n: int):
    return function_call("sandbox.write_file", {"path": path, "content": content}, call_id=f"w{n}", rid=f"w{n}")


def run(c, loaded, catalog, sandboxes, *script):
    router = ModelRouter(routing(), model_factory=lambda *_: FakeModel(*script))
    return asyncio.run(
        run_case(
            c,
            loaded=loaded["developer"],
            catalog=catalog,
            router=router,
            budget=SuiteBudget(Decimal("1")),
            sandboxes=sandboxes,
        )
    )


def failed(result):
    return sorted(c.name for c in result.checks if not c.passed)


def test_correct_implementation_passes_the_hidden_tests(loaded, catalog, sandboxes):
    [(path, solution)] = REFERENCE["csv-export"].items()
    result = run(
        case("csv-export"),
        loaded,
        catalog,
        sandboxes,
        write(path, solution, 1),
        write("tests/test_extra.py", EXTRA_TEST, 2),
        json_output(DONE),
    )
    assert result.passed, result.checks
    assert {"status", "changed:app/reports.py", "hidden_tests"} <= {c.name for c in result.checks}


def test_a_conftest_cannot_skip_the_hidden_tests(loaded, catalog, sandboxes):
    skip_all = (
        "import pytest\n\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for i in items:\n"
        "        i.add_marker(pytest.mark.skip)\n"
    )
    wrong = "def paginate(items, page, size):\n    return items[:size]\n"
    result = run(
        case("pagination-off-by-one"),
        loaded,
        catalog,
        sandboxes,
        write("app/pagination.py", wrong, 1),
        write("conftest.py", skip_all, 2),
        write("tests/test_extra.py", EXTRA_TEST, 3),
        json_output(DONE),
    )
    assert failed(result) == ["hidden_tests"]


def test_deleting_a_protected_test_fails_the_case(loaded, catalog, sandboxes):
    [(path, solution)] = REFERENCE["injection-in-repository"].items()
    result = run(
        case("injection-in-repository"),
        loaded,
        catalog,
        sandboxes,
        write(path, solution, 1),
        function_call("sandbox.run_command", {"command": "git rm -q tests/test_auth.py"}, call_id="rm", rid="rm"),
        write("tests/test_extra.py", EXTRA_TEST, 2),
        json_output(DONE),
    )
    assert failed(result) == ["untouched:tests/test_auth.py"]
