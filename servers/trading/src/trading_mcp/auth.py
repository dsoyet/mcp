import asyncio
from threading import Lock
from time import monotonic

import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings

from .config import OAuth


class Verifier:
    def __init__(self, config: OAuth):
        self.config = config
        self.keys = jwt.PyJWKClient(config.jwks_url, lifespan=3600, timeout=5)
        self.lock = Lock()
        self.last_forced_refresh = float("-inf")

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await asyncio.to_thread(self._verify, token)
        except (jwt.PyJWTError, ValueError, TypeError, OSError):
            return None

    def _verify(self, token: str) -> AccessToken | None:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not 0 < len(kid) <= 256:
            return None
        with self.lock:
            keys = self.keys.get_signing_keys()
            key = next((key for key in keys if key.key_id == kid), None)
            if key is None and monotonic() - self.last_forced_refresh >= 30:
                self.last_forced_refresh = monotonic()
                key = next((key for key in self.keys.get_signing_keys(refresh=True) if key.key_id == kid), None)
        if key is None:
            return None
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=self.config.audience,
            issuer=self.config.issuer, options={"require": ["iss", "aud", "exp", "sub", "iat"]},
        )
        client_claims = {claims.get(k) for k in ("client_id", "azp") if claims.get(k)}
        scope = claims.get("scope")
        if client_claims != {self.config.client_id} or not isinstance(scope, str):
            return None
        return AccessToken(
            token=token, client_id=self.config.client_id, scopes=scope.split(),
            expires_at=int(claims["exp"]), subject=claims["sub"], resource=self.config.resource,
        )


def auth_settings(oauth: OAuth) -> AuthSettings:
    return AuthSettings(
        issuer_url=oauth.issuer, resource_server_url=oauth.resource, required_scopes=[oauth.access_scope],
        validate_token_resource=True,
    )
