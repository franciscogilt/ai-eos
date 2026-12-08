"""infrastructure/aws/local_agents.py with fake AWS clients: no AWS calls are made."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infrastructure" / "aws"))

import local_agents as la

OUT = {
    "ClusterName": "aieos-staging",
    "DbTunnelTaskDefinition": "arn:aws:ecs:us-east-1:111111111111:task-definition/tunnel:1",
    "DbTunnelSecurityGroup": "sg-tunnel",
    "DbEndpoint": "db.internal.example",
    "PrivateSubnets": "subnet-a,subnet-b",
    "TemporalAddress": "ns.acct.tmprl.cloud:7233",
    "TemporalNamespace": "ns.acct",
    "OidcIssuer": "https://issuer.example",
    "OidcAudience": "client-id",
    "OidcJwksUrl": "https://issuer.example/jwks.json",
}
TASK = "arn:aws:ecs:us-east-1:111111111111:task/aieos-staging/abc123"


class FakeEcs:
    def __init__(self, running: list[str] | None = None, states: list[dict[str, Any]] | None = None) -> None:
        self.running = running or []
        self.states = states or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tasks(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("list_tasks", kw))
        return {"taskArns": self.running}

    def run_task(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("run_task", kw))
        return {"tasks": [{"taskArn": TASK}], "failures": []}

    def describe_tasks(self, **kw: Any) -> dict[str, Any]:
        return {"tasks": [self.states.pop(0)]}


def task_state(status: str, agent: str | None) -> dict[str, Any]:
    managed = [{"name": "ExecuteCommandAgent", "lastStatus": agent}] if agent else []
    return {"lastStatus": status, "containers": [{"runtimeId": "abc123-999", "managedAgents": managed}]}


def test_outputs_must_come_from_a_local_agents_stack():
    class Cf:
        def describe_stacks(self, StackName):
            return {"Stacks": [{"Outputs": [{"OutputKey": "ClusterNameOutput", "OutputValue": "c"}]}]}

    with pytest.raises(la.SetupError, match="agents_location=local"):
        la.stack_outputs(Cf(), "aieos-staging")


def test_starts_a_private_tunnel_task_with_exec_enabled():
    ecs = FakeEcs()
    assert la.ensure_tunnel_task(ecs, OUT) == TASK
    (_, kw) = next(c for c in ecs.calls if c[0] == "run_task")
    assert kw["enableExecuteCommand"] is True and kw["startedBy"] == la.STARTED_BY
    vpc = kw["networkConfiguration"]["awsvpcConfiguration"]
    assert vpc == {"subnets": ["subnet-a", "subnet-b"], "securityGroups": ["sg-tunnel"], "assignPublicIp": "DISABLED"}


def test_reuses_a_running_tunnel_task():
    ecs = FakeEcs(running=[TASK])
    assert la.ensure_tunnel_task(ecs, OUT) == TASK
    assert not [c for c in ecs.calls if c[0] == "run_task"]


def test_waits_for_the_exec_agent_then_builds_the_target():
    ecs = FakeEcs(
        states=[task_state("PENDING", None), task_state("RUNNING", "PENDING"), task_state("RUNNING", "RUNNING")]
    )
    target = la.ssm_target(ecs, "aieos-staging", TASK, sleep=lambda _: None)
    assert target == "ecs:aieos-staging_abc123_abc123-999"


def test_a_stopped_tunnel_task_is_reported():
    ecs = FakeEcs(states=[{"lastStatus": "STOPPED", "stoppedReason": "no capacity", "containers": [{}]}])
    with pytest.raises(la.SetupError, match="no capacity"):
        la.ssm_target(ecs, "c", TASK, sleep=lambda _: None)


def test_port_forward_goes_to_the_database_only():
    cmd = la.port_forward_command("ecs:c_t_r", "db.internal.example", 15432, ["--region", "us-east-1"])
    assert Path(cmd[0]).stem == "aws" and cmd[1:3] == ["ssm", "start-session"]
    assert cmd[cmd.index("--document-name") + 1] == "AWS-StartPortForwardingSessionToRemoteHost"
    params = json.loads(cmd[cmd.index("--parameters") + 1])
    assert params == {"host": ["db.internal.example"], "portNumber": ["5432"], "localPortNumber": ["15432"]}


def test_worker_env_uses_the_tunnel_and_drops_conflicting_local_settings(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://local/should-not-win")
    monkeypatch.setenv("TEMPORAL_ADDRESS", "localhost:7233")
    monkeypatch.delenv("MODEL_ROUTING_PATH", raising=False)
    env = la.worker_env(OUT, db_password="pw-from-secrets", temporal_key="tk", local_port=15432, env_name="staging")
    assert "DATABASE_URL" not in env
    assert (env["DB_HOST"], env["DB_PORT"], env["DB_SSLMODE"]) == ("127.0.0.1", "15432", "require")
    assert env["DB_USER"] == "aieos_api" and env["DB_PASSWORD"] == "pw-from-secrets"
    assert env["TEMPORAL_ADDRESS"] == OUT["TemporalAddress"] and env["TEMPORAL_TLS"] == "true"
    assert env["MODEL_ROUTING_PATH"] == "engineering/model-routing.local.yaml"
    assert env["ENVIRONMENT"] == "staging"


def test_the_worker_settings_accept_that_environment(monkeypatch):
    """The environment built above is enough for the worker's settings (no OIDC or DB values missing)."""
    from aieos.core.settings import Settings

    env = la.worker_env(OUT, db_password="pw", temporal_key="tk", local_port=15432, env_name="staging")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    s = Settings(_env_file=None)
    url = s.database_url.get_secret_value()
    assert url.startswith("postgresql+psycopg://aieos_api:pw@127.0.0.1:15432/aieos") and "sslmode=require" in url
