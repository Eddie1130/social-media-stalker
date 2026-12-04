"""Authentication at the origin for Cloudflare Access application JWTs."""

import os
import re

TEAM_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com")
HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?")


class AccessPolicy:
    def __init__(self, host, team, audience, *, keys=None):
        domain = team.removeprefix("https://").removesuffix("/").lower()
        self.host = host.lower()
        if not TEAM_DOMAIN.fullmatch(domain) or not HOST.fullmatch(self.host) or not audience.strip():
            raise ValueError("VIEWER_ACCESS_CONFIG_REQUIRED")
        import jwt

        self.jwt = jwt
        self.issuer = "https://" + domain
        self.audience = audience
        self.keys = keys if keys is not None else jwt.PyJWKClient(
            self.issuer + "/cdn-cgi/access/certs", lifespan=300, timeout=4)

    def authorize(self, host, token):
        """Return an HTTP error code, or None for a valid application token."""
        if (host or "").lower() != self.host:
            return 403
        if not token or len(token) > 16384:
            return 401
        try:
            header = self.jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                return 401
            # Use the cached JWKS set. An arbitrary unknown kid must not force
            # a fresh network request on every invalid client token.
            key = next((key for key in self.keys.get_signing_keys() if key.key_id == kid), None)
            if key is None:
                return 401
            claims = self.jwt.decode(token, key.key, algorithms=["RS256"], audience=self.audience,
                                     issuer=self.issuer, options={"require": ["aud", "iss", "exp", "type"]})
            if claims["type"] != "app":
                return 401
        except (self.jwt.PyJWTError, TypeError, ValueError, OverflowError, OSError):
            return 401
        return None


class LocalAccess:
    def authorize(self, host, token):
        return None if LOCAL_HOST.fullmatch((host or "").lower()) else 403


def access_from_environment(bind, env=None):
    env = os.environ if env is None else env
    if env.get("ARCHIVE_VIEWER_DEV_BYPASS") == "1":
        if bind != "127.0.0.1":
            raise ValueError("VIEWER_DEV_BYPASS_REQUIRES_LOOPBACK")
        print("Archive Viewer local development mode: Cloudflare Access disabled on 127.0.0.1", flush=True)
        return LocalAccess()
    return AccessPolicy(env.get("ARCHIVE_VIEWER_HOST", ""),
                        env.get("ARCHIVE_VIEWER_ACCESS_TEAM_DOMAIN", ""),
                        env.get("ARCHIVE_VIEWER_ACCESS_AUD", ""))
