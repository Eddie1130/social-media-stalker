import importlib.util
from types import SimpleNamespace
import unittest

from viewer.access import AccessPolicy, access_from_environment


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


if __name__ == "__main__":
    unittest.main()
