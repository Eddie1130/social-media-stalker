import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from viewer.access import AccessPolicy, ViewerControlGate, access_from_environment, control_gate_from_environment


class AccessConfigurationTests(unittest.TestCase):
    def test_bypass_requires_explicit_loopback(self):
        env = {"ARCHIVE_VIEWER_DEV_BYPASS": "1"}
        for bind in ("0.0.0.0", "localhost", "::1", "127.0.0.2"):
            with self.subTest(bind=bind):
                with self.assertRaisesRegex(ValueError, "VIEWER_DEV_BYPASS_REQUIRES_LOOPBACK"):
                    access_from_environment(bind, env)
        access = access_from_environment("127.0.0.1", env)
        self.assertIsNone(access.authorize("localhost:8080", None))
        self.assertIsNone(access.authorize("127.0.0.1:8080", None))
        self.assertEqual(access.authorize("untrusted.example.com", None), 403)

    def test_requires_cloudflare_access_configuration(self):
        with self.assertRaisesRegex(ValueError, "VIEWER_ACCESS_CONFIG_REQUIRED"):
            access_from_environment("127.0.0.1", {})
        with self.assertRaisesRegex(ValueError, "VIEWER_ACCESS_CONFIG_REQUIRED"):
            AccessPolicy("viewer.example.com", "http://127.0.0.1", "audience")
        with self.assertRaisesRegex(ValueError, "VIEWER_ACCESS_CONFIG_REQUIRED"):
            AccessPolicy("viewer.example.com/path", "test.cloudflareaccess.com", "audience")

    def test_control_gate_fails_closed_and_tracks_settings_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            control_root = Path(tmp)
            settings_path = control_root / "settings.json"
            gate = ViewerControlGate(control_root, enforce=True)

            # Missing settings file fails closed.
            self.assertFalse(gate.is_enabled())

            # Missing viewer field or non-boolean true fails closed.
            for payload in ({}, {"viewer": {}}, {"viewer": {"enabled": False}}, {"viewer": {"enabled": "true"}}, {"viewer": {"enabled": 1}}):
                settings_path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertFalse(gate.is_enabled())

            # Enabling via atomic replace takes effect immediately.
            tmp_file = control_root / "settings.json.tmp"
            tmp_file.write_text(json.dumps({"viewer": {"enabled": True, "updatedAt": 1234}}), encoding="utf-8")
            tmp_file.replace(settings_path)
            self.assertTrue(gate.is_enabled())

            # Corrupt JSON fails closed.
            settings_path.write_text("{broken", encoding="utf-8")
            self.assertFalse(gate.is_enabled())

            # Environment helper enforces in production and only bypasses in dev mode unless explicitly enabled.
            self.assertTrue(control_gate_from_environment(control_root, {}).enforce)
            self.assertTrue(control_gate_from_environment(control_root, {"ARCHIVE_VIEWER_DEV_BYPASS": "0"}).enforce)
            self.assertFalse(control_gate_from_environment(control_root, {"ARCHIVE_VIEWER_DEV_BYPASS": "1"}).enforce)
            self.assertTrue(control_gate_from_environment(
                control_root, {"ARCHIVE_VIEWER_DEV_BYPASS": "1", "ARCHIVE_VIEWER_CONTROL_GATE": "1"}).enforce)


@unittest.skipUnless(importlib.util.find_spec("jwt") and importlib.util.find_spec("cryptography"),
                     "install viewer/requirements.txt for production JWT tests")
class AccessTokenTests(unittest.TestCase):
    def test_requires_current_rs256_token_for_expected_issuer_audience_and_host(self):
        from datetime import datetime, timedelta, timezone
        from cryptography.hazmat.primitives.asymmetric import rsa
        import jwt

        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = private.public_key()
        revoked = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        host = "viewer.example.com"
        issuer = "https://test.cloudflareaccess.com"
        audience = "test-audience"
        now = datetime.now(timezone.utc)
        claims = {"aud": [audience], "iss": issuer, "exp": now + timedelta(minutes=5), "type": "app"}
        keys = SimpleNamespace(get_signing_keys=lambda: [SimpleNamespace(key_id="test-key", key=public)])
        access = AccessPolicy(host, issuer, audience, keys=keys)

        def token(payload, key=private, kid="test-key"):
            return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})

        valid = token(claims)
        self.assertIsNone(access.authorize(host, valid))
        self.assertIsNone(access.authorize(f"{host}:443", valid))
        self.assertIsNone(access.authorize(f"{host}:80", valid))
        self.assertEqual(access.authorize(f"{host}:8443", valid), 403)
        self.assertEqual(access.authorize("untrusted.example.com", valid), 403)

        for value in (None, "not-a-token", "x" * 16385,
                      token({**claims, "exp": now - timedelta(seconds=1)}),
                      token({**claims, "aud": "wrong-audience"}),
                      token({**claims, "iss": "https://wrong.cloudflareaccess.com"}),
                      token({**claims, "type": "org"}),
                      token({key: value for key, value in claims.items() if key != "exp"}),
                      token(claims, revoked),
                      token(claims, kid="unknown"),
                      jwt.encode(claims, b"not-a-valid-signing-key" * 4, algorithm="HS256",
                                 headers={"kid": "test-key"})):
            with self.subTest(status="invalid-token"):
                self.assertEqual(access.authorize(host, value), 401)

    def test_unknown_kid_triggers_rate_limited_jwks_refresh(self):
        from datetime import datetime, timedelta, timezone
        from cryptography.hazmat.primitives.asymmetric import rsa
        import jwt

        old_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        rotated_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        host = "viewer.example.com"
        issuer = "https://test.cloudflareaccess.com"
        audience = "test-audience"
        claims = {"aud": [audience], "iss": issuer, "exp": datetime.now(timezone.utc) + timedelta(minutes=5), "type": "app"}
        refresh_calls = 0
        cached = [SimpleNamespace(key_id="old-kid", key=old_key.public_key())]

        def get_signing_keys(refresh=False):
            nonlocal refresh_calls, cached
            if refresh:
                refresh_calls += 1
                cached = [SimpleNamespace(key_id="rotated-kid", key=rotated_key.public_key())]
            return cached

        access = AccessPolicy(host, issuer, audience, keys=SimpleNamespace(get_signing_keys=get_signing_keys), refresh_cooldown=30.0)
        rotated_token = jwt.encode(claims, rotated_key, algorithm="RS256", headers={"kid": "rotated-kid"})
        unknown_token = jwt.encode(claims, rotated_key, algorithm="RS256", headers={"kid": "bogus-kid"})

        # Key rotation triggers a single forced refresh and immediately authorizes the new key.
        self.assertIsNone(access.authorize(host, rotated_token))
        self.assertEqual(refresh_calls, 1)

        # Subsequent unknown kids within the cooldown window do not trigger another network refresh.
        self.assertEqual(access.authorize(host, unknown_token), 401)
        self.assertEqual(access.authorize(host, unknown_token), 401)
        self.assertEqual(refresh_calls, 1)


if __name__ == "__main__":
    unittest.main()
