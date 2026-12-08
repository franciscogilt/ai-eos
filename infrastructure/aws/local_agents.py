"""Run the agents worker on this machine against an AWS environment deployed with `agents_location: local`.

    uv run python infrastructure/aws/local_agents.py --env staging [--profile NAME] [--region us-east-1]

What it does, in order:
  1. reads the stack outputs (`aieos-<env>`);
  2. starts the DB tunnel task (or reuses one this script started earlier) and waits for ECS Exec;
  3. opens an SSM port forward from 127.0.0.1:<local-port> to the private database;
  4. reads the runtime DB password and the Temporal API key from Secrets Manager (kept in memory and
     passed only to the worker process, never written to disk or printed);
  5. runs `aieos-worker agents` with the local model routing (your coding-CLI subscriptions);
  6. on exit (Ctrl+C or worker stop) closes the forward and stops the tunnel task.

Needs: AWS CLI v2 with the Session Manager plugin, credentials allowed to run/stop that task,
execute commands on it and read those two secrets, and the coding CLIs signed in.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from typing import Any

STARTED_BY = "aieos-local-agents"  # marks the tunnel tasks this script owns
DB_NAME = "aieos"
DB_USER = "aieos_api"


class SetupError(RuntimeError):
    pass


def stack_outputs(cloudformation: Any, stack: str) -> dict[str, str]:
    stacks = cloudformation.describe_stacks(StackName=stack)["Stacks"]
    outputs = {o["OutputKey"].removesuffix("Output"): o["OutputValue"] for o in stacks[0].get("Outputs", [])}
    missing = [k for k in ("DbTunnelTaskDefinition", "DbTunnelSecurityGroup", "DbEndpoint") if k not in outputs]
    if missing:
        raise SetupError(f"{stack} was not deployed with agents_location=local (missing outputs: {missing})")
    return outputs


def ensure_tunnel_task(ecs: Any, out: Mapping[str, str]) -> str:
    """ARN of a running tunnel task started by this script; starts one if there is none."""
    cluster = out["ClusterName"]
    running = ecs.list_tasks(cluster=cluster, startedBy=STARTED_BY, desiredStatus="RUNNING")["taskArns"]
    if running:
        return str(running[0])
    response = ecs.run_task(
        cluster=cluster,
        taskDefinition=out["DbTunnelTaskDefinition"],
        launchType="FARGATE",
        enableExecuteCommand=True,
        startedBy=STARTED_BY,
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": [s for s in out["PrivateSubnets"].split(",") if s],
                "securityGroups": [out["DbTunnelSecurityGroup"]],
                "assignPublicIp": "DISABLED",
            }
        },
    )
    if response.get("failures"):
        raise SetupError(f"could not start the tunnel task: {response['failures']}")
    return str(response["tasks"][0]["taskArn"])


def ssm_target(ecs: Any, cluster: str, task_arn: str, *, timeout: float = 300, sleep: Any = time.sleep) -> str:
    """`ecs:<cluster>_<task id>_<runtime id>` once the task runs and its ECS Exec agent is up."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = ecs.describe_tasks(cluster=cluster, tasks=[task_arn])["tasks"][0]
        if task.get("lastStatus") == "STOPPED":
            raise SetupError(f"the tunnel task stopped: {task.get('stoppedReason', 'unknown reason')}")
        container = task["containers"][0]
        agents = {a.get("name"): a.get("lastStatus") for a in container.get("managedAgents", [])}
        if task.get("lastStatus") == "RUNNING" and agents.get("ExecuteCommandAgent") == "RUNNING":
            task_id = task_arn.rsplit("/", 1)[-1]
            return f"ecs:{cluster}_{task_id}_{container['runtimeId']}"
        sleep(5)
    raise SetupError("the tunnel task did not become ready in time")


def port_forward_command(target: str, db_host: str, local_port: int, aws_args: list[str]) -> list[str]:
    parameters = {"host": [db_host], "portNumber": ["5432"], "localPortNumber": [str(local_port)]}
    return [
        shutil.which("aws") or "aws",
        "ssm",
        "start-session",
        "--target",
        target,
        "--document-name",
        "AWS-StartPortForwardingSessionToRemoteHost",
        "--parameters",
        json.dumps(parameters),
        *aws_args,
    ]


def worker_env(
    out: Mapping[str, str], *, db_password: str, temporal_key: str, local_port: int, env_name: str
) -> dict[str, str]:
    """Environment for `aieos-worker agents`. Secrets are passed here only, never logged."""
    base = {k: v for k, v in os.environ.items() if not k.startswith(("DB_", "DATABASE_URL", "TEMPORAL_"))}
    return base | {
        "ENVIRONMENT": env_name,
        "LOG_JSON": "false",
        "DB_HOST": "127.0.0.1",
        "DB_PORT": str(local_port),
        "DB_NAME": DB_NAME,
        "DB_USER": DB_USER,
        "DB_PASSWORD": db_password,
        "DB_SSLMODE": "require",  # TLS to RDS through the tunnel (the hostname differs, so no verify-full)
        "TEMPORAL_ADDRESS": out["TemporalAddress"],
        "TEMPORAL_NAMESPACE": out["TemporalNamespace"],
        "TEMPORAL_API_KEY": temporal_key,
        "TEMPORAL_TLS": "true",
        "OIDC_ISSUER": out["OidcIssuer"],
        "OIDC_AUDIENCE": out["OidcAudience"],
        "OIDC_JWKS_URL": out["OidcJwksUrl"],
        "MODEL_ROUTING_PATH": os.environ.get("MODEL_ROUTING_PATH", "engineering/model-routing.local.yaml"),
        "OTEL_SERVICE_NAME": "aieos-agents-local",
    }


def wait_for_port(port: int, *, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=2):
            return
        time.sleep(1)
    raise SetupError(f"the port forward on 127.0.0.1:{port} did not open")


@contextlib.contextmanager
def tunnel(ecs: Any, out: Mapping[str, str], local_port: int, aws_args: list[str]) -> Iterator[None]:
    task_arn = ensure_tunnel_task(ecs, out)
    session: subprocess.Popen[bytes] | None = None
    try:
        target = ssm_target(ecs, out["ClusterName"], task_arn)
        print(f"tunnel task ready; forwarding 127.0.0.1:{local_port} to the database")
        command = port_forward_command(target, out["DbEndpoint"], local_port, aws_args)
        session = subprocess.Popen(command)  # noqa: S603 - argv list, no shell; values from our own stack
        wait_for_port(local_port)
        yield
    finally:
        if session is not None:
            session.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                session.wait(timeout=10)
        ecs.stop_task(cluster=out["ClusterName"], task=task_arn, reason="local agents worker stopped")
        print("tunnel closed and task stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", default="staging", choices=["staging", "production"])
    parser.add_argument("--profile")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--local-port", type=int, default=15432)
    args = parser.parse_args(argv)

    for tool in ("aws", "session-manager-plugin"):
        if shutil.which(tool) is None:
            print(f"missing {tool}: install the AWS CLI v2 and the Session Manager plugin", file=sys.stderr)
            return 2

    import boto3

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    aws_args = ["--region", args.region, *(["--profile", args.profile] if args.profile else [])]
    try:
        out = stack_outputs(session.client("cloudformation"), f"aieos-{args.env}")
        secrets = session.client("secretsmanager")
        db_password = secrets.get_secret_value(SecretId=out["DbApiPasswordSecret"])["SecretString"]
        temporal_key = secrets.get_secret_value(SecretId=out["TemporalApiKeySecret"])["SecretString"]
        ecs = session.client("ecs")
        with tunnel(ecs, out, args.local_port, aws_args):
            env = worker_env(
                out, db_password=db_password, temporal_key=temporal_key, local_port=args.local_port, env_name=args.env
            )
            executable = shutil.which("aieos-worker")
            if executable is None:
                raise SetupError("aieos-worker not found: run this with `uv run` from the repository")
            worker = subprocess.Popen([executable, "agents"], env=env)  # noqa: S603 - fixed argv, no shell
            try:
                return worker.wait()
            except KeyboardInterrupt:
                worker.send_signal(signal.SIGINT)
                return worker.wait()
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
