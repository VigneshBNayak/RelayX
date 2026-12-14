import base64
import json
import subprocess
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aws.deployment_rollout import (
    APPLICATION_SERVICES,
    DeploymentError,
    SECRET_FIELDS,
    SecretManagerError,
    RetrievedSecretVersion,
    deployment_lock,
    read_secret_identifier,
    retrieve_production_secrets,
    run_deployment,
    validate_secret_document,
)
from aws.deployment_validation import SERVICE_REPOSITORIES

SECRET_ID = "relayx/production"
AWS_REGION = "us-east-1"
PASSWORD = "production-db-password-at-least-32-characters"
API_KEY = "tenant-api-key-that-is-long-enough"
VERSION_ID = "a" * 32


def write_production_env_file(env_file: Path) -> None:
    env_file.write_text(
        f"RELAYX_SECRETS_MANAGER_SECRET_ID={SECRET_ID}\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,192.0.2.0/24\n",
        encoding="utf-8",
    )


def aws_response(document, version_id=VERSION_ID):
    return json.dumps(
        {
            "VersionId": version_id,
            "SecretString": json.dumps(document),
        }
    )


def valid_secret_document():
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
    return {
        "POSTGRES_PASSWORD": PASSWORD,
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


def test_matching_ed25519_key_pair_is_validated_and_converted_for_compose():
    document = valid_secret_document()

    environment = validate_secret_document(document)

    assert environment["POSTGRES_PASSWORD"] == PASSWORD
    assert json.loads(environment["RELAYX_API_KEYS"]) == document["RELAYX_API_KEYS"]
    assert set(environment) == set(document)


def test_mismatched_ed25519_key_pair_is_rejected_without_exposing_private_material():
    document = valid_secret_document()
    other_private_key = Ed25519PrivateKey.generate()
    other_public_pem = other_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    document["RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"] = base64.b64encode(
        other_public_pem
    ).decode()
    private_key = document["RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"]

    with pytest.raises(SecretManagerError, match="key pair does not match") as error:
        validate_secret_document(document)

    assert private_key not in str(error.value)


def test_ed25519_key_pair_failure_aborts_preflight_before_compose_or_state_changes(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    document = valid_secret_document()
    other_private_key = Ed25519PrivateKey.generate()
    document["RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"] = base64.b64encode(
        other_private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    ).decode()
    compose_calls = []

    def fake_runner(command, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(document),
            stderr="",
        )

    with pytest.raises(SecretManagerError, match="key pair does not match"):
        run_deployment(
            env_file,
            {},
            health_timeout=180,
            aws_region=AWS_REGION,
            secrets_runner=fake_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
            preflight_only=True,
        )

    assert compose_calls == []
    assert not (tmp_path / ".relayx-deployment.json").exists()
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()


def test_shell_deployment_preflight_runs_before_building_or_pushing_images():
    script = (Path(__file__).parents[1] / "aws" / "deploy.sh").read_text(
        encoding="utf-8"
    )

    assert script.index("--preflight") < script.index("docker build")
    assert script.index("--preflight") < script.index("docker push")


def test_invalid_trusted_proxy_configuration_aborts_before_secret_retrieval(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"RELAYX_SECRETS_MANAGER_SECRET_ID={SECRET_ID}\n"
        "RELAYX_REQUIRE_HTTPS=true\n"
        "RELAYX_TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128\n",
        encoding="utf-8",
    )
    secret_calls = []
    compose_calls = []

    with pytest.raises(DeploymentError, match="Trusted proxy CIDRs"):
        run_deployment(
            env_file,
            {},
            health_timeout=180,
            aws_region=AWS_REGION,
            secrets_runner=lambda *args, **kwargs: secret_calls.append(args),
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
            preflight_only=True,
        )

    assert secret_calls == []
    assert compose_calls == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.pop("POSTGRES_PASSWORD"),
        lambda value: value.pop("RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"),
        lambda value: value.pop("RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"),
        lambda value: value.update({"RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64": "not-base64"}),
        lambda value: value.update(
            {
                "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64": base64.b64encode(
                    b"-----BEGIN PUBLIC KEY-----\\nZm9v\\n-----END PUBLIC KEY-----"
                ).decode()
            }
        ),
        lambda value: value.update({"RELAYX_KEY_EVENT_GATEWAY": 7}),
        lambda value: value.update({"RELAYX_API_KEYS": []}),
        lambda value: value.update({"UNEXPECTED_CREDENTIAL": "do-not-echo-this-value"}),
    ],
)
def test_missing_or_malformed_secret_fields_are_rejected_without_values(mutate):
    document = valid_secret_document()
    mutate(document)

    with pytest.raises(SecretManagerError) as error:
        validate_secret_document(document)

    assert "do-not-echo-this-value" not in str(error.value)
    assert PASSWORD not in str(error.value)


def test_secret_retrieval_uses_instance_role_and_captures_response_only(monkeypatch, capsys):
    document = valid_secret_document()
    observations = {}
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "do-not-use-static-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-use-static-secret-key")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "do-not-use-static-session-token")
    monkeypatch.setenv("AWS_PROFILE", "attacker-profile")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", "attacker-token-file")
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://attacker.invalid/creds")
    monkeypatch.setenv("AWS_ENDPOINT_URL_SECRETSMANAGER", "http://attacker.invalid")

    def fake_runner(command, **kwargs):
        observations["command"] = command
        observations["env"] = kwargs["env"]
        observations["timeout"] = kwargs["timeout"]
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(document),
            stderr="",
        )

    retrieved = retrieve_production_secrets(SECRET_ID, AWS_REGION, fake_runner)

    assert isinstance(retrieved, RetrievedSecretVersion)
    assert retrieved.version_id == VERSION_ID
    assert retrieved.environment["POSTGRES_PASSWORD"] == PASSWORD
    assert observations["command"][0:3] == ["aws", "--no-cli-pager", "secretsmanager"]
    assert SECRET_ID in observations["command"]
    assert VERSION_ID not in observations["command"]
    assert PASSWORD not in observations["command"]
    assert API_KEY not in observations["command"]
    assert observations["timeout"] > 0
    assert observations["env"]["AWS_CONFIG_FILE"] == "/dev/null"
    assert observations["env"]["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null"
    assert observations["env"]["AWS_EC2_METADATA_DISABLED"] == "false"
    assert observations["env"]["AWS_CLI_AUTO_PROMPT"] == "off"
    assert all(not name.upper().startswith("AWS_") for name in observations["env"] if name not in {
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_EC2_METADATA_DISABLED",
        "AWS_CLI_AUTO_PROMPT",
    })
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""


def test_credential_process_and_shared_profiles_are_ignored(tmp_path, monkeypatch):
    config = tmp_path / "config"
    credentials = tmp_path / "credentials"
    config.write_text(
        "[default]\ncredential_process = echo attacker\n"
        "[profile unexpected]\ncredential_process = echo attacker\n",
        encoding="utf-8",
    )
    credentials.write_text(
        "[default]\naws_access_key_id = attacker\naws_secret_access_key = attacker\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_DEFAULT_PROFILE", "unexpected")
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::000000000000:role/attacker")
    document = valid_secret_document()
    observed = {}

    def fake_runner(command, **kwargs):
        observed["env"] = kwargs["env"]
        observed["command"] = command
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(document),
            stderr="",
        )

    retrieve_production_secrets(SECRET_ID, AWS_REGION, fake_runner)

    assert observed["env"]["AWS_CONFIG_FILE"] == "/dev/null"
    assert observed["env"]["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null"
    assert "AWS_PROFILE" not in observed["env"]
    assert "AWS_DEFAULT_PROFILE" not in observed["env"]
    assert "AWS_ROLE_ARN" not in observed["env"]
    assert str(config) not in observed["command"]
    assert str(credentials) not in observed["command"]


def test_denied_iam_access_is_redacted(capsys):
    leaked_value = "sensitive-access-key-content"

    def denied_runner(command, **kwargs):
        return SimpleNamespace(
            returncode=255,
            stdout="",
            stderr=f"AccessDenied while handling {leaked_value}",
        )

    with pytest.raises(SecretManagerError) as error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, denied_runner)

    assert leaked_value not in str(error.value)
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""


def test_secret_retrieval_rejects_missing_secret_string():
    def missing_runner(command, **kwargs):
        return SimpleNamespace(returncode=0, stdout='{"VersionId":"x"}', stderr="")

    with pytest.raises(SecretManagerError, match="invalid or mismatched version"):
        retrieve_production_secrets(SECRET_ID, AWS_REGION, missing_runner)


def test_malformed_secret_response_does_not_echo_secret_content():
    sensitive_content = "private-material-that-must-not-be-echoed"

    def malformed_runner(command, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=f"not-json:{sensitive_content}",
            stderr="",
        )

    with pytest.raises(SecretManagerError) as error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, malformed_runner)

    assert sensitive_content not in str(error.value)


def test_secret_json_and_validation_tracebacks_do_not_echo_sentinels():
    sentinel = "UNIQUE_SECRET_SENTINEL_VALUE"

    def malformed_runner(command, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "VersionId": VERSION_ID,
                    "SecretString": f'{{"POSTGRES_PASSWORD":"{sentinel}"',
                }
            ),
            stderr="",
        )

    with pytest.raises(SecretManagerError) as error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, malformed_runner)

    assert sentinel not in str(error.value)
    assert sentinel not in "".join(traceback.format_exception(error.value))


def test_sensitive_aws_cli_errors_and_timeouts_are_redacted(capsys):
    sentinel = "UNIQUE_AWS_ERROR_SENTINEL"

    def error_runner(command, **kwargs):
        return SimpleNamespace(returncode=255, stdout=sentinel, stderr=sentinel)

    with pytest.raises(SecretManagerError) as error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, error_runner)
    assert sentinel not in str(error.value)

    def timeout_runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=sentinel, stderr=sentinel)

    with pytest.raises(SecretManagerError) as timeout_error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, timeout_runner)
    assert sentinel not in str(timeout_error.value)
    assert sentinel not in "".join(traceback.format_exception(timeout_error.value))
    output = capsys.readouterr()
    assert sentinel not in output.out
    assert sentinel not in output.err

    def raised_runner(command, **kwargs):
        raise subprocess.CalledProcessError(
            255,
            command,
            output=sentinel,
            stderr=sentinel,
        )

    with pytest.raises(SecretManagerError) as raised_error:
        retrieve_production_secrets(SECRET_ID, AWS_REGION, raised_runner)
    assert sentinel not in str(raised_error.value)
    assert sentinel not in "".join(traceback.format_exception(raised_error.value))


def test_requested_secret_version_must_match_response():
    requested_version = "b" * 32

    def mismatch_runner(command, **kwargs):
        assert "--version-id" in command
        assert requested_version in command
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), VERSION_ID),
            stderr="",
        )

    with pytest.raises(SecretManagerError, match="mismatched version"):
        retrieve_production_secrets(
            SECRET_ID,
            AWS_REGION,
            mismatch_runner,
            version_id=requested_version,
        )


def test_production_environment_rejects_inline_secret_material(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"RELAYX_SECRETS_MANAGER_SECRET_ID={SECRET_ID}\n"
        f"POSTGRES_PASSWORD={PASSWORD}\n",
        encoding="utf-8",
    )

    with pytest.raises(SecretManagerError, match="Remove application and AWS credentials"):
        read_secret_identifier(env_file)


def test_production_environment_example_contains_no_application_secret_values():
    example = Path("aws/.env.production.example").read_text(encoding="utf-8")

    assert "RELAYX_SECRETS_MANAGER_SECRET_ID=relayx/production" in example
    assert all(field not in example for field in SECRET_FIELDS)


def test_github_deployment_workflow_does_not_access_application_secrets():
    workflow = Path(".github/workflows/deploy.yml").read_text(encoding="utf-8")

    assert "secretsmanager" not in workflow.lower()
    assert all(field not in workflow for field in SECRET_FIELDS)
    assert "secrets.EC2_SSH_KEY" in workflow


def test_failed_secret_retrieval_aborts_before_compose_or_rollback(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    compose_calls = []
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }

    def denied_runner(command, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="AccessDenied")

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=denied_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert set(images) == set(APPLICATION_SERVICES)
    assert not (tmp_path / ".relayx-deployment.json").exists()
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()
    assert not (tmp_path / ".relayx-deployment.lock").exists()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"RELAYX_API_KEYS": {"tenant-a": ["not-a-key"]}}),
        lambda value: value.update({"RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64": "malformed-key"}),
    ],
)
def test_malformed_secret_fields_abort_before_any_compose_call(tmp_path, mutate):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    document = valid_secret_document()
    mutate(document)
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    compose_calls = []

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=lambda *args, **kwargs: SimpleNamespace(
                returncode=0,
                stdout=aws_response(document),
                stderr="",
            ),
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()


@pytest.mark.parametrize("rotation", ["postgres", "ed25519"])
def test_unsupported_rotation_aborts_before_compose_and_preserves_manifest(tmp_path, rotation):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    previous_id = "p" * 32
    current_id = "c" * 32
    previous = valid_secret_document()
    current = dict(previous)
    if rotation == "postgres":
        current["POSTGRES_PASSWORD"] = "new-production-db-password-at-least-32-characters"
    else:
        key = Ed25519PrivateKey.generate()
        current["RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"] = base64.b64encode(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode()
        current["RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"] = base64.b64encode(
            key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ).decode()
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    original_manifest = json.dumps(
        {
            "version": 2,
            "images": images,
            "secret_version_id": previous_id,
            "rollback_secret_version_id": None,
            "rollout_id": "d" * 32,
        }
    )
    manifest_path.write_text(original_manifest, encoding="utf-8")
    compose_calls = []

    def versioned_runner(command, **kwargs):
        requested = command[command.index("--version-id") + 1] if "--version-id" in command else None
        if requested == previous_id:
            return SimpleNamespace(
                returncode=0,
                stdout=aws_response(previous, previous_id),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(current, current_id),
            stderr="",
        )

    expected_error = (
        "POSTGRES_PASSWORD rotation is unsupported"
        if rotation == "postgres"
        else "dual-key application support"
    )
    with pytest.raises(DeploymentError, match=expected_error):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=versioned_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()
    assert not (tmp_path / ".relayx-deployment.lock").exists()


def test_unavailable_previous_secret_version_aborts_before_compose(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    previous_id = "p" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": images,
                "secret_version_id": previous_id,
                "rollback_secret_version_id": None,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    original_manifest = manifest_path.read_text(encoding="utf-8")
    compose_calls = []

    def unavailable_runner(command, **kwargs):
        if "--version-id" in command:
            return SimpleNamespace(returncode=255, stdout="", stderr="ResourceNotFound")
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), VERSION_ID),
            stderr="",
        )

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=unavailable_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()


def test_unavailable_retained_rollback_version_aborts_before_compose(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    previous_id = "p" * 32
    rollback_id = "r" * 32
    current_id = "c" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    original_manifest = json.dumps(
        {
            "version": 2,
            "images": images,
            "secret_version_id": previous_id,
            "rollback_secret_version_id": rollback_id,
            "rollout_id": "d" * 32,
        }
    )
    manifest_path.write_text(original_manifest, encoding="utf-8")
    compose_calls = []
    document = valid_secret_document()

    def versioned_runner(command, **kwargs):
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else current_id
        )
        if requested == rollback_id:
            return SimpleNamespace(returncode=255, stdout="", stderr="ResourceNotFound")
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(document, requested),
            stderr="",
        )

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=versioned_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert manifest_path.read_text(encoding="utf-8") == original_manifest


def test_unavailable_pending_new_secret_version_aborts_before_compose(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    previous_id = "p" * 32
    abandoned_id = "b" * 32
    current_id = "c" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": images,
                "secret_version_id": previous_id,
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
                "previous_images": images,
                "observed_images": images,
                "new_images": images,
                "previous_secret_version_id": previous_id,
                "previous_rollback_secret_version_id": None,
                "previous_rollout_id": "d" * 32,
                "new_secret_version_id": abandoned_id,
                "rollout_id": "e" * 32,
            }
        ),
        encoding="utf-8",
    )
    original_pending = pending_path.read_text(encoding="utf-8")
    compose_calls = []

    def unavailable_runner(command, **_kwargs):
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else current_id
        )
        if requested == abandoned_id:
            return SimpleNamespace(returncode=255, stdout="", stderr="ResourceNotFound")
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), requested),
            stderr="",
        )

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=unavailable_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert pending_path.read_text(encoding="utf-8") == original_pending
    assert manifest_path.exists()


def test_unavailable_active_version_does_not_rewrite_interrupted_recovery_state(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    active_id = "a" * 32
    current_id = "c" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "images": images,
                "secret_version_id": active_id,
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
                "previous_images": images,
                "observed_images": images,
                "new_images": images,
                "previous_secret_version_id": active_id,
                "previous_rollback_secret_version_id": None,
                "previous_rollout_id": "d" * 32,
                "new_secret_version_id": active_id,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    original_pending = pending_path.read_text(encoding="utf-8")
    compose_calls = []

    def unavailable_runner(command, **_kwargs):
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else current_id
        )
        if requested == active_id:
            return SimpleNamespace(returncode=255, stdout="", stderr="ResourceNotFound")
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), requested),
            stderr="",
        )

    with pytest.raises(SecretManagerError):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=unavailable_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert pending_path.read_text(encoding="utf-8") == original_pending


def test_unversioned_stopped_deployment_is_not_adopted_as_rollback_target(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    manifest_path = tmp_path / ".relayx-deployment.json"
    manifest_path.write_text(
        json.dumps({"version": 1, "images": images}),
        encoding="utf-8",
    )
    compose_calls = []

    def empty_compose(command, **kwargs):
        compose_calls.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with pytest.raises(DeploymentError, match="no running containers to verify"):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=lambda *args, **kwargs: SimpleNamespace(
                returncode=0,
                stdout=aws_response(valid_secret_document()),
                stderr="",
            ),
            compose_runner=empty_compose,
        )

    assert all("pull" not in command and "up" not in command for command in compose_calls)
    assert not (tmp_path / ".relayx-deployment.pending.json").exists()


def test_previous_version_response_mismatch_aborts_before_compose(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    previous_id = "p" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    (tmp_path / ".relayx-deployment.json").write_text(
        json.dumps(
            {
                "version": 2,
                "images": images,
                "secret_version_id": previous_id,
                "rollback_secret_version_id": None,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    compose_calls = []

    def mismatched_runner(command, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), VERSION_ID),
            stderr="",
        )

    with pytest.raises(SecretManagerError, match="mismatched version"):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=mismatched_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []


def test_recovery_secret_version_must_match_last_verified_manifest(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    manifest_version = "m" * 32
    pending_version = "p" * 32
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }
    (tmp_path / ".relayx-deployment.json").write_text(
        json.dumps(
            {
                "version": 2,
                "images": images,
                "secret_version_id": manifest_version,
                "rollback_secret_version_id": None,
                "rollout_id": "d" * 32,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".relayx-deployment.pending.json").write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "applying",
                "previous_images": images,
                "observed_images": images,
                "new_images": images,
                "previous_secret_version_id": pending_version,
                "previous_rollback_secret_version_id": None,
                "previous_rollout_id": "d" * 32,
                "new_secret_version_id": VERSION_ID,
                "rollout_id": "e" * 32,
            }
        ),
        encoding="utf-8",
    )
    compose_calls = []
    aws_calls = []

    def fake_runner(command, **kwargs):
        aws_calls.append(command)
        requested = (
            command[command.index("--version-id") + 1]
            if "--version-id" in command
            else VERSION_ID
        )
        return SimpleNamespace(
            returncode=0,
            stdout=aws_response(valid_secret_document(), requested),
            stderr="",
        )

    with pytest.raises(DeploymentError, match="does not match the verified manifest"):
        run_deployment(
            env_file,
            images,
            health_timeout=1,
            aws_region=AWS_REGION,
            secrets_runner=fake_runner,
            compose_runner=lambda *args, **kwargs: compose_calls.append(args),
        )

    assert compose_calls == []
    assert len(aws_calls) == 1


def test_concurrent_deployment_lock_refuses_second_writer(tmp_path):
    env_file = tmp_path / ".env"
    write_production_env_file(env_file)
    compose_calls = []
    aws_calls = []
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            f"{repository}@sha256:{'a' * 64}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }

    with deployment_lock(env_file):
        with pytest.raises(DeploymentError, match="Another deployment is running"):
            run_deployment(
                env_file,
                images,
                health_timeout=1,
                aws_region=AWS_REGION,
                secrets_runner=lambda *args, **kwargs: aws_calls.append(args),
                compose_runner=lambda *args, **kwargs: compose_calls.append(args),
            )

    assert aws_calls == []
    assert compose_calls == []
