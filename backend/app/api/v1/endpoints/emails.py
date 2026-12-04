"""
Emails API endpoints (Presentation Layer).

Provides:
  - GET    /              — List emails with filters & pagination
  - GET    /stats         — Email processing statistics
  - POST   /upload        — Upload .eml file for parsing (admin)
  - POST   /sync          — Fetch new emails from IMAP now (admin; the inbox Sync button)
  - GET    /test-pipeline — Same as /sync (admin; 404 in production)
  - GET    /test-poll     — Trigger Celery poll task (admin; 404 in production)
  - GET    /{email_id}    — Email detail + bodies, attachments, parsed data
  - GET    /{email_id}/attachments/{attachment_id} — Download stored file
  - PATCH  /{email_id}    — Update email status/fields (admin)
  - POST   /{email_id}/approve   — Approve a reviewed email
  - POST   /{email_id}/reject    — Reject with reason
  - POST   /{email_id}/reprocess — Re-run through pipeline (admin)

Suppliers only see emails assigned to them or that one of their POs came from;
anything else answers 404.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile, File
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func, select, case, desc, cast, String, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import CodedHTTPException
from app.api.v1.deps import CurrentUser, get_current_user, is_admin, require_admin
from app.db.session import get_db
from app.models.email_attachment import EmailAttachment
from app.models.email_message import EmailRecord
from app.models.enums import UserRole
from app.models.parsed_data import ParsedData
from app.models.purchase_order import PurchaseOrder
from app.models.supplier import Supplier
from app.core.config import get_settings

logger = logging.getLogger(__name__)

router = APIRouter()


# ─── Pydantic Schemas ───────────────────────────────────────────
class EmailListItem(BaseModel):
    id: str
    company_id: str
    from_address: Optional[str] = None
    to_address: Optional[str] = None
    subject: Optional[str] = None
    status: Optional[str] = None
    email_type: Optional[str] = None
    direction: Optional[str] = None
    received_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    error_message: Optional[str] = None

    model_config = {"from_attributes": True}


class ParsedDataResponse(BaseModel):
    id: str
    parser_used: Optional[str] = None
    raw_extracted: Optional[dict] = None
    normalized: Optional[dict] = None
    validation_errors: Optional[list] = None
    po_number_extracted: Optional[str] = None
    supplier_id_extracted: Optional[str] = None
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class EmailAttachmentResponse(BaseModel):
    id: str
    filename: Optional[str] = None
    content_type: Optional[str] = None
    file_size: Optional[int] = None
    is_original: bool = False
    created_at: Optional[datetime] = None


class EmailDetailResponse(BaseModel):
    id: str
    company_id: str
    from_address: Optional[str] = None
    to_address: Optional[str] = None
    subject: Optional[str] = None
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    message_id: Optional[str] = None
    status: Optional[str] = None
    email_type: Optional[str] = None
    direction: Optional[str] = None
    received_at: Optional[datetime] = None
    fetched_at: Optional[datetime] = None
    processed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    error_message: Optional[str] = None
    retry_count: int = 0
    attachments: list[EmailAttachmentResponse] = []
    parsed_data: list[ParsedDataResponse] = []
    # XML company info (extracted from first parsed_data entry)
    xml_legal_name: Optional[str] = None
    xml_iungo_email_address: Optional[str] = None
    xml_transmission_date: Optional[str] = None

    model_config = {"from_attributes": True}


class EmailUpdateRequest(BaseModel):
    status: Optional[str] = None
    email_type: Optional[str] = None
    error_message: Optional[str] = None


class RejectRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000)


class PaginatedEmailResponse(BaseModel):
    items: list[EmailListItem]
    total: int
    page: int
    per_page: int
    pages: int


class EmailStatsResponse(BaseModel):
    total: int = 0
    queued: int = 0
    processing: int = 0
    parsed: int = 0
    review: int = 0
    committed: int = 0
    rejected: int = 0
    error: int = 0


# ─── Helpers ────────────────────────────────────────────────────


def _extract_xml_field(
    parsed_items: list,
    field_name: str,
    record: Optional[EmailRecord] = None,
) -> Optional[str]:
    """Extract a named field from the first parsed_data entry's raw_extracted JSON.
    
    For 'legal_name', also falls back to 'buyer_name' for backward compatibility.
    For 'iungo_email_address', also checks the email body text/html for @iungomail.com if missing.
    """
    fallbacks = {"legal_name": ["buyer_name"]}
    keys_to_try = [field_name] + fallbacks.get(field_name, [])
    
    for pd in parsed_items:
        raw = getattr(pd, "raw_extracted", None)
        if isinstance(raw, dict):
            for key in keys_to_try:
                val = raw.get(key)
                if val and isinstance(val, str) and val.strip():
                    return val.strip()

    if field_name == "iungo_email_address" and record:
        text = f"{record.body_text or ''} {record.body_html or ''}"
        m = re.search(r'([a-zA-Z0-9._%+-]+@(?:[a-zA-Z0-9-]+\.)?iungomail\.com)', text, re.IGNORECASE)
        if m:
            return m.group(1).strip()

    if field_name == "transmission_date" and record:
        text = f"{record.body_text or ''} {record.body_html or ''}"
        m = re.search(r'<TransmissionDate>(.*?)</TransmissionDate>', text, re.IGNORECASE)
        if m:
            return m.group(1).strip()

    return None


# ─── GET / — List Emails ────────────────────────────────────────

@router.get("", response_model=PaginatedEmailResponse)
@router.get("/", response_model=PaginatedEmailResponse, include_in_schema=False)
async def list_emails(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    status: Optional[str] = Query(None, description="Filter by status"),
    email_type: Optional[str] = Query(None, description="Filter by type"),
    search: Optional[str] = Query(None, description="Search subject, sender, PO number, or vendor code"),
    po_number: Optional[str] = Query(None, description="Filter explicitly by PO number"),
    vendor_code: Optional[str] = Query(None, description="Filter explicitly by vendor/supplier code"),
    company_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
):
    """List emails with optional filters (including PO number and vendor code search) and pagination."""
    query = select(EmailRecord).where(
        EmailRecord.email_type != "ASN_DISPATCH",
        EmailRecord.direction != "OUTBOUND",
    )

    # Scoping for supplier role: suppliers only see their own emails
    if current_user.role == UserRole.SUPPLIER:
        supp_conditions = []
        if current_user.supplier_id:
            supp_conditions.append(EmailRecord.supplier_id == current_user.supplier_id)
            po_subq = select(PurchaseOrder.source_email_id).where(
                PurchaseOrder.supplier_id == current_user.supplier_id
            )
            supp_conditions.append(EmailRecord.id.in_(po_subq))
        if current_user.supplier_code:
            v_code = current_user.supplier_code
            parsed_subq = select(ParsedData.email_record_id).where(
                (ParsedData.supplier_id_extracted == v_code)
                | cast(ParsedData.raw_extracted, String).ilike(f"%{v_code}%")
            )
            supp_conditions.append(EmailRecord.id.in_(parsed_subq))
        if supp_conditions:
            query = query.where(or_(*supp_conditions))
        else:
            query = query.where(EmailRecord.id.is_(None))

    if company_id:
        query = query.where(EmailRecord.company_id == company_id)
    if status:
        query = query.where(EmailRecord.status == status.upper())
    if email_type:
        query = query.where(EmailRecord.email_type == email_type)

    if po_number:
        po_filter = f"%{po_number}%"
        parsed_po_subq = select(ParsedData.email_record_id).where(
            ParsedData.po_number_extracted.ilike(po_filter)
            | cast(ParsedData.raw_extracted, String).ilike(po_filter)
        )
        po_subq = select(PurchaseOrder.source_email_id).where(
            PurchaseOrder.po_number.ilike(po_filter)
        )
        query = query.where(
            EmailRecord.subject.ilike(po_filter)
            | EmailRecord.body_html.ilike(po_filter)
            | EmailRecord.body_text.ilike(po_filter)
            | EmailRecord.id.in_(parsed_po_subq)
            | EmailRecord.id.in_(po_subq)
        )

    if vendor_code:
        v_filter = f"%{vendor_code}%"
        supp_ids_subq = select(Supplier.id).where(
            Supplier.supplier_code.ilike(v_filter)
            | Supplier.name.ilike(v_filter)
        )
        parsed_v_subq = select(ParsedData.email_record_id).where(
            ParsedData.supplier_id_extracted.ilike(v_filter)
            | cast(ParsedData.raw_extracted, String).ilike(v_filter)
        )
        po_supp_subq = select(PurchaseOrder.source_email_id).where(
            PurchaseOrder.supplier_id.in_(supp_ids_subq)
        )
        query = query.where(
            EmailRecord.from_address.ilike(v_filter)
            | EmailRecord.body_html.ilike(v_filter)
            | EmailRecord.body_text.ilike(v_filter)
            | EmailRecord.supplier_id.in_(supp_ids_subq)
            | EmailRecord.id.in_(parsed_v_subq)
            | EmailRecord.id.in_(po_supp_subq)
        )

    if search:
        search_filter = f"%{search}%"
        supp_ids_subq = select(Supplier.id).where(
            Supplier.supplier_code.ilike(search_filter)
            | Supplier.name.ilike(search_filter)
        )
        parsed_subq = select(ParsedData.email_record_id).where(
            ParsedData.po_number_extracted.ilike(search_filter)
            | ParsedData.supplier_id_extracted.ilike(search_filter)
            | cast(ParsedData.raw_extracted, String).ilike(search_filter)
        )
        po_subq = select(PurchaseOrder.source_email_id).where(
            PurchaseOrder.po_number.ilike(search_filter)
            | PurchaseOrder.client_code.ilike(search_filter)
            | PurchaseOrder.style_number.ilike(search_filter)
            | PurchaseOrder.description.ilike(search_filter)
            | cast(PurchaseOrder.extra_data, String).ilike(search_filter)
        )

        query = query.where(
            EmailRecord.subject.ilike(search_filter)
            | EmailRecord.from_address.ilike(search_filter)
            | EmailRecord.to_address.ilike(search_filter)
            | EmailRecord.body_html.ilike(search_filter)
            | EmailRecord.body_text.ilike(search_filter)
            | EmailRecord.supplier_id.in_(supp_ids_subq)
            | EmailRecord.id.in_(parsed_subq)
            | EmailRecord.id.in_(po_subq)
        )

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.order_by(desc(EmailRecord.received_at))
    query = query.offset((page - 1) * per_page).limit(per_page)

    result = await db.execute(query)
    records = result.scalars().all()

    pages = max(1, (total + per_page - 1) // per_page)

    return PaginatedEmailResponse(
        items=[
            EmailListItem(
                id=str(r.id),
                company_id=str(r.company_id),
                from_address=r.from_address,
                to_address=r.to_address,
                subject=r.subject,
                status=r.status,
                email_type=r.email_type,
                direction=r.direction,
                received_at=r.received_at,
                created_at=r.created_at,
                error_message=r.error_message,
            )
            for r in records
        ],
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


# ─── GET /stats — Email Statistics ──────────────────────────────

@router.get("/stats", response_model=EmailStatsResponse)
async def email_stats(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    company_id: Optional[str] = Query(None),
):
    """Get email processing statistics broken down by status."""
    query = select(
        func.count().label("total"),
        func.count().filter(EmailRecord.status == "QUEUED").label("queued"),
        func.count().filter(EmailRecord.status == "PROCESSING").label("processing"),
        func.count().filter(EmailRecord.status == "PARSED").label("parsed"),
        func.count().filter(EmailRecord.status == "REVIEW").label("review"),
        func.count().filter(EmailRecord.status == "COMMITTED").label("committed"),
        func.count().filter(EmailRecord.status == "REJECTED").label("rejected"),
        func.count().filter(EmailRecord.status == "ERROR").label("error"),
    ).where(
        EmailRecord.email_type != "ASN_DISPATCH",
        EmailRecord.direction != "OUTBOUND",
    )

    if current_user.role == UserRole.SUPPLIER:
        supp_conditions = []
        if current_user.supplier_id:
            supp_conditions.append(EmailRecord.supplier_id == current_user.supplier_id)
            po_subq = select(PurchaseOrder.source_email_id).where(
                PurchaseOrder.supplier_id == current_user.supplier_id
            )
            supp_conditions.append(EmailRecord.id.in_(po_subq))
        if current_user.supplier_code:
            v_code = current_user.supplier_code
            parsed_subq = select(ParsedData.email_record_id).where(
                (ParsedData.supplier_id_extracted == v_code)
                | cast(ParsedData.raw_extracted, String).ilike(f"%{v_code}%")
            )
            supp_conditions.append(EmailRecord.id.in_(parsed_subq))
        if supp_conditions:
            query = query.where(or_(*supp_conditions))
        else:
            query = query.where(EmailRecord.id.is_(None))

    if company_id:
        query = query.where(EmailRecord.company_id == company_id)

    result = await db.execute(query)
    row = result.one()

    return EmailStatsResponse(
        total=row.total,
        queued=row.queued,
        processing=row.processing,
        parsed=row.parsed,
        review=row.review,
        committed=row.committed,
        rejected=row.rejected,
        error=row.error,
    )


# ─── POST /upload — Upload .eml File ────────────────────────────

@router.post("/upload", dependencies=[Depends(require_admin)])
async def upload_email(
    file: UploadFile = File(...),
    company_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Upload a .eml or raw .xml file, parse it, and save results to DB."""
    import uuid
    from app.email.mime_decoder import decode, DecodedEmail, Attachment
    from app.email.classifier import classify, ClassificationResult, EmailFormat
    from app.email.parsers import parse
    from app.email.parsers.xml_parser import parse_xml_all
    from app.services.email_service import process_and_save

    settings = get_settings()
    resolved_company_id = (
        company_id
        or settings.DEFAULT_COMPANY_ID
        or os.getenv("DEFAULT_COMPANY_ID")
    )
    if not resolved_company_id:
        raise HTTPException(status_code=400, detail="company_id is required")

    raw_bytes = await file.read()
    fname = (file.filename or "").lower()
    is_xml = (
        fname.endswith(".xml")
        or raw_bytes.strip().startswith(b"<?xml")
        or b"<SdDataSlice" in raw_bytes[:300]
    )

    if is_xml:
        parsed_pos = parse_xml_all(raw_bytes, file.filename or "upload.xml")
        po_nums = [p.po_number for p in parsed_pos if p.po_number]
        decoded = DecodedEmail(
            message_id=f"<xml-upload-{uuid.uuid4().hex[:12]}@asn.portal>",
            from_address="edi@orders.buyer.org",
            to_address="orders@sirio.lk",
            subject=f"XML Import - {file.filename} (PO: {', '.join(po_nums) if po_nums else 'Unknown'})",
            body_text=f"Direct XML upload of {file.filename} containing {len(parsed_pos)} purchase order(s).",
            raw=raw_bytes,
            attachments=[
                Attachment(
                    filename=file.filename or "uploaded.xml",
                    content_type="application/xml",
                    payload=raw_bytes,
                )
            ],
        )
        classification = ClassificationResult(
            format=EmailFormat.XML_ATTACHMENT,
            xml_attachment_indices=[0],
            confidence="high",
            reason="Direct XML upload",
        )
    else:
        decoded = decode(raw_bytes)
        classification = classify(decoded)
        parsed_pos = parse(decoded, classification)

    result = await process_and_save(
        db, decoded, classification, parsed_pos, resolved_company_id
    )

    return {
        "status": "ok",
        "filename": file.filename,
        "subject": decoded.subject,
        "format": classification.format.value,
        "po_count": len(parsed_pos),
        "pos": [p.po_number for p in parsed_pos],
        "db": result,
    }


# ─── GET /test-pipeline — Test Full Pipeline ────────────────────

def _not_in_production() -> None:
    """Developer tools answer 404 in production."""
    if (get_settings().ENVIRONMENT or "").lower() == "production":
        raise HTTPException(status_code=404, detail="Not Found")


# ─── POST /sync — Fetch New Emails Now ───────────────────────────

@router.post("/sync", dependencies=[Depends(require_admin)])
async def sync_mailbox(
    company_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Fetch new order emails from the IMAP mailbox now (the inbox's Sync button)."""
    return await _run_mailbox_sync(db, company_id)


@router.get("/test-pipeline", dependencies=[Depends(_not_in_production), Depends(require_admin)])
async def test_pipeline(
    company_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Developer tool: same as POST /sync. Not available in production."""
    return await _run_mailbox_sync(db, company_id)


async def _run_mailbox_sync(db: AsyncSession, company_id: Optional[str]) -> dict:
    """The full IMAP → parse → DB pipeline (no Celery)."""
    from app.email.imap_client import IMAPClient, IMAPConfig
    from app.email.mime_decoder import decode
    from app.email.classifier import classify, validate_order_email
    from app.email.parsers import parse
    from app.services.email_service import process_and_save

    settings = get_settings()

    resolved_company_id = (
        company_id
        or settings.DEFAULT_COMPANY_ID
        or os.getenv("DEFAULT_COMPANY_ID")
    )
    if not resolved_company_id:
        raise HTTPException(status_code=400, detail="company_id is required")

    if not settings.IMAP_USERNAME or not settings.IMAP_PASSWORD:
        raise HTTPException(status_code=400, detail="IMAP credentials not configured")

    config = IMAPConfig(
        host=settings.IMAP_HOST,
        port=settings.IMAP_PORT,
        username=settings.IMAP_USERNAME,
        password=settings.IMAP_PASSWORD,
        mailbox=settings.IMAP_MAILBOX,
        use_ssl=settings.IMAP_USE_SSL,
    )

    # Fetch existing Message-IDs so emails already ingested aren't fetched again,
    # but any new/unseen emails or emails opened in Gmail are reliably fetched.
    stmt = select(EmailRecord.message_id).where(EmailRecord.message_id.isnot(None))
    db_res = await db.execute(stmt)
    existing_message_ids = {m.strip() for m in db_res.scalars().all() if m}

    results = []
    with IMAPClient(config) as client:
        raw_emails = client.fetch_unprocessed(
            existing_message_ids=existing_message_ids,
            limit=25,
            scan_depth=50,
        )

        for raw in raw_emails:
            decoded = decode(raw.raw)
            is_valid, val_reason, classification = validate_order_email(decoded)
            if not is_valid:
                logger.info(
                    "test_pipeline: Skipping non-order email UID %s: %s",
                    raw.uid,
                    val_reason,
                )
                client.mark_as_read(raw.uid)
                continue

            parsed_pos = parse(decoded, classification)

            # Skip persistence if no POs were found and there are no XML attachments
            if not parsed_pos and not classification.xml_attachment_indices:
                logger.info(
                    "test_pipeline: Skipping non-XML email with 0 POs: subject=%r",
                    decoded.subject,
                )
                client.mark_as_read(raw.uid)
                continue

            try:
                db_result = await process_and_save(
                    db, decoded, classification, parsed_pos, resolved_company_id
                )
                client.mark_as_read(raw.uid)
            except Exception as e:
                logger.exception("Failed to process email UID %s: %s", raw.uid, e)
                db_result = {"error": str(e)}

            results.append({
                "subject": decoded.subject,
                "from": decoded.from_address,
                "format": classification.format.value,
                "po_count": len(parsed_pos),
                "pos": [
                    {
                        "po_number": po.po_number,
                        "items": len(po.line_items),
                        "qty": po.total_quantity,
                    }
                    for po in parsed_pos
                ],
                "db": db_result,
            })

    return {
        "status": "ok",
        "emails_processed": len(raw_emails),
        "results": results,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ─── GET /test-poll — Trigger Celery Task ────────────────────────

@router.get("/test-poll", dependencies=[Depends(_not_in_production), Depends(require_admin)])
async def test_poll():
    """Trigger the Celery email polling task."""
    try:
        from app.tasks.email_tasks import poll_mailboxes
        task = poll_mailboxes.delay()
        return {"status": "queued", "task_id": str(task.id)}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


async def _may_open_email(db: AsyncSession, user: CurrentUser, record: EmailRecord) -> bool:
    """
    Admins may open every email. A supplier may open an email assigned to it, or one
    that one of its POs came from (emails stay unassigned when the supplier was
    onboarded after the PO arrived). Unassigned emails with no PO of theirs: no.
    """
    if is_admin(user):
        return True
    if not user.supplier_id:
        return False
    if record.supplier_id == user.supplier_id:
        return True
    linked = await db.execute(
        select(PurchaseOrder.id)
        .where(
            PurchaseOrder.source_email_id == record.id,
            PurchaseOrder.supplier_id == user.supplier_id,
        )
        .limit(1)
    )
    return linked.first() is not None


# ─── GET /{email_id} — Email Detail ─────────────────────────────

@router.get("/{email_id}", response_model=EmailDetailResponse)
async def get_email(
    email_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get full email detail: bodies, stored attachments, and parsed data."""
    from app.services.email_service import (
        ORIGINAL_EML_CONTENT_TYPE,
        ORIGINAL_EML_FILENAME,
    )

    result = await db.execute(
        select(EmailRecord).where(EmailRecord.id == email_id)
    )
    record = result.scalar_one_or_none()
    if not record:
        raise CodedHTTPException(code="EMAIL_NOT_FOUND", status_code=404, detail="Email not found")

    if not await _may_open_email(db, current_user, record):
        raise CodedHTTPException(code="EMAIL_NOT_FOUND", status_code=404, detail="Email not found")

    pd_result = await db.execute(
        select(ParsedData)
        .where(ParsedData.email_record_id == str(email_id))
        .order_by(ParsedData.created_at.desc())
    )
    raw_parsed_items = pd_result.scalars().all()
    # Deduplicate defensively by po_number_extracted so each distinct PO appears at most once
    seen_pos: set[str] = set()
    parsed_items: list[ParsedData] = []
    for pd in raw_parsed_items:
        po_key = (pd.po_number_extracted or "").strip()
        if po_key:
            if po_key in seen_pos:
                continue
            seen_pos.add(po_key)
        parsed_items.append(pd)

    att_result = await db.execute(
        select(EmailAttachment)
        .where(EmailAttachment.email_record_id == email_id)
        .order_by(EmailAttachment.created_at)
    )
    attachments = att_result.scalars().all()

    return EmailDetailResponse(
        id=str(record.id),
        company_id=str(record.company_id),
        from_address=record.from_address,
        to_address=record.to_address,
        subject=record.subject,
        body_text=record.body_text,
        body_html=record.body_html,
        message_id=record.message_id,
        status=record.status,
        email_type=record.email_type,
        direction=record.direction,
        received_at=record.received_at,
        fetched_at=record.fetched_at,
        processed_at=record.processed_at,
        created_at=record.created_at,
        error_message=record.error_message,
        retry_count=record.retry_count or 0,
        attachments=[
            EmailAttachmentResponse(
                id=str(att.id),
                filename=att.filename,
                content_type=att.content_type,
                file_size=att.file_size,
                is_original=(
                    att.filename == ORIGINAL_EML_FILENAME
                    and att.content_type == ORIGINAL_EML_CONTENT_TYPE
                ),
                created_at=att.created_at,
            )
            for att in attachments
        ],
        parsed_data=[
            ParsedDataResponse(
                id=str(pd.id),
                parser_used=pd.parser_used,
                raw_extracted=pd.raw_extracted,
                normalized=pd.normalized,
                validation_errors=pd.validation_errors,
                po_number_extracted=pd.po_number_extracted,
                supplier_id_extracted=pd.supplier_id_extracted,
                created_at=pd.created_at,
            )
            for pd in parsed_items
        ],
        xml_legal_name=_extract_xml_field(parsed_items, "legal_name", record),
        xml_iungo_email_address=_extract_xml_field(parsed_items, "iungo_email_address", record),
        xml_transmission_date=_extract_xml_field(parsed_items, "transmission_date", record),
    )


# ─── GET /{email_id}/attachments/{attachment_id} — Download File ─

@router.get("/{email_id}/attachments/{attachment_id}")
async def download_email_attachment(
    email_id: UUID,
    attachment_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return a stored attachment (or the original .eml) from MinIO."""
    from app.storage.minio_client import download_attachment

    record = (await db.execute(select(EmailRecord).where(EmailRecord.id == email_id))).scalar_one_or_none()
    if not record or not await _may_open_email(db, current_user, record):
        raise CodedHTTPException(code="ATTACHMENT_NOT_FOUND", status_code=404, detail="Attachment not found")

    result = await db.execute(
        select(EmailAttachment).where(
            EmailAttachment.id == attachment_id,
            EmailAttachment.email_record_id == email_id,
        )
    )
    attachment = result.scalar_one_or_none()
    if not attachment or not attachment.minio_key:
        raise CodedHTTPException(code="ATTACHMENT_NOT_FOUND", status_code=404, detail="Attachment not found")

    try:
        content = await run_in_threadpool(
            download_attachment, attachment.minio_key, attachment.minio_bucket
        )
    except Exception as e:
        logger.error("Failed to read attachment %s from MinIO: %s", attachment_id, e)
        raise CodedHTTPException(code="ATTACHMENT_READ_FAILED",
            status_code=502, detail="Could not read attachment from storage"
        )

    filename = attachment.filename or "attachment"
    return Response(
        content=content,
        media_type=attachment.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            # Email content is untrusted — never let it run as a page on our origin
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ─── PATCH /{email_id} — Update Email ───────────────────────────

@router.patch("/{email_id}", dependencies=[Depends(require_admin)])
async def update_email(
    email_id: UUID,
    body: EmailUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Update email status or fields."""
    result = await db.execute(
        select(EmailRecord).where(EmailRecord.id == email_id)
    )
    record = result.scalar_one_or_none()
    if not record:
        raise CodedHTTPException(code="EMAIL_NOT_FOUND", status_code=404, detail="Email not found")

    if body.status is not None:
        record.status = body.status.upper()
    if body.email_type is not None:
        record.email_type = body.email_type
    if body.error_message is not None:
        record.error_message = body.error_message

    record.updated_at = datetime.now(timezone.utc)
    await db.commit()

    return {"status": "updated", "email_id": str(email_id)}


# ─── POST /{email_id}/reprocess — Re-run Pipeline ───────────────

@router.post("/{email_id}/reprocess", dependencies=[Depends(require_admin)])
async def reprocess_email(
    email_id: UUID,
    db: AsyncSession = Depends(get_db),
):
    """Re-queue an email for reprocessing through the parsing pipeline."""
    result = await db.execute(
        select(EmailRecord).where(EmailRecord.id == email_id)
    )
    record = result.scalar_one_or_none()
    if not record:
        raise CodedHTTPException(code="EMAIL_NOT_FOUND", status_code=404, detail="Email not found")

    record.status = "QUEUED"
    record.error_message = None
    record.retry_count = (record.retry_count or 0) + 1
    record.updated_at = datetime.now(timezone.utc)

    await db.commit()

    logger.info("Re-queued email %s for reprocessing", email_id)
    return {"status": "requeued", "email_id": str(email_id)}