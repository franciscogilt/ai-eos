"""OIDC bearer-token verification.

Asymmetric algorithms only; the allowed list is checked against the token header
before any key lookup, so `alg: none` and HS256-with-public-key confusion are
rejected up front. iss, aud, exp, iat and sub are mandatory.

Amazon Cognito access tokens carry no `aud`: with `audience_claim="client_id"` the audience is
checked against the `client_id` claim instead (still mandatory, still exact), and `token_use`
must be "access", so a Cognito ID token is never accepted as an API credential.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from jwt import PyJWKClient, PyJWKSet

from aieos.core.errors import AuthenticationError

KeyResolver = Callable[[str, dict[str, Any]], Any]

LEEWAY_SECONDS = 30


@dataclass(frozen=True, slots=True)
class VerifiedToken:
    sub: str
    email: str | None
    name: str | None
    claims: dict[str, Any]


class TokenVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        algorithms: tuple[str, ...],
        resolve_key: KeyResolver,
        audience_claim: str = "aud",
    ):
        if audience_claim not in ("aud", "client_id"):
            raise ValueError("audience_claim must be aud or client_id")
        self._issuer = issuer
        self._audience = audience
        self._audience_claim = audience_claim
        self._algorithms = algorithms
        self._resolve_key = resolve_key

    def verify(self, token: str) -> VerifiedToken:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthenticationError("malformed token") from None
        if header.get("alg") not in self._algorithms:
            raise AuthenticationError("token algorithm not allowed")
        key = self._resolve_key(token, header)
        try:
            by_aud = self._audience_claim == "aud"
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=list(self._algorithms),
                audience=self._audience if by_aud else None,
                issuer=self._issuer,
                leeway=LEEWAY_SECONDS,
                options={
                    "require": ["exp", "iat", "iss", "sub", "aud" if by_aud else "client_id"],
                    "verify_aud": by_aud,
                },
            )
        except jwt.ExpiredSignatureError:
            raise AuthenticationError("token expired") from None
        except jwt.PyJWTError:
            raise AuthenticationError("invalid token") from None
        if not by_aud and (claims.get("client_id") != self._audience or claims.get("token_use") != "access"):
            raise AuthenticationError("invalid token")
        sub = claims["sub"]
        if not isinstance(sub, str) or not sub or len(sub) > 255:
            raise AuthenticationError("invalid subject")
        email = claims.get("email")
        name = claims.get("name")
        return VerifiedToken(
            sub=sub,
            email=email if isinstance(email, str) and "@" in email else None,
            name=name if isinstance(name, str) else None,
            claims=claims,
        )


def jwks_url_resolver(url: str) -> KeyResolver:
    """Remote JWKS with key caching (PyJWKClient refetches on unknown kid)."""
    client = PyJWKClient(url, cache_keys=True, lifespan=300, timeout=5)

    def resolve(token: str, _header: dict[str, Any]) -> Any:
        try:
            return client.get_signing_key_from_jwt(token).key
        except jwt.PyJWTError:
            raise AuthenticationError("signing key not found") from None

    return resolve


def jwks_file_resolver(path: Path) -> KeyResolver:
    """Local JWKS file for local/test environments (see `aieos-admin dev-keys`)."""
    keyset = PyJWKSet.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def resolve(_token: str, header: dict[str, Any]) -> Any:
        kid = header.get("kid")
        for key in keyset.keys:
            if key.key_id == kid:
                return key.key
        raise AuthenticationError("signing key not found")

    return resolve
