from services.common.redaction import redact_destination_url


def test_destination_redaction_removes_userinfo_and_sensitive_query_values():
    result = redact_destination_url(
        "https://alice:private-password@hooks.example/path"
        "?token=private-token&region=west&X-Amz-Signature=private-signature"
    )

    assert result == (
        "https://hooks.example/path?token=%5BREDACTED%5D&region=west"
        "&X-Amz-Signature=%5BREDACTED%5D"
    )
    assert "alice" not in result
    assert "private-password" not in result


def test_malformed_destination_url_is_not_returned():
    assert redact_destination_url("https://example.com:invalid/hook") == "[redacted URL]"
