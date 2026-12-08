"""Pause or resume an AWS environment to save money while nobody uses it.

    uv run python infrastructure/aws/pause.py pause  --env staging [--stop-db] [--profile NAME]
    uv run python infrastructure/aws/pause.py resume --env staging [--profile NAME]
    uv run python infrastructure/aws/pause.py status --env staging

pause   scales the API, gateway (and agents, when they run in AWS) to 0 tasks and stops the DB tunnel
        task. With --stop-db it also stops the database. AWS starts a stopped RDS instance again
        by itself after 7 days, so a longer pause needs another `pause --stop-db`.
resume  starts the database if it is stopped, waits until it is available, then sets each service
        back to 1 task (or to --count).

What keeps costing while paused: the NAT gateway, the load balancer, the ECR interface endpoints,
KMS, Secrets Manager, and the database storage (plus its instance unless --stop-db). Running
workflows wait in Temporal and continue after resume. A `cdk deploy` also restores the configured
task counts.

Production is refused unless --allow-production is given.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

SERVICES = ("ApiServiceName", "GatewayServiceName", "AgentsServiceName")
TUNNEL_STARTED_BY = "aieos-local-agents"


def outputs(cloudformation: Any, stack: str) -> dict[str, str]:
    stacks = cloudformation.describe_stacks(StackName=stack)["Stacks"]
    return {o["OutputKey"].removesuffix("Output"): o["OutputValue"] for o in stacks[0].get("Outputs", [])}


def services(out: dict[str, str]) -> list[str]:
    return [out[k] for k in SERVICES if out.get(k)]


def pause(ecs: Any, rds: Any, out: dict[str, str], *, stop_db: bool, say: Callable[[str], None] = print) -> None:
    cluster = out["ClusterName"]
    for name in services(out):
        ecs.update_service(cluster=cluster, service=name, desiredCount=0)
        say(f"{name}: 0 tasks")
    for arn in ecs.list_tasks(cluster=cluster, startedBy=TUNNEL_STARTED_BY, desiredStatus="RUNNING")["taskArns"]:
        ecs.stop_task(cluster=cluster, task=arn, reason="environment paused")
        say("DB tunnel task stopped")
    if stop_db:
        status = db_status(rds, out["DbInstanceId"])
        if status == "available":
            rds.stop_db_instance(DBInstanceIdentifier=out["DbInstanceId"])
            say("database stopping (AWS starts it again by itself after 7 days)")
        else:
            say(f"database is {status}; not stopped")


def resume(
    ecs: Any,
    rds: Any,
    out: dict[str, str],
    *,
    count: int,
    wait_db: Callable[[], None],
    say: Callable[[str], None] = print,
) -> None:
    status = db_status(rds, out["DbInstanceId"])
    if status in ("stopped", "stopping"):
        if status == "stopped":
            rds.start_db_instance(DBInstanceIdentifier=out["DbInstanceId"])
        say("database starting; waiting until it is available (usually a few minutes)")
    if status != "available":
        wait_db()
    cluster = out["ClusterName"]
    for name in services(out):
        ecs.update_service(cluster=cluster, service=name, desiredCount=count)
        say(f"{name}: {count} task(s)")


def db_status(rds: Any, instance_id: str) -> str:
    return str(rds.describe_db_instances(DBInstanceIdentifier=instance_id)["DBInstances"][0]["DBInstanceStatus"])


def status(ecs: Any, rds: Any, out: dict[str, str], say: Callable[[str], None] = print) -> None:
    names = services(out)
    described = ecs.describe_services(cluster=out["ClusterName"], services=names)["services"] if names else []
    for svc in described:
        say(f"{svc['serviceName']}: desired {svc['desiredCount']}, running {svc['runningCount']}")
    say(f"database: {db_status(rds, out['DbInstanceId'])}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["pause", "resume", "status"])
    parser.add_argument("--env", default="staging", choices=["staging", "production"])
    parser.add_argument("--stop-db", action="store_true", help="pause: also stop the database")
    parser.add_argument("--count", type=int, default=1, help="resume: tasks per service")
    parser.add_argument("--profile")
    parser.add_argument("--region")
    parser.add_argument("--allow-production", action="store_true")
    args = parser.parse_args(argv)
    if args.env == "production" and args.action != "status" and not args.allow_production:
        print("refusing to pause or resume production without --allow-production", file=sys.stderr)
        return 2
    if not 1 <= args.count <= 10:
        print("--count must be between 1 and 10", file=sys.stderr)
        return 2

    import boto3

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    ecs, rds = session.client("ecs"), session.client("rds")
    out = outputs(session.client("cloudformation"), f"aieos-{args.env}")
    if args.action == "pause":
        pause(ecs, rds, out, stop_db=args.stop_db)
    elif args.action == "resume":

        def wait_db() -> None:
            rds.get_waiter("db_instance_available").wait(
                DBInstanceIdentifier=out["DbInstanceId"], WaiterConfig={"Delay": 30, "MaxAttempts": 40}
            )

        resume(ecs, rds, out, count=args.count, wait_db=wait_db)
    else:
        status(ecs, rds, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
