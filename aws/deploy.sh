#!/usr/bin/env bash
set +x
set -euo pipefail

: "${AWS_REGION:?Set AWS_REGION}"
: "${EC2_HOST:?Set EC2_HOST}"
: "${EC2_USER:?Set EC2_USER}"
: "${EC2_SSH_KEY:?Set EC2_SSH_KEY to a readable private-key file}"
: "${EC2_KNOWN_HOSTS_FILE:?Set EC2_KNOWN_HOSTS_FILE to a verified known_hosts file}"
: "${REMOTE_DIR:?Set REMOTE_DIR to the existing RelayX checkout on EC2}"
HEALTH_TIMEOUT="${RELAYX_HEALTH_TIMEOUT_SECONDS:-180}"
AWS_ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
COMMIT_SHA="$(git rev-parse HEAD)"
BUILD_ID="${GITHUB_RUN_ID:-$(date -u +%Y%m%d%H%M%S)-$$}"
if [[ -n "${GITHUB_RUN_ATTEMPT:-}" ]]; then
  BUILD_ID="${BUILD_ID}-${GITHUB_RUN_ATTEMPT}"
fi
IMAGE_TAG="${COMMIT_SHA}-${BUILD_ID}"
REGISTRY="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
if [[ ! "$AWS_ACCOUNT_ID" =~ ^[0-9]{12}$ \
  || ! "$AWS_REGION" =~ ^[a-z]{2}(-[a-z0-9]+)+-[0-9]+$ \
  || ! "$IMAGE_TAG" =~ ^[0-9a-f]{40}-[A-Za-z0-9._-]+$ \
  || ! "$HEALTH_TIMEOUT" =~ ^[1-9][0-9]{0,3}$ \
  || ! "$REMOTE_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
  echo "AWS account, region, commit identifier, health timeout, or remote directory is invalid." >&2
  exit 1
fi
if (( HEALTH_TIMEOUT > 3600 )); then
  echo "Health timeout must not exceed 3600 seconds." >&2
  exit 1
fi

if [[ ! -r "$EC2_SSH_KEY" || ! -r "$EC2_KNOWN_HOSTS_FILE" ]]; then
  echo "SSH key or verified known_hosts file is not readable." >&2
  exit 1
fi

preflight_command="cd '${REMOTE_DIR}' && python3 - --preflight --env-file .env --aws-region '${AWS_REGION}'"
ssh -i "$EC2_SSH_KEY" \
  -o BatchMode=yes \
  -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$EC2_KNOWN_HOSTS_FILE" \
  "${EC2_USER}@${EC2_HOST}" \
  "$preflight_command" < aws/deployment_rollout.py

aws ecr get-login-password --region "$AWS_REGION" |
  docker login --username AWS --password-stdin "$REGISTRY"

services=(api-gateway event-service delivery-service analytics-service)
declare -A image_references
for service in "${services[@]}"; do
  image="${REGISTRY}/relayx-${service}:${IMAGE_TAG}"
  docker build -f "services/${service//-/_}/Dockerfile" -t "$image" .
  push_output="$(docker push "$image" 2>&1)"
  digest="$(printf '%s\n' "$push_output" | sed -nE 's/.*[Dd]igest: (sha256:[a-f0-9]{64}).*/\1/p' | tail -n 1)"
  if [[ ! "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]; then
    echo "Could not determine pushed image digest for ${service}." >&2
    exit 1
  fi
  printf 'Pushed %s image at %s\n' "$service" "$digest"
  image_references["$service"]="${REGISTRY}/relayx-${service}@${digest}"
done

remote_command="cd '${REMOTE_DIR}' && python3 - --env-file .env --health-timeout '${HEALTH_TIMEOUT}' --aws-region '${AWS_REGION}'"
for service in "${services[@]}"; do
  remote_command+=" --image-${service} '${image_references[$service]}'"
done

ssh -i "$EC2_SSH_KEY" \
  -o BatchMode=yes \
  -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$EC2_KNOWN_HOSTS_FILE" \
  "${EC2_USER}@${EC2_HOST}" \
  "$remote_command" < aws/deployment_rollout.py
