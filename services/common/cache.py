import hashlib


def event_cache_key(tenant_id: str, event_id: str) -> str:
    tenant_fingerprint = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()
    return f"relayx:v2:event:{tenant_fingerprint}:{event_id}"
