"""The isolated HTTP child and its two nonce-bearing callers agree on UUID syntax."""

from dlr.worker import claim_http_child_v4 as child
from dlr.worker import claim_http_v4 as transport


def test_cleanup_and_upload_accept_only_canonical_nonzero_uuid_text():
    canonical = "ceffa101-900f-4ce7-b71f-ac9238934cd2"
    for value, expected in (
        (canonical, True),
        (canonical.upper(), False),
        (canonical.replace("-", ""), False),
        ("00000000-0000-0000-0000-000000000000", False),
        ("invalid", False),
        (None, False),
    ):
        assert child._canonical_uuid(value) is expected
        upload = transport._Upload(fd=3, size_bytes=1, observation_nonce=value)
        cleanup = transport._Cleanup(
            cleanup_token="test", verification_key=bytes(32), intent_id=value
        )
        assert transport._valid_upload_identity(upload) is expected
        assert transport._valid_cleanup_identity(cleanup, None) is expected
