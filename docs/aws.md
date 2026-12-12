# Deploying AI-EOS to AWS

Code only so far: nothing has been created in any AWS account. Every step below is something **you**
run, after deciding to.

## What gets created (per environment)
- **Network:** a VPC across 2 AZs with NAT, an S3 gateway endpoint and flow logs (rejected traffic).
- **Encryption:** one KMS key with rotation, used for S3, RDS, ECR, secrets and logs.
- **Data:**
  - RDS PostgreSQL 16 in isolated subnets, encrypted, with TLS forced.
  - Backups are kept 7 days in staging and 30 days in production; production also has deletion
    protection and Multi-AZ.
  - An S3 artifact bucket: private, TLS only, versioned, KMS.
- **ECR repositories:** platform and sandbox images, with immutable tags and scan on push.
- **ECS:**
  - API on Fargate behind an ALB (HTTPS with a certificate);
  - agent worker on Fargate;
  - tool gateway on Fargate;
  - one Fargate task per code sandbox, in isolated subnets with no internet route and no AWS
    credentials;
  - a one-off admin task.
- **Secrets Manager:**
  - generated: RDS master, owner and runtime DB passwords;
  - placeholders you fill in: GitHub App key, Temporal Cloud API key, model API keys.
- **GitHub OIDC deploy role:** only this repository's `<env>` GitHub environment can use it.

These resources cost money while they exist, even when idle: NAT gateway, RDS, ALB and the ECR interface
endpoints. Sandbox tasks cost only while they run. Check current AWS prices for your region before deploying.

## First deploy (by hand, with admin credentials)
1. Fill `infrastructure/aws/cdk.json` → `aieos:staging`:
   - with `"identity": "external"` only: your OIDC issuer, audience and JWKS URL (staging uses Cognito);
   - your Temporal Cloud address and namespace;
   - optionally `certificate_arn` and `github_app_id`;
   - optionally `oidc_ui_client_id` for the web dashboard: a **public** client at your identity provider with
     redirect URI `https://<api-host>/ui/` (plus `oidc_ui_audience` / `oidc_ui_extra_origins` if your provider
     needs them);
   - optionally `"tracing": true` (see below).
2. Install and log in:
   - `uv sync --group infra`, plus Node.js;
   - log in to AWS with an admin profile.
3. Bootstrap CDK in the account and region:
   `cd infrastructure/aws && npx aws-cdk@2 bootstrap`.
4. Create the stack without running services, because their images do not exist yet:
   `npx aws-cdk@2 deploy aieos-staging -c env=staging -c first_deploy=true`.
5. Fill the placeholder secrets in Secrets Manager. The stack outputs list their ARNs.
   - `GitHubAppKey`: the PEM.
   - `TemporalApiKey`.
   - `ModelApiKeys`: JSON with the keys you use (only with `"agents_location": "cloud"`).
6. In GitHub → Settings → Environments → `staging`:
   - add required reviewers;
   - set the variables `AWS_REGION` and `AWS_DEPLOY_ROLE_ARN` (the `DeployRoleArn` output).

## Every deploy after that
Actions → **deploy** → choose the environment. On the first run, tick `bootstrap_db`. The workflow:
1. builds and pushes the two images (platform and sandbox), tagged with the commit SHA;
2. runs `cdk deploy` with that tag;
3. runs the admin task: `bootstrap-db` (first time only), `alembic upgrade head`, then `publish-agents`.

## HTTPS and sign-in without a domain (`cloudfront`, `identity: cognito`)
Staging ships with both:
- **`"cloudfront": true`**: CloudFront serves the API and the dashboard over HTTPS at
  `https://<id>.cloudfront.net` (its default certificate; nothing to buy). The load balancer is
  **internal**. CloudFront reaches it through a VPC origin over AWS's network, and its security group
  admits only CloudFront's origin-facing range. Nothing is cached, and the `Authorization` header is
  forwarded. The `ApiUrl` output is the address.
- **`"identity": "cognito"`**: the stack creates an Amazon Cognito user pool (no self sign-up, minimum
  password length 12, optional TOTP MFA) and the dashboard's public app client (authorization code + PKCE, no
  secret, callback `<ApiUrl>/ui/`). The API accepts only Cognito **access** tokens for that client:
  ID tokens and tokens for other clients are refused. The Cognito free tier covers 10,000 monthly
  active users.

Creating a user and giving them access (the pool id is the `UserPoolId` output):

```
aws cognito-idp admin-create-user --user-pool-id <UserPoolId> --username ana@example.com \
  --user-attributes Name=email,Value=ana@example.com Name=email_verified,Value=true
aws cognito-idp admin-get-user --user-pool-id <UserPoolId> --username ana@example.com \
  --query 'UserAttributes[?Name==`sub`].Value' --output text      # the user's sub
```

Then create the organization with that `sub` as its owner (`aieos-admin create-org`, from the admin task).
After that, owners and admins add people from the dashboard (**Miembros**): the API creates their Cognito
user (Cognito emails a temporary password) and the membership in one step. With another identity
provider, the dashboard stores an invitation instead. It becomes a membership when someone signs in whose
token carries that email as **verified** (`email_verified: true`).

## Agents on your machine (`agents_location: local`)
Staging ships with `"agents_location": "local"`. The agents worker does not run in AWS and no model API keys
are stored there. It runs on your computer with your coding-CLI subscriptions (see `docs/local-models.md`)
and connects to:
- Temporal Cloud, with the API key from Secrets Manager;
- the private database, through an on-demand **tunnel task**: a Fargate task with ECS Exec and no other AWS
  permission. Your machine opens an SSM port forward through it to RDS. Nothing listens on the internet, and
  the database stays private. The task stops on its own after 12 hours.

Run it (needs AWS CLI v2, the Session Manager plugin, and credentials that can run/stop that task, use ECS Exec
on it and read the `DbApiPassword` and `TemporalApiKey` secrets):

```
uv run python infrastructure/aws/local_agents.py --env staging --profile <your-profile>
```

Ctrl+C stops the worker, closes the forward and stops the tunnel task. Secrets stay in memory and go only to the
worker process. Workflows wait (Temporal keeps them) while the worker is off and continue when it comes back.

With `"agents_location": "cloud"` the stack runs the agents worker on Fargate instead and creates the
`ModelApiKeys` secret for API keys.

## Cheaper staging (`nat: instance`, `endpoint_azs: 1`)
Staging ships with both:
- **`"nat": "instance"`**: a t4g.nano NAT instance on Amazon Linux 2023, instead of a managed NAT gateway.
  It costs about 7 USD/month with its public IPv4 address, against about 37 for a NAT gateway. It accepts
  traffic only from the VPC's own range, and installs security updates automatically. There is no failover:
  if the instance stops, services lose their way out until it is replaced, so production refuses this option.
- **`"endpoint_azs": 1`**: the two ECR interface endpoints that sandboxes pull images through live in one
  zone instead of two, which halves their hourly cost. Sandboxes in the other zone reach them through the VPC.

## Pausing to save money
```
uv run python infrastructure/aws/pause.py pause  --env staging --stop-db   # services to 0, DB stopped
uv run python infrastructure/aws/pause.py resume --env staging             # DB started, services back
uv run python infrastructure/aws/pause.py status --env staging
```
While paused, you still pay for the NAT (gateway or instance), the load balancer, the ECR interface endpoints,
KMS, Secrets Manager and the DB storage. Without `--stop-db`, the DB instance also keeps running. AWS starts a
stopped database again after 7 days, so a longer pause needs `pause --stop-db` again. Workflows in
progress wait in Temporal and continue after `resume`. Resume before deploying: a deploy sets the
services back to their configured counts, and they fail if the database is stopped. Production is refused
unless you pass `--allow-production`.

## Email notifications (optional, `notifications_from`)
With `"notifications_from": "aieos@your-domain"` the gateway emails:
- **owners and approvers**, when an approval is waiting;
- **owners and admins**, when a workflow uses 80% or all of its budget.

Messages are plain text with a link to the workflow. They contain only platform facts (workflow title, tool,
amounts), never text an agent wrote. Each event is sent once, retried with backoff on errors, and recorded
as failed after 5 attempts.

The stack creates the SES identity, and AWS emails that address a verification link to click. New SES
accounts start in the **sandbox**: they can send only to verified addresses (verify each recipient in the
SES console), at most 200 a day. Request production access in the SES console to send to anyone. Locally,
`NOTIFY_BACKEND=log` writes the messages to the gateway's log instead.

## Traces (optional)
With `"tracing": true`, the API, agents and gateway tasks each get an ADOT collector sidecar
(`aws-otel-collector`, pinned version). It listens only on the task's loopback (`127.0.0.1:4318`) and
sends traces to AWS X-Ray. The services' task roles get `xray:PutTraceSegments` and
`xray:PutTelemetryRecords`. Sandbox tasks never get a collector.

Search in the X-Ray / CloudWatch traces console by the annotations `aieos.workflow_id`, `aieos.org_id`,
`aieos.agent_run_id` and `gen_ai.agent.name`. X-Ray charges per trace recorded and retrieved beyond its
free tier, and each sidecar takes a little of its task's CPU and memory. Check current prices before you
turn it on in production. The sidecar image comes from the public ECR gallery through the NAT gateway.

## Not covered yet
- **Sandbox start time.** A sandbox takes about a minute to start on Fargate.
- **Testing.** `bootstrap-db` is exercised only by its argument checks in tests. Run it against a staging
  RDS before production.
