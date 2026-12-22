"""Authentication at the origin for Cloudflare Access application JWTs."""

import inspect
import json
import os
from pathlib import Path
import re
from threading import Lock
import time

TEAM_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com")
HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?")


class AccessPolicy:
    def __init__(self, host, team, audience, *, keys=None, refresh_cooldown=30.0):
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
        self.refresh_cooldown = float(refresh_cooldown)
        self._jwks_lock = Lock()
        self._last_refresh = None
        self._allowed_hosts = frozenset((self.host, f"{self.host}:443", f"{self.host}:80"))

    def _supports_refresh(self):
        try:
            params = inspect.signature(self.keys.get_signing_keys).parameters
        except (TypeError, ValueError):
            return False
        return "refresh" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )

    def _find_key(self, kid):
        with self._jwks_lock:
            key = next((item for item in self.keys.get_signing_keys() if item.key_id == kid), None)
            if key is not None:
                return key
            now = time.monotonic()
            if (self._last_refresh is None or now - self._last_refresh >= self.refresh_cooldown) and self._supports_refresh():
                self._last_refresh = now
                refreshed = self.keys.get_signing_keys(refresh=True)
                return next((item for item in refreshed if item.key_id == kid), None)
            return None

    def authorize(self, host, token):
        """Return an HTTP error code, or None for a valid application token."""
        if (host or "").lower() not in self._allowed_hosts:
            return 403
        if not token or len(token) > 16384:
            return 401
        try:
            header = self.jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                return 401
            # Use the cached JWKS set, allowing at most one rate-limited refresh per cooldown window
            # so key rotation recovers promptly without letting invalid tokens trigger network floods.
            key = self._find_key(kid)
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


class ViewerControlGate:
    """Fail-closed runtime toggle backed by stalker-telegram's read-only settings.json."""

    def __init__(self, control_root, *, enforce=True):
        self.settings_path = Path(control_root) / "settings.json"
        self.enforce = bool(enforce)
        self._lock = Lock()
        self._cached_sig = None
        self._cached_enabled = False

    def is_enabled(self):
        if not self.enforce:
            return True
        with self._lock:
            try:
                info = os.stat(self.settings_path)
            except OSError:
                self._cached_sig = None
                self._cached_enabled = False
                return False
            sig = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            if sig == self._cached_sig:
                return self._cached_enabled
            try:
                with open(self.settings_path, "r", encoding="utf-8") as stream:
                    data = json.load(stream)
            except (OSError, ValueError, TypeError):
                self._cached_sig = None
                self._cached_enabled = False
                return False
            viewer = data.get("viewer") if isinstance(data, dict) else None
            enabled = isinstance(viewer, dict) and viewer.get("enabled") is True
            self._cached_sig = sig
            self._cached_enabled = enabled
            return enabled


def control_gate_from_environment(control_root, env=None):
    env = os.environ if env is None else env
    if env.get("ARCHIVE_VIEWER_DEV_BYPASS") == "1" and env.get("ARCHIVE_VIEWER_CONTROL_GATE") != "1":
        return ViewerControlGate(control_root, enforce=False)
    return ViewerControlGate(control_root, enforce=True)
