import base64
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aws.deployment_rollout import (
    ALL_SERVICES,
    APPLICATION_SERVICES,
    DeploymentError,
    DeploymentRollout,
    run_deployment,
    validate_secret_document,
)
from aws.deployment_validation import SERVICE_REPOSITORIES

VALID_PASSWORD = "this-is-a-valid-production-password-123456"
API_KEY = "test-api-key-that-must-never-be-printed"
OLD_DIGEST = "1" * 64
NEW_DIGEST = "2" * 64
REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"


def image_references(digest):
    return {
        service: f"{REGISTRY}/{repository}@sha256:{digest}"
        for service, repository in SERVICE_REPOSITORIES.items()
    }


def valid_secret_environment():
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return validate_secret_document(
        {
            "POSTGRES_PASSWORD": VALID_PASSWORD,
            "RELAYX_API_KEYS": {"tenant-a": API_KEY},
            "RELAYX_KEY_EVENT_GATEWAY": "event-gateway-key-0123456789012345",
            "RELAYX_KEY_DELIVERY_GATEWAY": "delivery-gateway-key-0123456789012345",
            "RELAYX_KEY_ANALYTICS_GATEWAY": "analytics-gateway-key-0123456789012345",
            "RELAYX_KEY_DELIVERY_EVENT": "delivery-event-key-0123456789012345",
            "RELAYX_KEY_ANALYTICS_EVENT": "analytics-event-key-0123456789012345",
            "RELAYX_KEY_ANALYTICS_DELIVERY": "analytics-delivery-key-0123456789012345",
            "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64": base64.b64encode(private_pem).decode(),
            "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64": base64.b64encode(public_pem).decode(),
        }
    )


def secret_document(environment):
    document = dict(environment)
    document["RELAYX_API_KEYS"] = json.loads(environment["RELAYX_API_KEYS"])
    return document


def aws_secret_response(environment, version_id):
    return json.dumps(
        {
            "VersionId": version_id,
            "SecretString": json.dumps(secret_document(environment)),
        }
    )


class FakeDocker:
    def __init__(self, scenario=None, secret_environment=None):
        self.scenario = scenario
        self.images = image_references(OLD_DIGEST)
        self.health = {service: "healthy" for service in ALL_SERVICES}
        self.calls = []
        self.environments = []
        self.runtime_environments = {
            service: self._runtime_environment(service, secret_environment or {})
            for service in ("postgres", *APPLICATION_SERVICES)
        }
        self.up_count = 0
        self.smoke_count = 0

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if command[0:2] == ["docker", "compose"]:
            self.environments.append(kwargs.get("env") or {})
            return self._compose(command, kwargs.get("env") or {})
        if command[0:2] == ["docker", "inspect"]:
            return self._inspect(command)
        return SimpleNamespace(returncode=1, stdout="", stderr="hidden test error")

    def _compose(self, command, environment):
        if "ps" in command:
            service = command[-1]
            exists = service in self.images or service in {"postgres", "redis"}
            return self._result(0, f"container-{service}\n" if exists else "")
        if "pull" in command:
            return self._result(0)
        if "up" in command:
            self.up_count += 1
            requested_images = {
                service: environment.get(f"{service.replace('-', '_').upper()}_IMAGE")
                for service in APPLICATION_SERVICES
            }
            if self.up_count == 1 and self.scenario == "partial_start":
                for service in APPLICATION_SERVICES[:2]:
                    self.images[service] = requested_images[service]
                    self.runtime_environments[service] = self._runtime_environment(
                        service, environment
                    )
                return self._result(1)
            if self.up_count > 1 and self.scenario == "rollback_failure":
                return self._result(1)
            self.images.update(requested_images)
            self.runtime_environments.update(
                {
                    service: self._runtime_environment(service, environment)
                    for service in ("postgres", *APPLICATION_SERVICES)
                }
            )
            if self.up_count == 1 and self.scenario == "health_timeout":
                self.health["api-gateway"] = "starting"
            else:
                self.health = {service: "healthy" for service in ALL_SERVICES}
            return self._result(0)
        if "exec" in command:
            self.smoke_count += 1
            if self.scenario in {"smoke_failure", "rollback_failure"} and self.smoke_count == 1:
                return self._result(1)
            return self._result(0)
        if "stop" in command:
            for service in APPLICATION_SERVICES:
                self.images.pop(service, None)
            return self._result(0)
        return self._result(0)

    def _inspect(self, command):
        formatted = command[2]
        containers = command[3:]
        services = [container.removeprefix("container-") for container in containers]
        if ".Config.Image" in formatted:
            return self._result(0, "".join(f"{self.images[service]}\n" for service in services))
        if ".Config.Env" in formatted:
            return self._result(
                0,
                "".join(
                    f"{json.dumps([f'{key}={value}' for key, value in self.runtime_environments[service].items()])}\n"
                    for service in services
                ),
            )
        if ".State.Status" in formatted:
            return self._result(
                0,
                "".join(
                    f"running {self.health.get(service, 'healthy')}\n"
                    for service in services
                ),
            )
        return self._result(1)

    @staticmethod
    def _result(returncode, stdout=""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="hidden test error")

    @staticmethod
    def _runtime_environment(service, environment):
        if service == "postgres":
            keys = ("POSTGRES_PASSWORD",)
        elif service == "api-gateway":
            keys = (
                "RELAYX_API_KEYS",
                "RELAYX_KEY_EVENT_GATEWAY",
                "RELAYX_KEY_DELIVERY_GATEWAY",
                "RELAYX_KEY_ANALYTICS_GATEWAY",
                "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64",
            )
        elif service == "event-service":
            keys = (
                "RELAYX_KEY_EVENT_GATEWAY",
                "RELAYX_KEY_DELIVERY_EVENT",
                "RELAYX_KEY_ANALYTICS_EVENT",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        elif service == "delivery-service":
            keys = (
                "RELAYX_KEY_DELIVERY_GATEWAY",
                "RELAYX_KEY_DELIVERY_EVENT",
                "RELAYX_KEY_ANALYTICS_DELIVERY",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        else:
            keys = (
                "RELAYX_KEY_ANALYTICS_GATEWAY",
                "RELAYX_KEY_ANALYTICS_EVENT",
                "RELAYX_KEY_ANALYTICS_DELIVERY",
                "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64",
            )
        result = {key: environment[key] for key in keys if key in environment}
        if service in {"event-service", "delivery-service"} and "POSTGRES_PASSWORD" in environment:
            result["DATABASE_URL"] = (
                "postgresql+psycopg://relayx:"
                f"{environment['POSTGRES_PASSWORD']}@postgres:5432/relayx"
            )
        return result


def make_rollout(tmp_path, scenario=None, timeout=1):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )
    secret_environment = valid_secret_environment()
    fake_docker = FakeDocker(scenario, secret_environment)
    elapsed = [0]

    def fake_sleep(seconds):
        elapsed[0] += seconds

    rollout = DeploymentRollout(
        env_file,
        timeout,
        secret_environment,
        runner=fake_docker,
        clock=lambda: elapsed[0],
        sleeper=fake_sleep,
        poll_interval=1,
    )
    return rollout, fake_docker


def assert_persistent_volumes_preserved(docker):
    for call in docker.calls:
        assert "down" not in call
        assert "volume" not in call
        assert "--volumes" not in call
        assert "-v" not in call


@pytest.mark.parametrize(
    "settings",
    [
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        "RELAYX_REQUIRE_HTTPS=false\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        "RELAYX_REQUIRE_HTTPS=true\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,10.0.0.0/8\n",
        "RELAYX_REQUIRE_HTTPS=true\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.0.0/15\n",
        "RELAYX_REQUIRE_HTTPS=true\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,2001:db8::/47\n",
        "RELAYX_REQUIRE_HTTPS=true\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\nRETRY_BACKOFF_BASE_SECONDS=6\n",
        "RELAYX_REQUIRE_HTTPS=true\nRELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\nRELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS=5\n",
    ],
)
def test_invalid_preflight_settings_fail_before_compose_mutation(tmp_path, settings):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n" + settings,
        encoding="utf-8",
    )
    docker = FakeDocker(secret_environment=valid_secret_environment())

    with pytest.raises(DeploymentError):
        DeploymentRollout(
            env_file,
            1,
            valid_secret_environment(),
            runner=docker,
        )

    assert docker.calls == []


def test_successful_deployment_commits_manifest_only_after_health_and_smoke(tmp_path, monkeypatch):
    rollout, docker = make_rollout(tmp_path)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "must-not-reach-compose")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-reach-compose")
    monkeypatch.setenv("RELAYX_TRUSTED_PROXY_CIDRS", "0.0.0.0/0")

    rollout.deploy(image_references(NEW_DIGEST))

    manifest = json.loads(rollout.manifest_path.read_text(encoding="utf-8"))
    assert manifest["images"] == image_references(NEW_DIGEST)
    assert not rollout.pending_path.exists()
    assert docker.smoke_count == 1
    assert all(service in docker.images for service in APPLICATION_SERVICES)
    assert docker.environments
    assert docker.environments[-1]["POSTGRES_PASSWORD"] == VALID_PASSWORD
    assert docker.environments[-1]["RELAYX_TRUSTED_PROXY_CIDRS"] == (
        "127.0.0.1/32,192.0.2.0/24"
    )
    assert all(
        name not in docker.environments[-1]
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
    )
    commands = " ".join(" ".join(call) for call in docker.calls)
    assert all(value not in commands for value in rollout.secret_environment.values())
    assert_persistent_volumes_preserved(docker)


def test_successful_secrets_manager_deployment_records_version_ids_only(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )
    environment = valid_secret_environment()
    version_id = "v" * 32
    docker = FakeDocker(secret_environment=environment)
    rollout_images = image_references(NEW_DIGEST)

    def fake_secrets_runner(*_args, **_kwargs):
        _ = _args, _kwargs
        return SimpleNamespace(
            returncode=0,
            stdout=aws_secret_response(environment, version_id),
            stderr="",
        )

    run_deployment(
        env_file,
        rollout_images,
        health_timeout=1,
        aws_region="us-east-1",
        secrets_runner=fake_secrets_runner,
        compose_runner=docker,
    )

    manifest_text = (tmp_path / ".relayx-deployment.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert manifest["version"] == 2
    assert manifest["images"] == rollout_images
    assert manifest["secret_version_id"] == version_id
    assert manifest["rollback_secret_version_id"] == version_id
    assert all(value not in manifest_text for value in environment.values())
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()
    assert_persistent_volumes_preserved(docker)


@pytest.mark.parametrize("scenario", ["health_timeout", "smoke_failure", "partial_start"])
def test_failed_rollout_restores_and_verifies_previous_digests(tmp_path, scenario):
    rollout, docker = make_rollout(tmp_path, scenario)

    with pytest.raises(DeploymentError, match="Previous deployment restored and verified"):
        rollout.deploy(image_references(NEW_DIGEST))

    assert docker.images == image_references(OLD_DIGEST)
    assert json.loads(rollout.manifest_path.read_text(encoding="utf-8"))["images"] == image_references(
        OLD_DIGEST
    )
    assert not rollout.pending_path.exists()
    assert_persistent_volumes_preserved(docker)


def test_failed_rollback_is_reported_and_recovery_state_is_retained(tmp_path):
    rollout, docker = make_rollout(tmp_path, "rollback_failure")

    with pytest.raises(DeploymentError, match="Automatic rollback failed"):
        rollout.deploy(image_references(NEW_DIGEST))

    assert rollout.pending_path.exists()
    assert docker.smoke_count == 1
    assert_persistent_volumes_preserved(docker)


def test_running_images_that_drift_from_manifest_block_rollout(tmp_path):
    rollout, docker = make_rollout(tmp_path)
    rollout.manifest_path.write_text(
        json.dumps({"version": 1, "images": image_references(NEW_DIGEST)}),
        encoding="utf-8",
    )

    with pytest.raises(DeploymentError, match="differ from the last verified"):
        rollout.deploy(image_references("3" * 64))

    assert docker.up_count == 0
    assert not rollout.pending_path.exists()


def test_deployment_failures_do_not_leak_environment_secrets(tmp_path):
    rollout, _ = make_rollout(tmp_path, "smoke_failure")

    with pytest.raises(DeploymentError) as error:
        rollout.deploy(image_references(NEW_DIGEST))

    message = str(error.value)
    assert API_KEY not in message
    assert VALID_PASSWORD not in message
    assert "hidden test error" not in message


def test_rotated_application_secret_failure_rolls_back_matching_secret_version(
    tmp_path, capsys
):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )
    previous_environment = valid_secret_environment()
    current_environment = dict(previous_environment)
    previous_api_key = "previous-tenant-key-uniquely-identifiable"
    current_api_key = "current-tenant-key-uniquely-identifiable"
    previous_environment["RELAYX_API_KEYS"] = json.dumps(
        {"tenant-a": previous_api_key}, separators=(",", ":")
    )
    current_environment["RELAYX_API_KEYS"] = json.dumps(
        {"tenant-a": current_api_key}, separators=(",", ":")
    )
    previous_version = "p" * 32
    rollback_version = "r" * 32
    current_version = "c" * 32
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": image_references(OLD_DIGEST),
                "secret_version_id": previous_version,
                "rollback_secret_version_id": rollback_version,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    docker = FakeDocker("smoke_failure", previous_environment)
    requested_versions = []

    def fake_secrets_runner(command, **_kwargs):
        _ = _kwargs
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else None
        )
        if requested is not None:
            requested_versions.append(requested)
        if requested in {previous_version, rollback_version}:
            response = aws_secret_response(previous_environment, requested)
        else:
            response = aws_secret_response(current_environment, current_version)
        return SimpleNamespace(returncode=0, stdout=response, stderr="")

    with pytest.raises(DeploymentError, match="Previous deployment restored and verified") as error:
        run_deployment(
            env_file,
            image_references(NEW_DIGEST),
            health_timeout=1,
            aws_region="us-east-1",
            secrets_runner=fake_secrets_runner,
            compose_runner=docker,
        )

    assert previous_api_key not in str(error.value)
    assert current_api_key not in str(error.value)
    assert docker.images == image_references(OLD_DIGEST)
    assert docker.runtime_environments["api-gateway"]["RELAYX_API_KEYS"] == json.dumps(
        {"tenant-a": previous_api_key}, separators=(",", ":")
    )
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["secret_version_id"] == previous_version
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()
    assert any("stop" in call for call in docker.calls)
    assert_persistent_volumes_preserved(docker)
    output = capsys.readouterr()
    assert previous_api_key not in output.out + output.err
    assert current_api_key not in output.out + output.err
    persisted_state = manifest_path.read_text(encoding="utf-8")
    assert previous_api_key not in persisted_state
    assert current_api_key not in persisted_state
    assert previous_version in requested_versions
    assert rollback_version in requested_versions


def test_interrupted_rollout_recovers_old_bundle_then_applies_current_version(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )
    previous_environment = valid_secret_environment()
    current_environment = dict(previous_environment)
    previous_api_key = "previous-recovery-key-uniquely-identifiable"
    current_api_key = "current-recovery-key-uniquely-identifiable"
    previous_environment["RELAYX_API_KEYS"] = json.dumps(
        {"tenant-a": previous_api_key}, separators=(",", ":")
    )
    current_environment["RELAYX_API_KEYS"] = json.dumps(
        {"tenant-a": current_api_key}, separators=(",", ":")
    )
    previous_version = "p" * 32
    abandoned_new_version = "b" * 32
    current_version = "c" * 32
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": image_references(OLD_DIGEST),
                "secret_version_id": previous_version,
                "rollback_secret_version_id": None,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    pending_path = tmp_path / ".relayx-deployment.pending.json"
    pending_path.write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "applying",
                "previous_images": image_references(OLD_DIGEST),
                "observed_images": image_references(OLD_DIGEST),
                "new_images": image_references("3" * 64),
                "previous_secret_version_id": previous_version,
                "previous_rollback_secret_version_id": None,
                "previous_rollout_id": "d" * 32,
                "new_secret_version_id": abandoned_new_version,
                "rollout_id": "e" * 32,
            }
        ),
        encoding="utf-8",
    )
    docker = FakeDocker(secret_environment=current_environment)
    docker.images.update(
        {
            "api-gateway": image_references("3" * 64)["api-gateway"],
            "event-service": image_references("3" * 64)["event-service"],
        }
    )

    def fake_secrets_runner(command, **_kwargs):
        _ = _kwargs
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else None
        )
        if requested == previous_version:
            response = aws_secret_response(previous_environment, previous_version)
        elif requested == abandoned_new_version:
            response = aws_secret_response(current_environment, abandoned_new_version)
        else:
            response = aws_secret_response(current_environment, current_version)
        return SimpleNamespace(returncode=0, stdout=response, stderr="")

    run_deployment(
        env_file,
        image_references(NEW_DIGEST),
        health_timeout=1,
        aws_region="us-east-1",
        secrets_runner=fake_secrets_runner,
        compose_runner=docker,
    )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert docker.images == image_references(NEW_DIGEST)
    assert docker.runtime_environments["api-gateway"]["RELAYX_API_KEYS"] == json.dumps(
        {"tenant-a": current_api_key}, separators=(",", ":")
    )
    assert manifest["secret_version_id"] == current_version
    assert manifest["rollback_secret_version_id"] == previous_version
    assert not pending_path.exists()
    assert docker.up_count == 2
    assert_persistent_volumes_preserved(docker)


def test_manifest_commit_before_pending_commit_is_reconciled_without_rollback(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )
    environment = valid_secret_environment()
    current_version = "c" * 32
    rollback_version = "p" * 32
    committed_rollout_id = "e" * 32
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": image_references(OLD_DIGEST),
                "secret_version_id": current_version,
                "rollback_secret_version_id": rollback_version,
                "rollout_id": committed_rollout_id,
            }
        ),
        encoding="utf-8",
    )
    pending_path = tmp_path / ".relayx-deployment.pending.json"
    pending_path.write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "applying",
                "previous_images": image_references("3" * 64),
                "observed_images": image_references("3" * 64),
                "new_images": image_references(OLD_DIGEST),
                "previous_secret_version_id": rollback_version,
                "previous_rollback_secret_version_id": None,
                "previous_rollout_id": "d" * 32,
                "new_secret_version_id": current_version,
                "rollout_id": committed_rollout_id,
            }
        ),
        encoding="utf-8",
    )
    docker = FakeDocker(secret_environment=environment)

    def fake_secrets_runner(command, **_kwargs):
        _ = _kwargs
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else current_version
        )
        return SimpleNamespace(
            returncode=0,
            stdout=aws_secret_response(environment, requested),
            stderr="",
        )

    run_deployment(
        env_file,
        image_references(NEW_DIGEST),
        health_timeout=1,
        aws_region="us-east-1",
        secrets_runner=fake_secrets_runner,
        compose_runner=docker,
    )

    assert docker.images == image_references(NEW_DIGEST)
    assert docker.up_count == 1
    assert not pending_path.exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["images"] == image_references(
        NEW_DIGEST
    )
