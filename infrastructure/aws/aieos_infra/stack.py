"""AI-EOS on AWS: one stack per environment.

Network     VPC over 2 AZs: public (ALB, NAT), private with egress (services), isolated (RDS).
Data        RDS PostgreSQL 16 (encrypted, TLS forced, isolated subnets); S3 artifact bucket (KMS,
            TLS only, no public access, versioned). One customer-managed KMS key with rotation.
Edge        Either a public ALB with an ACM certificate, or (`cloudfront`) CloudFront with its default
            certificate in front of an internal ALB reached through a VPC origin.
Identity    An external OIDC provider, or (`identity: cognito`) an Amazon Cognito user pool.
Compute     ECS cluster.
            - api: Fargate behind the ALB.
            - agents worker: Fargate, no inbound traffic, no S3 and no GitHub access (it reaches tools
              only through the gateway, via Temporal); or, with `agents_location: local`, on an
              operator's machine through an on-demand DB tunnel task.
            - gateway worker: Fargate. It alone holds the GitHub App key and S3 write access, and starts
              one Fargate task per code sandbox (isolated subnets, no AWS credentials).
            - one-off tasks: bootstrap-db, migrate, publish-agents.
Secrets     Secrets Manager: RDS master (generated), owner and runtime DB passwords (generated), and
            empty placeholders for the GitHub App key, Temporal Cloud API key and model API keys that
            an operator fills in. No secret is ever passed as plain text in a task definition.
Deploy      GitHub Actions OIDC role, limited to this repository's `<env>` environment.

Synthesizing creates nothing. Deploying is a separate, deliberate `cdk deploy` (see README).
"""

from __future__ import annotations

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_ses as ses
from constructs import Construct

from aieos_infra.config import EnvConfig

DB_NAME = "aieos"
SANDBOX_IMAGE_TAG = "latest"  # the deploy workflow passes an immutable tag via the image_tag context

# Pinned: >= v0.34 is needed for X-Ray to accept W3C trace ids. Update deliberately.
ADOT_COLLECTOR_IMAGE = "public.ecr.aws/aws-observability/aws-otel-collector:v0.49.0"
OTLP_HTTP_PORT = 4318
# Listens on loopback only (no other task can send to it). Indexed attributes become searchable
# X-Ray annotations. Spans hold no prompts or tool content (see docs/observability.md).
COLLECTOR_CONFIG = f"""
receivers:
  otlp:
    protocols:
      http:
        endpoint: 127.0.0.1:{OTLP_HTTP_PORT}
processors:
  batch: {{}}
exporters:
  awsxray:
    indexed_attributes: [aieos.workflow_id, aieos.org_id, aieos.agent_run_id, gen_ai.agent.name]
service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [batch]
      exporters: [awsxray]
"""


class AieosStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cfg: EnvConfig,
        image_tag: str,
        first_deploy: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.cfg = cfg
        # First deploy: create everything but run no service tasks (their images are not pushed yet).
        running = 0 if first_deploy else None
        retain = RemovalPolicy.RETAIN if cfg.production else RemovalPolicy.SNAPSHOT

        # ------------------------------------------------------------------ network
        nat_provider = _nat_instance() if cfg.nat == "instance" else None
        self.vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=cfg.nat_gateways,
            nat_gateway_provider=nat_provider,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="private", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=22),
                ec2.SubnetConfiguration(name="data", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
                # Code sandboxes: no route out of the VPC at all.
                ec2.SubnetConfiguration(name="sandbox", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=22),
            ],
        )
        if isinstance(nat_provider, ec2.NatInstanceProviderV2):
            # OUTBOUND_ONLY opens no inbound rule: without this the instance drops the private subnets'
            # traffic. Only the VPC's own range may use it; nothing from the internet.
            nat_provider.connections.allow_from(
                ec2.Peer.ipv4(self.vpc.vpc_cidr_block), ec2.Port.all_traffic(), "NAT for this VPC"
            )
        sandbox_subnets = ec2.SubnetSelection(subnet_group_name="sandbox")
        self.vpc.add_gateway_endpoint(
            "S3Endpoint",
            service=ec2.GatewayVpcEndpointAwsService.S3,
            subnets=[ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)],
        )
        # Sandboxes reach S3 only to pull image layers from ECR's bucket (no other bucket, so no exfiltration).
        self.vpc.add_gateway_endpoint(
            "SandboxS3Endpoint", service=ec2.GatewayVpcEndpointAwsService.S3, subnets=[sandbox_subnets]
        ).add_to_policy(
            iam.PolicyStatement(
                principals=[iam.AnyPrincipal()],
                actions=["s3:GetObject"],
                resources=[f"arn:aws:s3:::prod-{self.region}-starport-layer-bucket/*"],
            )
        )
        self.vpc.add_flow_log("FlowLog", traffic_type=ec2.FlowLogTrafficType.REJECT)

        # ------------------------------------------------------------------ encryption and storage
        # Never deleted with the stack: it protects backups and retained data.
        self.key = kms.Key(
            self,
            "DataKey",
            enable_key_rotation=True,
            alias=f"alias/aieos-{cfg.name}",
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.bucket = s3.Bucket(
            self,
            "Artifacts",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=self.key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=Duration.days(30))],
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ------------------------------------------------------------------ database
        self.db_sg = ec2.SecurityGroup(
            self, "DbSg", vpc=self.vpc, allow_all_outbound=False, description="PostgreSQL: only from AI-EOS tasks"
        )
        params = rds.ParameterGroup(
            self,
            "DbParams",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_16),
            parameters={"rds.force_ssl": "1", "log_min_duration_statement": "2000"},
        )
        self.db = rds.DatabaseInstance(
            self,
            "Db",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_16),
            instance_type=ec2.InstanceType(cfg.db_instance_class),
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            security_groups=[self.db_sg],
            credentials=rds.Credentials.from_generated_secret("aieos_master", encryption_key=self.key),
            allocated_storage=cfg.db_allocated_storage_gb,
            max_allocated_storage=cfg.db_allocated_storage_gb * 5,
            storage_encrypted=True,
            storage_encryption_key=self.key,
            multi_az=cfg.db_multi_az,
            publicly_accessible=False,
            backup_retention=Duration.days(30 if cfg.production else 7),
            deletion_protection=cfg.production,
            parameter_group=params,
            cloudwatch_logs_exports=["postgresql"],
            auto_minor_version_upgrade=True,
            removal_policy=retain,
        )

        def generated(name: str, description: str) -> secretsmanager.Secret:
            return secretsmanager.Secret(
                self,
                name,
                description=description,
                encryption_key=self.key,
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    exclude_punctuation=True, password_length=40
                ),
            )

        def operator_filled(name: str, description: str) -> secretsmanager.Secret:
            # Created with a random placeholder; an operator replaces the value (never from code).
            return secretsmanager.Secret(self, name, description=description, encryption_key=self.key)

        self.owner_pw = generated("DbOwnerPassword", "aieos_owner: migrations and tenant administration")
        self.api_pw = generated("DbApiPassword", "aieos_api: runtime role (member of aieos_app, subject to RLS)")
        self.github_key = operator_filled("GitHubAppKey", "GitHub App private key (PEM), read by the gateway only")
        self.temporal_key = operator_filled("TemporalApiKey", "Temporal Cloud API key")
        cloud_agents = cfg.agents_location == "cloud"
        self.model_keys = (
            operator_filled(
                "ModelApiKeys", 'JSON: {"ANTHROPIC_API_KEY": "...", "GEMINI_API_KEY": "...", "OPENAI_API_KEY": "..."}'
            )
            if cloud_agents
            else None  # local agents use the operator's coding CLIs: no model API keys in AWS
        )

        # ------------------------------------------------------------------ images and cluster
        def repository(name: str) -> ecr.Repository:
            return ecr.Repository(
                self,
                name,
                image_scan_on_push=True,
                image_tag_mutability=ecr.TagMutability.IMMUTABLE,
                encryption=ecr.RepositoryEncryption.KMS,
                encryption_key=self.key,
                lifecycle_rules=[ecr.LifecycleRule(max_image_count=30)],
                removal_policy=RemovalPolicy.RETAIN,
            )

        self.platform_repo = repository("PlatformRepo")
        self.sandbox_repo = repository("SandboxRepo")
        platform_image = ecs.ContainerImage.from_ecr_repository(self.platform_repo, image_tag)

        self.cluster = ecs.Cluster(self, "Cluster", vpc=self.vpc, container_insights_v2=ecs.ContainerInsights.ENABLED)
        self.log_group = logs.LogGroup(
            self,
            "Logs",
            retention=_retention(cfg.log_retention_days),
            removal_policy=RemovalPolicy.RETAIN if cfg.production else RemovalPolicy.DESTROY,
        )

        # ------------------------------------------------------------------ identity
        self.user_pool: cognito.UserPool | None = None
        if cfg.identity == "cognito":
            self.user_pool = cognito.UserPool(
                self,
                "Users",
                self_sign_up_enabled=False,  # an operator creates users (aws cognito-idp admin-create-user)
                sign_in_aliases=cognito.SignInAliases(email=True),
                feature_plan=cognito.FeaturePlan.ESSENTIALS,
                mfa=cognito.Mfa.OPTIONAL,
                mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
                password_policy=cognito.PasswordPolicy(min_length=12),
                account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
                deletion_protection=cfg.production,
                removal_policy=RemovalPolicy.RETAIN if cfg.production else RemovalPolicy.DESTROY,
            )
            self.user_pool_domain = self.user_pool.add_domain(
                "LoginDomain",
                cognito_domain=cognito.CognitoDomainOptions(domain_prefix=f"aieos-{cfg.name}-{self.account}"),
            )
            oidc_issuer = f"https://cognito-idp.{self.region}.amazonaws.com/{self.user_pool.user_pool_id}"
            oidc_jwks_url = f"{oidc_issuer}/.well-known/jwks.json"
        else:
            oidc_issuer, oidc_jwks_url = cfg.oidc_issuer, cfg.oidc_jwks_url

        common_env = {
            **({"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{OTLP_HTTP_PORT}"} if cfg.tracing else {}),
            "ENVIRONMENT": cfg.name,
            "LOG_JSON": "true",
            "OIDC_ISSUER": oidc_issuer,
            "OIDC_JWKS_URL": oidc_jwks_url,
            # With Cognito the audience is the app client, created after the edge (set below).
            **({"OIDC_AUDIENCE": cfg.oidc_audience} if cfg.identity == "external" else {}),
            "TEMPORAL_ADDRESS": cfg.temporal_address,
            "TEMPORAL_NAMESPACE": cfg.temporal_namespace,
            "TEMPORAL_TLS": "true",
            "S3_ARTIFACT_BUCKET": self.bucket.bucket_name,
            "S3_REGION": self.region,
            "S3_KMS_KEY_ID": self.key.key_arn,
            "MODEL_ROUTING_PATH": cfg.model_routing_path,
            "DB_HOST": self.db.db_instance_endpoint_address,
            "DB_PORT": self.db.db_instance_endpoint_port,
            "DB_NAME": DB_NAME,
            "DB_USER": "aieos_api",
        }
        runtime_secrets = {
            "DB_PASSWORD": ecs.Secret.from_secrets_manager(self.api_pw),
            "TEMPORAL_API_KEY": ecs.Secret.from_secrets_manager(self.temporal_key),
        }
        model_secrets = (
            {
                name: ecs.Secret.from_secrets_manager(self.model_keys, name)
                for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")
            }
            if self.model_keys is not None
            else {}
        )

        # ------------------------------------------------------------------ api (public, behind the ALB)
        certificate = (
            acm.Certificate.from_certificate_arn(self, "ApiCert", cfg.certificate_arn) if cfg.certificate_arn else None
        )
        api = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Api",
            cluster=self.cluster,
            desired_count=cfg.api_desired_count,
            cpu=512,
            memory_limit_mib=1024,
            public_load_balancer=not cfg.cloudfront,
            open_listener=not cfg.cloudfront,  # behind CloudFront: only CloudFront may connect (below)
            certificate=certificate,
            redirect_http=certificate is not None,
            protocol=elbv2.ApplicationProtocol.HTTPS if certificate else elbv2.ApplicationProtocol.HTTP,
            task_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=platform_image,
                container_port=8000,
                environment={
                    **common_env,
                    **(_ui_env(cfg) if cfg.identity == "external" else {}),
                    "OTEL_SERVICE_NAME": "aieos-api",
                },
                secrets=runtime_secrets,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_group=self.log_group),
            ),
        )
        if running is not None:  # the pattern refuses 0; set it on the underlying resource instead
            api.service.node.default_child.add_property_override("DesiredCount", running)  # type: ignore[union-attr]
        api.target_group.configure_health_check(path="/healthz", healthy_http_codes="200")
        api.load_balancer.set_attribute("routing.http.drop_invalid_header_fields.enabled", "true")
        self.bucket.grant_read(api.task_definition.task_role)  # downloads via presigned URLs
        self._collector(api.task_definition, cfg, "api")
        self._db_access(api.service.connections)
        self.api = api

        # ------------------------------------------------------------------ edge (HTTPS without a domain)
        self.distribution: cloudfront.Distribution | None = None
        if cfg.cloudfront:
            api.load_balancer.connections.allow_from(
                ec2.Peer.prefix_list(_managed_prefix_list(self, "CloudFrontPrefixList", CLOUDFRONT_ORIGIN_FACING)),
                ec2.Port.tcp(80),
                "CloudFront origin-facing servers only",
            )
            self.distribution = cloudfront.Distribution(
                self,
                "Edge",
                comment=f"aieos-{cfg.name}",
                default_behavior=cloudfront.BehaviorOptions(
                    origin=origins.VpcOrigin.with_application_load_balancer(
                        api.load_balancer, protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY
                    ),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                    # Nothing is cached, so the Authorization header can be forwarded to the API.
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                ),
                price_class=cloudfront.PriceClass.PRICE_CLASS_100,
                http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            )
        public_url = (
            f"https://{self.distribution.distribution_domain_name}"
            if self.distribution is not None
            else f"{'https' if certificate else 'http'}://{api.load_balancer.load_balancer_dns_name}"
        )

        # ------------------------------------------------------------------ dashboard sign-in (Cognito)
        oidc_audience = cfg.oidc_audience
        if self.user_pool is not None:
            client = self.user_pool.add_client(
                "Dashboard",
                generate_secret=False,  # a browser app: authorization code + PKCE, no client secret
                auth_flows=cognito.AuthFlow(user_password=False, user_srp=False, admin_user_password=False),
                o_auth=cognito.OAuthSettings(
                    flows=cognito.OAuthFlows(authorization_code_grant=True, implicit_code_grant=False),
                    scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                    callback_urls=[f"{public_url}/ui/"],
                    logout_urls=[f"{public_url}/ui/"],
                ),
                access_token_validity=Duration.hours(1),
                id_token_validity=Duration.hours(1),
                refresh_token_validity=Duration.hours(12),
                prevent_user_existence_errors=True,
            )
            oidc_audience = client.user_pool_client_id
            common_env["OIDC_AUDIENCE"] = oidc_audience
            container = api.task_definition.default_container
            assert container is not None
            for key, value in {
                "OIDC_AUDIENCE": oidc_audience,
                "OIDC_AUDIENCE_CLAIM": "client_id",  # Cognito access tokens carry client_id, not aud
                "OIDC_UI_CLIENT_ID": oidc_audience,
                "OIDC_UI_SCOPES": "openid email profile",
                "OIDC_UI_EXTRA_ORIGINS": self.user_pool_domain.base_url(),  # the token endpoint's origin
                "COGNITO_USER_POOL_ID": self.user_pool.user_pool_id,  # members invited from the dashboard
            }.items():
                container.add_environment(key, value)
            # Inviting a member creates (or finds) their Cognito user: these two actions, on this pool only.
            api.task_definition.add_to_task_role_policy(
                iam.PolicyStatement(
                    actions=["cognito-idp:AdminCreateUser", "cognito-idp:AdminGetUser"],
                    resources=[self.user_pool.user_pool_arn],
                )
            )

        # ------------------------------------------------------------------ agents worker (no inbound)
        self.agents: ecs.FargateService | None = None
        self.tunnel_td: ecs.FargateTaskDefinition | None = None
        if cloud_agents:
            agents_td = ecs.FargateTaskDefinition(self, "AgentsTask", cpu=1024, memory_limit_mib=2048)
            agents_td.add_container(
                "agents",
                image=platform_image,
                entry_point=["aieos-worker"],
                command=["agents"],
                environment={**common_env, "OTEL_SERVICE_NAME": "aieos-agents"},
                secrets={**runtime_secrets, **model_secrets},
                logging=ecs.LogDrivers.aws_logs(stream_prefix="agents", log_group=self.log_group),
                readonly_root_filesystem=True,
            )
            self._collector(agents_td, cfg, "agents")
            self.agents = ecs.FargateService(
                self,
                "Agents",
                cluster=self.cluster,
                task_definition=agents_td,
                desired_count=cfg.agents_desired_count if running is None else running,
                vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            )
            self._db_access(self.agents.connections)
        else:
            self._db_tunnel(platform_image)

        # ------------------------------------------------------------------ code sandboxes (one Fargate task each)
        self.sandbox_sg = ec2.SecurityGroup(
            self, "SandboxSg", vpc=self.vpc, allow_all_outbound=False, description="Code sandbox: no internet"
        )
        endpoint_sg = ec2.SecurityGroup(
            self,
            "SandboxEndpointSg",
            vpc=self.vpc,
            allow_all_outbound=False,
            description="ECR endpoints for sandbox image pulls",
        )
        endpoint_sg.add_ingress_rule(self.sandbox_sg, ec2.Port.tcp(443), "sandbox image pulls")
        for name, service in (
            ("EcrApiEndpoint", ec2.InterfaceVpcEndpointAwsService.ECR),
            ("EcrDkrEndpoint", ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER),
        ):
            self.vpc.add_interface_endpoint(
                name,
                service=service,
                subnets=ec2.SubnetSelection(
                    subnet_group_name="sandbox", availability_zones=self.vpc.availability_zones[: cfg.endpoint_azs]
                ),
                security_groups=[endpoint_sg],
                private_dns_enabled=True,
            )
        self.sandbox_sg.add_egress_rule(endpoint_sg, ec2.Port.tcp(443), "ECR endpoints")
        # S3 (image layers) through the restricted gateway endpoint above.
        self.sandbox_sg.add_egress_rule(
            ec2.Peer.prefix_list(_s3_prefix_list(self)), ec2.Port.tcp(443), "S3 gateway endpoint (ECR layers)"
        )

        self.sandbox_td = ecs.FargateTaskDefinition(
            self,
            "SandboxTask",
            family=f"aieos-{cfg.name}-sandbox",
            cpu=1024,
            memory_limit_mib=2048,
            ephemeral_storage_gib=21,
        )
        self.sandbox_td.add_volume(name="workspace")
        self.sandbox_td.add_volume(name="tmp")
        sandbox = self.sandbox_td.add_container(
            "sandbox",
            image=ecs.ContainerImage.from_ecr_repository(self.sandbox_repo, image_tag),
            entry_point=["python3", "/opt/aieos/executor.py"],
            user="0",  # the executor drops every command to uid 65534
            readonly_root_filesystem=True,
            port_mappings=[ecs.PortMapping(container_port=7070)],
            environment={"AIEOS_WORKSPACE": "/workspace", "AIEOS_EXECUTOR_PORT": "7070"},
            linux_parameters=ecs.LinuxParameters(self, "SandboxLinux", init_process_enabled=True),
        )
        sandbox.add_mount_points(
            ecs.MountPoint(source_volume="workspace", container_path="/workspace", read_only=False),
            ecs.MountPoint(source_volume="tmp", container_path="/tmp", read_only=False),  # noqa: S108
        )
        # No task role at all: code in a sandbox gets no AWS credentials.
        self.sandbox_td.node.default_child.add_property_deletion_override("TaskRoleArn")  # type: ignore[union-attr]
        self.sandbox_repo.grant_pull(self.sandbox_td.obtain_execution_role())
        self.sandbox_token = generated("SandboxTokenKey", "Gateway key for per-sandbox executor tokens")

        # ------------------------------------------------------------------ gateway worker (Fargate, no inbound)
        gateway_td = ecs.FargateTaskDefinition(self, "GatewayTask", cpu=512, memory_limit_mib=1024)
        gateway_td.add_container(
            "gateway",
            image=platform_image,
            entry_point=["aieos-worker"],
            command=["gateway"],
            environment={
                **common_env,
                "OTEL_SERVICE_NAME": "aieos-gateway",
                "SANDBOX_BACKEND": "fargate",
                "SANDBOX_ECS_CLUSTER": self.cluster.cluster_name,
                "SANDBOX_TASK_DEFINITION": self.sandbox_td.task_definition_arn,
                "SANDBOX_SUBNETS": ",".join(
                    sn.subnet_id for sn in self.vpc.select_subnets(subnet_group_name="sandbox").subnets
                ),
                "SANDBOX_SECURITY_GROUPS": self.sandbox_sg.security_group_id,
                "SANDBOX_TOKEN_SECRET_ARN": self.sandbox_token.secret_arn,
                # Valid Fargate size: 1 vCPU with 2 GB.
                "SANDBOX_DEFAULT_CPUS": "1",
                "SANDBOX_DEFAULT_MEMORY_MB": "2048",
                "GITHUB_APP_PRIVATE_KEY_SECRET_ARN": self.github_key.secret_arn,
                **({"GITHUB_APP_ID": cfg.github_app_id} if cfg.github_app_id else {}),
            },
            secrets=runtime_secrets,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="gateway", log_group=self.log_group),
            readonly_root_filesystem=True,
        )
        self._collector(gateway_td, cfg, "gateway")
        if cfg.notifications_from:
            sender = ses.EmailIdentity(self, "NotifySender", identity=ses.Identity.email(cfg.notifications_from))
            gateway_container = gateway_td.default_container
            assert gateway_container is not None
            for key, value in {
                "NOTIFY_BACKEND": "ses",
                "NOTIFY_FROM": cfg.notifications_from,
                "PUBLIC_URL": public_url,
            }.items():
                gateway_container.add_environment(key, value)
            # Only this sender identity; SES checks the From identity on SendEmail.
            gateway_td.add_to_task_role_policy(
                iam.PolicyStatement(
                    actions=["ses:SendEmail"],
                    resources=[f"arn:aws:ses:{self.region}:{self.account}:identity/{sender.email_identity_name}"],
                )
            )
        gateway_role = gateway_td.task_role
        self.github_key.grant_read(gateway_role)
        self.sandbox_token.grant_read(gateway_role)
        self.bucket.grant_read_write(gateway_role)
        gateway_role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="StartSandboxTasks",
                actions=["ecs:RunTask"],
                resources=[self.sandbox_td.task_definition_arn],
                conditions={"ArnEquals": {"ecs:cluster": self.cluster.cluster_arn}},
            )
        )
        gateway_role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="ManageSandboxTasks",
                actions=["ecs:StopTask", "ecs:DescribeTasks", "ecs:ListTasks", "ecs:TagResource"],
                resources=["*"],
                conditions={"ArnEquals": {"ecs:cluster": self.cluster.cluster_arn}},
            )
        )
        gateway_role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="PassSandboxExecutionRole",
                actions=["iam:PassRole"],
                resources=[self.sandbox_td.obtain_execution_role().role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}},
            )
        )
        self.gateway = ecs.FargateService(
            self,
            "Gateway",
            cluster=self.cluster,
            task_definition=gateway_td,
            desired_count=1 if running is None else running,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
        )
        self._db_access(self.gateway.connections)
        self.sandbox_sg.add_ingress_rule(
            self.gateway.connections.security_groups[0], ec2.Port.tcp(7070), "gateway to sandbox executor"
        )

        # ------------------------------------------------------------------ one-off tasks (run by the deploy workflow)
        self.admin_sg = ec2.SecurityGroup(self, "AdminTaskSg", vpc=self.vpc, description="One-off admin tasks")
        self._db_access(ec2.Connections(security_groups=[self.admin_sg]))
        self.admin_td = ecs.FargateTaskDefinition(self, "AdminTask", cpu=256, memory_limit_mib=512)
        self.admin_td.add_container(
            "admin",
            image=platform_image,
            entry_point=["sh", "-c"],
            command=["echo 'override the command: bootstrap-db | migrate | publish-agents'"],
            environment={
                "MASTER_DB_HOST": self.db.db_instance_endpoint_address,
                "MASTER_DB_NAME": "postgres",
                "OWNER_DB_HOST": self.db.db_instance_endpoint_address,
                "OWNER_DB_NAME": DB_NAME,
                "OWNER_DB_USER": "aieos_owner",
            },
            secrets={
                "MASTER_DB_USER": ecs.Secret.from_secrets_manager(self.db.secret, "username"),  # type: ignore[arg-type]
                "MASTER_DB_PASSWORD": ecs.Secret.from_secrets_manager(self.db.secret, "password"),  # type: ignore[arg-type]
                "OWNER_DB_PASSWORD": ecs.Secret.from_secrets_manager(self.owner_pw),
                "DB_PASSWORD": ecs.Secret.from_secrets_manager(self.api_pw),
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="admin", log_group=self.log_group),
        )

        # ------------------------------------------------------------------ GitHub Actions deploy role (OIDC)
        self.deploy_role = self._deploy_role(cfg)

        for name, value in {
            "ApiUrl": public_url,
            "ClusterName": self.cluster.cluster_name,
            "PlatformRepo": self.platform_repo.repository_uri,
            "SandboxRepo": self.sandbox_repo.repository_uri,
            "AdminTaskDefinition": self.admin_td.task_definition_arn,
            "AdminSecurityGroup": self.admin_sg.security_group_id,
            "PrivateSubnets": ",".join(s.subnet_id for s in self.vpc.private_subnets),
            "DeployRoleArn": self.deploy_role.role_arn,
            "ApiServiceName": api.service.service_name,
            "GatewayServiceName": self.gateway.service_name,
            "DbInstanceId": self.db.instance_identifier,
            **({"AgentsServiceName": self.agents.service_name} if self.agents is not None else {}),
            "GitHubAppKeySecret": self.github_key.secret_arn,
            "TemporalApiKeySecret": self.temporal_key.secret_arn,
            "TemporalAddress": cfg.temporal_address,
            "TemporalNamespace": cfg.temporal_namespace,
            "OidcIssuer": oidc_issuer,
            "OidcAudience": oidc_audience,
            "OidcJwksUrl": oidc_jwks_url,
            **({"UserPoolId": self.user_pool.user_pool_id} if self.user_pool is not None else {}),
            **({"ModelApiKeysSecret": self.model_keys.secret_arn} if self.model_keys is not None else {}),
            **(
                {
                    "DbTunnelTaskDefinition": self.tunnel_td.task_definition_arn,
                    "DbTunnelSecurityGroup": self.tunnel_sg.security_group_id,
                    "DbEndpoint": self.db.db_instance_endpoint_address,
                    "DbApiPasswordSecret": self.api_pw.secret_arn,
                }
                if self.tunnel_td is not None
                else {}
            ),
        }.items():
            CfnOutput(self, f"{name}Output", value=value)

    def _db_tunnel(self, image: ecs.ContainerImage) -> None:
        """On-demand task an operator starts to reach the private database from their machine through
        SSM port forwarding (ECS Exec). Nothing listens on the internet; the database stays private.
        It sleeps at most 12 hours, then stops on its own."""
        self.tunnel_sg = ec2.SecurityGroup(self, "DbTunnelSg", vpc=self.vpc, description="On-demand DB tunnel")
        self._db_access(ec2.Connections(security_groups=[self.tunnel_sg]))
        self.tunnel_td = ecs.FargateTaskDefinition(self, "DbTunnelTask", cpu=256, memory_limit_mib=512)
        self.tunnel_td.add_container(
            "tunnel",
            image=image,
            entry_point=["sleep"],
            command=["43200"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="tunnel", log_group=self.log_group),
        )
        # ECS Exec needs only these, on the task role; the task holds no other AWS permission.
        self.tunnel_td.add_to_task_role_policy(
            iam.PolicyStatement(
                actions=[
                    "ssmmessages:CreateControlChannel",
                    "ssmmessages:CreateDataChannel",
                    "ssmmessages:OpenControlChannel",
                    "ssmmessages:OpenDataChannel",
                ],
                resources=["*"],
            )
        )

    def _collector(self, task_definition: ecs.TaskDefinition, cfg: EnvConfig, name: str) -> None:
        """ADOT collector sidecar: OTLP/HTTP on the task's loopback only, exported to X-Ray.

        Not essential: if it stops, the service keeps running and spans are dropped."""
        if not cfg.tracing:
            return
        task_definition.add_container(
            "otel-collector",
            image=ecs.ContainerImage.from_registry(ADOT_COLLECTOR_IMAGE),
            essential=False,
            memory_reservation_mib=64,
            environment={"AOT_CONFIG_CONTENT": COLLECTOR_CONFIG},
            logging=ecs.LogDrivers.aws_logs(stream_prefix=f"{name}-otel", log_group=self.log_group),
        )
        # X-Ray has no resource-level permissions for these two actions.
        task_definition.add_to_task_role_policy(
            iam.PolicyStatement(actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"], resources=["*"])
        )

    def _db_access(self, connections: ec2.Connections) -> None:
        self.db_sg.connections.allow_from(connections, ec2.Port.tcp(5432), "AI-EOS task to PostgreSQL")

    def _deploy_role(self, cfg: EnvConfig) -> iam.Role:
        issuer = "token.actions.githubusercontent.com"
        if cfg.create_github_oidc_provider:
            # Native AWS::IAM::OIDCProvider (no custom-resource Lambda).
            provider_arn = iam.OidcProviderNative(
                self, "GitHubOidc", url=f"https://{issuer}", client_ids=["sts.amazonaws.com"]
            ).oidc_provider_arn
        else:  # one provider per account: reuse the one another environment created
            provider_arn = f"arn:aws:iam::{self.account}:oidc-provider/{issuer}"
        role = iam.Role(
            self,
            "DeployRole",
            description=f"GitHub Actions deploys of {cfg.github_repository} ({cfg.name} environment only)",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.WebIdentityPrincipal(
                provider_arn,
                conditions={
                    "StringEquals": {
                        f"{issuer}:aud": "sts.amazonaws.com",
                        # Only jobs that run in this repository's protected GitHub environment.
                        f"{issuer}:sub": f"repo:{cfg.github_repository}:environment:{cfg.name}",
                    }
                },
            ),
        )
        for repo in (self.platform_repo, self.sandbox_repo):
            repo.grant_pull_push(role)
        role.add_to_policy(
            iam.PolicyStatement(
                sid="AssumeCdkDeployRoles",
                actions=["sts:AssumeRole"],
                resources=[f"arn:aws:iam::{self.account}:role/cdk-hnb659fds-*-{self.account}-{self.region}"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadStackOutputs",
                actions=["cloudformation:DescribeStacks"],
                resources=[self.stack_id],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="RunOneOffAdminTasks",
                actions=["ecs:RunTask"],
                resources=[self.admin_td.task_definition_arn],
                conditions={"ArnEquals": {"ecs:cluster": self.cluster.cluster_arn}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="WatchAdminTasks",
                actions=["ecs:DescribeTasks"],
                resources=["*"],
                conditions={"ArnEquals": {"ecs:cluster": self.cluster.cluster_arn}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="PassAdminTaskRoles",
                actions=["iam:PassRole"],
                resources=[self.admin_td.task_role.role_arn, self.admin_td.obtain_execution_role().role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadAdminTaskLogs",
                actions=["logs:GetLogEvents", "logs:FilterLogEvents"],
                resources=[self.log_group.log_group_arn, f"{self.log_group.log_group_arn}:*"],
            )
        )
        return role


def _ui_env(cfg: EnvConfig) -> dict[str, str]:
    values = {
        "OIDC_UI_CLIENT_ID": cfg.oidc_ui_client_id,
        "OIDC_UI_AUDIENCE": cfg.oidc_ui_audience,
        "OIDC_UI_EXTRA_ORIGINS": cfg.oidc_ui_extra_origins,
    }
    return {k: v for k, v in values.items() if v}


CLOUDFRONT_ORIGIN_FACING = "com.amazonaws.global.cloudfront.origin-facing"


def _nat_instance() -> ec2.NatProvider:
    """A t4g.nano NAT instance on Amazon Linux 2023: outbound only (inbound from the VPC alone), with
    automatic security updates, since NAT instances are not patched by AWS."""
    user_data = ec2.UserData.for_linux()
    user_data.add_commands(
        *ec2.NatInstanceProviderV2.DEFAULT_USER_DATA_COMMANDS,
        "dnf install -y dnf-automatic",
        "sed -i 's/^upgrade_type = .*/upgrade_type = security/; s/^apply_updates = .*/apply_updates = yes/' "
        "/etc/dnf/automatic.conf",
        "systemctl enable --now dnf-automatic.timer",
    )
    return ec2.NatProvider.instance_v2(
        instance_type=ec2.InstanceType("t4g.nano"),
        machine_image=ec2.MachineImage.latest_amazon_linux2023(cpu_type=ec2.AmazonLinuxCpuType.ARM_64),
        default_allowed_traffic=ec2.NatTrafficDirection.OUTBOUND_ONLY,
        user_data=user_data,
    )


def _managed_prefix_list(stack: Stack, construct_id: str, name: str) -> str:
    """An AWS-managed prefix list id by name, resolved at deploy time (ids differ per region)."""
    from aws_cdk import custom_resources as cr

    lookup = cr.AwsCustomResource(
        stack,
        construct_id,
        on_update=cr.AwsSdkCall(
            service="EC2",
            action="describeManagedPrefixLists",
            parameters={"Filters": [{"Name": "prefix-list-name", "Values": [name]}]},
            physical_resource_id=cr.PhysicalResourceId.of(f"{construct_id}-{stack.region}"),
            output_paths=["PrefixLists.0.PrefixListId"],
        ),
        policy=cr.AwsCustomResourcePolicy.from_sdk_calls(resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE),
        install_latest_aws_sdk=False,
    )
    return lookup.get_response_field("PrefixLists.0.PrefixListId")


def _retention(days: int) -> logs.RetentionDays:
    """The shortest supported CloudWatch retention that keeps at least `days`."""
    options = [
        (7, logs.RetentionDays.ONE_WEEK),
        (14, logs.RetentionDays.TWO_WEEKS),
        (30, logs.RetentionDays.ONE_MONTH),
        (60, logs.RetentionDays.TWO_MONTHS),
        (90, logs.RetentionDays.THREE_MONTHS),
        (180, logs.RetentionDays.SIX_MONTHS),
        (365, logs.RetentionDays.ONE_YEAR),
    ]
    return next((r for d, r in options if d >= days), logs.RetentionDays.TWO_YEARS)


def _s3_prefix_list(stack: Stack) -> str:
    """The region's managed S3 prefix list, resolved at deploy time (no account lookup at synthesis)."""
    from aws_cdk import custom_resources as cr

    lookup = cr.AwsCustomResource(
        stack,
        "S3PrefixList",
        on_update=cr.AwsSdkCall(
            service="EC2",
            action="describeManagedPrefixLists",
            parameters={"Filters": [{"Name": "prefix-list-name", "Values": [f"com.amazonaws.{stack.region}.s3"]}]},
            physical_resource_id=cr.PhysicalResourceId.of(f"s3-prefix-list-{stack.region}"),
            output_paths=["PrefixLists.0.PrefixListId"],
        ),
        policy=cr.AwsCustomResourcePolicy.from_sdk_calls(resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE),
        install_latest_aws_sdk=False,
    )
    return lookup.get_response_field("PrefixLists.0.PrefixListId")
