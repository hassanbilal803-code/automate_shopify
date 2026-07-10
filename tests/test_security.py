from app.core.security import verify_meta_hmac, verify_shopify_hmac


class TestShopifyHmac:
    def test_valid_signature_verifies(self):
        import base64
        import hashlib
        import hmac

        secret = "shhh"
        body = b'{"id": 1}'
        digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
        signature = base64.b64encode(digest).decode()

        assert verify_shopify_hmac(body, signature, secret) is True

    def test_tampered_body_fails(self):
        import base64
        import hashlib
        import hmac

        secret = "shhh"
        signature = base64.b64encode(hmac.new(secret.encode(), b"original", hashlib.sha256).digest()).decode()

        assert verify_shopify_hmac(b"tampered", signature, secret) is False

    def test_missing_secret_fails_closed(self):
        assert verify_shopify_hmac(b"body", "somesig", "") is False

    def test_missing_signature_fails_closed(self):
        assert verify_shopify_hmac(b"body", "", "secret") is False


class TestMetaHmac:
    def test_valid_signature_verifies(self):
        import hashlib
        import hmac

        secret = "meta-secret"
        body = b'{"entry": []}'
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

        assert verify_meta_hmac(body, signature, secret) is True

    def test_wrong_prefix_fails(self):
        assert verify_meta_hmac(b"body", "sha1=deadbeef", "secret") is False

    def test_tampered_body_fails(self):
        import hashlib
        import hmac

        secret = "meta-secret"
        signature = "sha256=" + hmac.new(secret.encode(), b"original", hashlib.sha256).hexdigest()

        assert verify_meta_hmac(b"tampered", signature, secret) is False
