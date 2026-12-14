import base64
import binascii
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import Header, HTTPException, Request, status
from jwt.exceptions import InvalidTokenError

TENANT_CONTEXT_AUDIENCE = "relayx-internal"
TENANT_CONTEXT_ISSUER = "relayx-api-gateway"
TENANT_CONTEXT_TTL_SECONDS = 3600
MIN_SERVICE_KEY_BYTES = 32
DELIVERY_RECOVERY_SUBJECT = "relayx-delivery-recovery"
DELIVERY_RECOVERY_SCOPE = "deliveries:enumerate-recovery-tenants"


@dataclass(frozen=True)
class InternalContext:
    caller: str
    tenant_id: str
    token: str


@dataclass(frozen=True)
class InternalRecoveryContext:
    caller: str
    token: str


def parse_api_keys() -> dict[str, str]:
    raw = os.getenv("RELAYX_API_KEYS", "").strip()
    if not raw:
        raise RuntimeError("RELAYX_API_KEYS must be configured")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("RELAYX_API_KEYS must be valid JSON") from error
    if not isinstance(value, dict) or not value:
        raise RuntimeError("RELAYX_API_KEYS must contain at least one tenant")

    api_keys: dict[str, str] = {}
    for tenant_id, api_key in value.items():
        tenant = str(tenant_id).strip()
        key = str(api_key).strip() if api_key is not None else ""
        if not valid_tenant_id(tenant):
            raise RuntimeError("RELAYX_API_KEYS contains an invalid tenant ID")
        if not key or len(key) < 16:
            raise RuntimeError("RelayX API keys must contain at least 16 characters")
        api_keys[key] = tenant
    return api_keys


def valid_tenant_id(tenant_id: str) -> bool:
    return bool(
        tenant_id
        and len(tenant_id) <= 128
        and tenant_id != "legacy"
        and not tenant_id.startswith("__relayx_")
    )


def require_api_key(request: Request) -> str:
    supplied = request.headers.get("X-API-Key")
    if not supplied:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key is required")
    tenant_id = next(
        (
            tenant
            for api_key, tenant in parse_api_keys().items()
            if hmac.compare_digest(supplied, api_key)
        ),
        None,
    )
    if tenant_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    return tenant_id


def service_key_environment_name(first_service: str, second_service: str) -> str:
    first, second = sorted((first_service.upper(), second_service.upper()))
    return f"RELAYX_KEY_{first}_{second}"


def _encoded_key(environment_name: str) -> bytes:
    raw = os.getenv(environment_name, "").strip()
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as error:
        raise RuntimeError(f"{environment_name} must be valid base64-encoded PEM") from error
    if not key:
        raise RuntimeError(f"{environment_name} must be configured")
    return key


def validate_tenant_context_key(role: str) -> None:
    environment_name = (
        "RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"
        if role == "private"
        else "RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"
    )
    try:
        pem = _encoded_key(environment_name)
        key = (
            serialization.load_pem_private_key(pem, password=None)
            if role == "private"
            else serialization.load_pem_public_key(pem)
        )
    except (ValueError, TypeError, RuntimeError) as error:
        raise RuntimeError(f"{environment_name} is not a valid Ed25519 PEM key") from error
    expected_type = Ed25519PrivateKey if role == "private" else Ed25519PublicKey
    if not isinstance(key, expected_type):
        raise RuntimeError(f"{environment_name} must contain an Ed25519 key")


def validate_service_config(service: str, peers: set[str], signing_key_role: str) -> None:
    for peer in peers:
        environment_name = service_key_environment_name(service, peer)
        key = os.getenv(environment_name, "")
        if len(key.encode("utf-8")) < MIN_SERVICE_KEY_BYTES:
            raise RuntimeError(f"{environment_name} must contain at least 32 bytes")
    validate_tenant_context_key(signing_key_role)


def create_tenant_context_token(tenant_id: str) -> str:
    if not valid_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail="Invalid tenant ID")
    private_key = _encoded_key("RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64")
    issued_at = int(time.time())
    return jwt.encode(
        {
            "iss": TENANT_CONTEXT_ISSUER,
            "aud": TENANT_CONTEXT_AUDIENCE,
            "sub": tenant_id,
            "iat": issued_at,
            "exp": issued_at + TENANT_CONTEXT_TTL_SECONDS,
            "jti": str(uuid.uuid4()),
        },
        private_key,
        algorithm="EdDSA",
    )


def create_delivery_recovery_token() -> str:
    private_key = _encoded_key("RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64")
    issued_at = int(time.time())
    return jwt.encode(
        {
            "iss": TENANT_CONTEXT_ISSUER,
            "aud": TENANT_CONTEXT_AUDIENCE,
            "sub": DELIVERY_RECOVERY_SUBJECT,
            "scope": DELIVERY_RECOVERY_SCOPE,
            "iat": issued_at,
            "exp": issued_at + TENANT_CONTEXT_TTL_SECONDS,
            "jti": str(uuid.uuid4()),
        },
        private_key,
        algorithm="EdDSA",
    )


def decode_tenant_context(token: str) -> str:
    public_key = _encoded_key("RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            public_key,
            algorithms=["EdDSA"],
            audience=TENANT_CONTEXT_AUDIENCE,
            issuer=TENANT_CONTEXT_ISSUER,
            options={"require": ["iss", "aud", "sub", "iat", "exp", "jti"]},
        )
    except (InvalidTokenError, ValueError, TypeError, RuntimeError) as error:
        raise HTTPException(status_code=401, detail="Invalid tenant context") from error
    tenant_id = claims.get("sub")
    if not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id):
        raise HTTPException(status_code=401, detail="Invalid tenant context")
    return tenant_id


def validate_delivery_recovery_token(token: str) -> None:
    public_key = _encoded_key("RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            public_key,
            algorithms=["EdDSA"],
            audience=TENANT_CONTEXT_AUDIENCE,
            issuer=TENANT_CONTEXT_ISSUER,
            options={"require": ["iss", "aud", "sub", "scope", "iat", "exp", "jti"]},
        )
    except (InvalidTokenError, ValueError, TypeError, RuntimeError) as error:
        raise HTTPException(status_code=401, detail="Invalid recovery context") from error
    if (
        claims.get("sub") != DELIVERY_RECOVERY_SUBJECT
        or claims.get("scope") != DELIVERY_RECOVERY_SCOPE
    ):
        raise HTTPException(status_code=401, detail="Invalid recovery context")


def create_internal_headers(
    caller: str,
    service: str,
    tenant_id: str,
    tenant_context_token: str | None = None,
) -> dict[str, str]:
    environment_name = service_key_environment_name(caller, service)
    service_key = os.getenv(environment_name, "").strip()
    if len(service_key.encode("utf-8")) < MIN_SERVICE_KEY_BYTES:
        raise HTTPException(status_code=503, detail="Service authentication is not configured")
    return {
        "X-RelayX-Service-Key": service_key,
        "X-RelayX-Tenant-Context": tenant_context_token or create_tenant_context_token(tenant_id),
    }


def create_delivery_recovery_headers() -> dict[str, str]:
    environment_name = service_key_environment_name("gateway", "delivery")
    service_key = os.getenv(environment_name, "").strip()
    if len(service_key.encode("utf-8")) < MIN_SERVICE_KEY_BYTES:
        raise HTTPException(status_code=503, detail="Service authentication is not configured")
    return {
        "X-RelayX-Service-Key": service_key,
        "X-RelayX-Tenant-Context": create_delivery_recovery_token(),
    }


def internal_service_dependency(
    service: str,
    allowed_callers: set[str],
) -> Callable[..., InternalContext]:
    def dependency(
        x_relayx_service_key: str | None = Header(default=None, alias="X-RelayX-Service-Key"),
        x_relayx_tenant_context: str | None = Header(default=None, alias="X-RelayX-Tenant-Context"),
    ) -> InternalContext:
        if not x_relayx_service_key:
            raise HTTPException(status_code=401, detail="Invalid internal service credentials")
        caller = None
        for allowed_caller in allowed_callers:
            expected = os.getenv(service_key_environment_name(allowed_caller, service), "").strip()
            if expected and hmac.compare_digest(x_relayx_service_key, expected):
                caller = allowed_caller
                break
        if caller is None:
            raise HTTPException(status_code=401, detail="Invalid internal service credentials")
        if not x_relayx_tenant_context:
            raise HTTPException(status_code=401, detail="Tenant context is required")
        tenant_id = decode_tenant_context(x_relayx_tenant_context)
        return InternalContext(caller=caller, tenant_id=tenant_id, token=x_relayx_tenant_context)

    return dependency


def internal_delivery_recovery_dependency() -> Callable[..., InternalRecoveryContext]:
    def dependency(
        x_relayx_service_key: str | None = Header(default=None, alias="X-RelayX-Service-Key"),
        x_relayx_tenant_context: str | None = Header(default=None, alias="X-RelayX-Tenant-Context"),
    ) -> InternalRecoveryContext:
        expected = os.getenv(service_key_environment_name("gateway", "delivery"), "").strip()
        if (
            not x_relayx_service_key
            or not expected
            or not hmac.compare_digest(x_relayx_service_key, expected)
        ):
            raise HTTPException(status_code=401, detail="Invalid internal service credentials")
        if not x_relayx_tenant_context:
            raise HTTPException(status_code=401, detail="Recovery context is required")
        validate_delivery_recovery_token(x_relayx_tenant_context)
        return InternalRecoveryContext(caller="gateway", token=x_relayx_tenant_context)

    return dependency
