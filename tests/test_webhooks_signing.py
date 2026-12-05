"""Webhook signatures (Standard Webhooks) and sealed secrets. No database."""

from __future__ import annotations

import base64
import uuid

import pytest

from specivo_speech.core.secrets import SecretBox, SecretUnavailable, secret_box
from specivo_speech.webhooks import signing

KEY = "a-secret-key-of-the-deployment-long-enough-0001"
OTHER_KEY = "another-secret-key-of-the-deployment-long-0002"


def test_the_reference_vector_of_the_specification():
    """The published Standard Webhooks / Svix test vector: our signature is the one
    every verification library expects."""
    secret = base64.b64decode("MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    sig = signing.signature(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
    assert sig == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_a_secret_is_32_random_bytes_shown_as_whsec():
    secret = signing.new_secret()
    shown = signing.shown(secret)
    assert len(secret) == 32 and shown.startswith("whsec_")
    assert base64.b64decode(shown.removeprefix("whsec_")) == secret
    assert signing.new_secret() != secret


def _signed(secrets: list[bytes], body: bytes = b'{"type":"ping"}', ts: int = 1_800_000_000) -> dict[str, str]:
    return signing.headers(secrets, "0193b300-aaaa-7bbb-8ccc-0123456789ab", ts, body)


def test_headers_verify_with_the_secret():
    secret = signing.new_secret()
    headers = _signed([secret])
    assert set(headers) == {"webhook-id", "webhook-timestamp", "webhook-signature"}
    signing.verify(signing.shown(secret), b'{"type":"ping"}', headers, now=1_800_000_010)


def test_a_changed_body_or_another_secret_fails():
    secret = signing.new_secret()
    headers = _signed([secret])
    with pytest.raises(signing.InvalidSignature):
        signing.verify(signing.shown(secret), b'{"type":"pong"}', headers, now=1_800_000_000)
    with pytest.raises(signing.InvalidSignature):
        signing.verify(signing.shown(signing.new_secret()), b'{"type":"ping"}', headers, now=1_800_000_000)


@pytest.mark.parametrize("offset", [-301, 301])
def test_a_timestamp_beyond_five_minutes_fails(offset: int):
    secret = signing.new_secret()
    with pytest.raises(signing.InvalidSignature, match="tolerance"):
        signing.verify(signing.shown(secret), b'{"type":"ping"}', _signed([secret]), now=1_800_000_000 + offset)


def test_after_a_rotation_both_secrets_verify():
    new, old = signing.new_secret(), signing.new_secret()
    headers = _signed([new, old])
    assert len(headers["webhook-signature"].split(" ")) == 2
    for secret in (new, old):
        signing.verify(signing.shown(secret), b'{"type":"ping"}', headers, now=1_800_000_000)


def test_missing_headers_fail():
    with pytest.raises(signing.InvalidSignature, match="missing"):
        signing.verify(signing.shown(signing.new_secret()), b"{}", {"webhook-id": "x"}, now=0)


# -- sealed secrets -------------------------------------------------------------------


def test_a_sealed_secret_opens_only_with_its_context():
    box = SecretBox(KEY)
    tenant, endpoint = uuid.uuid4(), uuid.uuid4()
    secret = signing.new_secret()
    sealed = signing.seal(box, secret, tenant, endpoint)
    assert secret.hex() not in sealed and base64.b64encode(secret).decode() not in sealed
    assert sealed.startswith(f"v1.{box.key_id}.")
    assert signing.unseal(box, sealed, tenant, endpoint) == secret
    with pytest.raises(SecretUnavailable):
        signing.unseal(box, sealed, tenant, uuid.uuid4())  # copied to another endpoint's row


def test_two_seals_of_one_secret_differ():
    box = SecretBox(KEY)
    assert box.seal(b"x" * 32, "c") != box.seal(b"x" * 32, "c")


def test_a_rotated_key_still_opens_old_secrets():
    old_box = SecretBox(OTHER_KEY)
    sealed = old_box.seal(b"secret", "ctx")
    rotated = SecretBox(KEY, previous=[OTHER_KEY])
    assert rotated.open(sealed, "ctx") == b"secret"
    assert rotated.seal(b"secret", "ctx").split(".")[1] == SecretBox(KEY).key_id
    with pytest.raises(SecretUnavailable, match="not configured"):
        SecretBox(KEY).open(sealed, "ctx")


@pytest.mark.parametrize("sealed", ["", "v2.abc.def", "v1.x", "v1.{kid}.!!!", "v1.{kid}.AAAA"])
def test_garbage_does_not_open(sealed: str):
    box = SecretBox(KEY)
    with pytest.raises(SecretUnavailable):
        box.open(sealed.replace("{kid}", box.key_id), "ctx")


def test_no_key_no_box():
    assert secret_box(None) is None
    assert secret_box(KEY) is not None
