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

Services communicate using internal HTTP APIs. PostgreSQL is shared by the event and delivery services, with separate tables and ownership; neither service reads the other's tables. Analytics reads the service APIs instead of querying the database directly. Redis is used by the gateway for rate limits and a short-lived event cache. The event service invalidates that cache when delivery status changes.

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

The local-only PostgreSQL password default in Compose is intentionally not suitable for deployment. For any shared or deployed environment, set a unique `POSTGRES_PASSWORD` in an untracked `.env`. The gateway is available at `http://localhost:8000`; OpenAPI docs are at `/docs`.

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
  -Headers @{ "Idempotency-Key" = "order-42" } `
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

Event request:

```json
{
  "event_type": "order.created",
  "payload": {"order_id": "order-42"},
  "destination_url": "https://webhook.example.com/orders"
}
```

Create response includes `event_id`, `status`, `created_at`, and the submitted event fields. The response is `201` for a new event and `200` when the idempotency key returns an existing event. Delivery history includes each attempt's HTTP status, truncated response body, outcome, duration, and timestamp.

The Event Service also provides `POST /events`, `GET /events`, `GET /events/{event_id}`, and `PATCH /events/{event_id}/status`. The Delivery Service provides `POST /deliveries`, `GET /deliveries`, `GET /deliveries/{event_id}`, and `POST /deliveries/{event_id}/retry`. The Analytics Service provides the three `/analytics/*` routes in the table. Each service has a `/health` route.

## Data and delivery behavior

- `events`: UUID event ID, event type, JSON payload, destination, status, unique optional idempotency key, and timestamps.
- `deliveries`: unique event ID, destination, status, attempt count, and timestamps.
- `delivery_attempts`: delivery/event IDs, attempt number, response details, outcome, duration, and timestamp.
- The database tables are created at service startup for this MVP. For schema evolution in a long-lived deployment, add and adopt Alembic migrations before changing deployed models.
- A new delivery is queued once per event. The worker makes up to four total HTTP requests (the initial attempt plus at most three retries), with exponential backoff; configure `RETRY_BACKOFF_BASE_SECONDS` for the base delay.
- Failed requests and non-2xx webhook responses are recorded. Manual retry starts a new bounded retry run and appends to the attempt history.
- Outbound requests have a 10-second timeout and do not follow redirects. In `RELAYX_ENV=production`, the delivery service rejects non-public IP destinations and hostnames resolving to private/non-global IP addresses. Production DNS rebinding protection and broader egress controls should also be enforced at the network layer.
- Redis rate limiting fails open with a warning if Redis is unavailable. Event cache reads/writes and invalidation are best-effort; PostgreSQL remains the source of truth.

## Run tests and lint

```powershell
python -m pip install -r requirements.txt
python -m pytest -q
ruff check services tests
```

Tests use SQLite in memory and mock webhook/service HTTP requests. PostgreSQL and Redis are not required to run the test suite. For local services without Docker, run each app separately after installing its `requirements.txt`; set `DATABASE_URL` to a reachable PostgreSQL URL for the event and delivery services and configure the service URLs and `REDIS_URL` for the gateway.

## CI/CD

`.github/workflows/ci.yml` runs lint, pytest, import checks, Compose configuration validation, and image builds on pushes and pull requests. It does not need AWS credentials.

`.github/workflows/deploy.yml` runs only when manually dispatched. It tests, builds and pushes version-tagged images to pre-created ECR repositories, then updates an already prepared EC2 checkout over SSH. Configure repository secrets: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `AWS_ACCOUNT_ID`, `EC2_HOST`, `EC2_USER`, `EC2_SSH_KEY`, `EC2_KNOWN_HOSTS`, and `EC2_REMOTE_DIR`. `EC2_KNOWN_HOSTS` must contain the EC2 host key verified out of band. Use least-privilege AWS credentials and an EC2 instance role that can pull the four ECR repositories.

## Push to GitHub

Run these commands from the RelayX folder, not from its parent Downloads folder. Create an empty GitHub repository first, then replace `<owner>` with its owner:

```powershell
Set-Location C:\Users\vigne\Downloads\Projects\RelayX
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

1. Create an EC2 instance, security group, and four ECR repositories (`relayx-api-gateway`, `relayx-event-service`, `relayx-delivery-service`, `relayx-analytics-service`) in your chosen region. Permit inbound SSH only from trusted IPs and the gateway port only from intended clients. Do not expose PostgreSQL or Redis.
2. Install Docker Engine and the Compose plugin on EC2; attach an instance role with permission to authenticate to ECR and pull those repositories.
3. Clone this repository on EC2. Copy `aws/.env.production.example` to `.env`, set a unique strong URL-safe PostgreSQL password, the ECR registry, and a deployment image tag. Start once with `docker compose up -d` after the images have been published.
4. On the deployment runner, configure AWS CLI credentials and verified SSH host keys. Set the required environment variables and run `bash aws/deploy.sh`. The script builds and pushes images, then uses strict host-key checking to pull and restart the remote Compose stack. It does not create AWS resources.
5. Restrict the EC2 security group to the gateway and SSH only. Back up the database volume and monitor disk usage and service logs.

The MVP uses Dockerized PostgreSQL and Redis. To migrate, provision Amazon RDS and ElastiCache separately, back up and restore PostgreSQL data, update service connection environment variables/network rules, and then remove the local database/cache containers and volumes only after validating the cutover. Use TLS and managed secret storage for production.

## Limitations and future work

- The delivery queue is persisted in PostgreSQL, but scheduling is in-process; a process crash can leave `processing` records requiring operational recovery. A leased database poller would improve restart recovery without adding Kafka.
- Delivery is at-least-once, not exactly-once. A destination may receive a request even if RelayX loses the response; consumers should deduplicate using the event ID.
- Authentication/authorization, tenant isolation, durable queue claiming across replicas, database migrations, metrics export, and production-grade SSRF/egress controls are not implemented.
- Analytics reads a maximum of 1,000 records per service request; pagination/aggregation endpoints are appropriate before larger datasets.
- AWS deployment has not been run or verified against an AWS account. No screenshots or performance claims are included.
