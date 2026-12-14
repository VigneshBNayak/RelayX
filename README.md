# RelayX

RelayX is a small, runnable webhook delivery platform built from four separately deployable FastAPI services. The API gateway accepts events, the event service persists them, the delivery service sends webhooks with bounded retries, and analytics aggregates service APIs. PostgreSQL and Redis run locally in Docker Compose.

The project is an MVP reference implementation: it favors a working local system and explicit service boundaries over a broker, Kubernetes, or a claim of production-grade exactly-once delivery.

## Architecture

```mermaid
flowchart LR
    Client --> Gateway[API Gateway]
    Gateway --> Events[Event Service]
    Gateway --> Delivery[Delivery Service]
    Gateway --> Analytics[Analytics Service]
    Gateway --> Redis[(Redis)]
    Events --> Postgres[(PostgreSQL)]
    Delivery --> Postgres
    Delivery --> Events
    Analytics --> Events
    Analytics --> Delivery
    Delivery --> Webhook[Customer webhook]
```

Services communicate using internal HTTP APIs with a distinct credential for each service pair. The gateway signs a short-lived tenant-context token with an Ed25519 private key; internal services verify it with the public key and use its tenant claim rather than trusting a client-supplied tenant ID. PostgreSQL is shared by the event and delivery services, with separate tables and ownership; neither service reads the other's tables. Analytics reads the service APIs instead of querying the database directly. Redis is used by the gateway for rate limits and a short-lived event cache. The event service invalidates that cache when delivery status changes.

## Services

| Service | Local URL | Responsibility |
| --- | --- | --- |
| API Gateway | `http://localhost:8000` | Public API, request routing, Redis-backed rate limiting, event cache |
| Event Service | Internal port 8000 | Event validation, idempotency, persistence and processing status |
| Delivery Service | Internal port 8000 | Idempotent delivery queue, HTTP POST, attempt history and retries |
| Analytics Service | Internal port 8000 | Counts, delivery success percentage, and attempt latency |

Each service has its own FastAPI app, entry point, dependencies, Dockerfile, and `/health` endpoint. Only the gateway port is published by Compose.

## Run locally

Requirements: Python 3.11+ for tests; Docker Desktop with the Compose plugin for the full stack.

```powershell
Copy-Item .env.example .env
docker compose up --build
```

For local development only, replace the placeholder values in `.env`:

- `RELAYX_API_KEYS` is JSON mapping tenant IDs to API keys, for example `{"tenant-a":"a-long-random-key"}`.
- Generate a different random secret of at least 32 bytes for each service pair: `RELAYX_KEY_EVENT_GATEWAY`, `RELAYX_KEY_DELIVERY_GATEWAY`, `RELAYX_KEY_ANALYTICS_GATEWAY`, `RELAYX_KEY_DELIVERY_EVENT`, `RELAYX_KEY_ANALYTICS_EVENT`, and `RELAYX_KEY_ANALYTICS_DELIVERY`. A pair key is supplied only to those two services.
- Generate a dedicated Ed25519 key pair for tenant-context signing. Keep the private key only in the gateway environment; supply the public key to internal services. For example:

  ```powershell
  openssl genpkey -algorithm ED25519 -out tenant-context-private.pem
  openssl pkey -in tenant-context-private.pem -pubout -out tenant-context-public.pem
  $privateB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("tenant-context-private.pem"))
  $publicB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("tenant-context-public.pem"))
  ```

  Copy the resulting base64 strings to `RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64` and `RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64` in the untracked local `.env`. Keep the PEM files outside the repository; production values belong in AWS Secrets Manager, not in `.env`.
- `RELAYX_REQUIRE_HTTPS=false` is for local development only. Production must set it to `true`; protected routes then require the ALB's `X-Forwarded-Proto: https` header. The `/health` route remains available to container health checks.

Send `X-API-Key: <tenant-api-key>` to every protected gateway route. The `/health` endpoints remain unauthenticated for infrastructure checks. Missing or invalid public keys return `401`. Records outside the authenticated tenant return `404` to avoid confirming that another tenant's record exists. Local Compose exposes HTTP on `localhost:8000`; do not expose this port directly to public production clients.

Compose requires `POSTGRES_PASSWORD`; the local-only value in `.env.example` is for development. Production passwords must be unique, URL-safe, and at least 32 characters; production deployment retrieves them from AWS Secrets Manager before pulling images or starting containers. PostgreSQL and Redis have no published host ports. The gateway is available at `http://localhost:8000`; OpenAPI docs are at `/docs`.

Stop the stack with `docker compose down`. Add `-v` only when you intentionally want to delete the persistent PostgreSQL and Redis data volumes.

### Example request

```powershell
$body = @{
  event_type = "order.created"
  payload = @{ order_id = "order-42" }
  destination_url = "https://webhook.example.com/orders"
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/api/events `
  -Headers @{ "Idempotency-Key" = "order-42"; "X-API-Key" = "replace-with-the-tenant-api-key" } `
  -ContentType "application/json" -Body $body
```

The event is persisted before delivery is enqueued. A successful response means it was accepted by the delivery service, not that the destination has acknowledged it. Delivery runs as an in-process FastAPI background task; inspect its current state with `GET /api/events/{event_id}/deliveries`.

## API

| Method and path (gateway) | Description |
| --- | --- |
| `GET /health` | Gateway liveness |
| `POST /api/events` | Create event; optional `Idempotency-Key` header |
| `GET /api/events?limit=100&offset=0` | List events |
| `GET /api/events/{event_id}` | Get event (short-lived Redis cache) |
| `GET /api/events/{event_id}/deliveries` | Get delivery and attempt history |
| `POST /api/events/{event_id}/retry` | Manually retry a failed delivery |
| `GET /api/analytics/overview` | Event and delivery totals, success rate, average attempt duration |
| `GET /api/analytics/deliveries` | Delivery counts grouped by status |
| `GET /api/analytics/events` | Event counts grouped by status and recent events |

Protected route requests require `X-API-Key`. Event payload and delivery operations are scoped to the tenant represented by that key. API keys and internal service credentials must be stored in environment variables or a secret manager; never commit real values.

Event request:

```json
{
  "event_type": "order.created",
  "payload": {"order_id": "order-42"},
  "destination_url": "https://webhook.example.com/orders"
}
```

Create and retrieval responses include the event payload for the authenticated tenant. Tenant IDs and idempotency keys are not returned. Destination URLs are shown without embedded username/password credentials and with sensitive query values redacted; the stored URL used for delivery is not changed. The response is `201` for a new event and `200` when the idempotency key returns an existing event. Delivery history includes attempt HTTP status, outcome, duration, and timestamp. Webhook response bodies and response headers are neither stored by current code nor returned.

The Event Service also provides `POST /events`, `GET /events`, `GET /events/{event_id}`, and `PATCH /events/{event_id}/status`. The Delivery Service provides `POST /deliveries`, `GET /deliveries`, `GET /deliveries/{event_id}`, and `POST /deliveries/{event_id}/retry`. The Analytics Service provides the three `/analytics/*` routes in the table. Each service has a `/health` route.

## Data and delivery behavior

- `events`: UUID event ID, event type, JSON payload, destination, status, tenant-scoped optional idempotency key, and timestamps.
- `deliveries`: unique event ID, destination, status, attempt count, and timestamps.
- `delivery_attempts`: delivery/event IDs, attempt number, response status, outcome, duration, and timestamp. Webhook response bodies are not persisted by current code.
- The database tables are created at service startup for this MVP. For schema evolution in a long-lived deployment, add and adopt Alembic migrations before changing deployed models.
- A new delivery is queued once per event. The worker makes up to four total HTTP requests (the initial attempt plus at most three retries), with exponential backoff; configure `RETRY_BACKOFF_BASE_SECONDS` for the base delay.
- Failed requests and non-2xx webhook responses are recorded. Manual retry starts a new bounded retry run and appends to the attempt history.
- Outbound webhook requests are restricted to public destinations in every environment. The delivery service resolves all DNS answers before accepting a URL, rejects loopback/private/link-local/multicast/reserved/unspecified addresses, and pins each HTTP connection to a vetted IP. HTTPS uses the original hostname for TLS SNI and certificate verification. Every delivery attempt and retry resolves and validates again; redirects are not followed. Responses are limited to 64 KiB and compressed responses are rejected.
- Compose keeps PostgreSQL, Redis, Event Service, and Analytics Service on an internal-only network. The gateway additionally joins an ingress bridge for its published API port; Delivery Service additionally joins a separate egress-capable bridge for webhook traffic. Docker Compose bridge networks do not provide destination-specific firewall rules; use host/cloud firewall or an egress proxy for stronger destination filtering.
- Redis rate limiting fails open with a warning if Redis is unavailable. Event cache reads/writes and invalidation are best-effort; PostgreSQL remains the source of truth.
- The gateway event cache is tenant-scoped and validates the tenant on cache hits. Prior unscoped cache keys are not read.
- On startup, existing event/delivery rows with no tenant or the former `legacy` tenant marker are moved to the reserved `__relayx_unassigned__` tenant. That tenant cannot be configured with a public API key, so these rows are not accessible through the API. Reassign them only after ownership is established from trusted records. Existing database installations may still physically contain webhook response bodies written by older versions; those historical values are not exposed by the API, but operators should apply their approved retention/purge procedure after reviewing backup and retention requirements.

## Run tests and lint

```powershell
python -m pip install -r requirements.txt
python -m pytest -q
ruff check services tests
```

Tests use SQLite in memory and mock webhook/service HTTP requests. PostgreSQL and Redis are not required to run the test suite. For local services without Docker, run each app separately after installing its `requirements.txt`; set `DATABASE_URL` to a reachable PostgreSQL URL for the event and delivery services and configure the service URLs and `REDIS_URL` for the gateway.

## CI/CD

`.github/workflows/ci.yml` runs lint, pytest, import checks, Compose configuration validation, and image builds on pushes and pull requests. It does not need AWS credentials.

`.github/workflows/deploy.yml` runs only when manually dispatched from `main`. It tests, builds and pushes images tagged with the full source commit SHA plus a unique workflow-run identifier to pre-created ECR repositories, captures each pushed digest, validates the remote production environment, and deploys using `repository@sha256:digest` image references. The deployment does not rely on mutable application-image tags. GitHub Actions obtains short-lived AWS credentials through OIDC; no AWS access-key secrets are used. Configure repository variables `AWS_ROLE_ARN` and `AWS_REGION`. Configure repository secrets `EC2_HOST`, `EC2_USER`, `EC2_SSH_KEY`, `EC2_KNOWN_HOSTS`, and `EC2_REMOTE_DIR`. `EC2_KNOWN_HOSTS` must contain the EC2 host key verified out of band.

Before building or pushing images, `aws/deploy.sh` streams the rollout helper to EC2 for a read-only preflight. It validates the trusted-proxy configuration, `AWSCURRENT`, the active and rollback versions, and every version referenced by pending recovery state, including the attempted new version. It also checks credential rotation and key-pair validity. The deployment repeats this validation immediately before rollout; the preflight does not change Compose or recovery state. GitHub Actions receives only a generic preflight result, never the application secret document or values.

The remote rollout records the last verified application image digests and Secrets Manager `VersionId` in `.relayx-deployment.json`; the pending recovery file contains only image references and version IDs, never secret values. A host-local deployment lock prevents concurrent rollouts from overwriting recovery state. A stale lock is not removed automatically; verify no deployment is active before operator cleanup. The EC2-side helper retrieves and validates the current secret version and all active, rollback, and pending-recovery versions before any image pull or Compose change. The rollback path restores the prior image digests with that prior in-memory secret bundle, then verifies health and an authenticated read-only gateway request. If any referenced version is missing, malformed, or does not match the recorded recovery state, deployment stops before Compose is changed. Operators must retain every version referenced by the active manifest and pending recovery state for the full recovery period; this helper does not alter version staging labels, prevent AWS-side version cleanup, or delete old versions. If AWS no longer has a referenced version, recovery fails closed and requires operator intervention. The rollout pulls only the four digest-pinned application images, starts Compose with pulling disabled, waits for all four applications plus PostgreSQL and Redis to report healthy, then performs an authenticated read-only analytics request through the gateway. The Compose PostgreSQL and Redis references are also pinned by digest; their exact images must already be present on the host because rollout startup disables pulling. The previous manifest is not replaced until all health and smoke checks pass. Persistent volumes are never removed, and recovery state is retained if automatic rollback fails. Set the optional `RELAYX_HEALTH_TIMEOUT_SECONDS` repository variable to a value from 1 to 3600; the default is 180 seconds. On the first deployment, if no previous digest-pinned application deployment exists, a failed rollout stops the application services and reports that no image rollback was available.

### Production application secrets

Create one AWS Secrets Manager `SecretString` containing exactly the fields below. The angle-bracketed strings are placeholders, not credentials. `RELAYX_API_KEYS` is a JSON object mapping tenant IDs to API-key strings. The tenant-context values are base64-encoded PEM Ed25519 keys (PKCS#8 private key and SubjectPublicKeyInfo public key).

```json
{
  "POSTGRES_PASSWORD": "<unique-url-safe-random-value-at-least-32-characters>",
  "RELAYX_API_KEYS": {
    "tenant-a": "<random-api-key-at-least-16-characters>"
  },
  "RELAYX_KEY_EVENT_GATEWAY": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_KEY_DELIVERY_GATEWAY": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_KEY_ANALYTICS_GATEWAY": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_KEY_DELIVERY_EVENT": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_KEY_ANALYTICS_EVENT": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_KEY_ANALYTICS_DELIVERY": "<distinct-random-value-at-least-32-bytes>",
  "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64": "<base64-encoded-Ed25519-private-PEM>",
  "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64": "<base64-encoded-Ed25519-public-PEM>"
}
```

Set `RELAYX_SECRETS_MANAGER_SECRET_ID` in the EC2 checkout's `.env` to the secret name or ARN; this identifier is configuration, not a credential. The rollout uses the configured region and invokes AWS CLI on EC2 without passing secret values in arguments. It removes inherited `AWS_*` environment variables, disables shared config/credential files and named profiles, and captures (never prints) AWS CLI output. This prevents inherited static keys, profiles, credential-process configuration, web identity, container credentials, and endpoint overrides from replacing the EC2 instance-profile provider. The helper enables EC2 metadata credentials; it cannot prove the instance's metadata options from source code. Configure the EC2 instance metadata service with `HttpTokens=required` (IMDSv2), and verify that setting on the actual instance. The EC2 host needs AWS CLI v2, an attached instance profile, and network access to Secrets Manager (through an appropriate VPC endpoint or egress path). The host Python interpreter used for deployment must also have the pinned validator dependency installed with `python3 -m pip install -r aws/requirements.txt`; without it, key-pair validation fails closed before any deployment action.

Production deployment preflight requires `RELAYX_REQUIRE_HTTPS=true`. The gateway accepts `X-Forwarded-Proto: https` only when the TCP peer address belongs to `RELAYX_TRUSTED_PROXY_CIDRS`. Uvicorn forwarded-header rewriting is disabled so the application can check the actual socket peer before trusting the header. Configure that list with `127.0.0.1/32` for the deployment smoke test and the narrow CIDRs actually observed as the gateway's peer addresses for the trusted ALB path; entries broader than IPv4 `/16` or IPv6 `/48` are rejected. The app rejects an empty or loopback-only list at startup. Docker/NAT may affect the peer address, so verify it on the deployed host. The gateway uses the rightmost `X-Forwarded-For` address for rate limiting only when the TCP peer is trusted; configure the proxy to append the actual client address. This check complements, and does not replace, a security group that allows gateway port 8000 only from the ALB. The proxy must set/overwrite the forwarded-protocol header. AWS source addresses, Docker peer-address behavior, and security-group rules require infrastructure verification.

Grant the EC2 instance role `secretsmanager:GetSecretValue` only for this secret's exact ARN, in addition to its separately scoped ECR pull access. The helper reads `AWSCURRENT` for a new rollout and uses `VersionId` for rollback/recovery reads; no permission to update or delete secret versions is needed. Replace all placeholders, including the Secrets Manager generated suffix:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:<AWS_REGION>:<AWS_ACCOUNT_ID>:secret:relayx/production-<SECRET_SUFFIX>"
    }
  ]
}
```

Do not grant the GitHub OIDC deployment role Secrets Manager access; it only needs its ECR push and identity permissions. If the secret uses a customer-managed KMS key, grant the instance role `kms:Decrypt` on that key with conditions for `kms:ViaService` equal to `secretsmanager.<AWS_REGION>.amazonaws.com` and `kms:EncryptionContext:SecretARN` equal to the exact secret ARN. AWS operators must create the secret, configure these IAM policies, attach the instance role, ensure Secrets Manager network access, and set the secret ID in `.env`; this repository does not provision them.

The application values stay in memory in the EC2 rollout process and are supplied to Docker Compose as environment values; subprocess output is captured and secret values are never written to command-line arguments, deployment/recovery manifests, or temporary secret files. The production `.env` must contain no application secrets, `DATABASE_URL`, or AWS environment configuration. The helper rejects those entries there, so remove legacy secret entries during migration. The rollout compares existing container environment values with the recorded prior secret version before reusing a legacy/unversioned deployment. As with all environment-based container configuration, a host administrator with Docker-daemon access can inspect container environment values or process environments. Restrict host/Docker access, avoid diagnostics that print resolved Compose configuration, and protect container logs. The GitHub SSH private key remains a GitHub Actions transport secret; it is not an application secret and is never sent to Secrets Manager. Before Compose receives the bundle, the helper parses both Ed25519 PEM keys, derives the public key from the private key, and requires an exact match; malformed, unsupported, missing, or mismatched key material is rejected without logging key contents.

**Rotation behavior (implemented limits):**

- Changes to tenant API keys or service-pair credentials are supported as one transition: after the new digest images are pulled, the rollout stops all four application services before recreating them with the new bundle. If startup, health, or smoke tests fail, it restores the previous images and exact prior secret version. PostgreSQL and Redis are not stopped or removed by this transition. Keep each tenant ID configured while its deliveries remain outstanding; removing the tenant from `RELAYX_API_KEYS` removes it from the recovery poll set and can strand its pending work.
- A changed `POSTGRES_PASSWORD` is rejected before image pushes, image pulls, or Compose operations. Compose's `POSTGRES_PASSWORD` initializes only a new PostgreSQL data directory; changing it does not alter the password of the existing `relayx` role in the persistent data directory. Therefore rollback to an older application secret can fail database authentication if an operator changes the database role password independently. Password rotation is unsupported by this deployment. A future backward-compatible procedure requires application support for a versioned database username as well as password: create a second least-privilege login role with equivalent required schema/table/sequence access while the old role remains valid; deploy services using the new role; verify database access, health, and smoke tests; retain the old role through the rollback window; then revoke it only after the new deployment and rollback window are accepted. To roll back, restore the old application secret and image while the old role still exists. Current configuration hardcodes the `relayx` username and exposes only `POSTGRES_PASSWORD`, so operators must not attempt this procedure using the current implementation.
- Any change to either Ed25519 tenant-context key is rejected before image pushes, image pulls, or Compose operations. The gateway signs with one private key and internal services validate with one public key; the deployment preflight derives the public key from the configured private key and requires an exact match, but there is no key identifier or dual-key verification window. A safe future transition needs verification-key-ring support: first deploy validators that accept both old and new public keys while the gateway still signs with the old private key; then switch the gateway signer to the new private key; after all tokens and rollback windows using the old key expire, remove the old verification key. Rollback must retain the old signing and verification pair. This transition is not implemented or enabled.
- The rollback manifest stores secret version IDs, not key/password values. Ensure every version referenced by the active manifest and pending recovery file remains available in Secrets Manager; the preflight checks their availability, and rollout fails closed if any required version is unavailable. This helper never deletes versions, but AWS-side version retention/cleanup policy and actual EC2 IMDSv2 configuration require manual verification. Do not delete, relabel, or otherwise make referenced versions unavailable during the rollback period.

### AWS GitHub OIDC role setup

This repository does not create AWS resources. In the AWS account, create the GitHub OIDC identity provider with issuer `https://token.actions.githubusercontent.com` and audience `sts.amazonaws.com`, then create a deployment role with this trust policy. Replace every `<...>` placeholder before applying it. The subject is deliberately restricted to this repository's `main` branch; the workflow also refuses to deploy from other refs.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<AWS_ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:VigneshBNayak/RelayX:ref:refs/heads/main"
        }
      }
    }
  ]
}
```

Set the repository variable `AWS_ROLE_ARN` to `arn:aws:iam::<AWS_ACCOUNT_ID>:role/<GITHUB_DEPLOY_ROLE>` and `AWS_REGION` to the deployment region. The deployment script obtains the account ID from the assumed role's `sts:GetCallerIdentity` response; it is not configured in source or as a GitHub secret.

Attach a narrowly scoped ECR push policy to that role. `ecr:GetAuthorizationToken` requires `"Resource": "*"`, while image upload actions are limited to the four RelayX repository ARNs. Replace `<AWS_REGION>` and `<AWS_ACCOUNT_ID>` before applying:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "ecr:GetAuthorizationToken",
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "ecr:BatchCheckLayerAvailability",
        "ecr:CompleteLayerUpload",
        "ecr:InitiateLayerUpload",
        "ecr:PutImage",
        "ecr:UploadLayerPart"
      ],
      "Resource": [
        "arn:aws:ecr:<AWS_REGION>:<AWS_ACCOUNT_ID>:repository/relayx-api-gateway",
        "arn:aws:ecr:<AWS_REGION>:<AWS_ACCOUNT_ID>:repository/relayx-event-service",
        "arn:aws:ecr:<AWS_REGION>:<AWS_ACCOUNT_ID>:repository/relayx-delivery-service",
        "arn:aws:ecr:<AWS_REGION>:<AWS_ACCOUNT_ID>:repository/relayx-analytics-service"
      ]
    }
  ]
}
```

The EC2 instance role separately needs only ECR pull actions for those same repositories. Configure each pre-created ECR repository for tag immutability (`IMMUTABLE`) so commit-SHA identification tags cannot be overwritten. For each of the four existing repositories, an operator can apply the setting with:

```sh
aws ecr put-image-tag-mutability \
  --repository-name relayx-api-gateway \
  --image-tag-mutability IMMUTABLE
```

Repeat with `relayx-event-service`, `relayx-delivery-service`, and `relayx-analytics-service`. This repository does not change AWS settings. Scope the deployment principal's push permissions (`ecr:BatchCheckLayerAvailability`, `ecr:CompleteLayerUpload`, `ecr:InitiateLayerUpload`, `ecr:PutImage`, and `ecr:UploadLayerPart`) to the four RelayX repository ARNs; `ecr:GetAuthorizationToken` requires `"Resource": "*"`. Scope the EC2 instance role's pull permissions (`ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`, and `ecr:BatchCheckLayerAvailability`) to those same repositories. The deployed Compose configuration receives digest references from the deployment script; direct/manual production runs must also use validated digest references.

## Push to GitHub

Run these commands from the RelayX folder, not from its parent Downloads folder. Create an empty GitHub repository first, then replace `<owner>` with its owner:

```powershell
Set-Location C:\path\to\RelayX
git init
git add .
git commit -m "Initial RelayX webhook platform"
git branch -M main
git remote add origin https://github.com/<owner>/RelayX.git
git push -u origin main
```

`.env` and local database files are ignored. Review `git status` before committing and do not add real credentials.

## AWS deployment (manual preparation required)

No AWS resources are provisioned by this repository or by this session. Deployment incurs AWS costs and is deliberately an explicit, operator-triggered step.

1. Create an EC2 instance, an Application Load Balancer (ALB), a target group, a security group, and four ECR repositories (`relayx-api-gateway`, `relayx-event-service`, `relayx-delivery-service`, `relayx-analytics-service`) in your chosen region. Attach an ACM certificate to the ALB's HTTPS listener. Configure its HTTP listener to redirect to HTTPS. Permit EC2 port 8000 only from the ALB security group, and SSH only from trusted IPs. Do not expose PostgreSQL or Redis.
2. Install Docker Engine, the Compose plugin, AWS CLI v2, and Python on EC2; install the pinned helper dependency from `aws/requirements.txt`; attach an instance profile with `secretsmanager:GetSecretValue` for only the RelayX production secret, ECR pull access scoped to the four repositories, and conditional KMS decrypt access if using a customer-managed key. Configure and verify EC2 metadata options with IMDSv2 required (`HttpTokens=required`).
3. Clone this repository on EC2. Copy `aws/.env.production.example` to `.env`, set `RELAYX_SECRETS_MANAGER_SECRET_ID` to the secret name or ARN, retain non-secret settings, set `RELAYX_REQUIRE_HTTPS=true`, and configure `RELAYX_TRUSTED_PROXY_CIDRS` with loopback plus the actual narrow ALB peer ranges. Put the required application secret fields in Secrets Manager, not in `.env`. The image-reference placeholders are supplied by the deployment script; do not start a production stack with them.
4. Configure each ECR repository's tag mutability to `IMMUTABLE` and scope deployment and instance-role permissions to the four RelayX repositories. Configure GitHub OIDC and the repository variables/secrets described above; do not configure long-lived AWS access keys or Secrets Manager access on the GitHub role. Run the manually dispatched workflow from `main` or, from a checkout with the same full commit and an assumed AWS role, `bash aws/deploy.sh`. It builds and pushes commit-tagged images, deploys their captured digests, retrieves and validates application secrets on EC2 before Compose changes, and uses strict host-key checking. It does not create or modify AWS resources.
5. Configure the ALB target group to forward to the EC2 private address on port 8000 and use `/health` for health checks. Set the ALB listener response-header policy to include HSTS. Verify that only the ALB security group can reach port 8000; the application rejects non-HTTPS forwarded requests when `RELAYX_REQUIRE_HTTPS=true`. Back up the database volume and monitor disk usage and service logs.

The MVP uses Dockerized PostgreSQL and Redis. To migrate, provision Amazon RDS and ElastiCache separately, back up and restore PostgreSQL data, update service connection environment variables/network rules, and then remove the local database/cache containers and volumes only after validating the cutover. Use managed secret storage for production. No ALB, certificate, or other AWS resource is provisioned by this repository.

## Limitations and future work

- Delivery rows are persisted in PostgreSQL. The gateway obtains a narrowly scoped, service-authenticated inventory of tenants with recoverable work from Delivery Service, then lists and claims each delivery using a fresh tenant-scoped signed context. Recovery no longer depends on a tenant API key remaining configured, so removing or rotating a key does not strand previously accepted deliveries. The inventory reveals only tenant IDs and requires the gateway service credential plus a specifically scoped signed token; delivery listing and processing still require the normal per-tenant signed context. An empty inventory is a no-op. The gateway polls every 10 seconds by default; `RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS` can be set from 10 to 3600. Retry backoff defaults to 1 second and is limited to 0–5 seconds so the four bounded webhook attempts (10-second request timeout each) fit within the 120-second stale threshold; deployment preflight rejects invalid timing settings before Compose changes. Recovery uses the separate `delivery_id`, atomically claims by delivery and tenant, and does not persist tenant-context bearer tokens. Failed deliveries still require the authenticated retry endpoint. Recovery is eventual and depends on the gateway and PostgreSQL becoming available again.
- Delivery is at-least-once, not exactly-once. A crash after a destination accepts a webhook but before RelayX commits success can cause a duplicate on recovery. RelayX sends the event ID in both the payload and the `Idempotency-Key` request header; consumers must honor that key to deduplicate. The recovery claim is an atomic tenant-scoped database update, so concurrent gateway pollers do not normally process the same lease simultaneously. SQLite tests do not establish PostgreSQL concurrency behavior; verify claim behavior against the production PostgreSQL version before relying on multi-replica recovery.
- Terminal delivery status and its Event Service synchronization request are written atomically to the delivery database's `delivery_status_outbox`. The additive table is created on startup by the existing SQLAlchemy `Base.metadata.create_all` mechanism; it does not rewrite delivery rows. The gateway retries due outbox entries with exponential backoff capped at 300 seconds, and marks an entry complete only after Event Service accepts the tenant-scoped status update. Repeated updates set the same status and are idempotent. A retry of a failed delivery is blocked while its prior terminal status is still awaiting synchronization, preventing contradictory status transitions. Synchronization is eventual and requires the gateway, Delivery Service, Event Service, and database to become available; no PostgreSQL multi-replica concurrency guarantee has been established by the SQLite tests.
- Internal calls use pair-specific credentials plus a short-lived EdDSA-signed tenant-context token. The gateway's private signing key must remain secret; internal services receive only the public key. Service-pair credentials can be transitioned through the deployment rollback process. Ed25519 key rotation is unsupported and rejected; changing signing key pairs requires a future dual-verification-key implementation. This does not replace network segmentation or least-privilege database credentials.
- Tenant assignment and model evolution use startup compatibility logic rather than a versioned migration framework. Review database backups and migration effects before upgrading a long-lived deployment.
- Durable queue claiming is tenant-scoped and atomic across gateway replicas. Metrics export and a separate worker process are not implemented.
- Analytics reads a maximum of 1,000 records per service request; pagination/aggregation endpoints are appropriate before larger datasets.
- AWS deployment has not been run or verified against an AWS account. No screenshots or performance claims are included.
