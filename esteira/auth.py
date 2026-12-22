"""OIDC bearer authentication and role helpers for the access API."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

import jwt
from fastapi import Depends, HTTPException, Request, status
from jwt import PyJWKClient, PyJWKClientConnectionError, PyJWKClientError


class AuthenticationUnavailable(RuntimeError):
    """Authentication cannot be completed because its trusted config is unavailable."""


class InvalidAccessToken(ValueError):
    """The bearer token is invalid or does not identify an eligible user."""


@dataclass(frozen=True)
class AuthSettings:
    issuer: str
    audience: str
    jwks_url: str
    algorithms: tuple[str, ...] = ("RS256",)
    email_claim: str = "email"
    email_verified_claim: str = "email_verified"
    roles_claim: str = "roles"
    rh_roles: frozenset[str] = frozenset({"rh", "admin"})
    auditor_roles: frozenset[str] = frozenset({"auditor", "admin"})
    admin_roles: frozenset[str] = frozenset({"admin"})
    jwks_cache_seconds: int = 300

    @classmethod
    def from_env(cls) -> AuthSettings:
        issuer = os.getenv("OIDC_ISSUER", "").strip()
        audience = os.getenv("OIDC_AUDIENCE", "").strip()
        jwks_url = os.getenv("OIDC_JWKS_URL", "").strip()
        if not issuer or not audience or not jwks_url:
            raise AuthenticationUnavailable(
                "OIDC_ISSUER, OIDC_AUDIENCE e OIDC_JWKS_URL são obrigatórios"
            )

        parsed_issuer = urlparse(issuer)
        parsed_jwks = urlparse(jwks_url)
        if parsed_issuer.scheme != "https" or not parsed_issuer.netloc:
            raise AuthenticationUnavailable("OIDC_ISSUER deve ser uma URL HTTPS válida")
        if parsed_jwks.scheme not in {"https", "http"} or not parsed_jwks.netloc:
            raise AuthenticationUnavailable("OIDC_JWKS_URL deve ser uma URL válida")
        if parsed_jwks.scheme != "https" and parsed_jwks.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise AuthenticationUnavailable("OIDC_JWKS_URL deve usar HTTPS fora do loopback")

        algorithms = tuple(
            item.strip()
            for item in os.getenv("OIDC_ALLOWED_ALGORITHMS", "RS256").split(",")
            if item.strip()
        )
        if not algorithms or any(item.lower() == "none" for item in algorithms):
            raise AuthenticationUnavailable("OIDC_ALLOWED_ALGORITHMS não é válido")
        # The API only supports asymmetric algorithms so a token cannot confuse
        # an RSA public key for an HMAC secret (the HS/RS algorithm confusion).
        if any(not item.startswith(("RS", "PS", "ES")) for item in algorithms):
            raise AuthenticationUnavailable("Somente algoritmos assimétricos são permitidos")

        cache_seconds = _positive_int(os.getenv("OIDC_JWKS_CACHE_SECONDS", "300"), 300)
        return cls(
            issuer=issuer.rstrip("/"),
            audience=audience,
            jwks_url=jwks_url,
            algorithms=algorithms,
            email_claim=os.getenv("OIDC_EMAIL_CLAIM", "email").strip() or "email",
            email_verified_claim=os.getenv("OIDC_EMAIL_VERIFIED_CLAIM", "email_verified").strip()
            or "email_verified",
            roles_claim=os.getenv("OIDC_ROLES_CLAIM", "roles").strip() or "roles",
            rh_roles=_role_set(os.getenv("OIDC_RH_ROLES", "rh,admin")),
            auditor_roles=_role_set(os.getenv("OIDC_AUDITOR_ROLES", "auditor,admin")),
            admin_roles=_role_set(os.getenv("OIDC_ADMIN_ROLES", "admin")),
            jwks_cache_seconds=cache_seconds,
        )


@dataclass(frozen=True)
class Principal:
    issuer: str
    subject: str
    email: str | None
    email_verified: bool
    roles: frozenset[str]

    @property
    def identity(self) -> dict[str, str]:
        """Stable authenticated identity suitable for persistence and audit."""
        return {"issuer": self.issuer, "subject": self.subject}

    @property
    def verified_email(self) -> str | None:
        if not self.email_verified or self.email is None:
            return None
        return self.email.strip().casefold()


def _positive_int(raw: str, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _role_set(raw: str) -> frozenset[str]:
    return frozenset(item.strip().casefold() for item in raw.split(",") if item.strip())


def _claim(claims: dict[str, Any], path: str) -> Any:
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _extract_roles(value: Any) -> frozenset[str]:
    if isinstance(value, str):
        candidates = value.split()
    elif isinstance(value, list):
        candidates = value
    else:
        candidates = []
    return frozenset(item.strip().casefold() for item in candidates if isinstance(item, str) and item.strip())


@lru_cache(maxsize=16)
def _jwks_client(url: str, cache_seconds: int) -> PyJWKClient:
    return PyJWKClient(
        url,
        cache_jwk_set=True,
        lifespan=cache_seconds,
        cache_keys=False,
        timeout=5,
    )


def clear_jwks_cache() -> None:
    """Clear cached JWKS clients, primarily for tests and config rotation."""
    _jwks_client.cache_clear()


def verify_access_token(
    token: str,
    settings: AuthSettings,
    *,
    jwks_client: Any | None = None,
) -> Principal:
    """Validate a signed OIDC token and return only trusted identity claims."""
    try:
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg")
        if not isinstance(algorithm, str) or algorithm not in settings.algorithms:
            raise InvalidAccessToken("Algoritmo de assinatura não permitido")
        client = jwks_client or _jwks_client(settings.jwks_url, settings.jwks_cache_seconds)
        signing_key = client.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=list(settings.algorithms),
            issuer=settings.issuer,
            audience=settings.audience,
            options={"require": ["iss", "sub", "aud", "exp"]},
            leeway=0,
        )
    except PyJWKClientConnectionError as error:
        raise AuthenticationUnavailable("Não foi possível consultar as chaves OIDC") from error
    except (jwt.PyJWTError, PyJWKClientError) as error:
        raise InvalidAccessToken("Token de acesso inválido") from error

    issuer = claims.get("iss")
    subject = claims.get("sub")
    if not isinstance(issuer, str) or not issuer or not isinstance(subject, str) or not subject:
        raise InvalidAccessToken("Token sem identidade OIDC válida")

    email_value = _claim(claims, settings.email_claim)
    email = email_value.strip() if isinstance(email_value, str) and email_value.strip() else None
    verified_value = _claim(claims, settings.email_verified_claim)
    email_verified = verified_value is True
    roles = _extract_roles(_claim(claims, settings.roles_claim))
    return Principal(
        issuer=issuer,
        subject=subject,
        email=email,
        email_verified=email_verified,
        roles=roles,
    )


async def get_current_principal(request: Request) -> Principal:
    authorization = request.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer token obrigatório",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        settings = AuthSettings.from_env()
        return verify_access_token(token.strip(), settings)
    except AuthenticationUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Autenticação OIDC indisponível",
        ) from error
    except InvalidAccessToken as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de acesso inválido",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error


def require_any_role(*allowed_roles: str):
    """Build a FastAPI dependency requiring at least one configured role."""

    expected = frozenset(role.casefold() for role in allowed_roles)

    async def dependency(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.roles.intersection(expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Papel insuficiente",
            )
        return principal

    return dependency
