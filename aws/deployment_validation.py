#!/usr/bin/env python3
import argparse
import re
from pathlib import Path

MIN_PRODUCTION_PASSWORD_LENGTH = 32
PLACEHOLDER_PASSWORDS = {
    "change-me",
    "changeme",
    "example",
    "password",
    "placeholder",
    "postgres",
    "relayx-local-only",
    "secret",
}
PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "example",
    "placeholder",
    "replace-with",
    "replace_with",
    "sample",
    "your-",
    "your_",
)
IMAGE_REFERENCE_PATTERN = re.compile(
    r"[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+"
    r"@sha256:[a-f0-9]{64}"
)
SERVICE_REPOSITORIES = {
    "api-gateway": "relayx-api-gateway",
    "event-service": "relayx-event-service",
    "delivery-service": "relayx-delivery-service",
    "analytics-service": "relayx-analytics-service",
}


def validate_production_password(password: str | None) -> None:
    if not password or password != password.strip():
        raise ValueError("Production POSTGRES_PASSWORD is missing or invalid")
    normalized = password.lower()
    if (
        len(password) < MIN_PRODUCTION_PASSWORD_LENGTH
        or normalized in PLACEHOLDER_PASSWORDS
        or any(marker in normalized for marker in PLACEHOLDER_MARKERS)
        or re.fullmatch(r"[A-Za-z0-9._~-]+", password) is None
    ):
        raise ValueError("Production POSTGRES_PASSWORD is missing or invalid")


def validate_production_env_file(env_file: Path) -> None:
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ValueError("Production environment file is unavailable") from error

    values = [
        line.split("=", 1)[1].strip()
        for line in lines
        if line.strip().startswith("POSTGRES_PASSWORD=")
    ]
    if len(values) != 1:
        raise ValueError("Production POSTGRES_PASSWORD is missing or invalid")
    value = values[0]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    validate_production_password(value)


def validate_image_reference(service: str, reference: str) -> None:
    if service not in SERVICE_REPOSITORIES or IMAGE_REFERENCE_PATTERN.fullmatch(reference) is None:
        raise ValueError(f"{service} image must be pinned by a sha256 digest")
    repository = reference.split("@", 1)[0].rsplit("/", 1)[-1]
    if repository != SERVICE_REPOSITORIES[service]:
        raise ValueError(f"{service} image repository is invalid")


def validate_deployment(env_file: Path, image_references: dict[str, str]) -> None:
    validate_production_env_file(env_file)
    if set(image_references) != set(SERVICE_REPOSITORIES):
        raise ValueError("All four service image references are required")
    for service, reference in image_references.items():
        validate_image_reference(service, reference)


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate RelayX production deployment inputs")
    parser.add_argument("--env-file", type=Path, required=True)
    for service in SERVICE_REPOSITORIES:
        parser.add_argument(f"--image-{service}", required=True)
    arguments = parser.parse_args()
    images = {
        service: getattr(arguments, f"image_{service.replace('-', '_')}")
        for service in SERVICE_REPOSITORIES
    }
    try:
        validate_deployment(arguments.env_file, images)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
