from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jwt import PyJWKClientConnectionError
from starlette.requests import Request

from esteira.auth import (
    AuthSettings,
    AuthenticationUnavailable,
    InvalidAccessToken,
    get_current_principal,
    verify_access_token,
)


ISSUER = "https://issuer.test"
AUDIENCE = "esteira-test"
JWKS_URL = "https://issuer.test/.well-known/jwks.json"


@pytest.fixture
def rsa_keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, wrong_private


@pytest.fixture
def settings():
    return AuthSettings(issuer=ISSUER, audience=AUDIENCE, jwks_url=JWKS_URL)


def _claims(**overrides):
    claims = {
        "iss": ISSUER,
        "sub": "user-123",
        "aud": AUDIENCE,
        "exp": int(time.time()) + 300,
        "email": "user@nimbus.dev",
        "email_verified": True,
        "roles": ["RH", "auditor"],
    }
    claims.update(overrides)
    return claims


def _token(private_key, claims=None, *, kid="test-key", algorithm="RS256"):
    return jwt.encode(
        claims or _claims(),
        private_key,
        algorithm=algorithm,
        headers={"kid": kid},
    )


class StaticJwks:
    def __init__(self, key):
        self.key = key
        self.lookups = 0

    def get_signing_key_from_jwt(self, _token):
        self.lookups += 1
        return SimpleNamespace(key=self.key)


class RotatingJwks:
    def __init__(self, keys):
        self.keys = keys
        self.lookups = []

    def get_signing_key_from_jwt(self, token):
        kid = jwt.get_unverified_header(token)["kid"]
        self.lookups.append(kid)
        return SimpleNamespace(key=self.keys[kid])


def test_valid_oidc_token_returns_only_trusted_identity_and_roles(settings, rsa_keys):
    private, _ = rsa_keys
    principal = verify_access_token(
        _token(private),
        settings,
        jwks_client=StaticJwks(private.public_key()),
    )

    assert principal.identity == {"issuer": ISSUER, "subject": "user-123"}
    assert principal.verified_email == "user@nimbus.dev"
    assert principal.roles == frozenset({"rh", "auditor"})


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://untrusted.test"},
        {"aud": "another-api"},
        {"exp": int(time.time()) - 60},
        {"nbf": int(time.time()) + 60},
        {"sub": ""},
    ],
)
def test_invalid_standard_claims_are_rejected(settings, rsa_keys, claims):
    private, _ = rsa_keys
    token = _token(private, _claims(**claims))

    with pytest.raises(InvalidAccessToken):
        verify_access_token(token, settings, jwks_client=StaticJwks(private.public_key()))


def test_bad_signature_is_rejected(settings, rsa_keys):
    private, other_private = rsa_keys
    token = _token(other_private)

    with pytest.raises(InvalidAccessToken):
        verify_access_token(token, settings, jwks_client=StaticJwks(private.public_key()))


def test_disallowed_signing_algorithm_is_rejected_before_key_lookup(settings, rsa_keys):
    private, _ = rsa_keys
    token = _token(private, algorithm="RS384")
    jwks = StaticJwks(private.public_key())

    with pytest.raises(InvalidAccessToken):
        verify_access_token(token, settings, jwks_client=jwks)
    assert jwks.lookups == 0


@pytest.mark.parametrize("verified", [False, "true", 1, None])
def test_email_is_not_trusted_unless_verified_claim_is_boolean_true(
    settings, rsa_keys, verified
):
    private, _ = rsa_keys
    token = _token(private, _claims(email_verified=verified))

    principal = verify_access_token(
        token,
        settings,
        jwks_client=StaticJwks(private.public_key()),
    )

    assert principal.email == "user@nimbus.dev"
    assert principal.verified_email is None


def test_jwks_key_rotation_accepts_tokens_signed_by_the_new_key(settings, rsa_keys):
    old_private, new_private = rsa_keys
    jwks = RotatingJwks({"old": old_private.public_key()})
    old_token = _token(old_private, kid="old")
    assert verify_access_token(old_token, settings, jwks_client=jwks).subject == "user-123"

    # A JWKS refresh after rotation exposes the newly published signing key.
    jwks.keys = {"new": new_private.public_key()}
    new_token = _token(new_private, kid="new")
    assert verify_access_token(new_token, settings, jwks_client=jwks).subject == "user-123"
    assert jwks.lookups == ["old", "new"]


def test_jwks_connection_failure_fails_closed_as_unavailable(settings, rsa_keys):
    private, _ = rsa_keys

    class OfflineJwks:
        def get_signing_key_from_jwt(self, _token):
            raise PyJWKClientConnectionError("offline")

    with pytest.raises(AuthenticationUnavailable):
        verify_access_token(_token(private), settings, jwks_client=OfflineJwks())


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "obrigatórios"),
        (
            {
                "OIDC_ISSUER": "http://issuer.test",
                "OIDC_AUDIENCE": AUDIENCE,
                "OIDC_JWKS_URL": JWKS_URL,
            },
            "HTTPS",
        ),
        (
            {
                "OIDC_ISSUER": ISSUER,
                "OIDC_AUDIENCE": AUDIENCE,
                "OIDC_JWKS_URL": "http://remote.test/jwks",
            },
            "HTTPS",
        ),
        (
            {
                "OIDC_ISSUER": ISSUER,
                "OIDC_AUDIENCE": AUDIENCE,
                "OIDC_JWKS_URL": JWKS_URL,
                "OIDC_ALLOWED_ALGORITHMS": "none",
            },
            "não é válido",
        ),
        (
            {
                "OIDC_ISSUER": ISSUER,
                "OIDC_AUDIENCE": AUDIENCE,
                "OIDC_JWKS_URL": JWKS_URL,
                "OIDC_ALLOWED_ALGORITHMS": "HS256",
            },
            "assimétricos",
        ),
    ],
)
def test_oidc_configuration_fails_closed(monkeypatch, env, message):
    for key in (
        "OIDC_ISSUER",
        "OIDC_AUDIENCE",
        "OIDC_JWKS_URL",
        "OIDC_ALLOWED_ALGORITHMS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(AuthenticationUnavailable, match=message):
        AuthSettings.from_env()


def _request_with_authorization(value: str | None) -> Request:
    headers = []
    if value is not None:
        headers.append((b"authorization", value.encode("latin-1")))
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/pedidos/example",
            "raw_path": b"/pedidos/example",
            "query_string": b"",
            "headers": headers,
            "server": ("test", 443),
            "client": ("127.0.0.1", 1234),
        }
    )


def test_http_dependency_requires_bearer_token():
    with pytest.raises(HTTPException) as error:
        asyncio.run(get_current_principal(_request_with_authorization(None)))

    assert error.value.status_code == 401
    assert error.value.headers["WWW-Authenticate"] == "Bearer"


def test_http_dependency_returns_unavailable_when_oidc_config_is_missing(monkeypatch):
    for key in ("OIDC_ISSUER", "OIDC_AUDIENCE", "OIDC_JWKS_URL"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(HTTPException) as error:
        asyncio.run(get_current_principal(_request_with_authorization("Bearer placeholder")))

    assert error.value.status_code == 503
