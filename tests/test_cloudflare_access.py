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


class Clock:
    def __init__(self):
        self.at = 1000.0

    def __call__(self):
        return self.at


@pytest.fixture
def outage(access):
    """The verifier on a clock the test moves, whose fetch answers or raises `answer[0]`."""
    verifier, mint, key, calls = access
    clock = verifier.now = Clock()
    answer = [{"keys": [_jwk(key)]}]

    def fetch():
        calls.append(clock.at)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    verifier.fetch = fetch
    return verifier, lambda **claims: mint(email="a@example.com", **claims), clock, answer, calls


def _with_kid(token_key, kid):
    claims = {
        "aud": "aud",
        "iss": "https://team.cloudflareaccess.com",
        "exp": time.time() + 300,
        "iat": time.time(),
        "email": "a@example.com",
    }
    return jwt.encode(claims, token_key, algorithm="RS256", headers={"kid": kid})


def test_cached_keys_outlive_a_failed_refresh_by_one_hour_at_most(outage):
    verifier, mint, clock, answer, _ = outage
    verifier.verify(mint())
    answer[0] = OSError("down")
    for age in (3600, 5400, 7199):
        clock.at = 1000 + age
        assert verifier.verify(mint())["email"] == "a@example.com"
    for age in (7200, 7201, 7300, 90000):
        clock.at = 1000 + age
        with pytest.raises(AccessError, match="could not fetch signing keys"):
            verifier.verify(mint())


def test_the_grace_period_ends_even_while_a_fetch_is_failing_slowly(outage):
    verifier, mint, clock, _, _ = outage
    verifier.verify(mint())
    clock.at = 1000 + 7198

    def slow():
        clock.at += 5
        raise TimeoutError

    verifier.fetch = slow
    with pytest.raises(AccessError, match="could not fetch signing keys"):
        verifier.verify(mint())


def test_expired_keys_are_fetched_again_when_the_fetch_works(outage):
    verifier, mint, clock, answer, calls = outage
    verifier.verify(mint())
    answer[0] = {"keys": []}  # the key was withdrawn
    clock.at += 3600
    with pytest.raises(AccessError, match="unknown signing key"):
        verifier.verify(mint())
    assert 4600 in calls


def test_a_recovered_fetch_starts_a_new_hour(outage):
    verifier, mint, clock, answer, calls = outage
    verifier.verify(mint())
    good, answer[0] = answer[0], OSError("down")
    clock.at = 1000 + 3600
    verifier.verify(mint())
    answer[0] = good
    clock.at += 60
    verifier.verify(mint())
    clock.at += 3599
    verifier.verify(mint())
    assert calls == [1000, 4600, 4660]


def test_failed_refreshes_are_held_off(outage):
    verifier, mint, clock, answer, calls = outage
    verifier.verify(mint())
    answer[0] = OSError("down")
    for age in (3600, 3601, 3659, 3660, 3661):
        clock.at = 1000 + age
        verifier.verify(mint())
    assert calls == [1000, 4600, 4660]


def test_failed_fetches_for_an_unknown_kid_are_held_off(outage, access):
    verifier, mint, clock, answer, calls = outage
    verifier.verify(mint())
    answer[0] = OSError("down")
    for age in (10, 11, 69, 70):
        clock.at = 1000 + age
        with pytest.raises(AccessError):
            verifier.verify(_with_kid(access[2], "new"))
        verifier.verify(mint())
    assert calls == [1000, 1010, 1070]


def test_without_cached_keys_a_failed_fetch_refuses_and_is_held_off(outage):
    verifier, mint, clock, answer, calls = outage
    good, answer[0] = answer[0], OSError("down")
    for at in (1000, 1001, 1059):
        clock.at = at
        with pytest.raises(AccessError, match="could not fetch signing keys"):
            verifier.verify(mint())
    assert calls == [1000]
    answer[0] = good
    clock.at = 1060
    assert verifier.verify(mint())["email"] == "a@example.com"


def test_an_answer_without_a_usable_key_set_gets_no_grace(outage):
    verifier, mint, clock, answer, _ = outage
    verifier.verify(mint())
    answer[0] = {"error": "no such team"}
    clock.at = 1000 + 3600
    for _ in range(2):
        with pytest.raises(AccessError, match="could not fetch signing keys"):
            verifier.verify(mint())
    answer[0] = OSError("down")
    clock.at += 60
    with pytest.raises(AccessError, match="could not fetch signing keys"):
        verifier.verify(mint())


def test_token_checks_stay_strict_during_the_grace_period(outage, access):
    verifier, mint, clock, answer, _ = outage
    verifier.verify(mint())
    answer[0] = OSError("down")
    clock.at = 1000 + 3600
    verifier.verify(mint())
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    refused = [
        mint(aud="wrong"),
        mint(iss="https://other"),
        mint(exp=1),
        access[1](email="no@example.com"),
        _with_kid(other, "one"),
        _with_kid(access[2], "new"),
    ]
    for token in refused:
        with pytest.raises(AccessError):
            verifier.verify(token)
