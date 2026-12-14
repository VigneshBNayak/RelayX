import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_SENSITIVE_QUERY_KEY = re.compile(
    r"(?:^|[_-])(api[_-]?key|key|token|secret|password|passwd|authorization|auth|"
    r"credential|signature|sig|client[_-]?secret|access[_-]?token|refresh[_-]?token|code)(?:$|[_-])",
    re.IGNORECASE,
)


def redact_destination_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if not hostname:
            return "[redacted URL]"
        if ":" in hostname:
            hostname = f"[{hostname}]"
        netloc = hostname
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
        query = urlencode(
            [
                (key, "[REDACTED]" if _SENSITIVE_QUERY_KEY.search(key.replace(".", "_")) else value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            ],
            doseq=True,
        )
        return urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))
    except ValueError:
        return "[redacted URL]"
