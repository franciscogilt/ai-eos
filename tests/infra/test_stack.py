"""AWS infrastructure: synthesize the CDK stack (nothing is deployed) and check its security properties.

Needs the `infra` dependency group and Node.js:  uv sync --group infra
Skipped when aws-cdk-lib is missing, unless AIEOS_REQUIRE_CDK=1 (set in CI).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infrastructure" / "aws"))

try:
    import aws_cdk as cdk
    from aws_cdk.assertions import Match, Template
except ImportError:  # pragma: no cover
    if os.environ.get("AIEOS_REQUIRE_CDK") == "1":
        raise
    pytest.skip("aws-cdk-lib not installed (uv sync --group infra)", allow_module_level=True)

from aieos_infra.config import EnvConfig, load  # noqa: E402
from aieos_infra.stack import AieosStack  # noqa: E402

CONTEXT = {
    "github_repository": "franciscogilt/ai-eos",
    "oidc_issuer": "https://issuer.example",
    "oidc_audience": "aieos",
    "oidc_jwks_url": "https://issuer.example/.well-known/jwks.json",
    "temporal_address": "ns.acct.tmprl.cloud:7233",
    "temporal_namespace": "ns.acct",
    "github_app_id": "123",
}


def synth(**overrides: Any) -> Template:
    name = overrides.pop("name", "staging")
    first = overrides.pop("first_deploy", False)
    cfg = load(name, {**CONTEXT, **overrides})
    app = cdk.App()
    stack = AieosStack(
        app,
        f"t-{name}",
        cfg=cfg,
        image_tag="abc123",
        first_deploy=first,
        env=cdk.Environment(account="111111111111", region="us-east-1"),
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def staging() -> Template:
    return synth()


@pytest.fixture(scope="module")
def production() -> Template:
    return synth(
        name="production",
        certificate_arn="arn:aws:acm:us-east-1:111111111111:certificate/x",
        db_multi_az=True,
        create_github_oidc_provider=False,
    )


def resources(t: Template, kind: str) -> dict[str, Any]:
    return t.find_resources(kind)


def task_def(t: Template, container: str) -> dict[str, Any]:
    for res in resources(t, "AWS::ECS::TaskDefinition").values():
        defs = res["Properties"]["ContainerDefinitions"]
        if any(d["Name"] == container for d in defs):
            return res
    raise AssertionError(f"no task definition with container {container}")


def env_of(td: dict[str, Any], container: str) -> dict[str, Any]:
    d = next(d for d in td["Properties"]["ContainerDefinitions"] if d["Name"] == container)
    return {e["Name"]: e["Value"] for e in d.get("Environment", [])} | {
        s["Name"]: "<secret>" for s in d.get("Secrets", [])
    }


def policy_text_for_role(t: Template, role_logical_id_fragment: str) -> str:
    out = []
    for res in resources(t, "AWS::IAM::Policy").values():
        if role_logical_id_fragment in json.dumps(res["Properties"].get("Roles", [])):
            out.append(json.dumps(res["Properties"]["PolicyDocument"]))
    return "\n".join(out)


# ------------------------------------------------------------------ config validation
def test_placeholders_and_missing_https_are_refused():
    with pytest.raises(ValueError, match="oidc_issuer"):
        load("staging", {**CONTEXT, "oidc_issuer": "REPLACE_oidc_issuer_url"})
    with pytest.raises(ValueError, match="certificate_arn"):
        load("production", CONTEXT)
    with pytest.raises(ValueError, match="staging or production"):
        load("dev", CONTEXT)
    assert isinstance(load("staging", CONTEXT), EnvConfig)


def test_shipped_cdk_json_has_placeholders_until_configured():
    context = json.loads((ROOT / "infrastructure" / "aws" / "cdk.json").read_text())["context"]
    with pytest.raises(ValueError, match=r"set these in cdk\.json"):
        load("staging", context["aieos:staging"])


# ------------------------------------------------------------------ data protection
def test_artifact_bucket_is_private_encrypted_and_tls_only(staging):
    staging.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [
                    Match.object_like({"ServerSideEncryptionByDefault": Match.object_like({"SSEAlgorithm": "aws:kms"})})
                ]
            },
            "VersioningConfiguration": {"Status": "Enabled"},
        },
    )
    policy = json.dumps(resources(staging, "AWS::S3::BucketPolicy"))
    assert '"aws:SecureTransport": "false"' in policy and '"Effect": "Deny"' in policy


def test_database_is_private_encrypted_and_forces_tls(staging, production):
    staging.has_resource_properties(
        "AWS::RDS::DBInstance", {"StorageEncrypted": True, "PubliclyAccessible": False, "Engine": "postgres"}
    )
    staging.has_resource_properties(
        "AWS::RDS::DBParameterGroup", {"Parameters": Match.object_like({"rds.force_ssl": "1"})}
    )
    production.has_resource_properties(
        "AWS::RDS::DBInstance", {"DeletionProtection": True, "MultiAZ": True, "BackupRetentionPeriod": 30}
    )
    production.has_resource("AWS::RDS::DBInstance", {"DeletionPolicy": "Retain"})
    staging.has_resource("AWS::RDS::DBInstance", {"DeletionPolicy": "Snapshot"})


def test_database_accepts_only_aieos_tasks(staging):
    ingress = [
        r["Properties"]
        for r in resources(staging, "AWS::EC2::SecurityGroupIngress").values()
        if r["Properties"].get("FromPort") == 5432
    ]
    assert len(ingress) == 4  # api, agents, gateway, admin tasks
    assert all("SourceSecurityGroupId" in i and "CidrIp" not in i for i in ingress)


def test_kms_key_rotates_and_survives_stack_deletion(staging):
    staging.has_resource_properties("AWS::KMS::Key", {"EnableKeyRotation": True})
    staging.has_resource("AWS::KMS::Key", {"DeletionPolicy": "Retain"})


def test_images_are_immutable_and_scanned(staging):
    repos = resources(staging, "AWS::ECR::Repository")
    assert len(repos) == 2  # platform, sandbox
    for repo in repos.values():
        p = repo["Properties"]
        assert p["ImageTagMutability"] == "IMMUTABLE" and p["ImageScanningConfiguration"] == {"ScanOnPush": True}


# ------------------------------------------------------------------ least privilege between services
def test_no_plaintext_secrets_in_task_definitions(staging):
    for res in resources(staging, "AWS::ECS::TaskDefinition").values():
        for d in res["Properties"]["ContainerDefinitions"]:
            for e in d.get("Environment", []):
                name = e["Name"]
                assert not name.endswith(("PASSWORD", "API_KEY", "PRIVATE_KEY")), name
                assert "BEGIN" not in json.dumps(e["Value"])


def test_only_the_gateway_holds_github_and_s3_write(staging):
    gateway = task_def(staging, "gateway")
    agents = task_def(staging, "agents")
    gw_env, ag_env = env_of(gateway, "gateway"), env_of(agents, "agents")
    assert gw_env["SANDBOX_BACKEND"] == "fargate" and "GITHUB_APP_PRIVATE_KEY_SECRET_ARN" in gw_env
    assert "GITHUB_APP_PRIVATE_KEY_SECRET_ARN" not in ag_env and "SANDBOX_BACKEND" not in ag_env
    assert "ANTHROPIC_API_KEY" in ag_env and "ANTHROPIC_API_KEY" not in gw_env  # model keys: agents only

    gateway_policy = policy_text_for_role(staging, "GatewayTaskTaskRole")
    agents_policy = policy_text_for_role(staging, "AgentsTaskTaskRole")
    assert "s3:PutObject" in gateway_policy and "secretsmanager:GetSecretValue" in gateway_policy
    assert "s3:" not in agents_policy and "GitHubAppKey" not in agents_policy


def test_sandbox_tasks_have_no_credentials_and_no_internet(staging):
    td = task_def(staging, "sandbox")
    assert "TaskRoleArn" not in td["Properties"]  # no AWS credentials inside a sandbox
    container = td["Properties"]["ContainerDefinitions"][0]
    assert container["ReadonlyRootFilesystem"] is True and container["User"] == "0"
    assert container["EntryPoint"] == ["python3", "/opt/aieos/executor.py"]
    assert "LogConfiguration" not in container  # no egress to CloudWatch needed

    sg = next(
        r["Properties"]
        for r in resources(staging, "AWS::EC2::SecurityGroup").values()
        if r["Properties"].get("GroupDescription") == "Code sandbox: no internet"
    )
    egress = [e for e in sg.get("SecurityGroupEgress", [])]
    egress += [
        r["Properties"]
        for r in resources(staging, "AWS::EC2::SecurityGroupEgress").values()
        if "SandboxSg" in json.dumps(r["Properties"].get("GroupId"))
    ]
    assert egress and all(e.get("FromPort") == 443 and "CidrIp" not in e for e in egress)
    ingress = [
        r["Properties"]
        for r in resources(staging, "AWS::EC2::SecurityGroupIngress").values()
        if "SandboxSg" in json.dumps(r["Properties"].get("GroupId"))
    ]
    assert [i["FromPort"] for i in ingress] == [7070] and "Gateway" in json.dumps(ingress[0]["SourceSecurityGroupId"])

    # Sandbox subnets are isolated: no route to a NAT or internet gateway.
    for rt in resources(staging, "AWS::EC2::Route").values():
        if "sandbox" in json.dumps(rt["Properties"]["RouteTableId"]).lower():
            raise AssertionError("sandbox subnets must not have routes out of the VPC")

    # Their S3 endpoint only serves ECR's layer bucket.
    policies = [
        json.dumps(r["Properties"].get("PolicyDocument", {}))
        for r in resources(staging, "AWS::EC2::VPCEndpoint").values()
        if r["Properties"].get("VpcEndpointType", "Gateway") == "Gateway"
    ]
    assert any("starport-layer-bucket" in p for p in policies)


def test_gateway_may_start_only_sandbox_tasks(staging):
    policy = policy_text_for_role(staging, "GatewayTaskTaskRole")
    assert "ecs:RunTask" in policy and "SandboxTask" in policy
    assert "iam:PassRole" in policy and '"Action": "*"' not in policy


def test_api_is_https_only_in_production(production, staging):
    listeners = [r["Properties"] for r in resources(production, "AWS::ElasticLoadBalancingV2::Listener").values()]
    assert {li["Protocol"] for li in listeners} == {"HTTPS", "HTTP"}
    http = next(li for li in listeners if li["Protocol"] == "HTTP")
    assert http["DefaultActions"][0]["Type"] == "redirect"
    production.has_resource_properties("AWS::ElasticLoadBalancingV2::TargetGroup", {"HealthCheckPath": "/healthz"})


# ------------------------------------------------------------------ deploy role
def test_deploy_role_trusts_only_this_repositorys_environment(staging, production):
    for template, env in ((staging, "staging"), (production, "production")):
        roles = [
            r["Properties"]
            for r in resources(template, "AWS::IAM::Role").values()
            if "GitHub Actions deploys" in r["Properties"].get("Description", "")
        ]
        assert len(roles) == 1
        trust = json.dumps(roles[0]["AssumeRolePolicyDocument"])
        assert f"repo:franciscogilt/ai-eos:environment:{env}" in trust and "StringLike" not in trust
        assert roles[0].get("MaxSessionDuration") == 3600
    policy = policy_text_for_role(staging, "DeployRole")
    assert '"Action": "*"' not in policy and "iam:CreateRole" not in policy
    assert len(resources(production, "AWS::IAM::OIDCProvider")) == 0  # reuses the account's provider
    assert len(resources(staging, "AWS::IAM::OIDCProvider")) == 1
    assert not resources(staging, "Custom::AWSCDKOpenIdConnectProvider")  # no custom-resource Lambda


def test_first_deploy_runs_no_service_tasks():
    template = synth(first_deploy=True)
    for svc in resources(template, "AWS::ECS::Service").values():
        assert svc["Properties"]["DesiredCount"] == 0
    for svc in resources(synth(), "AWS::ECS::Service").values():
        assert svc["Properties"]["DesiredCount"] >= 1


def test_tracing_is_off_by_default(staging):
    for res in resources(staging, "AWS::ECS::TaskDefinition").values():
        names = [d["Name"] for d in res["Properties"]["ContainerDefinitions"]]
        assert "otel-collector" not in names
        for d in res["Properties"]["ContainerDefinitions"]:
            assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env_of(res, d["Name"])
    assert "xray:" not in json.dumps(resources(staging, "AWS::IAM::Policy"))


def test_tracing_adds_a_loopback_collector_to_the_three_services_only():
    t = synth(tracing=True)
    for service in ("web", "agents", "gateway"):  # "web" is the API container (ALB pattern)
        td = task_def(t, service)
        defs = {d["Name"]: d for d in td["Properties"]["ContainerDefinitions"]}
        main = next(n for n in defs if n != "otel-collector")
        collector = defs["otel-collector"]
        assert collector["Essential"] is False
        assert collector["Image"] == "public.ecr.aws/aws-observability/aws-otel-collector:v0.49.0"
        assert "PortMappings" not in collector  # nothing outside the task can reach it
        config = yaml.safe_load(env_of(td, "otel-collector")["AOT_CONFIG_CONTENT"])
        assert config["receivers"]["otlp"]["protocols"] == {"http": {"endpoint": "127.0.0.1:4318"}}
        assert config["service"]["pipelines"] == {
            "traces": {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["awsxray"]}
        }
        assert "aieos.workflow_id" in config["exporters"]["awsxray"]["indexed_attributes"]
        assert env_of(td, main)["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318"
    sandbox = task_def(t, "sandbox")["Properties"]["ContainerDefinitions"]
    assert [d["Name"] for d in sandbox] == ["sandbox"]
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env_of(task_def(t, "sandbox"), "sandbox")
    for role in ("GatewayTaskTaskRole", "AgentsTaskTaskRole"):
        policy = policy_text_for_role(t, role)
        assert "xray:PutTraceSegments" in policy and "xray:GetSamplingRules" not in policy


def test_dashboard_sign_in_settings_reach_the_api_only():
    t = synth(oidc_ui_client_id="aieos-ui", oidc_ui_extra_origins="https://login.example.com")
    api_env = env_of(task_def(t, "web"), "web")
    assert api_env["OIDC_UI_CLIENT_ID"] == "aieos-ui"
    assert api_env["OIDC_UI_EXTRA_ORIGINS"] == "https://login.example.com"
    assert "OIDC_UI_AUDIENCE" not in api_env
    assert "OIDC_UI_CLIENT_ID" not in env_of(task_def(t, "agents"), "agents")


def test_cloud_agents_by_default(staging):
    assert task_def(staging, "agents")
    assert "ModelApiKeys" in json.dumps(resources(staging, "AWS::SecretsManager::Secret"))
    assert not [
        r
        for r in resources(staging, "AWS::ECS::TaskDefinition").values()
        if any(d["Name"] == "tunnel" for d in r["Properties"]["ContainerDefinitions"])
    ]


def test_local_agents_leave_no_agents_service_or_model_keys_in_aws():
    t = synth(agents_location="local")
    names = [
        d["Name"]
        for r in resources(t, "AWS::ECS::TaskDefinition").values()
        for d in r["Properties"]["ContainerDefinitions"]
    ]
    assert "agents" not in names and "tunnel" in names
    assert not [s for s in resources(t, "AWS::ECS::Service") if "Agents" in s]
    assert "ModelApiKeys" not in json.dumps(resources(t, "AWS::SecretsManager::Secret"))

    tunnel = task_def(t, "tunnel")
    container = tunnel["Properties"]["ContainerDefinitions"][0]
    assert container["EntryPoint"] == ["sleep"] and container["Command"] == ["43200"]  # stops on its own
    assert "Secrets" not in container and "Environment" not in container  # holds no credentials
    policy = policy_text_for_role(t, "DbTunnelTaskTaskRole")
    assert "ssmmessages:OpenDataChannel" in policy
    for forbidden in ("s3:", "secretsmanager:", "ecs:", "iam:"):
        assert forbidden not in policy

    # The database accepts the tunnel's security group on 5432, and is still not public.
    ingress = [
        r["Properties"]
        for r in resources(t, "AWS::EC2::SecurityGroupIngress").values()
        if "DbTunnelSg" in json.dumps(r["Properties"].get("SourceSecurityGroupId"))
    ]
    assert [(i["FromPort"], i["ToPort"]) for i in ingress] == [(5432, 5432)]
    db = next(iter(resources(t, "AWS::RDS::DBInstance").values()))["Properties"]
    assert db.get("PubliclyAccessible") is False

    outputs = t.find_outputs("*")
    for key in (
        "DbTunnelTaskDefinition",
        "DbTunnelSecurityGroup",
        "DbEndpoint",
        "DbApiPasswordSecret",
        "TemporalAddress",
        "OidcIssuer",
    ):
        assert f"{key}Output" in outputs
    assert "ModelApiKeysSecretOutput" not in outputs


def test_agents_location_is_validated():
    with pytest.raises(ValueError, match="agents_location"):
        load("staging", {**CONTEXT, "agents_location": "mars"})


# ------------------------------------------------------------------ HTTPS without a domain + Cognito
EDGE = {k: v for k, v in CONTEXT.items() if not k.startswith("oidc_")} | {"identity": "cognito", "cloudfront": True}


@pytest.fixture(scope="module")
def edge() -> Template:
    cfg = load("staging", EDGE)
    app = cdk.App()
    stack = AieosStack(
        app,
        "t-edge",
        cfg=cfg,
        image_tag="abc123",
        first_deploy=False,
        env=cdk.Environment(account="111111111111", region="us-east-1"),
    )
    return Template.from_stack(stack)


def test_alb_is_internal_and_reachable_only_from_cloudfront(edge):
    (alb,) = resources(edge, "AWS::ElasticLoadBalancingV2::LoadBalancer").values()
    assert alb["Properties"]["Scheme"] == "internal"
    lb_sgs = json.dumps(alb["Properties"]["SecurityGroups"])
    rules = []
    for logical, sg in resources(edge, "AWS::EC2::SecurityGroup").items():
        if logical in lb_sgs:
            rules += sg["Properties"].get("SecurityGroupIngress", [])
    rules += [
        r["Properties"]
        for r in resources(edge, "AWS::EC2::SecurityGroupIngress").values()
        if json.dumps(r["Properties"]["GroupId"]).split('"')[3] in lb_sgs
    ]
    assert rules, "the ALB needs an ingress rule"
    for rule in rules:
        assert "CidrIp" not in rule and "CidrIpv6" not in rule  # never 0.0.0.0/0
        assert "SourcePrefixListId" in rule and rule["FromPort"] == 80
    assert "com.amazonaws.global.cloudfront.origin-facing" in json.dumps(resources(edge, "Custom::AWS"))


def test_cloudfront_forwards_auth_without_caching(edge):
    (dist,) = resources(edge, "AWS::CloudFront::Distribution").values()
    behavior = dist["Properties"]["DistributionConfig"]["DefaultCacheBehavior"]
    assert behavior["ViewerProtocolPolicy"] == "redirect-to-https"
    assert behavior["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # Managed-CachingDisabled
    assert behavior["OriginRequestPolicyId"] == "b689b0a8-53d0-40ab-baf2-68738e2966ac"  # AllViewerExceptHostHeader
    origin = dist["Properties"]["DistributionConfig"]["Origins"][0]
    assert "VpcOriginConfig" in origin
    assert resources(edge, "AWS::CloudFront::VpcOrigin")


def test_cognito_pool_and_public_pkce_client(edge):
    (pool,) = resources(edge, "AWS::Cognito::UserPool").values()
    props = pool["Properties"]
    assert props["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert props["Policies"]["PasswordPolicy"]["MinimumLength"] >= 12
    (client,) = resources(edge, "AWS::Cognito::UserPoolClient").values()
    c = client["Properties"]
    assert c.get("GenerateSecret") is False
    assert c["AllowedOAuthFlows"] == ["code"] and c["AllowedOAuthFlowsUserPoolClient"] is True
    assert c["PreventUserExistenceErrors"] == "ENABLED"
    callback = json.dumps(c["CallbackURLs"])
    assert "https://" in callback and "/ui/" in callback and "Edge" in callback  # the CloudFront address

    web = env_of(task_def(edge, "web"), "web")
    assert web["OIDC_AUDIENCE_CLAIM"] == "client_id"
    assert "cognito-idp" in json.dumps(web["OIDC_ISSUER"]) and "OIDC_UI_CLIENT_ID" in web
    gateway = env_of(task_def(edge, "gateway"), "gateway")
    assert "OIDC_AUDIENCE" in gateway and "OIDC_UI_CLIENT_ID" not in gateway
    assert "Edge" in json.dumps(edge.find_outputs("ApiUrlOutput"))


@pytest.mark.parametrize(
    "over,msg",
    [
        ({"identity": "cognito", "cloudfront": False}, "needs cloudfront"),
        ({"cloudfront": True, "certificate_arn": "arn:x"}, "either cloudfront or certificate_arn"),
        ({"identity": "okta"}, "identity must be"),
    ],
)
def test_edge_and_identity_validation(over, msg):
    with pytest.raises(ValueError, match=msg):
        load("staging", {**CONTEXT, **over})


def test_external_identity_still_needs_oidc_settings():
    with pytest.raises(ValueError, match="oidc_issuer"):
        load("staging", {k: v for k, v in CONTEXT.items() if k != "oidc_issuer"})


def test_pause_script_finds_what_it_needs_in_the_outputs(staging):
    outputs = staging.find_outputs("*")
    for key in ("ClusterName", "ApiServiceName", "GatewayServiceName", "DbInstanceId", "AgentsServiceName"):
        assert f"{key}Output" in outputs
    local = synth(agents_location="local").find_outputs("*")
    assert "AgentsServiceNameOutput" not in local and "ApiServiceNameOutput" in local


# ------------------------------------------------------------------ cheaper staging
def test_nat_instance_is_outbound_only_and_patched():
    t = synth(nat="instance", endpoint_azs=1)
    assert not resources(t, "AWS::EC2::NatGateway")
    (inst,) = resources(t, "AWS::EC2::Instance").values()
    assert inst["Properties"]["InstanceType"] == "t4g.nano"
    assert inst["Properties"]["SourceDestCheck"] is False
    assert "dnf-automatic" in json.dumps(inst["Properties"]["UserData"])
    nat_sgs = json.dumps(inst["Properties"]["SecurityGroupIds"])
    ingress = []
    for logical, sg in resources(t, "AWS::EC2::SecurityGroup").items():
        if logical in nat_sgs:
            ingress += sg["Properties"].get("SecurityGroupIngress", [])
    # It must accept the VPC's own traffic (or nothing gets out), and nothing from the internet.
    (vpc_id,) = resources(t, "AWS::EC2::VPC")
    assert ingress and all(r.get("CidrIp") != "0.0.0.0/0" for r in ingress)
    assert all(r.get("CidrIp") == {"Fn::GetAtt": [vpc_id, "CidrBlock"]} for r in ingress)
    # Private subnets route out through the instance.
    routes = [r["Properties"] for r in resources(t, "AWS::EC2::Route").values() if "InstanceId" in r["Properties"]]
    assert routes


def test_one_az_of_ecr_endpoints_when_asked(staging):
    def subnet_count(template):
        eps = [
            e["Properties"]
            for e in resources(template, "AWS::EC2::VPCEndpoint").values()
            if e["Properties"].get("VpcEndpointType") == "Interface"
        ]
        return sorted(len(e["SubnetIds"]) for e in eps)

    assert subnet_count(staging) == [2, 2]
    assert subnet_count(synth(endpoint_azs=1)) == [1, 1]


@pytest.mark.parametrize(
    "over,msg",
    [
        ({"nat": "cheap"}, "nat must be"),
        ({"endpoint_azs": 3}, "endpoint_azs"),
        ({"name": "production", "nat": "instance", "certificate_arn": "arn:x"}, "production uses NAT gateways"),
    ],
)
def test_cost_options_are_validated(over, msg):
    name = over.pop("name", "staging")
    with pytest.raises(ValueError, match=msg):
        load(name, {**CONTEXT, **over})


# ------------------------------------------------------------------ email notifications
def test_notifications_off_by_default(staging):
    assert not resources(staging, "AWS::SES::EmailIdentity")
    assert "NOTIFY_BACKEND" not in env_of(task_def(staging, "gateway"), "gateway")
    assert "ses:" not in json.dumps(resources(staging, "AWS::IAM::Policy"))


def test_notifications_give_only_the_gateway_one_sender_identity():
    t = synth(notifications_from="aieos@example.com")
    (identity,) = resources(t, "AWS::SES::EmailIdentity").values()
    assert identity["Properties"]["EmailIdentity"] == "aieos@example.com"
    gw = env_of(task_def(t, "gateway"), "gateway")
    assert gw["NOTIFY_BACKEND"] == "ses" and gw["NOTIFY_FROM"] == "aieos@example.com" and "PUBLIC_URL" in gw
    policy = policy_text_for_role(t, "GatewayTaskTaskRole")
    assert (
        "ses:SendEmail" in policy
        and "identity/" in policy
        and '"Resource": "*"' not in policy.split("ses:SendEmail")[1][:200]
    )
    for role in ("AgentsTaskTaskRole", "ApiTaskDefTaskRole"):
        assert "ses:" not in policy_text_for_role(t, role)
    with pytest.raises(ValueError, match="notifications_from"):
        load("staging", {**CONTEXT, "notifications_from": "not an address"})


def test_only_the_api_may_create_users_in_the_pool(edge):
    web = env_of(task_def(edge, "web"), "web")
    assert "COGNITO_USER_POOL_ID" in web
    (pool_id,) = resources(edge, "AWS::Cognito::UserPool")
    statements = [
        st
        for res in resources(edge, "AWS::IAM::Policy").values()
        if "ApiTaskDef" in json.dumps(res["Properties"].get("Roles", []))
        for st in res["Properties"]["PolicyDocument"]["Statement"]
        if "cognito-idp" in json.dumps(st["Action"])
    ]
    assert statements == [
        {
            "Action": ["cognito-idp:AdminCreateUser", "cognito-idp:AdminGetUser"],
            "Effect": "Allow",
            "Resource": {"Fn::GetAtt": [pool_id, "Arn"]},  # this pool only, these two actions only
        }
    ]
    for role in ("GatewayTaskTaskRole",):
        assert "cognito-idp" not in policy_text_for_role(edge, role)
