"""infrastructure/aws/pause.py with fake AWS clients: no AWS calls are made."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infrastructure" / "aws"))

import pause as p

OUT = {
    "ClusterName": "c",
    "ApiServiceName": "api",
    "GatewayServiceName": "gw",
    "DbInstanceId": "db1",
}


class Fake:
    def __init__(self, db: str = "available", tunnels: list[str] | None = None) -> None:
        self.db = db
        self.tunnels = tunnels or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def call(**kw: Any) -> Any:
            self.calls.append((name, kw))
            if name == "describe_db_instances":
                return {"DBInstances": [{"DBInstanceStatus": self.db}]}
            if name == "list_tasks":
                return {"taskArns": self.tunnels}
            return {}

        return call

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def test_pause_scales_to_zero_and_stops_the_tunnel_but_keeps_the_db_by_default():
    ecs, rds = Fake(tunnels=["arn:task/t1"]), Fake()
    p.pause(ecs, rds, OUT, stop_db=False, say=lambda _: None)
    updates = [kw for name, kw in ecs.calls if name == "update_service"]
    assert {(u["service"], u["desiredCount"]) for u in updates} == {("api", 0), ("gw", 0)}
    assert ("stop_task", {"cluster": "c", "task": "arn:task/t1", "reason": "environment paused"}) in ecs.calls
    assert "stop_db_instance" not in rds.names()


def test_pause_with_stop_db_and_cloud_agents():
    ecs, rds = Fake(), Fake()
    p.pause(ecs, rds, OUT | {"AgentsServiceName": "agents"}, stop_db=True, say=lambda _: None)
    assert {kw["service"] for name, kw in ecs.calls if name == "update_service"} == {"api", "gw", "agents"}
    assert ("stop_db_instance", {"DBInstanceIdentifier": "db1"}) in rds.calls


def test_pause_does_not_stop_a_db_that_is_not_available():
    rds = Fake(db="backing-up")
    p.pause(Fake(), rds, OUT, stop_db=True, say=lambda _: None)
    assert "stop_db_instance" not in rds.names()


def test_resume_starts_the_db_and_waits_before_the_services():
    ecs, rds, order = Fake(), Fake(db="stopped"), []
    p.resume(ecs, rds, OUT, count=1, wait_db=lambda: order.append("waited"), say=lambda _: None)
    assert ("start_db_instance", {"DBInstanceIdentifier": "db1"}) in rds.calls
    assert order == ["waited"]
    assert {(kw["service"], kw["desiredCount"]) for n, kw in ecs.calls if n == "update_service"} == {
        ("api", 1),
        ("gw", 1),
    }


def test_resume_with_a_running_db_does_not_wait():
    waited = []
    p.resume(Fake(), Fake(db="available"), OUT, count=2, wait_db=lambda: waited.append(1), say=lambda _: None)
    assert waited == []


def test_production_needs_an_explicit_flag(capsys):
    assert p.main(["pause", "--env", "production"]) == 2
    assert "allow-production" in capsys.readouterr().err
    assert p.main(["resume", "--count", "0"]) == 2
