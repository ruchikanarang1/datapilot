from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx
import jwt
from pwdlib import PasswordHash
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings
from app.db.engine import app_engine
from app.schemas.auth import UserPublic

_password_hasher = PasswordHash.recommended()

COOKIE_NAME = "datapilot_session"


def hash_password(plain_password: str) -> str:
    """Hash a password using Argon2id."""
    return _password_hasher.hash(plain_password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    return _password_hasher.verify(plain_password, hashed_password)


def create_access_token(user: UserPublic) -> str:
    """Mint a signed HS256 JWT containing user identity and workspace claims."""
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": user.user_id,
        "email": user.email,
        "name": user.name,
        "workspace": user.workspace,
        "provider": user.auth_provider,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.JWT_EXPIRE_MINUTES)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    """Decode and verify a session JWT."""
    return jwt.decode(
        token,
        settings.JWT_SECRET_KEY,
        algorithms=[settings.JWT_ALGORITHM],
    )


async def ensure_users_table(engine: AsyncEngine | None = None) -> None:
    """Create the datapilot_users table if it does not exist."""
    target = engine or app_engine
    ddl = """
    CREATE TABLE IF NOT EXISTS datapilot_users (
        user_id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        workspace TEXT NOT NULL,
        password_hash TEXT,
        auth_provider TEXT NOT NULL DEFAULT 'local',
        provider_sub TEXT,
        created_at TEXT NOT NULL
    )
    """
    async with target.begin() as conn:
        await conn.execute(text(ddl))


async def register_user(
    *,
    email: str,
    password: str,
    name: str,
    workspace: str,
    engine: AsyncEngine | None = None,
) -> UserPublic:
    target = engine or app_engine
    await ensure_users_table(target)
    norm_email = email.strip().lower()

    async with target.begin() as conn:
        existing = await conn.execute(
            text("SELECT user_id FROM datapilot_users WHERE email = :email"),
            {"email": norm_email},
        )
        if existing.first() is not None:
            raise ValueError("An account with this email already exists.")

        user_id = f"usr_{uuid4().hex[:12]}"
        pw_hash = hash_password(password)
        now_iso = datetime.now(timezone.utc).isoformat()
        await conn.execute(
            text(
                """
                INSERT INTO datapilot_users
                    (user_id, email, name, workspace, password_hash, auth_provider, created_at)
                VALUES
                    (:user_id, :email, :name, :workspace, :password_hash, 'local', :created_at)
                """
            ),
            {
                "user_id": user_id,
                "email": norm_email,
                "name": name.strip(),
                "workspace": workspace.strip(),
                "password_hash": pw_hash,
                "created_at": now_iso,
            },
        )

    return UserPublic(
        user_id=user_id,
        email=norm_email,
        name=name.strip(),
        workspace=workspace.strip(),
        auth_provider="local",
    )


async def authenticate_user(
    *,
    email: str,
    password: str,
    engine: AsyncEngine | None = None,
) -> UserPublic:
    target = engine or app_engine
    await ensure_users_table(target)
    norm_email = email.strip().lower()

    async with target.connect() as conn:
        row = (
            await conn.execute(
                text(
                    """
                    SELECT user_id, email, name, workspace, password_hash, auth_provider
                    FROM datapilot_users
                    WHERE email = :email
                    """
                ),
                {"email": norm_email},
            )
        ).mappings().first()

    if row is None or not row["password_hash"]:
        raise ValueError("Invalid email or password.")

    if not verify_password(password, row["password_hash"]):
        raise ValueError("Invalid email or password.")

    return UserPublic(
        user_id=row["user_id"],
        email=row["email"],
        name=row["name"],
        workspace=row["workspace"],
        auth_provider=row["auth_provider"],
    )


async def upsert_oidc_user(
    *,
    email: str,
    name: str,
    provider: str,
    provider_sub: str,
    engine: AsyncEngine | None = None,
) -> UserPublic:
    """Find or create a user authenticated via an OIDC provider (e.g. Google)."""
    target = engine or app_engine
    await ensure_users_table(target)
    norm_email = email.strip().lower()

    async with target.begin() as conn:
        row = (
            await conn.execute(
                text(
                    """
                    SELECT user_id, email, name, workspace, auth_provider
                    FROM datapilot_users
                    WHERE email = :email
                    """
                ),
                {"email": norm_email},
            )
        ).mappings().first()

        if row is not None:
            return UserPublic(
                user_id=row["user_id"],
                email=row["email"],
                name=row["name"],
                workspace=row["workspace"],
                auth_provider=row["auth_provider"],
            )

        user_id = f"usr_{uuid4().hex[:12]}"
        workspace = f"{name.split()[0]}'s Workspace" if name else "My Workspace"
        await conn.execute(
            text(
                """
                INSERT INTO datapilot_users
                    (user_id, email, name, workspace, password_hash, auth_provider, provider_sub, created_at)
                VALUES
                    (:user_id, :email, :name, :workspace, NULL, :provider, :sub, :created_at)
                """
            ),
            {
                "user_id": user_id,
                "email": norm_email,
                "name": name or norm_email,
                "workspace": workspace,
                "provider": provider,
                "sub": provider_sub,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return UserPublic(
            user_id=user_id,
            email=norm_email,
            name=name or norm_email,
            workspace=workspace,
            auth_provider=provider,
        )


async def exchange_google_oidc_code(code: str) -> dict[str, str]:
    """Exchange Google OIDC authorization code for userinfo (email, name, sub)."""
    if not settings.GOOGLE_OAUTH_CLIENT_ID or not settings.GOOGLE_OAUTH_CLIENT_SECRET:
        raise ValueError("Google OAuth is not configured on the server.")

    async with httpx.AsyncClient(timeout=15) as client:
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        token_resp.raise_for_status()
        tokens = token_resp.json()

        userinfo_resp = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        userinfo_resp.raise_for_status()
        info = userinfo_resp.json()
        return {
            "email": info["email"],
            "name": info.get("name", info["email"]),
            "sub": info["sub"],
        }
