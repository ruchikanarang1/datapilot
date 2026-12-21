from __future__ import annotations

import asyncio
import csv
import io
import re
import zipfile

import httpx
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from pydantic import BaseModel

from app.schemas.ingestion import ETLJobStatus, ETLReport
from app.schemas.semantic_memory import PendingReviewQueue, ReviewResolutionRequest
from app.services.ingestion import job_store, resume_ingestion_pipeline, run_ingestion_pipeline
from app.services.ingestion.semantic_evaluator import (
    SemanticQualityReport,
    evaluate_etl_semantic_quality,
)
from app.services.ingestion.semantic_memory import (
    build_pending_review_queue,
    resolve_review_item,
)

router = APIRouter(prefix="/ingestion", tags=["Ingestion"])

_GSHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_GDRIVE_ID_RE = re.compile(r"/file/d/([a-zA-Z0-9-_]+)")


class ImportUrlRequest(BaseModel):
    url: str
    dataset_slug: str = "cloud_sheet"
    source_type: str = "google_sheets"  # google_sheets | google_drive
    use_llm: bool = True


def _resolve_cloud_download_url(raw_url: str, source_type: str) -> tuple[str, str]:
    """Convert a Google Sheets or Google Drive share link into a direct download URL."""
    gs_match = _GSHEET_ID_RE.search(raw_url)
    if gs_match or source_type == "google_sheets":
        if not gs_match:
            raise ValueError("Invalid Google Sheets URL. Expected .../spreadsheets/d/<ID>/...")
        sheet_id = gs_match.group(1)
        return (
            f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx",
            f"google_sheet_{sheet_id[:8]}.xlsx",
        )

    gd_match = _GDRIVE_ID_RE.search(raw_url)
    if gd_match:
        file_id = gd_match.group(1)
        return (
            f"https://drive.google.com/uc?export=download&id={file_id}",
            f"google_drive_{file_id[:8]}.xlsx",
        )

    return raw_url, "remote_data.csv"


@router.post("/upload", response_model=ETLReport)
async def upload_and_ingest(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    dataset_slug: str = Form(default="uploaded_dataset"),
    use_llm: bool = Form(default=True),
):
    """Upload one or more Excel/CSV files and launch the autonomous ETL pipeline (Path B)."""
    if not files:
        raise HTTPException(status_code=400, detail="At least one file must be uploaded.")

    file_payloads: list[tuple[str, bytes]] = []
    for f in files:
        content = await f.read()
        file_payloads.append((f.filename or "upload.xlsx", content))

    report = job_store.create(dataset_slug)
    await job_store.persist(report)
    background_tasks.add_task(
        run_ingestion_pipeline,
        report.job_id,
        file_payloads,
        use_llm=use_llm,
    )
    return report


@router.post("/import-url", response_model=ETLReport)
async def import_from_url(
    payload: ImportUrlRequest,
    background_tasks: BackgroundTasks,
):
    """Fetch a Google Sheet, Google Drive file, or CSV/Excel URL and run the ETL pipeline."""
    try:
        download_url, filename = _resolve_cloud_download_url(payload.url, payload.source_type)
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            resp = await client.get(download_url)
            resp.raise_for_status()
            content = resp.content
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not fetch cloud file (ensure link sharing is 'Anyone with the link'): {exc}",
        ) from exc

    report = job_store.create(payload.dataset_slug)
    await job_store.persist(report)
    background_tasks.add_task(
        run_ingestion_pipeline,
        report.job_id,
        [(filename, content)],
        use_llm=payload.use_llm,
    )
    return report


@router.get("/jobs", response_model=list[ETLReport])
async def list_ingestion_jobs():
    """List all ingestion jobs and their current status (persisted across restarts)."""
    return await job_store.load_persisted_jobs()


@router.get("/jobs/{job_id}", response_model=ETLReport)
async def get_ingestion_job(job_id: str):
    """Poll the status, schema blueprint, and audit report for an ingestion job."""
    report = job_store.get(job_id)
    if report is None:
        await job_store.load_persisted_jobs()
        report = job_store.get(job_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
    return report


@router.get("/jobs/{job_id}/stream")
async def stream_ingestion_job(job_id: str):
    """Stream live ETL observability events via Server-Sent Events (SSE)."""
    if job_store.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")

    async def event_generator():
        last_sent = -1
        last_status = None
        while True:
            current = job_store.get(job_id)
            if current is None:
                break
            if len(current.events) != last_sent or current.status != last_status:
                last_sent = len(current.events)
                last_status = current.status
                yield f"data: {current.model_dump_json()}\n\n"
            if current.status in (ETLJobStatus.COMPLETED, ETLJobStatus.FAILED, ETLJobStatus.PAUSED):
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


class ResumeJobRequest(BaseModel):
    use_llm: bool = True


@router.post("/jobs/{job_id}/resume", response_model=ETLReport)
async def resume_ingestion_job(
    job_id: str,
    payload: ResumeJobRequest,
    background_tasks: BackgroundTasks,
):
    """Resume a paused or failed ingestion job from Stage 3."""
    report = job_store.get(job_id)
    if report is None:
        await job_store.load_persisted_jobs()
        report = job_store.get(job_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
    if job_store.get_stage2_checkpoint(job_id) is None:
        raise HTTPException(
            status_code=400,
            detail="Cannot resume because the server restarted and cleared the in-memory Stage 2 data. Please re-upload the file.",
        )

    report.status = ETLJobStatus.MODELING
    background_tasks.add_task(
        resume_ingestion_pipeline,
        job_id,
        use_llm=payload.use_llm,
    )
    return report


@router.get("/jobs/{job_id}/download/{fmt}")
async def download_cleaned_dataset(job_id: str, fmt: str):
    """Download the final cleaned & normalized datasheet as Excel (.xlsx) or CSV."""
    report = job_store.get(job_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")

    prepared = job_store.get_prepared(job_id)
    if not prepared:
        raise HTTPException(status_code=400, detail="Cleaned dataset is not ready yet.")

    fmt_lower = fmt.lower()
    if fmt_lower in ("excel", "xlsx"):
        wb = Workbook()
        wb.remove(wb.active)
        for item in prepared:
            ws = wb.create_sheet(title=item.spec.table_name[:31])
            ws.append(item.dataframe.columns)
            for row in item.dataframe.iter_rows():
                ws.append(list(row))
        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{report.dataset_slug}_cleaned.xlsx"'},
        )

    if fmt_lower == "csv":
        if len(prepared) == 1:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(prepared[0].dataframe.columns)
            for row in prepared[0].dataframe.iter_rows():
                writer.writerow(list(row))
            return Response(
                content=buf.getvalue(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{prepared[0].spec.table_name}.csv"'},
            )

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in prepared:
                c_buf = io.StringIO()
                writer = csv.writer(c_buf)
                writer.writerow(item.dataframe.columns)
                for row in item.dataframe.iter_rows():
                    writer.writerow(list(row))
                zf.writestr(f"{item.spec.table_name}.csv", c_buf.getvalue())
        return Response(
            content=zip_buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{report.dataset_slug}_cleaned_csv.zip"'},
        )

    raise HTTPException(status_code=400, detail="Unsupported format. Use: excel or csv.")


async def _get_report_or_404(job_id: str) -> ETLReport:
    report = job_store.get(job_id)
    if report is None:
        await job_store.load_persisted_jobs()
        report = job_store.get(job_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
    return report


@router.get("/jobs/{job_id}/reviews", response_model=PendingReviewQueue)
async def get_pending_reviews(job_id: str):
    """Return all unresolved grains, speculative FKs, entity matches, and ambiguous columns."""
    report = await _get_report_or_404(job_id)
    return build_pending_review_queue(report)


@router.post("/jobs/{job_id}/reviews/{item_id}")
async def submit_review_resolution(
    job_id: str,
    item_id: str,
    payload: ReviewResolutionRequest,
    workspace_id: str = "default",
):
    """Confirm or reject a pending review item and persist to workspace SemanticMemory."""
    report = await _get_report_or_404(job_id)
    try:
        memory, persistence = await resolve_review_item(
            report, item_id, payload, workspace_id=workspace_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    await job_store.persist(report)
    return {
        "memory": memory.model_dump(mode="json"),
        "persistence": persistence.model_dump(mode="json"),
        "remaining_queue": build_pending_review_queue(report).model_dump(mode="json"),
    }


@router.get("/jobs/{job_id}/semantic-quality", response_model=SemanticQualityReport)
async def get_semantic_quality(job_id: str):
    """Return Phase 2.6 semantic quality score, readiness verdict, and governance recommendations."""
    report = await _get_report_or_404(job_id)
    return evaluate_etl_semantic_quality(report)
