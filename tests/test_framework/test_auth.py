"""Tests for authentication module."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_toolkit.framework.auth import APIKeyAuth, JWTAuth, OAuthAuth, requires_scope


class TestAPIKeyAuth:
    async def test_register_and_authenticate(self, api_key_auth):
        api_key_auth.register_key("sk-test-123", "client-1", scopes=["read", "write"])
        result = await api_key_auth.authenticate("sk-test-123")
        assert result.authenticated is True
        assert result.client_id == "client-1"
        assert "read" in result.scopes
        assert "write" in result.scopes

    async def test_invalid_key(self, api_key_auth):
        result = await api_key_auth.authenticate("sk-invalid")
        assert result.authenticated is False
        assert "Invalid" in result.error

    async def test_empty_key(self, api_key_auth):
        result = await api_key_auth.authenticate("")
        assert result.authenticated is False
        assert "Missing" in result.error

    async def test_revoke_key(self, api_key_auth):
        api_key_auth.register_key("sk-revoke-me", "client-2")
        assert api_key_auth.revoke_key("sk-revoke-me") is True
        result = await api_key_auth.authenticate("sk-revoke-me")
        assert result.authenticated is False
        # Same message as an unknown key, so a caller cannot tell a key once existed.
        assert result.error == "Invalid API key"

    async def test_revoke_nonexistent_key(self, api_key_auth):
        assert api_key_auth.revoke_key("sk-nonexistent") is False

    async def test_check_scope(self, api_key_auth):
        api_key_auth.register_key("sk-scoped", "client-3", scopes=["read"])
        result = await api_key_auth.authenticate("sk-scoped")
        assert api_key_auth.check_scope(result, "read") is True
        assert api_key_auth.check_scope(result, "admin") is False

    def test_hash_key_deterministic(self):
        h1 = APIKeyAuth.hash_key("test-key")
        h2 = APIKeyAuth.hash_key("test-key")
        assert h1 == h2

    def test_hash_key_different_keys(self):
        h1 = APIKeyAuth.hash_key("key-1")
        h2 = APIKeyAuth.hash_key("key-2")
        assert h1 != h2

    async def test_register_with_custom_rate_limit(self, api_key_auth):
        record = api_key_auth.register_key("sk-limited", "client-4", rate_limit=50)
        assert record.rate_limit == 50
        result = await api_key_auth.authenticate("sk-limited")
        assert result.metadata["rate_limit"] == 50


class TestOAuthAuth:
    async def test_issue_and_validate_token(self, oauth_auth):
        token = oauth_auth.issue_token("client-1", scopes=["read", "write"])
        result = await oauth_auth.authenticate(token)
        assert result.authenticated is True
        assert result.client_id == "client-1"

    async def test_invalid_token(self, oauth_auth):
        result = await oauth_auth.authenticate("invalid-token")
        assert result.authenticated is False

    async def test_empty_token(self, oauth_auth):
        result = await oauth_auth.authenticate("")
        assert result.authenticated is False
        assert "Missing" in result.error

    async def test_expired_token(self, oauth_auth):
        token = oauth_auth.issue_token("client-1", expires_in=-1)
        result = await oauth_auth.authenticate(token)
        assert result.authenticated is False
        assert "expired" in result.error.lower()

    async def test_token_scopes(self, oauth_auth):
        token = oauth_auth.issue_token("client-1", scopes=["admin"])
        result = await oauth_auth.authenticate(token)
        assert "admin" in result.scopes


class TestJWTAuthHS256:
    """JWTAuth in HS256 (symmetric) mode."""

    @pytest.fixture
    def jwt_auth(self):
        return JWTAuth(secret="super-secret-key-for-the-hs256-tests", issuer="test-issuer")

    def _make_token(
        self,
        secret: str = "super-secret-key-for-the-hs256-tests",
        sub: str = "client-1",
        scopes: list | None = None,
        issuer: str = "test-issuer",
        expires_in: int = 3600,
        extra: dict | None = None,
    ) -> str:
        import time

        import jwt
        payload = {
            "sub": sub,
            "scope": " ".join(scopes or ["read"]),
            "iss": issuer,
            "exp": time.time() + expires_in,
            "iat": time.time(),
            **(extra or {}),
        }
        return jwt.encode(payload, secret, algorithm="HS256")

    async def test_valid_token(self, jwt_auth):
        token = self._make_token()
        result = await jwt_auth.authenticate(token)
        assert result.authenticated is True
        assert result.client_id == "client-1"

    async def test_scopes_extracted(self, jwt_auth):
        token = self._make_token(scopes=["read", "write", "db:query"])
        result = await jwt_auth.authenticate(token)
        assert "db:query" in result.scopes

    async def test_scp_claim_variant(self, jwt_auth):
        import time

        import jwt
        payload = {"sub": "u1", "scp": ["read", "admin"], "iss": "test-issuer", "exp": time.time() + 3600}
        token = jwt.encode(payload, "super-secret-key-for-the-hs256-tests", algorithm="HS256")
        result = await jwt_auth.authenticate(token)
        assert "admin" in result.scopes

    async def test_empty_token(self, jwt_auth):
        result = await jwt_auth.authenticate("")
        assert result.authenticated is False
        assert "Missing" in result.error

    async def test_bearer_prefix_stripped(self, jwt_auth):
        token = "Bearer " + self._make_token()
        result = await jwt_auth.authenticate(token)
        assert result.authenticated is True

    async def test_expired_token(self, jwt_auth):
        token = self._make_token(expires_in=-60)  # expired 60s ago, exceeds 30s leeway
        result = await jwt_auth.authenticate(token)
        assert result.authenticated is False
        assert "expired" in result.error.lower()

    async def test_wrong_secret(self, jwt_auth):
        token = self._make_token(secret="wrong-secret-key-for-the-hs256-tests-")  # gitleaks:allow (throwaway test value)
        result = await jwt_auth.authenticate(token)
        assert result.authenticated is False

    async def test_malformed_token(self, jwt_auth):
        result = await jwt_auth.authenticate("not.a.jwt")
        assert result.authenticated is False

    async def test_check_scope_pass(self, jwt_auth):
        token = self._make_token(scopes=["read", "db:write"])
        result = await jwt_auth.authenticate(token)
        assert jwt_auth.check_scope(result, "db:write") is True

    async def test_check_scope_fail(self, jwt_auth):
        token = self._make_token(scopes=["read"])
        result = await jwt_auth.authenticate(token)
        assert jwt_auth.check_scope(result, "admin") is False

    def test_missing_secret_and_jwks_raises(self):
        with pytest.raises(ValueError, match="secret"):
            JWTAuth()

    def test_both_secret_and_jwks_raises(self):
        with pytest.raises(ValueError, match="both"):
            JWTAuth(secret="s", jwks_uri="https://example.com/.well-known/jwks.json")


class TestRequiresScope:
    """requires_scope decorator."""

    @pytest.fixture
    def hs_auth(self):
        return JWTAuth(secret="requires-scope-test-secret-32-bytes-min")

    def _token(self, scopes: list[str]) -> str:
        import time

        import jwt
        return jwt.encode(
            {"sub": "u1", "scope": " ".join(scopes), "exp": time.time() + 3600},
            "requires-scope-test-secret-32-bytes-min", algorithm="HS256",
        )

    async def test_allows_with_correct_scope(self, hs_auth):
        @requires_scope(hs_auth, "read")
        async def my_tool(token: str = "") -> str:
            return "ok"

        result = await my_tool(token=self._token(["read", "write"]))
        assert result == "ok"

    async def test_blocks_missing_scope(self, hs_auth):
        @requires_scope(hs_auth, "admin")
        async def admin_tool(token: str = "") -> str:
            return "ok"

        with pytest.raises(ToolError, match="Forbidden:"):
            await admin_tool(token=self._token(["read"]))

    async def test_blocks_invalid_token(self, hs_auth):
        @requires_scope(hs_auth, "read")
        async def secure_tool(token: str = "") -> str:
            return "ok"

        with pytest.raises(ToolError, match="Unauthorized:"):
            await secure_tool(token="bad-token")

    async def test_no_scope_only_checks_auth(self, hs_auth):
        @requires_scope(hs_auth, "")
        async def any_authed(token: str = "") -> str:
            return "ok"

        result = await any_authed(token=self._token(["read"]))
        assert result == "ok"


@pytest.mark.parametrize("client_id", ["reader@example.test", "tenant-user-93"])
@pytest.mark.parametrize("revoked", [False, True])
async def test_api_key_audit_hashes_identity_without_changing_auth_result(
    client_id, revoked, caplog
):
    import hashlib
    import json
    import logging

    auth = APIKeyAuth()
    key = "audit-test-key"
    auth.register_key(key, client_id)
    if revoked:
        auth.revoke_key(key)
    with caplog.at_level(logging.INFO, logger="mcp_toolkit.auth.audit"):
        result = await auth.authenticate(key)

    assert result.authenticated is not revoked
    if not revoked:
        assert result.client_id == client_id
    entries = [json.loads(r.getMessage()) for r in caplog.records]
    assert len(entries) == 1
    assert entries[0]["client_hash"] == hashlib.sha256(client_id.encode()).hexdigest()[:16]
    assert "client_id" not in entries[0]
    assert client_id not in caplog.text
    assert key not in caplog.text


class TestHS256SecretLength:
    """RFC 7518 section 3.2: an HS256 secret shorter than 32 bytes is refused."""

    @pytest.mark.parametrize("secret", ["hunter2-short", "q7-throwaway", "x" * 31, "é" * 15])
    def test_short_secret_raises_without_echoing_it(self, secret):
        with pytest.raises(ValueError, match="at least 32 bytes") as excinfo:
            JWTAuth(secret=secret)
        assert secret not in str(excinfo.value)

    @pytest.mark.parametrize("secret", ["x" * 32, "x" * 64, "é" * 16])
    def test_secret_of_32_bytes_or_more_is_accepted(self, secret):
        # "é" * 16 is 16 characters but 32 UTF-8 bytes, the length PyJWT hands to HMAC.
        JWTAuth(secret=secret, audience="api")

    def test_jwks_mode_has_no_secret_to_check(self):
        JWTAuth(jwks_uri="https://example.com/.well-known/jwks.json", audience="api")

    def test_token_verifier_applies_the_same_minimum(self):
        from mcp_toolkit.framework.http_auth import JWTTokenVerifier

        with pytest.raises(ValueError, match="at least 32 bytes"):
            JWTTokenVerifier(secret="ci", audience="http://127.0.0.1:8000/mcp")


class TestEmptyScopes:
    """An explicit empty list grants nothing; only an omitted list defaults to read."""

    async def test_empty_scopes_are_refused_before_the_tool_body(self):
        from mcp_toolkit.framework.base_server import EnhancedMCP
        from mcp_toolkit.framework.testing import MCPTestClient

        auth, server, ran = APIKeyAuth(), EnhancedMCP("empty-scopes"), []
        auth.register_key("sk-none", "nobody", scopes=[])
        auth.register_key("sk-default", "reader")

        @server.auth_tool(auth, required_scope="read")
        async def read_it(api_key: str = "") -> str:
            ran.append(api_key)
            return "ok"

        client = MCPTestClient(server)
        refused = await client.call_tool_result("read_it", {"api_key": "sk-none"})
        assert refused.is_error and "Forbidden" in refused.content[0].text
        assert ran == []
        assert await client.call_tool("read_it", {"api_key": "sk-default"}) == "ok"

    async def test_empty_scopes_on_a_test_token_grant_nothing(self):
        auth = OAuthAuth(secret="s")
        assert (await auth.authenticate(auth.issue_token("c", scopes=[]))).scopes == []
        assert (await auth.authenticate(auth.issue_token("d"))).scopes == ["read"]

    def test_scopes_do_not_change_with_the_callers_list(self):
        granted = ["read"]
        record = APIKeyAuth().register_key("sk-copy", "c", scopes=granted)
        granted.append("admin")
        assert record.scopes == ["read"]
