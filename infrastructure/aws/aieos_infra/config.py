"""Per-environment settings, read from cdk.json context (`aieos:<env>`), validated before synthesis."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_PLACEHOLDER = re.compile(r"REPLACE")


@dataclass(frozen=True)
class EnvConfig:
    name: str  # staging | production
    github_repository: str  # owner/repo allowed to deploy through OIDC
    temporal_address: str
    temporal_namespace: str
    # "external": an OIDC provider you run (set oidc_issuer/audience/jwks_url).
    # "cognito": the stack creates an Amazon Cognito user pool and the dashboard's app client.
    identity: str = "external"
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    certificate_arn: str | None = None  # ACM certificate for the API's HTTPS listener
    github_app_id: str | None = None  # not secret; the private key is in Secrets Manager
    db_instance_class: str = "t4g.micro"
    db_multi_az: bool = False
    db_allocated_storage_gb: int = 20
    nat_gateways: int = 1
    # "gateway": AWS-managed NAT gateway (about 33 USD/month each). "instance": a t4g.nano NAT instance
    # (about 3 USD/month; no automatic failover, so for staging), with automatic security updates.
    nat: str = "gateway"
    # Availability zones that hold the sandboxes' ECR interface endpoints (each zone costs per hour).
    # Sandboxes in either zone reach them through the VPC; 1 is enough outside production.
    endpoint_azs: int = 2
    api_desired_count: int = 1
    agents_desired_count: int = 1
    # Web dashboard sign-in: a public OIDC client with redirect URI https://<api-host>/ui/.
    oidc_ui_client_id: str | None = None
    oidc_ui_audience: str | None = None
    oidc_ui_extra_origins: str | None = None  # comma-separated, when the token endpoint is on another origin
    # "cloud": the agents worker runs on Fargate with model API keys from Secrets Manager.
    # "local": it runs on an operator's machine (coding-CLI subscriptions, no API keys in AWS) and
    # reaches the private database through an on-demand SSM tunnel task (see infrastructure/aws/local_agents.py).
    agents_location: str = "cloud"
    # HTTPS without a domain: CloudFront (default *.cloudfront.net certificate) in front of an internal
    # ALB reached through a CloudFront VPC origin; the ALB has no public address.
    cloudfront: bool = False
    # Email notifications (pending approvals, budget alerts) through Amazon SES from this address.
    # The stack creates the SES identity; AWS emails the address a verification link.
    notifications_from: str | None = None
    # Traces to AWS X-Ray through an ADOT collector sidecar in the API, agents and gateway tasks.
    tracing: bool = False
    create_github_oidc_provider: bool = True
    log_retention_days: int = 30
    model_routing_path: str = "engineering/model-routing.yaml"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def production(self) -> bool:
        return self.name == "production"


def load(name: str, context: dict[str, Any] | None) -> EnvConfig:
    if name not in ("staging", "production"):
        raise ValueError("environment must be staging or production (cdk ... -c env=staging)")
    if not context:
        raise ValueError(f"no `aieos:{name}` block in cdk.json context")
    cfg = EnvConfig(name=name, **context)
    missing = [
        k
        for k in (
            "github_repository",
            "temporal_address",
            "temporal_namespace",
            *(
                ("oidc_issuer", "oidc_audience", "oidc_jwks_url")
                if context.get("identity", "external") == "external"
                else ()
            ),
        )
        if not getattr(cfg, k) or _PLACEHOLDER.search(str(getattr(cfg, k)))
    ]
    if missing:
        raise ValueError(f"aieos:{name}: set these in cdk.json before synthesizing: {', '.join(missing)}")
    if cfg.nat not in ("gateway", "instance"):
        raise ValueError("nat must be gateway or instance")
    if cfg.production and cfg.nat == "instance":
        raise ValueError("production uses NAT gateways: a NAT instance has no automatic failover")
    if cfg.endpoint_azs not in (1, 2):
        raise ValueError("endpoint_azs must be 1 or 2")
    if cfg.notifications_from is not None and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cfg.notifications_from):
        raise ValueError("notifications_from must be an email address")
    if cfg.identity not in ("external", "cognito"):
        raise ValueError("identity must be external or cognito")
    if cfg.production and not (cfg.certificate_arn or cfg.cloudfront):
        raise ValueError("production needs certificate_arn or cloudfront: the API is served over HTTPS only")
    if cfg.cloudfront and cfg.certificate_arn:
        raise ValueError("use either cloudfront or certificate_arn, not both")
    if cfg.identity == "cognito" and not cfg.cloudfront:
        raise ValueError("identity=cognito needs cloudfront: the sign-in redirect must be an HTTPS address")
    if cfg.agents_location not in ("cloud", "local"):
        raise ValueError("agents_location must be cloud or local")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cfg.github_repository):
        raise ValueError("github_repository must be owner/repo")
    return cfg
