from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from app.core.config import settings
from app.schemas.auth import LoginRequest, RegisterRequest, UserPublic
from app.services.auth import (
    COOKIE_NAME,
    authenticate_user,
    create_access_token,
    decode_access_token,
    exchange_google_oidc_code,
    register_user,
    upsert_oidc_user,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _set_session_cookie(response: Response, user: UserPublic) -> None:
    token = create_access_token(user)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        max_age=settings.JWT_EXPIRE_MINUTES * 60,
        path="/",
    )


async def get_current_user(request: Request) -> UserPublic:
    """FastAPI dependency that verifies the HttpOnly session cookie or Bearer token."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.removeprefix("Bearer ").strip()

    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        claims = decode_access_token(token)
        return UserPublic(
            user_id=claims["sub"],
            email=claims["email"],
            name=claims["name"],
            workspace=claims["workspace"],
            auth_provider=claims.get("provider", "local"),
        )
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired session") from exc


@router.post("/register", response_model=UserPublic)
async def register(payload: RegisterRequest, response: Response):
    """Create a new user with Argon2 password hashing and set HttpOnly JWT cookie."""
    try:
        user = await register_user(
            email=payload.email,
            password=payload.password,
            name=payload.name,
            workspace=payload.workspace,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _set_session_cookie(response, user)
    return user


@router.post("/login", response_model=UserPublic)
async def login(payload: LoginRequest, response: Response):
    """Authenticate email + password and issue an HttpOnly session cookie."""
    try:
        user = await authenticate_user(email=payload.email, password=payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    _set_session_cookie(response, user)
    return user


@router.post("/logout")
async def logout(response: Response):
    """Clear the HttpOnly session cookie."""
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me", response_model=UserPublic)
async def me(current_user: UserPublic = Depends(get_current_user)):
    """Return the currently authenticated user from the verified JWT cookie."""
    return current_user


@router.get("/google/login")
async def google_oidc_login():
    """Redirect to Google OpenID Connect consent screen."""
    if not settings.GOOGLE_OAUTH_CLIENT_ID:
        raise HTTPException(
            status_code=400,
            detail="Google OAuth is not configured. Set GOOGLE_OAUTH_CLIENT_ID in .env.",
        )
    params = urlencode(
        {
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "response_type": "code",
            "scope": "openid email profile",
            "access_type": "offline",
            "prompt": "select_account",
        }
    )
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@router.get("/google/callback")
async def google_oidc_callback(code: str):
    """Handle Google OIDC callback, upsert user, set HttpOnly cookie, and return to app."""
    try:
        info = await exchange_google_oidc_code(code)
        user = await upsert_oidc_user(
            email=info["email"],
            name=info["name"],
            provider="google",
            provider_sub=info["sub"],
        )
        resp = RedirectResponse(url="/")
        _set_session_cookie(resp, user)
        return resp
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Google OIDC failed: {exc}") from exc
