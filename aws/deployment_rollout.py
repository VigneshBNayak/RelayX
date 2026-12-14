#!/usr/bin/env python3
import argparse
import base64
import binascii
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from aws.deployment_validation import (
    SERVICE_REPOSITORIES,
    validate_image_reference,
    validate_production_password,
)

APPLICATION_SERVICES = tuple(SERVICE_REPOSITORIES)
ALL_SERVICES = (
    "postgres",
    "redis",
    "event-service",
    "delivery-service",
    "analytics-service",
    "api-gateway",
)
IMAGE_ENVIRONMENT_NAMES = {
    service: f"{service.replace('-', '_').upper()}_IMAGE"
    for service in APPLICATION_SERVICES
}
SECRET_FIELDS = frozenset(
    {
        "POSTGRES_PASSWORD",
        "RELAYX_API_KEYS",
        "RELAYX_KEY_EVENT_GATEWAY",
        "RELAYX_KEY_DELIVERY_GATEWAY",
        "RELAYX_KEY_ANALYTICS_GATEWAY",
        "RELAYX_KEY_DELIVERY_EVENT",
        "RELAYX_KEY_ANALYTICS_EVENT",
        "RELAYX_KEY_ANALYTICS_DELIVERY",
        "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64",
        "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
    }
)
SERVICE_SECRET_FIELDS = SECRET_FIELDS - {"POSTGRES_PASSWORD", "RELAYX_API_KEYS"} - {
    "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64",
    "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
}
ED25519_PRIVATE_DER_PREFIX = bytes.fromhex("302e020100300506032b657004220420")
ED25519_PUBLIC_DER_PREFIX = bytes.fromhex("302a300506032b6570032100")
AWS_SECRETS_MANAGER_TIMEOUT_SECONDS = 30
SECRET_VERSION_ID_PATTERN = re.compile(r"[A-Za-z0-9-]{32,64}\Z")
ROLLOUT_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
DEPLOYMENT_STATE_VERSION = 2
ROTATABLE_APPLICATION_SECRET_FIELDS = SERVICE_SECRET_FIELDS | {"RELAYX_API_KEYS"}
ED25519_SECRET_FIELDS = {
    "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64",
    "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
}
SMOKE_TEST = """
import json
import os
import sys
import urllib.request

try:
    keys = json.loads(os.environ["RELAYX_API_KEYS"])
    api_key = next(iter(keys.values()))
    request = urllib.request.Request(
        "http://127.0.0.1:8000/api/analytics/overview",
        headers={"X-API-Key": api_key, "X-Forwarded-Proto": "https"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        if response.status != 200:
            sys.exit(1)
except Exception:
    sys.exit(1)
"""


class DeploymentError(RuntimeError):
    pass


class SecretManagerError(DeploymentError):
    pass


@dataclass(frozen=True)
class RetrievedSecretVersion:
    version_id: str
    environment: dict[str, str] = field(repr=False)


@contextmanager
def deployment_lock(env_file: Path):
    lock_path = env_file.parent / ".relayx-deployment.lock"
    try:
        lock_path.mkdir(mode=0o700)
    except FileExistsError:
        raise DeploymentError(
            "Another deployment is running or a stale deployment lock requires operator review"
        ) from None
    except OSError:
        raise DeploymentError("Could not acquire the deployment lock") from None
    try:
        yield
    finally:
        try:
            lock_path.rmdir()
        except OSError:
            raise DeploymentError("Could not release the deployment lock") from None


def read_state_document(path: Path, description: str) -> dict | None:
    try:
        path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        raise DeploymentError(description) from None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise DeploymentError(description) from None
    if not isinstance(value, dict):
        raise DeploymentError(description)
    return value


def validate_secret_rotation(
    previous_environment: dict[str, str],
    current_environment: dict[str, str],
) -> bool:
    if previous_environment["POSTGRES_PASSWORD"] != current_environment["POSTGRES_PASSWORD"]:
        raise DeploymentError(
            "POSTGRES_PASSWORD rotation is unsupported; deployment was stopped before Compose changes"
        )
    if any(
        previous_environment[field] != current_environment[field]
        for field in ED25519_SECRET_FIELDS
    ):
        raise DeploymentError(
            "Tenant-context signing-key rotation requires dual-key application support; deployment was stopped"
        )
    return any(
        previous_environment[field] != current_environment[field]
        for field in ROTATABLE_APPLICATION_SECRET_FIELDS
    )


def _validate_tenant_id(tenant_id: str) -> bool:
    return bool(
        tenant_id
        and len(tenant_id) <= 128
        and tenant_id == tenant_id.strip()
        and tenant_id != "legacy"
        and not tenant_id.startswith("__relayx_")
    )


def _safe_header_secret(value: object, minimum_length: int) -> bool:
    if not isinstance(value, str) or len(value) < minimum_length or value != value.strip():
        return False
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        return False
    return not any(ord(character) < 32 or ord(character) == 127 for character in value)


def _validate_ed25519_pem(encoded_pem: object, field_name: str, private: bool) -> None:
    if not isinstance(encoded_pem, str):
        raise SecretManagerError(f"{field_name} must be a base64-encoded Ed25519 PEM")
    try:
        pem = base64.b64decode(encoded_pem, validate=True).decode("ascii")
        lines = pem.strip().splitlines()
        expected_begin = "-----BEGIN PRIVATE KEY-----" if private else "-----BEGIN PUBLIC KEY-----"
        expected_end = "-----END PRIVATE KEY-----" if private else "-----END PUBLIC KEY-----"
        if len(lines) < 3 or lines[0] != expected_begin or lines[-1] != expected_end:
            raise ValueError
        der = base64.b64decode("".join(lines[1:-1]), validate=True)
    except (UnicodeDecodeError, binascii.Error, ValueError):
        raise SecretManagerError(
            f"{field_name} must be a base64-encoded Ed25519 PEM"
        ) from None

    expected_prefix = ED25519_PRIVATE_DER_PREFIX if private else ED25519_PUBLIC_DER_PREFIX
    expected_length = len(expected_prefix) + 32
    if len(der) != expected_length or not der.startswith(expected_prefix):
        raise SecretManagerError(f"{field_name} must contain an Ed25519 key")


def _validate_ed25519_key_pair(private_encoded: str, public_encoded: str) -> None:
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
    except ImportError:
        raise SecretManagerError(
            "Ed25519 key-pair validation is unavailable; install the AWS helper requirements"
        ) from None

    try:
        private_pem = base64.b64decode(private_encoded, validate=True)
        public_pem = base64.b64decode(public_encoded, validate=True)
        private_key = serialization.load_pem_private_key(private_pem, password=None)
        public_key = serialization.load_pem_public_key(public_pem)
        if not isinstance(private_key, Ed25519PrivateKey) or not isinstance(
            public_key, Ed25519PublicKey
        ):
            raise ValueError
        derived_public_key = private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        configured_public_key = public_key.public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
    except (ValueError, TypeError, binascii.Error, UnsupportedAlgorithm):
        raise SecretManagerError("Tenant-context Ed25519 key pair is invalid") from None
    if derived_public_key != configured_public_key:
        raise SecretManagerError("Tenant-context Ed25519 key pair does not match")


def validate_secret_document(document: object) -> dict[str, str]:
    if not isinstance(document, dict) or set(document) != SECRET_FIELDS:
        raise SecretManagerError("Secrets Manager document has missing or unsupported fields")

    password = document["POSTGRES_PASSWORD"]
    if not isinstance(password, str):
        raise SecretManagerError("POSTGRES_PASSWORD is invalid")
    try:
        validate_production_password(password)
    except ValueError:
        raise SecretManagerError("POSTGRES_PASSWORD is invalid") from None

    api_keys = document["RELAYX_API_KEYS"]
    if not isinstance(api_keys, dict) or not api_keys:
        raise SecretManagerError("RELAYX_API_KEYS must be a non-empty tenant-to-key object")
    if any(
        not isinstance(tenant_id, str)
        or not _validate_tenant_id(tenant_id)
        or not _safe_header_secret(api_key, 16)
        for tenant_id, api_key in api_keys.items()
    ):
        raise SecretManagerError("RELAYX_API_KEYS contains an invalid entry")
    if len(set(api_keys.values())) != len(api_keys):
        raise SecretManagerError("RELAYX_API_KEYS contains duplicate keys")

    environment = {
        "POSTGRES_PASSWORD": password,
        "RELAYX_API_KEYS": json.dumps(api_keys, separators=(",", ":"), ensure_ascii=True),
    }
    for field_name in SERVICE_SECRET_FIELDS:
        value = document[field_name]
        if not _safe_header_secret(value, 32):
            raise SecretManagerError(f"{field_name} must contain at least 32 bytes")
        environment[field_name] = value

    private_field = "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"
    public_field = "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"
    _validate_ed25519_pem(document[private_field], private_field, private=True)
    _validate_ed25519_pem(document[public_field], public_field, private=False)
    _validate_ed25519_key_pair(
        document[private_field],
        document[public_field],
    )
    environment[private_field] = document[private_field]
    environment[public_field] = document[public_field]
    return environment


def validate_secret_environment(environment: dict[str, str]) -> dict[str, str]:
    if not isinstance(environment, dict) or set(environment) != SECRET_FIELDS:
        raise SecretManagerError("Production secret environment is incomplete")
    try:
        document = dict(environment)
        document["RELAYX_API_KEYS"] = json.loads(environment["RELAYX_API_KEYS"])
    except (TypeError, json.JSONDecodeError):
        raise SecretManagerError("RELAYX_API_KEYS is invalid") from None
    return validate_secret_document(document)


def read_secret_identifier(env_file: Path) -> str:
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise SecretManagerError("Production environment file is unavailable") from None

    secret_ids: list[str] = []
    for line in lines:
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("#") or "=" not in stripped_line:
            continue
        key, value = stripped_line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key in SECRET_FIELDS | {"DATABASE_URL"} or key.upper().startswith("AWS_"):
            raise SecretManagerError(
                "Remove application and AWS credentials from the production environment file"
            )
        if key == "RELAYX_SECRETS_MANAGER_SECRET_ID":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            secret_ids.append(value)

    if len(secret_ids) != 1 or re.fullmatch(r"[A-Za-z0-9:/_+=.@-]{1,2048}", secret_ids[0]) is None:
        raise SecretManagerError("RELAYX_SECRETS_MANAGER_SECRET_ID is missing or invalid")
    return secret_ids[0]


def _ec2_instance_role_environment() -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith("AWS_")
    }
    environment["AWS_CONFIG_FILE"] = "/dev/null"
    environment["AWS_SHARED_CREDENTIALS_FILE"] = "/dev/null"
    environment["AWS_EC2_METADATA_DISABLED"] = "false"
    environment["AWS_CLI_AUTO_PROMPT"] = "off"
    return environment


def retrieve_production_secrets(
    secret_id: str,
    aws_region: str,
    runner: Callable = subprocess.run,
    version_id: str | None = None,
) -> RetrievedSecretVersion:
    if (
        re.fullmatch(r"[A-Za-z0-9:/_+=.@-]{1,2048}", secret_id) is None
        or re.fullmatch(r"[a-z]{2}(-[a-z0-9]+)+-[0-9]+", aws_region) is None
        or (version_id is not None and SECRET_VERSION_ID_PATTERN.fullmatch(version_id) is None)
    ):
        raise SecretManagerError("Secrets Manager configuration is invalid")
    command = [
        "aws",
        "--no-cli-pager",
        "secretsmanager",
        "get-secret-value",
        "--secret-id",
        secret_id,
        "--region",
        aws_region,
        "--output",
        "json",
    ]
    command.extend(
        ["--version-id", version_id]
        if version_id is not None
        else ["--version-stage", "AWSCURRENT"]
    )
    try:
        result = runner(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=_ec2_instance_role_environment(),
            timeout=AWS_SECRETS_MANAGER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        raise SecretManagerError(
            "Secrets Manager retrieval failed; verify AWS CLI availability and EC2 role access"
        ) from None
    if result.returncode != 0:
        raise SecretManagerError(
            "Secrets Manager retrieval failed; verify EC2 instance-role permissions and network access"
        )
    try:
        response = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError):
        raise SecretManagerError("Secrets Manager returned an invalid response") from None
    if not isinstance(response, dict):
        raise SecretManagerError("Secrets Manager returned an invalid response")
    retrieved_version_id = response.get("VersionId")
    secret_string = response.get("SecretString")
    if (
        not isinstance(retrieved_version_id, str)
        or SECRET_VERSION_ID_PATTERN.fullmatch(retrieved_version_id) is None
        or (version_id is not None and retrieved_version_id != version_id)
        or not isinstance(secret_string, str)
    ):
        raise SecretManagerError("Secrets Manager returned an invalid or mismatched version")
    try:
        document = json.loads(secret_string)
    except (TypeError, json.JSONDecodeError):
        raise SecretManagerError("Secrets Manager returned an invalid secret document") from None
    return RetrievedSecretVersion(
        version_id=retrieved_version_id,
        environment=validate_secret_document(document),
    )


def _validate_secretless_environment_file(env_file: Path) -> str:
    return read_secret_identifier(env_file)


def _validate_runtime_configuration(env_file: Path) -> dict[str, str]:
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise DeploymentError("Production environment file is unavailable") from None
    settings: dict[str, list[str]] = {
        "RELAYX_REQUIRE_HTTPS": [],
        "RELAYX_TRUSTED_PROXY_CIDRS": [],
        "RETRY_BACKOFF_BASE_SECONDS": [],
        "RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS": [],
    }
    for line in lines:
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("#") or "=" not in stripped_line:
            continue
        key, value = stripped_line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key in settings:
            settings[key].append(value.strip().strip("\"'"))
    if (
        len(settings["RELAYX_REQUIRE_HTTPS"]) != 1
        or settings["RELAYX_REQUIRE_HTTPS"][0].lower() != "true"
    ):
        raise DeploymentError("RELAYX_REQUIRE_HTTPS must be true for production deployment")
    if len(settings["RELAYX_TRUSTED_PROXY_CIDRS"]) != 1:
        raise DeploymentError("Trusted proxy CIDRs must be configured for production deployment")
    try:
        networks = [
            ipaddress.ip_network(value.strip(), strict=False)
            for value in settings["RELAYX_TRUSTED_PROXY_CIDRS"][0].split(",")
            if value.strip()
        ]
    except ValueError:
        raise DeploymentError("Trusted proxy CIDRs are invalid") from None
    if any(
        network.prefixlen < (16 if network.version == 4 else 48)
        for network in networks
    ):
        raise DeploymentError("Trusted proxy CIDRs must use narrow IPv4 /16 or IPv6 /48 ranges")
    if (
        ipaddress.ip_network("127.0.0.1/32") not in networks
        or not any(not network.is_loopback for network in networks)
    ):
        raise DeploymentError("Trusted proxy CIDRs must include loopback and a narrow proxy range")

    def bounded_number_setting(
        name: str,
        default: str,
        minimum: float,
        maximum: float,
    ) -> str:
        values = settings[name]
        if len(values) > 1:
            raise DeploymentError(f"{name} must be configured at most once")
        raw = values[0] if values else default
        try:
            value = float(raw)
        except ValueError:
            raise DeploymentError(f"{name} must be a valid number") from None
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise DeploymentError(f"{name} must be between {minimum:g} and {maximum:g}")
        return str(value)

    return {
        "RELAYX_REQUIRE_HTTPS": "true",
        "RELAYX_TRUSTED_PROXY_CIDRS": settings["RELAYX_TRUSTED_PROXY_CIDRS"][0],
        "RETRY_BACKOFF_BASE_SECONDS": bounded_number_setting(
            "RETRY_BACKOFF_BASE_SECONDS", "1", 0, 5
        ),
        "RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS": bounded_number_setting(
            "RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS", "10", 10, 3600
        ),
    }


class DeploymentRollout:
    def __init__(
        self,
        env_file: Path,
        health_timeout: int,
        secret_environment: dict[str, str],
        secret_version_id: str | None = None,
        previous_secret_environment: dict[str, str] | None = None,
        previous_secret_version_id: str | None = None,
        previous_rollback_secret_version_id: str | None = None,
        previous_rollout_id: str | None = None,
        application_secrets_changed: bool = False,
        require_secret_environment_evidence: bool = False,
        runner: Callable = subprocess.run,
        clock: Callable = time.monotonic,
        sleeper: Callable = time.sleep,
        poll_interval: int = 5,
    ):
        self.env_file = env_file
        self.health_timeout = health_timeout
        self.runtime_environment = _validate_runtime_configuration(env_file)
        self.secret_environment = validate_secret_environment(secret_environment)
        self.current_secret_environment = self.secret_environment
        self.secret_version_id = secret_version_id
        self.previous_secret_environment = (
            validate_secret_environment(previous_secret_environment)
            if previous_secret_environment is not None
            else None
        )
        self.previous_secret_version_id = previous_secret_version_id
        self.previous_rollback_secret_version_id = previous_rollback_secret_version_id
        self.previous_rollout_id = previous_rollout_id
        self.current_rollout_id = uuid.uuid4().hex
        self.application_secrets_changed = application_secrets_changed
        self.require_secret_environment_evidence = require_secret_environment_evidence
        self.runner = runner
        self.clock = clock
        self.sleeper = sleeper
        self.poll_interval = poll_interval
        self.manifest_path = env_file.parent / ".relayx-deployment.json"
        self.pending_path = env_file.parent / ".relayx-deployment.pending.json"

    def _run(self, command: list[str], stage: str, env: dict[str, str] | None = None) -> str:
        try:
            result = self.runner(
                command,
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            raise DeploymentError(stage) from None
        if result.returncode != 0:
            raise DeploymentError(stage)
        return result.stdout.strip()

    def _compose(
        self,
        arguments: list[str],
        stage: str,
        images: dict[str, str] | None = None,
    ) -> str:
        environment = os.environ.copy()
        for name in tuple(environment):
            if name.upper().startswith("AWS_"):
                environment.pop(name)
        environment.update(self.runtime_environment)
        environment.update(self.secret_environment)
        if images:
            environment.update(
                {IMAGE_ENVIRONMENT_NAMES[service]: image for service, image in images.items()}
            )
        return self._run(
            ["docker", "compose", "--env-file", str(self.env_file), *arguments],
            stage,
            environment,
        )

    def _read_json(self, path: Path, description: str) -> dict | None:
        value = read_state_document(path, description)
        if value is None:
            return None
        version = value.get("version")
        if type(version) is not int or version not in {1, DEPLOYMENT_STATE_VERSION}:
            raise DeploymentError(description)
        return value

    def _validate_images(self, images: object, description: str) -> dict[str, str]:
        if not isinstance(images, dict) or set(images) != set(APPLICATION_SERVICES):
            raise DeploymentError(description)
        try:
            for service, image in images.items():
                validate_image_reference(service, image)
        except (TypeError, ValueError):
            raise DeploymentError(description) from None
        return images

    def _read_manifest(self) -> dict | None:
        description = "Existing deployment manifest is invalid"
        document = self._read_json(self.manifest_path, description)
        if document is None:
            return None
        document["images"] = self._validate_images(document.get("images"), description)
        if document["version"] == DEPLOYMENT_STATE_VERSION:
            if (
                not isinstance(document.get("secret_version_id"), str)
                or SECRET_VERSION_ID_PATTERN.fullmatch(document["secret_version_id"]) is None
                or "rollback_secret_version_id" not in document
                or not isinstance(document.get("rollout_id"), str)
                or ROLLOUT_ID_PATTERN.fullmatch(document["rollout_id"]) is None
            ):
                raise DeploymentError(description)
            rollback_version = document.get("rollback_secret_version_id")
            if rollback_version is not None and (
                not isinstance(rollback_version, str)
                or SECRET_VERSION_ID_PATTERN.fullmatch(rollback_version) is None
            ):
                raise DeploymentError(description)
        return document

    def _read_pending(self) -> dict | None:
        description = "Previous deployment recovery state is invalid"
        document = self._read_json(self.pending_path, description)
        if document is None:
            return None
        new_images = document.get("new_images")
        if new_images is not None:
            document["new_images"] = self._validate_images(new_images, description)
        previous_images = document.get("previous_images")
        if previous_images is not None:
            document["previous_images"] = self._validate_images(previous_images, description)
        if document.get("version") == DEPLOYMENT_STATE_VERSION:
            if (
                "previous_secret_version_id" not in document
                or "previous_rollback_secret_version_id" not in document
                or "previous_rollout_id" not in document
                or not isinstance(document.get("new_secret_version_id"), str)
                or not isinstance(document.get("rollout_id"), str)
            ):
                raise DeploymentError(description)
            for name in ("previous_rollout_id", "rollout_id"):
                rollout_id = document.get(name)
                if rollout_id is not None and (
                    not isinstance(rollout_id, str)
                    or ROLLOUT_ID_PATTERN.fullmatch(rollout_id) is None
                ):
                    raise DeploymentError(description)
            if ROLLOUT_ID_PATTERN.fullmatch(document["rollout_id"]) is None:
                raise DeploymentError(description)
            for name in (
                "previous_secret_version_id",
                "previous_rollback_secret_version_id",
                "new_secret_version_id",
            ):
                version_id = document.get(name)
                if version_id is not None and (
                    not isinstance(version_id, str)
                    or SECRET_VERSION_ID_PATTERN.fullmatch(version_id) is None
                ):
                    raise DeploymentError(description)
        if document.get("phase") not in {"applying", "verified"}:
            raise DeploymentError(description)
        return document

    def _atomic_write(self, path: Path, document: dict, description: str) -> None:
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f"{path.name}.",
                delete=False,
            ) as temporary_file:
                temporary_path = temporary_file.name
                os.chmod(temporary_path, 0o600)
                json.dump(document, temporary_file, sort_keys=True)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, path)
        except OSError:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass
            raise DeploymentError(description) from None

    def _remove_pending(self) -> None:
        try:
            self.pending_path.unlink(missing_ok=True)
        except OSError:
            raise DeploymentError("Could not clear deployment recovery state") from None

    def _manifest_document(
        self,
        images: dict[str, str],
        secret_version_id: str | None,
        rollback_secret_version_id: str | None,
        rollout_id: str | None = None,
    ) -> dict:
        if secret_version_id is None:
            return {"version": 1, "images": images}
        return {
            "version": DEPLOYMENT_STATE_VERSION,
            "images": images,
            "secret_version_id": secret_version_id,
            "rollback_secret_version_id": rollback_secret_version_id,
            "rollout_id": rollout_id or uuid.uuid4().hex,
        }

    def _pending_document(
        self,
        phase: str,
        previous_images: dict[str, str] | None,
        observed_images: dict[str, str | None],
        new_images: dict[str, str],
    ) -> dict:
        document = {
            "version": DEPLOYMENT_STATE_VERSION if self.secret_version_id else 1,
            "phase": phase,
            "previous_images": previous_images,
            "observed_images": observed_images,
            "new_images": new_images,
        }
        if self.secret_version_id:
            current_rollout_id = self.current_rollout_id
            document.update(
                {
                    "previous_secret_version_id": self.previous_secret_version_id,
                    "previous_rollback_secret_version_id": self.previous_rollback_secret_version_id,
                    "previous_rollout_id": self.previous_rollout_id,
                    "new_secret_version_id": self.secret_version_id,
                    "rollout_id": current_rollout_id,
                }
            )
            if previous_images is None:
                document["previous_secret_version_id"] = None
                document["previous_rollback_secret_version_id"] = None
        return document

    def _live_image_references(self) -> dict[str, str | None]:
        references: dict[str, str | None] = {}
        for service in APPLICATION_SERVICES:
            result = self._compose(["ps", "-q", service], "Could not inspect current services")
            container_ids = result.splitlines()
            if not container_ids:
                references[service] = None
                continue
            inspected = self._run(
                ["docker", "inspect", "--format={{.Config.Image}}", *container_ids],
                "Could not inspect current image references",
            )
            image_values = inspected.splitlines()
            references[service] = (
                image_values[0]
                if len(image_values) == len(container_ids)
                and len(set(image_values)) == 1
                else None
            )
        return references

    @staticmethod
    def _expected_secret_environment(
        service: str,
        environment: dict[str, str],
    ) -> dict[str, str]:
        if service == "postgres":
            return {"POSTGRES_PASSWORD": environment["POSTGRES_PASSWORD"]}
        if service == "api-gateway":
            fields = (
                "RELAYX_API_KEYS",
                "RELAYX_KEY_EVENT_GATEWAY",
                "RELAYX_KEY_DELIVERY_GATEWAY",
                "RELAYX_KEY_ANALYTICS_GATEWAY",
                "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64",
            )
        elif service == "event-service":
            fields = (
                "RELAYX_KEY_EVENT_GATEWAY",
                "RELAYX_KEY_DELIVERY_EVENT",
                "RELAYX_KEY_ANALYTICS_EVENT",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        elif service == "delivery-service":
            fields = (
                "RELAYX_KEY_DELIVERY_GATEWAY",
                "RELAYX_KEY_DELIVERY_EVENT",
                "RELAYX_KEY_ANALYTICS_DELIVERY",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        else:
            fields = (
                "RELAYX_KEY_ANALYTICS_GATEWAY",
                "RELAYX_KEY_ANALYTICS_EVENT",
                "RELAYX_KEY_ANALYTICS_DELIVERY",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        expected = {field: environment[field] for field in fields}
        if service in {"event-service", "delivery-service"}:
            expected["DATABASE_URL"] = (
                "postgresql+psycopg://relayx:"
                f"{environment['POSTGRES_PASSWORD']}@postgres:5432/relayx"
            )
        return expected

    def _assert_running_secret_bundle(self, environment: dict[str, str]) -> None:
        services = ("postgres", *APPLICATION_SERVICES)
        containers_by_service = {
            service: self._compose(
                ["ps", "-q", service],
                "Could not verify the currently deployed secret version",
            ).splitlines()
            for service in services
        }
        running_services = [service for service, ids in containers_by_service.items() if ids]
        if not running_services:
            if self.require_secret_environment_evidence:
                raise DeploymentError(
                    "Unversioned deployment has no running containers to verify; refusing an unsafe rollback target"
                )
            return
        if len(running_services) != len(services):
            raise DeploymentError(
                "Current services are incomplete; refusing to pair them with a different secret version"
            )
        for service, container_ids in containers_by_service.items():
            output = self._run(
                ["docker", "inspect", "--format={{json .Config.Env}}", *container_ids],
                "Could not verify the currently deployed secret version",
            )
            try:
                configured_environments = [json.loads(line) for line in output.splitlines()]
            except json.JSONDecodeError:
                raise DeploymentError(
                    "Could not verify the currently deployed secret version"
                ) from None
            if len(configured_environments) != len(container_ids):
                raise DeploymentError(
                    "Could not verify the currently deployed secret version"
                )
            expected = self._expected_secret_environment(service, environment)
            for configured in configured_environments:
                if not isinstance(configured, list):
                    raise DeploymentError(
                        "Could not verify the currently deployed secret version"
                    )
                actual = {}
                for entry in configured:
                    if isinstance(entry, str) and "=" in entry:
                        key, value = entry.split("=", 1)
                        if key in expected:
                            actual[key] = value
                if actual != expected:
                    raise DeploymentError(
                        "Running container secrets do not match the recorded secret version"
                    )

    def _select_previous_images(
        self,
        live_references: dict[str, str | None],
        manifest_images: dict[str, str] | None,
    ) -> dict[str, str] | None:
        complete_live_set = all(
            live_references.get(service) for service in APPLICATION_SERVICES
        )
        if manifest_images is not None:
            if complete_live_set:
                validated_live = self._validate_images(
                    live_references,
                    "Current deployment does not use valid digest-pinned images",
                )
                if validated_live != manifest_images:
                    raise DeploymentError(
                        "Running image references differ from the last verified deployment manifest"
                    )
            return manifest_images
        if complete_live_set:
            return self._validate_images(
                live_references,
                "Current deployment does not use valid digest-pinned images",
            )
        if any(live_references.values()):
            raise DeploymentError(
                "Current services lack a complete digest-pinned rollback target; refusing deployment"
            )
        return None

    def _running_images_must_match(self, expected: dict[str, str]) -> None:
        observed = self._live_image_references()
        if any(observed.get(service) != expected[service] for service in APPLICATION_SERVICES):
            raise DeploymentError("Running service images do not match the requested digests")

    def _wait_for_health(self) -> None:
        deadline = self.clock() + self.health_timeout
        while True:
            all_healthy = True
            for service in ALL_SERVICES:
                container_ids = self._compose(
                    ["ps", "-q", service],
                    "Could not inspect service health",
                ).splitlines()
                if not container_ids:
                    all_healthy = False
                    continue
                states = self._run(
                    [
                        "docker",
                        "inspect",
                        "--format={{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                        *container_ids,
                    ],
                    "Could not inspect service health",
                ).splitlines()
                if len(states) != len(container_ids) or any(
                    state.strip() != "running healthy" for state in states
                ):
                    all_healthy = False
            if all_healthy:
                return
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise DeploymentError("Service health checks timed out")
            self.sleeper(min(self.poll_interval, remaining))

    def _authenticated_smoke_test(self, images: dict[str, str]) -> None:
        self._compose(
            ["exec", "-T", "api-gateway", "python", "-c", SMOKE_TEST],
            "Authenticated gateway smoke test failed",
            images,
        )

    def _restore(self, images: dict[str, str]) -> None:
        try:
            self._compose(
                ["pull", *APPLICATION_SERVICES],
                "Rollback image pull failed",
                images,
            )
        except DeploymentError:
            # Compose up may still restore digest-pinned images available in its local cache.
            print(
                "Rollback image pull failed; attempting restoration from cached digest images.",
                file=sys.stderr,
            )
        self._compose(
            ["up", "-d", "--no-build", "--pull", "never"],
            "Rollback service restart failed",
            images,
        )
        self._running_images_must_match(images)
        self._wait_for_health()
        self._authenticated_smoke_test(images)

    def _recover_interrupted_rollout(self, pending: dict | None = None) -> None:
        if pending is None:
            return
        if pending.get("phase") == "verified":
            self._remove_pending()
            return
        previous = pending.get("previous_images")
        if previous is None:
            self._compose(
                ["stop", *APPLICATION_SERVICES],
                "Could not stop an incomplete first deployment",
            )
            self._remove_pending()
            return
        previous = self._validate_images(
            previous,
            "Previous deployment recovery state is invalid",
        )
        previous_version_id = pending.get("previous_secret_version_id")
        if pending.get("version") == DEPLOYMENT_STATE_VERSION:
            if (
                previous_version_id is None
                or previous_version_id != self.previous_secret_version_id
                or self.previous_secret_environment is None
            ):
                raise DeploymentError(
                    "Previous secret version is unavailable; refusing to alter running services"
                )
        try:
            if self.previous_secret_environment is not None:
                self.secret_environment = self.previous_secret_environment
            self._restore(previous)
            self.secret_environment = self.current_secret_environment
            self._atomic_write(
                self.manifest_path,
                self._manifest_document(
                    previous,
                    previous_version_id or self.previous_secret_version_id,
                    pending.get("previous_rollback_secret_version_id"),
                    pending.get("previous_rollout_id"),
                ),
                "Could not update the verified deployment manifest",
            )
            self._remove_pending()
        except DeploymentError:
            raise DeploymentError(
                "Interrupted deployment could not be recovered; refusing a new rollout"
            ) from None

    def _handle_failure(
        self,
        failure: DeploymentError,
        previous_images: dict[str, str] | None,
    ) -> None:
        if self.previous_secret_environment is not None:
            self.secret_environment = self.previous_secret_environment
        if previous_images is None:
            try:
                self._compose(
                    ["stop", *APPLICATION_SERVICES],
                    "Could not stop the incomplete first deployment",
                )
            except DeploymentError:
                raise DeploymentError(
                    f"{failure}. No previous digest deployment was available; stopping new services failed"
                ) from None
            raise DeploymentError(
                f"{failure}. No previous digest deployment was available; new application services were stopped"
            ) from None
        try:
            self._restore(previous_images)
            self._atomic_write(
                self.manifest_path,
                self._manifest_document(
                    previous_images,
                    self.previous_secret_version_id or self.secret_version_id,
                    self.previous_rollback_secret_version_id,
                    self.previous_rollout_id,
                ),
                "Could not update the verified deployment manifest after rollback",
            )
            self._remove_pending()
        except DeploymentError:
            raise DeploymentError(
                f"{failure}. Automatic rollback failed; recovery state was retained"
            ) from None
        raise DeploymentError(f"{failure}. Previous deployment restored and verified") from None

    def deploy(self, new_images: dict[str, str]) -> None:
        _validate_secretless_environment_file(self.env_file)
        if set(new_images) != set(APPLICATION_SERVICES):
            raise DeploymentError("All four digest-pinned application images are required")
        for service, image in new_images.items():
            validate_image_reference(service, image)

        manifest_document = self._read_manifest()
        pending_document = self._read_pending()
        if pending_document is not None and pending_document.get("phase") == "applying":
            pending_previous_version = pending_document.get("previous_secret_version_id")
            if (
                manifest_document is not None
                and manifest_document["version"] == DEPLOYMENT_STATE_VERSION
                and (
                    pending_previous_version != manifest_document["secret_version_id"]
                    or pending_document.get("previous_rollback_secret_version_id")
                    != manifest_document.get("rollback_secret_version_id")
                    or pending_document.get("previous_rollout_id")
                    != manifest_document.get("rollout_id")
                )
            ):
                raise DeploymentError(
                    "Deployment recovery secret version does not match the verified manifest"
                )
            if (
                pending_document.get("previous_images") is not None
                and pending_document["version"] == DEPLOYMENT_STATE_VERSION
                and pending_previous_version != self.previous_secret_version_id
            ):
                raise DeploymentError(
                    "Deployment recovery secret version does not match the retrieved version"
                )
        elif (
            manifest_document is not None
            and manifest_document["version"] == DEPLOYMENT_STATE_VERSION
            and manifest_document["secret_version_id"] != self.previous_secret_version_id
        ):
            raise DeploymentError(
                "Retrieved secret version does not match the verified deployment manifest"
            )

        self._recover_interrupted_rollout(pending_document)
        manifest_document = self._read_manifest()
        live_references = self._live_image_references()
        manifest_images = manifest_document["images"] if manifest_document else None
        previous_images = self._select_previous_images(live_references, manifest_images)
        if previous_images is not None and self.previous_secret_environment is not None:
            self._assert_running_secret_bundle(self.previous_secret_environment)

        previous_version_id = (
            self.previous_secret_version_id if previous_images is not None else None
        )
        self._atomic_write(
            self.pending_path,
            self._pending_document("applying", previous_images, live_references, new_images),
            "Could not save deployment recovery state",
        )

        try:
            self._compose(
                ["pull", *APPLICATION_SERVICES],
                "New image pull failed",
                new_images,
            )
            if self.application_secrets_changed:
                self._compose(
                    ["stop", *APPLICATION_SERVICES],
                    "Could not stop services for credential transition",
                    new_images,
                )
            self._compose(
                ["up", "-d", "--no-build", "--pull", "never"],
                "New service startup failed",
                new_images,
            )
            self._running_images_must_match(new_images)
            self._wait_for_health()
            self._authenticated_smoke_test(new_images)
            self._atomic_write(
                self.manifest_path,
                self._manifest_document(
                    new_images,
                    self.secret_version_id,
                    previous_version_id,
                    self.current_rollout_id,
                ),
                "Could not save the verified deployment manifest",
            )
            self._atomic_write(
                self.pending_path,
                self._pending_document("verified", previous_images, live_references, new_images),
                "Could not mark deployment verification complete",
            )
            self._remove_pending()
        except DeploymentError as error:
            self._handle_failure(error, previous_images)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safely deploy digest-pinned RelayX services")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--health-timeout", type=int)
    parser.add_argument("--aws-region", required=True)
    for service in APPLICATION_SERVICES:
        parser.add_argument(f"--image-{service}")
    arguments = parser.parse_args()
    if arguments.preflight:
        arguments.images = {}
        return arguments
    if arguments.health_timeout is None:
        parser.error("--health-timeout is required for a deployment")
    if arguments.health_timeout < 1 or arguments.health_timeout > 3600:
        parser.error("--health-timeout must be between 1 and 3600 seconds")
    if any(
        getattr(arguments, f"image_{service.replace('-', '_')}") is None
        for service in APPLICATION_SERVICES
    ):
        parser.error("all four --image-* arguments are required for a deployment")
    arguments.images = {
        service: getattr(arguments, f"image_{service.replace('-', '_')}")
        for service in APPLICATION_SERVICES
    }
    return arguments


def run_deployment(
    env_file: Path,
    images: dict[str, str],
    health_timeout: int,
    aws_region: str,
    secrets_runner: Callable = subprocess.run,
    compose_runner: Callable = subprocess.run,
    preflight_only: bool = False,
) -> None:
    if not preflight_only and set(images) != set(APPLICATION_SERVICES):
        raise DeploymentError("All four digest-pinned application images are required")
    if not preflight_only:
        for service, image in images.items():
            validate_image_reference(service, image)
    if health_timeout < 1 or health_timeout > 3600:
        raise DeploymentError("Health timeout must be between 1 and 3600 seconds")
    _validate_runtime_configuration(env_file)
    secret_id = _validate_secretless_environment_file(env_file)
    with deployment_lock(env_file):
        current_secret = retrieve_production_secrets(secret_id, aws_region, secrets_runner)
        state_reader = DeploymentRollout(
            env_file,
            health_timeout,
            current_secret.environment,
            secret_version_id=current_secret.version_id,
            runner=compose_runner,
        )
        manifest = state_reader._read_manifest()
        pending = state_reader._read_pending()
        reconcile_verified_pending = False

        if (
            pending is not None
            and pending.get("phase") == "applying"
            and manifest is not None
            and manifest["version"] == DEPLOYMENT_STATE_VERSION
            and pending.get("rollout_id") == manifest.get("rollout_id")
            and pending.get("new_secret_version_id") == manifest.get("secret_version_id")
            and pending.get("new_images") == manifest.get("images")
        ):
            pending["phase"] = "verified"
            reconcile_verified_pending = True

        if (
            pending is not None
            and pending.get("phase") == "applying"
            and pending.get("version") == DEPLOYMENT_STATE_VERSION
            and manifest is not None
            and manifest["version"] == DEPLOYMENT_STATE_VERSION
            and (
                pending.get("previous_secret_version_id") != manifest["secret_version_id"]
                or pending.get("previous_rollback_secret_version_id")
                != manifest.get("rollback_secret_version_id")
                or pending.get("previous_rollout_id") != manifest.get("rollout_id")
            )
        ):
            raise DeploymentError(
                "Deployment recovery secret version does not match the verified manifest"
            )

        previous_version_id = current_secret.version_id
        previous_rollback_version_id = None
        previous_rollout_id = None
        has_previous_deployment = manifest is not None
        require_secret_environment_evidence = bool(
            manifest is not None and manifest["version"] == 1
        )
        if pending is not None and pending.get("phase") == "applying":
            pending_previous_images = pending.get("previous_images")
            if pending_previous_images is None:
                previous_version_id = None
                has_previous_deployment = False
            elif pending.get("version") == DEPLOYMENT_STATE_VERSION:
                previous_version_id = pending.get("previous_secret_version_id")
                if previous_version_id is None:
                    raise DeploymentError(
                        "Previous secret version is missing from deployment recovery state"
                    )
                previous_rollback_version_id = pending.get(
                    "previous_rollback_secret_version_id"
                )
                previous_rollout_id = pending.get("previous_rollout_id")
                has_previous_deployment = True
            elif manifest is not None and manifest["version"] == DEPLOYMENT_STATE_VERSION:
                previous_version_id = manifest["secret_version_id"]
                previous_rollback_version_id = manifest.get("rollback_secret_version_id")
                previous_rollout_id = manifest.get("rollout_id")
                has_previous_deployment = True
            else:
                has_previous_deployment = True
                require_secret_environment_evidence = True
        elif manifest is not None and manifest["version"] == DEPLOYMENT_STATE_VERSION:
            previous_version_id = manifest["secret_version_id"]
            previous_rollback_version_id = manifest.get("rollback_secret_version_id")
            previous_rollout_id = manifest.get("rollout_id")

        if pending is not None and pending.get("phase") == "verified":
            if manifest is None:
                raise DeploymentError(
                    "Verified recovery state has no matching deployment manifest"
                )
            if (
                pending.get("version") == DEPLOYMENT_STATE_VERSION
                and (
                    pending.get("new_secret_version_id") != manifest.get("secret_version_id")
                    or pending.get("rollout_id") != manifest.get("rollout_id")
                    or pending.get("new_images") != manifest.get("images")
                )
            ):
                raise DeploymentError(
                    "Verified recovery secret version does not match the deployment manifest"
                )

        required_version_ids = []
        if manifest is not None and manifest["version"] == DEPLOYMENT_STATE_VERSION:
            required_version_ids.extend(
                [
                    manifest["secret_version_id"],
                    manifest.get("rollback_secret_version_id"),
                ]
            )
        if pending is not None and pending.get("version") == DEPLOYMENT_STATE_VERSION:
            required_version_ids.extend(
                [
                    pending.get("new_secret_version_id"),
                    pending.get("previous_secret_version_id"),
                    pending.get("previous_rollback_secret_version_id"),
                ]
            )
        retrieved_versions = {current_secret.version_id: current_secret}
        for required_version_id in required_version_ids:
            if required_version_id is None or required_version_id in retrieved_versions:
                continue
            retrieved_versions[required_version_id] = retrieve_production_secrets(
                secret_id,
                aws_region,
                secrets_runner,
                version_id=required_version_id,
            )

        previous_secret = None
        application_secrets_changed = False
        if previous_version_id is not None:
            previous_secret = retrieved_versions.get(previous_version_id)
            if previous_secret is None and has_previous_deployment:
                raise DeploymentError("Previous deployment secret version is unavailable")
        if has_previous_deployment and previous_secret is not None:
            application_secrets_changed = validate_secret_rotation(
                previous_secret.environment,
                current_secret.environment,
            )

        if preflight_only:
            return

        if reconcile_verified_pending:
            state_reader._atomic_write(
                state_reader.pending_path,
                pending,
                "Could not reconcile verified deployment recovery state",
            )

        DeploymentRollout(
            env_file,
            health_timeout,
            current_secret.environment,
            secret_version_id=current_secret.version_id,
            previous_secret_environment=(
                previous_secret.environment if previous_secret is not None else None
            ),
            previous_secret_version_id=previous_version_id,
            previous_rollback_secret_version_id=previous_rollback_version_id,
            previous_rollout_id=previous_rollout_id,
            application_secrets_changed=application_secrets_changed,
            require_secret_environment_evidence=require_secret_environment_evidence,
            runner=compose_runner,
        ).deploy(images)


def main() -> None:
    arguments = parse_arguments()
    try:
        run_deployment(
            arguments.env_file,
            arguments.images,
            arguments.health_timeout or 180,
            arguments.aws_region,
            preflight_only=arguments.preflight,
        )
    except (DeploymentError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    if arguments.preflight:
        print("Deployment preflight passed.")
        return
    print("Deployment health checks and authenticated gateway smoke test passed.")


if __name__ == "__main__":
    main()
