#!/usr/bin/env bash
set -euo pipefail

: "${AWS_REGION:?Set AWS_REGION}"
: "${AWS_ACCOUNT_ID:?Set AWS_ACCOUNT_ID}"
: "${EC2_HOST:?Set EC2_HOST}"
: "${EC2_USER:?Set EC2_USER}"
: "${EC2_SSH_KEY:?Set EC2_SSH_KEY to a readable private-key file}"
: "${EC2_KNOWN_HOSTS_FILE:?Set EC2_KNOWN_HOSTS_FILE to a verified known_hosts file}"
: "${REMOTE_DIR:?Set REMOTE_DIR to the existing RelayX checkout on EC2}"
IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short HEAD)}"
REGISTRY="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
if [[ ! "$IMAGE_TAG" =~ ^[A-Za-z0-9._-]+$ || ! "$REMOTE_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
  echo "IMAGE_TAG or REMOTE_DIR contains unsupported characters." >&2
  exit 1
fi
export ECR_REGISTRY="$REGISTRY"
export IMAGE_TAG

if [[ ! -r "$EC2_SSH_KEY" || ! -r "$EC2_KNOWN_HOSTS_FILE" ]]; then
  echo "SSH key or verified known_hosts file is not readable." >&2
  exit 1
fi

aws ecr get-login-password --region "$AWS_REGION" |
  docker login --username AWS --password-stdin "$REGISTRY"

services=(api-gateway event-service delivery-service analytics-service)
for service in "${services[@]}"; do
  image="${REGISTRY}/relayx-${service}:${IMAGE_TAG}"
  docker build -f "services/${service//-/_}/Dockerfile" -t "$image" .
  docker push "$image"
done

ssh -i "$EC2_SSH_KEY" \
  -o BatchMode=yes \
  -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$EC2_KNOWN_HOSTS_FILE" \
  "${EC2_USER}@${EC2_HOST}" \
  "cd '${REMOTE_DIR}' && export ECR_REGISTRY='${REGISTRY}' IMAGE_TAG='${IMAGE_TAG}' && docker compose pull && docker compose up -d --remove-orphans"
