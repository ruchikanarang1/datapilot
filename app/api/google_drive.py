from __future__ import annotations

import re
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from fastapi.responses import RedirectResponse

from app.api.auth import get_current_user
from app.schemas.auth import UserPublic
from app.schemas.google_drive import (
    DriveFileDetail,
    DriveFileListResponse,
    GoogleAccountConnectionPublic,
    GoogleSheetConnectionPublic,
    GoogleSheetConnectRequest,
    GoogleSheetUpdateRequest,
    GoogleSyncStatus,
)
from app.services.integrations.google_drive_client import (
    GoogleDriveApiError,
    create_oauth_state,
    google_drive_client,
    verify_oauth_state,
)
from app.services.integrations.google_drive_store import google_drive_store
from app.services.integrations.google_drive_sync import (
    get_valid_access_token,
    google_drive_sync_worker,
    process_drive_changes_for_account,
    setup_watch_channel_for_account,
)

router = APIRouter(prefix="/integrations/google", tags=["Google Drive Integration"])


def _safe_schema_name(slug: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", slug).strip("_").lower() or "gsheet"
    return f"ds_{clean[:40]}_{uuid4().hex[:6]}"


@router.get("/authorize")
async def authorize_google_drive(current_user: UserPublic = Depends(get_current_user)):
    """Return the Google OAuth consent URL with CSRF state bound to the current user & workspace."""
    state = create_oauth_state(user_id=current_user.user_id, workspace=current_user.workspace)
    try:
        url = google_drive_client.build_authorize_url(state)
        return {"authorize_url": url}
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/callback")
async def google_drive_callback(
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
):
    """Handle Google OAuth callback, encrypt & store tokens, register Drive watch channel, and redirect."""
    if error:
        return RedirectResponse(url=f"/?google_drive_error={error}", status_code=302)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state parameter.")

    try:
        claims = verify_oauth_state(state)
        token_data = await google_drive_client.exchange_code(code)
        start_page_token = await google_drive_client.get_changes_start_token(token_data["access_token"])
        account = await google_drive_store.upsert_account(
            user_id=claims["sub"],
            workspace=claims["workspace"],
            google_email=token_data.get("email") or "google-user",
            google_sub=token_data.get("sub") or token_data.get("email") or uuid4().hex,
            scopes=token_data.get("scope", "").split(),
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token", ""),
            expires_in=token_data.get("expires_in", 3600),
            changes_page_token=start_page_token,
        )
        try:
            await setup_watch_channel_for_account(account.account_id)
        except Exception:
            pass
        return RedirectResponse(url=f"/?google_drive_connected={account.account_id}", status_code=302)
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/accounts", response_model=list[GoogleAccountConnectionPublic])
async def list_google_accounts(current_user: UserPublic = Depends(get_current_user)):
    return await google_drive_store.list_accounts(
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )


@router.delete("/accounts/{account_id}")
async def disconnect_google_account(
    account_id: str,
    current_user: UserPublic = Depends(get_current_user),
):
    rec = await google_drive_store.get_account_record(
        account_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if rec is None:
        raise HTTPException(status_code=404, detail="Google Drive account not found.")
    old_channels = await google_drive_store.list_active_watch_channels_for_account(account_id)
    acc_token = rec.get("access_token") or ""
    if acc_token:
        for ch in old_channels:
            await google_drive_client.stop_watch_channel(acc_token, channel_id=ch["channel_id"], resource_id=ch["resource_id"])
    await google_drive_client.revoke_token(rec.get("refresh_token") or acc_token)
    await google_drive_store.disconnect_account(
        account_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    return {"disconnected": account_id}


@router.get("/drive/files", response_model=DriveFileListResponse)
async def browse_drive_files(
    account_id: str,
    q: str | None = None,
    page_token: str | None = None,
    page_size: int = 25,
    include_non_sheets: bool = False,
    current_user: UserPublic = Depends(get_current_user),
):
    rec = await google_drive_store.get_account_record(
        account_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if rec is None or rec["status"] == "disconnected":
        raise HTTPException(status_code=404, detail="Google Drive account not connected.")
    try:
        token = await get_valid_access_token(account_id)
        return await google_drive_client.list_spreadsheets(
            token,
            q=q,
            page_token=page_token,
            page_size=page_size,
            include_non_sheets=include_non_sheets,
        )
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/drive/files/{file_id}", response_model=DriveFileDetail)
async def get_drive_file_detail(
    file_id: str,
    account_id: str,
    current_user: UserPublic = Depends(get_current_user),
):
    rec = await google_drive_store.get_account_record(
        account_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if rec is None or rec["status"] == "disconnected":
        raise HTTPException(status_code=404, detail="Google Drive account not connected.")
    try:
        token = await get_valid_access_token(account_id)
        return await google_drive_client.get_spreadsheet_metadata(token, file_id)
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/sheets/connect", response_model=list[GoogleSheetConnectionPublic])
async def connect_google_sheets(
    payload: GoogleSheetConnectRequest,
    background_tasks: BackgroundTasks,
    current_user: UserPublic = Depends(get_current_user),
):
    rec = await google_drive_store.get_account_record(
        payload.account_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if rec is None or rec["status"] == "disconnected":
        raise HTTPException(status_code=404, detail="Google Drive account not connected.")

    try:
        token = await get_valid_access_token(payload.account_id)
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    created: list[GoogleSheetConnectionPublic] = []
    for sel in payload.spreadsheets:
        try:
            detail = await google_drive_client.get_spreadsheet_metadata(token, sel.spreadsheet_id)
        except GoogleDriveApiError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        tabs = (
            [t for t in detail.tabs if t.sheet_id in set(sel.tab_ids)]
            if sel.tab_ids
            else detail.tabs
        )
        slug = sel.dataset_slug or re.sub(r"[^a-zA-Z0-9]+", "_", detail.name).strip("_").lower() or "google_sheet"
        conn_obj = await google_drive_store.create_or_get_sheet_connection(
            account_id=payload.account_id,
            user_id=current_user.user_id,
            workspace=current_user.workspace,
            spreadsheet_id=detail.file_id,
            spreadsheet_name=detail.name,
            selected_tab_ids=[t.sheet_id for t in tabs],
            selected_tab_names=[t.title for t in tabs],
            dataset_slug=slug,
            target_schema=_safe_schema_name(slug),
        )
        created.append(conn_obj)
        background_tasks.add_task(
            google_drive_sync_worker.sync_connection,
            conn_obj.connection_id,
            use_llm=payload.use_llm,
            force=True,
        )
    return created


@router.get("/sheets/connections", response_model=list[GoogleSheetConnectionPublic])
async def list_sheet_connections(current_user: UserPublic = Depends(get_current_user)):
    return await google_drive_store.list_sheet_connections(
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )


@router.get("/sheets/connections/{connection_id}", response_model=GoogleSheetConnectionPublic)
async def get_sheet_connection(
    connection_id: str,
    current_user: UserPublic = Depends(get_current_user),
):
    conn_obj = await google_drive_store.get_sheet_connection(
        connection_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if conn_obj is None:
        raise HTTPException(status_code=404, detail="Google Sheet connection not found.")
    return conn_obj


@router.post("/sheets/connections/{connection_id}/sync")
async def trigger_manual_sheet_sync(
    connection_id: str,
    background_tasks: BackgroundTasks,
    use_llm: bool = True,
    current_user: UserPublic = Depends(get_current_user),
):
    conn_obj = await google_drive_store.get_sheet_connection(
        connection_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if conn_obj is None:
        raise HTTPException(status_code=404, detail="Google Sheet connection not found.")
    await google_drive_store.mark_connection_dirty(connection_id)
    background_tasks.add_task(
        google_drive_sync_worker.sync_connection,
        connection_id,
        use_llm=use_llm,
        force=True,
    )
    return {"connection_id": connection_id, "status": "sync_queued"}


@router.patch("/sheets/connections/{connection_id}", response_model=GoogleSheetConnectionPublic)
async def update_sheet_connection(
    connection_id: str,
    payload: GoogleSheetUpdateRequest,
    current_user: UserPublic = Depends(get_current_user),
):
    conn_obj = await google_drive_store.get_sheet_connection(
        connection_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if conn_obj is None:
        raise HTTPException(status_code=404, detail="Google Sheet connection not found.")
    selected_tab_ids: list[int] | None = None
    selected_tab_names: list[str] | None = None
    if payload.selected_tab_ids is not None:
        token = await get_valid_access_token(conn_obj.account_id)
        detail = await google_drive_client.get_spreadsheet_metadata(token, conn_obj.spreadsheet_id)
        tabs = [t for t in detail.tabs if t.sheet_id in set(payload.selected_tab_ids)]
        selected_tab_ids = [t.sheet_id for t in tabs]
        selected_tab_names = [t.title for t in tabs]
    updated = await google_drive_store.update_sheet_connection_settings(
        connection_id,
        selected_tab_ids=selected_tab_ids,
        selected_tab_names=selected_tab_names,
        sync_enabled=payload.sync_enabled,
    )
    assert updated is not None
    return updated


@router.delete("/sheets/connections/{connection_id}")
async def disconnect_sheet_connection(
    connection_id: str,
    current_user: UserPublic = Depends(get_current_user),
):
    conn_obj = await google_drive_store.get_sheet_connection(
        connection_id,
        user_id=current_user.user_id,
        workspace=current_user.workspace,
    )
    if conn_obj is None:
        raise HTTPException(status_code=404, detail="Google Sheet connection not found.")
    await google_drive_store.disconnect_sheet_connection(connection_id)
    return {"disconnected": connection_id}


@router.post("/drive/webhook")
async def receive_drive_webhook(
    x_goog_channel_id: str = Header(default=""),
    x_goog_resource_id: str = Header(default=""),
    x_goog_channel_token: str = Header(default=""),
    x_goog_resource_state: str = Header(default=""),
):
    """Validate Google Drive push notification and durably record changes before returning 200 OK."""
    if not x_goog_channel_id or not x_goog_resource_id or not x_goog_channel_token:
        raise HTTPException(status_code=400, detail="Missing Google Drive webhook headers.")
    account_id = await google_drive_store.validate_webhook_channel(
        channel_id=x_goog_channel_id,
        resource_id=x_goog_resource_id,
        webhook_token=x_goog_channel_token,
    )
    if account_id is None:
        raise HTTPException(status_code=401, detail="Invalid or inactive Google Drive watch channel.")
    if x_goog_resource_state == "sync":
        return {"ok": True, "state": "sync_acknowledged"}
    try:
        recorded = await process_drive_changes_for_account(account_id)
    except GoogleDriveApiError as exc:
        raise HTTPException(status_code=503 if exc.retryable else exc.status_code, detail=str(exc)) from exc
    return {"ok": True, "account_id": account_id, "changes_recorded": recorded}
