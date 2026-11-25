import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from job_pipeline.auth.cloudflare_access import AccessError, Settings, Verifier, settings


def _jwk(key, kid="one"):
    value = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    value.update(kid=kid, use="sig", alg="RS256")
    return value


@pytest.fixture
def access():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    config = Settings(
        "https://team.cloudflareaccess.com",
        "aud",
        frozenset({"a@example.com"}),
        frozenset({"robot"}),
        None,
    )
    calls = []
    verifier = Verifier(config, fetch=lambda: calls.append(1) or {"keys": [_jwk(key)]})

    def mint(**claims):
        value = {
            "aud": "aud",
            "iss": config.team_domain,
            "exp": time.time() + 300,
            "iat": time.time(),
            "sub": "subject",
        } | claims
        return jwt.encode(value, key, algorithm="RS256", headers={"kid": "one"})

    return verifier, mint, key, calls


def test_allowed_email_and_case_insensitive_match(access):
    verifier, mint, _, _ = access
    assert verifier.verify(mint(email="A@EXAMPLE.COM"))["email"] == "A@EXAMPLE.COM"


@pytest.mark.parametrize("claim,value", [("aud", "wrong"), ("iss", "https://other"), ("exp", 1)])
def test_bad_claims_are_rejected(access, claim, value):
    verifier, mint, _, _ = access
    with pytest.raises(AccessError):
        verifier.verify(mint(email="a@example.com", **{claim: value}))


def test_wrong_key_none_hs_and_unlisted_email_are_rejected(access):
    verifier, mint, _, _ = access
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad_key = jwt.encode(
        {
            "aud": "aud",
            "iss": "https://team.cloudflareaccess.com",
            "exp": time.time() + 300,
            "iat": time.time(),
        },
        other,
        algorithm="RS256",
        headers={"kid": "one"},
    )
    none = jwt.encode({"aud": "aud"}, key=None, algorithm="none")
    hs = jwt.encode({"aud": "aud"}, "secret", algorithm="HS256", headers={"kid": "one"})
    for token in (bad_key, none, hs, mint(email="no@example.com")):
        with pytest.raises(AccessError):
            verifier.verify(token)


def test_service_token_and_unknown_kid_refetch(access):
    verifier, mint, key, calls = access
    assert verifier.verify(mint(common_name="robot"))["common_name"] == "robot"
    token = jwt.encode(
        {
            "aud": "aud",
            "iss": "https://team.cloudflareaccess.com",
            "exp": time.time() + 300,
            "iat": time.time(),
        },
        key,
        algorithm="RS256",
        headers={"kid": "new"},
    )
    with pytest.raises(AccessError):
        verifier.verify(token)
    assert len(calls) == 2


def test_development_bypass_is_explicit(monkeypatch):
    for name in (
        "APP_ENV",
        "DEV_AUTH_EMAIL",
        "CF_ACCESS_TEAM_DOMAIN",
        "CF_ACCESS_AUD",
        "ALLOWED_EMAILS",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError):
        settings()
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_AUTH_EMAIL", "dev@example.com")
    assert Verifier(settings()).verify("")["email"] == "dev@example.com"
