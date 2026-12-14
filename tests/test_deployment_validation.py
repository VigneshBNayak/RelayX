import pytest

from aws.deployment_validation import (
    SERVICE_REPOSITORIES,
    validate_deployment,
    validate_image_reference,
    validate_production_env_file,
    validate_production_password,
)

VALID_PASSWORD = "this-is-a-valid-production-password-123456"
VALID_DIGEST = "a" * 64


@pytest.mark.parametrize(
    "password",
    [
        None,
        "",
        "   ",
        "relayx-local-only",
        "REPLACE_WITH_A_LONG_RANDOM_PASSWORD",
        "your-production-password-placeholder-123456789",
    ],
)
def test_invalid_production_passwords_are_rejected_without_echoing(password):
    with pytest.raises(ValueError) as error:
        validate_production_password(password)

    assert "POSTGRES_PASSWORD" in str(error.value)
    if password:
        assert password not in str(error.value)


def test_valid_production_password_is_accepted():
    validate_production_password(VALID_PASSWORD)


@pytest.mark.parametrize(
    "contents",
    [
        "RELAYX_REQUIRE_HTTPS=true\n",
        "POSTGRES_PASSWORD=\n",
        "POSTGRES_PASSWORD=relayx-local-only\n",
    ],
)
def test_production_environment_rejects_missing_empty_and_placeholder_password(tmp_path, contents):
    env_file = tmp_path / ".env"
    env_file.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        validate_production_env_file(env_file)


def test_production_environment_accepts_valid_password(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"POSTGRES_PASSWORD={VALID_PASSWORD}\n", encoding="utf-8")

    validate_production_env_file(env_file)


@pytest.mark.parametrize(
    "reference",
    [
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/relayx-api-gateway:latest",
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/relayx-api-gateway:abc123",
        "relayx-api-gateway@sha256:invalid",
    ],
)
def test_mutable_or_invalid_image_references_are_rejected(reference):
    with pytest.raises(ValueError, match="sha256 digest"):
        validate_image_reference("api-gateway", reference)


def test_valid_digest_image_reference_is_accepted():
    reference = (
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/"
        f"{SERVICE_REPOSITORIES['api-gateway']}@sha256:{VALID_DIGEST}"
    )

    validate_image_reference("api-gateway", reference)


def test_deployment_requires_digest_references_for_all_services(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"POSTGRES_PASSWORD={VALID_PASSWORD}\n", encoding="utf-8")
    images = {
        service: (
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/{repository}"
            f"@sha256:{VALID_DIGEST}"
        )
        for service, repository in SERVICE_REPOSITORIES.items()
    }

    validate_deployment(env_file, images)

    images["delivery-service"] = (
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/"
        "relayx-delivery-service:latest"
    )
    with pytest.raises(ValueError, match="sha256 digest"):
        validate_deployment(env_file, images)
