from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.main import app
from app.services.auth import (
    COOKIE_NAME,
    authenticate_user,
    create_access_token,
    decode_access_token,
    hash_password,
    register_user,
    upsert_oidc_user,
    verify_password,
)


def test_argon2_hash_and_jwt_roundtrip():
    hashed = hash_password("SuperSecret123!")
    assert hashed.startswith("$argon2")
    assert verify_password("SuperSecret123!", hashed) is True
    assert verify_password("WrongPassword", hashed) is False


@pytest.mark.asyncio
async def test_register_login_and_oidc_upsert_sqlite(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")

    user = await register_user(
        email="founder@msme.in",
        password="StrongPassword99",
        name="Aarav Shah",
        workspace="Shah Traders",
        engine=engine,
    )
    assert user.email == "founder@msme.in"

    with pytest.raises(ValueError, match="already exists"):
        await register_user(
            email="founder@msme.in",
            password="StrongPassword99",
            name="Aarav Shah",
            workspace="Shah Traders",
            engine=engine,
        )

    authed = await authenticate_user(
        email="founder@msme.in",
        password="StrongPassword99",
        engine=engine,
    )
    assert authed.user_id == user.user_id

    with pytest.raises(ValueError, match="Invalid email or password"):
        await authenticate_user(
            email="founder@msme.in",
            password="WrongPassword",
            engine=engine,
        )

    token = create_access_token(authed)
    claims = decode_access_token(token)
    assert claims["sub"] == user.user_id
    assert claims["workspace"] == "Shah Traders"

    oidc_user = await upsert_oidc_user(
        email="ops@msme.in",
        name="Meera Patel",
        provider="google",
        provider_sub="google-sub-123",
        engine=engine,
    )
    assert oidc_user.auth_provider == "google"
    await engine.dispose()


def test_auth_http_cookie_endpoints(tmp_path):
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'http_auth.db'}")

    with patch("app.services.auth.app_engine", test_engine):
        client = TestClient(app)

        # Unauthenticated /auth/me -> 401
        assert client.get("/auth/me").status_code == 401

        # Register sets HttpOnly cookie
        reg = client.post(
            "/auth/register",
            json={
                "email": "ruchika@acme.com",
                "password": "Password123!",
                "name": "Ruchika Narang",
                "workspace": "Acme Distributors",
            },
        )
        assert reg.status_code == 200
        assert COOKIE_NAME in reg.cookies

        # /auth/me succeeds automatically via cookie
        me_resp = client.get("/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == "ruchika@acme.com"

        # Logout clears cookie
        client.post("/auth/logout")
        assert client.get("/auth/me").status_code == 401
