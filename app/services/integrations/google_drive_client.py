from __future__ import annotations

import asyncio
import base64
import hashlib
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import jwt
import structlog
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings
from app.schemas.google_drive import (
    DriveFileDetail,
    DriveFileListResponse,
    DriveFileSummary,
    DriveTabInfo,
)

logger = structlog.get_logger(__name__)

GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_DRIVE_SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "openid",
    "email",
]

_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_DRIVE_CHANGES_URL = "https://www.googleapis.com/drive/v3/changes"
_SHEETS_BASE_URL = "https://sheets.googleapis.com/v4/spreadsheets"


class GoogleDriveApiError(RuntimeError):
    """Typed error for Google OAuth / Drive / Sheets API failures."""

    def __init__(self, message: str, *, status_code: int = 502, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def _get_fernet() -> Fernet:
    raw_key = settings.GOOGLE_DRIVE_TOKEN_KEY
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception:
            digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
            return Fernet(base64.urlsafe_b64encode(digest))
    digest = hashlib.sha256(f"datapilot-drive:{settings.JWT_SECRET_KEY}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_token(plaintext: str) -> str:
    """Encrypt an OAuth token at rest using Fernet."""
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_token(ciphertext: str) -> str:
    """Decrypt an OAuth token stored at rest."""
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise GoogleDriveApiError("Failed to decrypt stored Google OAuth token.", status_code=500) from exc


def create_oauth_state(*, user_id: str, workspace: str, ttl_minutes: int = 10) -> str:
    """Create a signed CSRF-protected OAuth state token."""
    now = datetime.now(timezone.utc)
    payload = {
        "purpose": "google_drive_oauth",
        "sub": user_id,
        "workspace": workspace,
        "nonce": uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def verify_oauth_state(state: str) -> dict[str, Any]:
    """Verify signed OAuth state token and return user_id + workspace claims."""
    try:
        claims = jwt.decode(state, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except Exception as exc:
        raise GoogleDriveApiError("Invalid or expired OAuth state.", status_code=400) from exc
    if claims.get("purpose") != "google_drive_oauth" or not claims.get("sub") or not claims.get("workspace"):
        raise GoogleDriveApiError("Malformed OAuth state claims.", status_code=400)
    return claims


def _col_index_to_a1(idx_1_based: int) -> str:
    res = ""
    n = idx_1_based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res or "A"


class GoogleDriveApiClient:
    """Async HTTP client for Google OAuth, Drive v3, and Sheets v4 with backoff and timeouts."""

    def __init__(self, *, timeout_seconds: float = 30.0, max_retries: int = 3) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    def build_authorize_url(self, state: str) -> str:
        client_id = settings.GOOGLE_DRIVE_CLIENT_ID or settings.GOOGLE_OAUTH_CLIENT_ID
        if not client_id:
            raise GoogleDriveApiError("GOOGLE_DRIVE_CLIENT_ID is not configured.", status_code=503)
        params = {
            "client_id": client_id,
            "redirect_uri": settings.GOOGLE_DRIVE_REDIRECT_URI,
            "response_type": "code",
            "scope": " ".join(GOOGLE_DRIVE_SCOPES),
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state,
        }
        return f"{_AUTH_URL}?{urlencode(params)}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        access_token: str | None = None,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                        data=data,
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    delay = float(retry_after) if (retry_after and retry_after.isdigit()) else (0.5 * (2**attempt))
                    delay += random.uniform(0.05, 0.35)
                    await asyncio.sleep(min(delay, 15.0))
                    continue

                if resp.status_code >= 400:
                    retryable = resp.status_code in (429, 500, 502, 503, 504)
                    # Never include token headers or raw customer data in error logs
                    raise GoogleDriveApiError(
                        f"Google API returned HTTP {resp.status_code} for {url.split('?')[0]}",
                        status_code=resp.status_code,
                        retryable=retryable,
                    )
                if not resp.content:
                    return {}
                return resp.json()
            except GoogleDriveApiError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(min(0.5 * (2**attempt) + random.uniform(0.05, 0.25), 10.0))
                    continue
                raise GoogleDriveApiError(
                    f"Google API network/timeout error: {type(exc).__name__}",
                    status_code=504,
                    retryable=True,
                ) from exc
        raise GoogleDriveApiError(f"Google API request failed: {last_exc}", status_code=502, retryable=True)

    async def exchange_code(self, code: str) -> dict[str, Any]:
        client_id = settings.GOOGLE_DRIVE_CLIENT_ID or settings.GOOGLE_OAUTH_CLIENT_ID
        client_secret = settings.GOOGLE_DRIVE_CLIENT_SECRET or settings.GOOGLE_OAUTH_CLIENT_SECRET
        if not client_id or not client_secret:
            raise GoogleDriveApiError("Google Drive OAuth credentials are not configured.", status_code=503)

        tokens = await self._request(
            "POST",
            _TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": settings.GOOGLE_DRIVE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        access_token = tokens.get("access_token", "")
        if not access_token:
            raise GoogleDriveApiError("Google OAuth did not return an access token.", status_code=400)
        userinfo = await self._request("GET", _USERINFO_URL, access_token=access_token)
        return {
            "access_token": access_token,
            "refresh_token": tokens.get("refresh_token", ""),
            "expires_in": int(tokens.get("expires_in", 3600)),
            "scope": tokens.get("scope", ""),
            "email": userinfo.get("email", ""),
            "sub": userinfo.get("sub", ""),
        }

    async def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        client_id = settings.GOOGLE_DRIVE_CLIENT_ID or settings.GOOGLE_OAUTH_CLIENT_ID
        client_secret = settings.GOOGLE_DRIVE_CLIENT_SECRET or settings.GOOGLE_OAUTH_CLIENT_SECRET
        if not client_id or not client_secret:
            raise GoogleDriveApiError("Google Drive OAuth credentials are not configured.", status_code=503)
        if not refresh_token:
            raise GoogleDriveApiError("Missing Google refresh token; reconnect Google Drive.", status_code=401)
        data = await self._request(
            "POST",
            _TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
            },
        )
        if not data.get("access_token"):
            raise GoogleDriveApiError("Failed to refresh Google access token.", status_code=401)
        return {
            "access_token": data["access_token"],
            "expires_in": int(data.get("expires_in", 3600)),
        }

    async def revoke_token(self, token: str) -> None:
        if not token:
            return
        try:
            await self._request("POST", _REVOKE_URL, data={"token": token})
        except GoogleDriveApiError as exc:
            logger.warning("google_token_revoke_warning", status_code=exc.status_code)

    async def list_spreadsheets(
        self,
        access_token: str,
        *,
        q: str | None = None,
        page_token: str | None = None,
        page_size: int = 25,
        include_non_sheets: bool = False,
    ) -> DriveFileListResponse:
        clauses = ["trashed = false"]
        if not include_non_sheets:
            clauses.append(f"mimeType = '{GOOGLE_SHEET_MIME}'")
        if q and q.strip():
            escaped = q.strip().replace("'", "\\'")
            clauses.append(f"name contains '{escaped}'")

        params: dict[str, Any] = {
            "q": " and ".join(clauses),
            "pageSize": max(1, min(page_size, 100)),
            "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,owners(displayName,emailAddress),trashed,webViewLink)",
            "orderBy": "modifiedTime desc",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token

        data = await self._request("GET", _DRIVE_FILES_URL, access_token=access_token, params=params)
        files: list[DriveFileSummary] = []
        for f in data.get("files", []):
            owners = [
                o.get("displayName") or o.get("emailAddress") or ""
                for o in f.get("owners", [])
                if o.get("displayName") or o.get("emailAddress")
            ]
            mime = f.get("mimeType", "")
            files.append(
                DriveFileSummary(
                    file_id=f["id"],
                    name=f.get("name", "Untitled"),
                    mime_type=mime,
                    is_google_sheet=(mime == GOOGLE_SHEET_MIME),
                    modified_time=f.get("modifiedTime"),
                    owners=owners,
                    trashed=bool(f.get("trashed", False)),
                    web_view_link=f.get("webViewLink"),
                )
            )
        return DriveFileListResponse(files=files, next_page_token=data.get("nextPageToken"))

    async def get_spreadsheet_metadata(self, access_token: str, spreadsheet_id: str) -> DriveFileDetail:
        drive_meta = await self._request(
            "GET",
            f"{_DRIVE_FILES_URL}/{spreadsheet_id}",
            access_token=access_token,
            params={
                "fields": "id,name,mimeType,modifiedTime,version,owners(displayName,emailAddress),trashed,webViewLink",
                "supportsAllDrives": "true",
            },
        )
        if drive_meta.get("trashed"):
            raise GoogleDriveApiError(f"Spreadsheet '{spreadsheet_id}' is in Google Drive Trash.", status_code=410)
        mime = drive_meta.get("mimeType", "")
        if mime != GOOGLE_SHEET_MIME:
            raise GoogleDriveApiError(
                f"File '{drive_meta.get('name', spreadsheet_id)}' is '{mime}', not a native Google Sheet.",
                status_code=400,
            )

        sheets_meta = await self._request(
            "GET",
            f"{_SHEETS_BASE_URL}/{spreadsheet_id}",
            access_token=access_token,
            params={"fields": "spreadsheetId,properties.title,sheets.properties(sheetId,title,index,gridProperties)"},
        )
        tabs: list[DriveTabInfo] = []
        for s in sheets_meta.get("sheets", []):
            props = s.get("properties", {})
            grid = props.get("gridProperties", {})
            tabs.append(
                DriveTabInfo(
                    sheet_id=int(props["sheetId"]),
                    title=props.get("title", "Sheet"),
                    index=int(props.get("index", 0)),
                    row_count=int(grid.get("rowCount", 0)),
                    column_count=int(grid.get("columnCount", 0)),
                )
            )
        owners = [
            o.get("displayName") or o.get("emailAddress") or ""
            for o in drive_meta.get("owners", [])
            if o.get("displayName") or o.get("emailAddress")
        ]
        return DriveFileDetail(
            file_id=drive_meta["id"],
            name=drive_meta.get("name") or sheets_meta.get("properties", {}).get("title") or "Untitled",
            mime_type=mime,
            is_google_sheet=True,
            modified_time=drive_meta.get("modifiedTime"),
            owners=owners,
            trashed=False,
            web_view_link=drive_meta.get("webViewLink"),
            tabs=tabs,
        )

    async def read_tab_values(
        self,
        access_token: str,
        spreadsheet_id: str,
        tab_title: str,
        *,
        row_count_hint: int = 0,
        col_count_hint: int = 0,
        chunk_rows: int = 5000,
    ) -> list[list[Any]]:
        """Read evaluated cell values in chunks while preserving native numbers/booleans and enforcing size limits."""
        max_rows = settings.GOOGLE_SHEETS_MAX_ROWS_PER_TAB
        max_cols = settings.GOOGLE_SHEETS_MAX_COLS_PER_TAB
        effective_cols = min(col_count_hint or max_cols, max_cols)
        last_col_a1 = _col_index_to_a1(max(1, effective_cols))
        quoted_title = tab_title.replace("'", "''")

        all_rows: list[list[Any]] = []
        start_row = 1
        total_limit = min(row_count_hint or max_rows, max_rows)

        while start_row <= total_limit:
            end_row = min(start_row + chunk_rows - 1, total_limit)
            a1_range = f"'{quoted_title}'!A{start_row}:{last_col_a1}{end_row}"
            data = await self._request(
                "GET",
                f"{_SHEETS_BASE_URL}/{spreadsheet_id}/values/{a1_range}",
                access_token=access_token,
                params={
                    "majorDimension": "ROWS",
                    "valueRenderOption": "UNFORMATTED_VALUE",
                    "dateTimeRenderOption": "FORMATTED_STRING",
                },
            )
            values = data.get("values") or []
            if not values:
                break
            all_rows.extend(values)
            if len(values) < (end_row - start_row + 1):
                break
            start_row = end_row + 1

        return all_rows

    async def get_changes_start_token(self, access_token: str) -> str:
        data = await self._request(
            "GET",
            f"{_DRIVE_CHANGES_URL}/startPageToken",
            access_token=access_token,
            params={"supportsAllDrives": "true"},
        )
        return str(data["startPageToken"])

    async def list_changes(self, access_token: str, page_token: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            _DRIVE_CHANGES_URL,
            access_token=access_token,
            params={
                "pageToken": page_token,
                "spaces": "drive",
                "includeItemsFromAllDrives": "true",
                "supportsAllDrives": "true",
                "fields": "nextPageToken,newStartPageToken,changes(fileId,removed,time,file(id,name,mimeType,trashed,modifiedTime,version))",
            },
        )

    async def watch_changes(
        self,
        access_token: str,
        *,
        page_token: str,
        channel_id: str,
        address: str,
        webhook_token: str,
        ttl_seconds: int = 86400 * 6,
    ) -> dict[str, Any]:
        exp_ms = int((datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).timestamp() * 1000)
        return await self._request(
            "POST",
            f"{_DRIVE_CHANGES_URL}/watch",
            access_token=access_token,
            params={"pageToken": page_token, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"},
            json_body={
                "id": channel_id,
                "type": "web_hook",
                "address": address,
                "token": webhook_token,
                "expiration": str(exp_ms),
            },
        )

    async def stop_watch_channel(self, access_token: str, *, channel_id: str, resource_id: str) -> None:
        try:
            await self._request(
                "POST",
                "https://www.googleapis.com/drive/v3/channels/stop",
                access_token=access_token,
                json_body={"id": channel_id, "resourceId": resource_id},
            )
        except GoogleDriveApiError as exc:
            logger.warning("google_watch_stop_warning", channel_id=channel_id, status_code=exc.status_code)


google_drive_client = GoogleDriveApiClient()
