"""
Shipments API endpoints.

Handles:
- GET  /template            — Download 12-column factory packing sheet Excel template
- POST /validate-excel      — Live verification of uploaded packing list (.xlsx)
- POST /create-from-excel   — Create shipment + allocate 20-digit HUs + generate Calzedonia ASN XML
- GET  /                    — List shipments
- GET  /{id}                — Shipment details
- GET  /{id}/labels         — Download 6"x4" vector Code 39 barcode PDF labels
- GET  /{id}/cartons        — List cartons with HU numbers and weight details
"""

from __future__ import annotations

import io
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import String, desc, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.deps import CurrentUser, get_current_user, is_admin, owns_record, scoped_supplier_id
from app.core.exceptions import CodedHTTPException
from app.db.session import get_db
from app.models.asn import ASNRecord
from app.models.company import Company
from app.models.enums import ASNStatus, ShipmentStatus
from app.models.hu_sequence import HUSequence
from app.models.packing_slip import PackingSlip
from app.models.purchase_order import PurchaseOrder
from app.models.shipment import Shipment
from app.models.shipment_line import ShipmentLine
from app.models.supplier import Supplier
from app.services.asn_xml_generator_service import (
    extract_asn_po_numbers,
    generate_asn_xml,
    get_asn_email_subject,
    get_asn_xml_filename,
    validate_asn_xml,
)
from app.core.plant_resolver import resolve_plant_and_location
from app.services.barcode_label_service import LABEL_SIZES, generate_batch_labels, parse_custom_size
from app.services.hu_service import format_hu_number, generate_batch_hu, sync_hu_sequence_max
from app.services.packing_excel_service import (
    ParsedCartonRow,
    generate_packing_template,
    validate_packing_excel,
)
from app.services.po_service import update_po_statuses
from app.services import notification_service

logger = logging.getLogger(__name__)

router = APIRouter()


def _shipment_not_found() -> CodedHTTPException:
    return CodedHTTPException(code="SHIPMENT_NOT_FOUND", status_code=404, detail="Shipment not found")


async def _check_pos_for_supplier(db: AsyncSession, user: CurrentUser, po_numbers) -> None:
    """A supplier may only use its own POs; POs not assigned to any supplier are refused too."""
    numbers = sorted({str(n).strip() for n in (po_numbers or []) if n and str(n).strip()})
    if is_admin(user) or not numbers:
        return
    rows = await db.execute(
        select(PurchaseOrder.po_number, PurchaseOrder.supplier_id).where(PurchaseOrder.po_number.in_(numbers))
    )
    for po_number, owner in rows.all():
        if owner is None or owner != user.supplier_id:
            raise CodedHTTPException(code="PO_NOT_FOUND", status_code=404, detail=f"Purchase order {po_number} not found")


async def _token_supplier(db: AsyncSession, user: CurrentUser) -> Optional[Supplier]:
    """The supplier in a supplier login's token; None for admins."""
    if is_admin(user) or not user.supplier_id:
        return None
    return (await db.execute(select(Supplier).where(Supplier.id == user.supplier_id))).scalar_one_or_none()


# ─── Delivery date validation ────────────────────────────────────────
# Delivery dates are calendar dates chosen in the user's local time zone.
# The server does not know that zone, so "today" is taken as the earliest
# local date anywhere on Earth (UTC-12): a date the user sees as today is
# never rejected, and anything earlier than every zone's today is.


def _earliest_local_today() -> date:
    return (datetime.now(timezone.utc) - timedelta(hours=12)).date()


def parse_delivery_date(value: Optional[str], *, label: str = "Delivery date") -> Optional[date]:
    """Parse YYYY-MM-DD and reject past dates with a 422. Empty input returns None."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        raise CodedHTTPException(
            code="DELIVERY_DATE_INVALID",
            params={"value": raw},
            status_code=422,
            detail=f"{label} '{raw}' is not a valid date (expected YYYY-MM-DD).",
        )
    if parsed < _earliest_local_today():
        raise CodedHTTPException(
            code="DELIVERY_DATE_PAST",
            params={"date": parsed.isoformat()},
            status_code=422,
            detail=f"{label} {parsed.isoformat()} is in the past. Choose today or a later date.",
        )
    return parsed


async def generate_po_shipment_number(db: AsyncSession, po_number: Optional[str]) -> str:
    """
    Generate unique shipment number based on PO number and dispatch sequence:
    e.g. 2001614890-01, 2001614890-02
    """
    if not po_number or not str(po_number).strip():
        today_str = datetime.now().strftime("%Y%m%d")
        base = f"SHP-{today_str}"
        seq = 1
        candidate = f"{base}-{str(seq).zfill(2)}"
        while True:
            exists = await db.scalar(
                select(func.count()).select_from(Shipment).where(Shipment.shipment_number == candidate)
            )
            if not exists:
                return candidate
            seq += 1
            candidate = f"{base}-{str(seq).zfill(2)}"

    po_clean = str(po_number).strip()

    # Count existing shipments linked to this PO number via ShipmentLine
    stmt = (
        select(func.count(distinct(Shipment.id)))
        .join(ShipmentLine, ShipmentLine.shipment_id == Shipment.id)
        .where(ShipmentLine.po_number == po_clean)
    )
    existing_count = (await db.scalar(stmt)) or 0

    seq = existing_count + 1
    candidate = f"{po_clean}-{str(seq).zfill(2)}"

    # Ensure strict uniqueness against shipments table
    while True:
        exists = await db.scalar(
            select(func.count()).select_from(Shipment).where(Shipment.shipment_number == candidate)
        )
        if not exists:
            return candidate
        seq += 1
        candidate = f"{po_clean}-{str(seq).zfill(2)}"


@router.get("/next-hu-sequence")
async def get_next_hu_sequence(
    supplier_code: Optional[str] = Query(None, description="Supplier partner code, e.g. 0000018194"),
    supplier_id: Optional[str] = Query(None, description="Supplier UUID"),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Get the next available 20-digit Handling Unit (SSCC) sequence number for a supplier.
    Ensures sequential continuity across cartons and shipments without gaps or random numbers.
    """
    if not is_admin(current_user):
        supplier_id, supplier_code = scoped_supplier_id(current_user, None), None
    supp = None
    if supplier_id and isinstance(supplier_id, str):
        try:
            res = await db.execute(select(Supplier).where(Supplier.id == uuid.UUID(supplier_id)))
            supp = res.scalar_one_or_none()
        except ValueError:
            pass

    if not supp and supplier_code:
        code_clean = supplier_code.strip()
        res = await db.execute(
            select(Supplier).where(
                (Supplier.supplier_code == code_clean)
                | (Supplier.supplier_code == code_clean.zfill(10))
                | (Supplier.supplier_code == code_clean.lstrip("0"))
            )
        )
        supp = res.scalar_one_or_none()

    if not supp:
        res = await db.execute(select(Supplier).limit(1))
        supp = res.scalar_one_or_none()

    resolved_code = supp.supplier_code if supp else (supplier_code or "0000018194")
    resolved_id = supp.id if supp else uuid.UUID("00000000-0000-0000-0000-000000018194")

    seq_res = await db.execute(
        select(HUSequence).where(HUSequence.supplier_id == resolved_id)
    )
    seq = seq_res.scalar_one_or_none()
    last_num = seq.last_number if seq else 0

    clean_code = resolved_code.lstrip("0")
    prefix = f"1{clean_code.zfill(9)}"

    # Check database packing slips to ensure we never duplicate any previously used HU
    try:
        from app.models.packing_slip import PackingSlip
        max_hu_stmt = (
            select(PackingSlip.hu_number)
            .join(Shipment, PackingSlip.shipment_id == Shipment.id)
            .where(
                Shipment.supplier_id == resolved_id,
                PackingSlip.hu_number.like(f"{prefix}%"),
            )
        )
        existing_res = await db.execute(max_hu_stmt)
        existing_hus = existing_res.scalars().all()
        serials = [int(h[10:]) for h in existing_hus if len(h) == 20 and h[10:].isdigit()]
        if serials:
            max_used = max(serials)
            if max_used > last_num:
                last_num = await sync_hu_sequence_max(db, resolved_id, max_used)
    except Exception as e:
        logger.warning("Could not auto-calibrate HU sequence from existing cartons: %s", e)

    next_num = last_num + 1
    next_hu = f"{prefix}{str(next_num).zfill(10)}"

    return {
        "supplier_id": str(resolved_id),
        "supplier_code": resolved_code,
        "prefix": prefix,
        "last_number": last_num,
        "next_number": next_num,
        "next_hu": next_hu,
    }


@router.get("/template")
async def download_packing_template(
    po_number: Optional[str] = Query(None, description="Optional PO number to pre-populate"),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """
    Generate and download the standard 12-column Calzedonia packing list Excel template.
    Optionally pre-populates open PO line items.
    """
    if po_number:
        await _check_pos_for_supplier(db, current_user, [po_number])
    sample_lines = None
    if po_number:
        try:
            stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == po_number)
            res = await db.execute(stmt)
            po = res.scalar_one_or_none()
            if po and po.extra_data and "items" in po.extra_data:
                sample_lines = []
                for it_idx, item in enumerate(po.extra_data["items"], start=1):
                    sample_lines.append({
                        "po_number": po.po_number,
                        "po_item": str(item.get("order_line_number") or item.get("line_number", "1")).strip(),
                        "pack_number": "PACK-01",
                        "carton_number": "1",
                        "supplier_carton_ref": "",
                        "product_code": item.get("material_code", "ELST1K 000615"),
                        "lot_number": "LOT-01",
                        "width": "",
                        "gw": "",
                        "nw": "",
                        "quantity": float(item.get("quantity", 0)),
                        "uom": item.get("uom") or item.get("size") or "M",
                    })
        except Exception as e:
            logger.warning("Could not pre-fetch PO for template: %s", e)

    excel_bytes = generate_packing_template(sample_lines)

    return StreamingResponse(
        io.BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename=Packing_List_Template.xlsx",
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


class PoPackConfig(BaseModel):
    po_number: str
    pack_type: str = "BOX"
    selected_lines: Optional[list[str]] = None
    line_carton_counts: Optional[dict[str, int]] = None

class ConfigureTemplateRequest(BaseModel):
    configs: list[PoPackConfig]

@router.post("/template/configured")
async def download_configured_packing_template(
    payload: ConfigureTemplateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """
    Generate a tailored Calzedonia packing list Excel template based on supplier's
    packaging setup (Box vs Roll per PO) and carton/roll count per line item.
    Cryptographically signs the template and leaves carton quantities blank for real measurement.
    """
    await _check_pos_for_supplier(db, current_user, [cfg.po_number for cfg in payload.configs])
    sample_lines = []
    running_carton_idx = 1
    supp_code = ""
    line_item_seq = 0
    
    for cfg in payload.configs:
        stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == cfg.po_number)
        res = await db.execute(stmt)
        po = res.scalar_one_or_none()
        if not po:
            continue

        if not supp_code and po.supplier_id:
            try:
                supp_res = await db.execute(select(Supplier.supplier_code).where(Supplier.id == po.supplier_id))
                supp_code = supp_res.scalar_one_or_none() or ""
            except Exception:
                pass

        raw_items = po.extra_data.get("items") if (po.extra_data and isinstance(po.extra_data, dict)) else None
        if not raw_items:
            raw_items = [{
                "line_number": "00100",
                "material_code": po.style_number or "ELST1K 000615",
                "description": po.description or "PO Line Item",
                "quantity": float(po.quantity or 500),
                "uom": "M",
            }]

        selected_keys = cfg.selected_lines if cfg.selected_lines is not None else [
            str(it.get("order_line_number") or it.get("line_number", "1")).strip() for it in raw_items
        ]

        for sel_key in selected_keys:
            clean_sel = str(sel_key).strip()
            # Match against raw_items
            it = next(
                (
                    item for item in raw_items
                    if str(item.get("order_line_number") or item.get("line_number", "")).strip() == clean_sel
                    or str(item.get("order_line_number") or item.get("line_number", "")).strip().lstrip("0") == clean_sel.lstrip("0")
                    or str(item.get("order_line_number") or item.get("line_number", "")).strip().zfill(5) == clean_sel.zfill(5)
                ),
                None
            )
            if not it:
                it = {
                    "line_number": clean_sel,
                    "material_code": po.style_number or "ELST1K 000615",
                    "description": po.description or "PO Line Item",
                    "quantity": float(po.quantity or 500),
                    "uom": "M",
                }

            line_item_seq += 1
            norm_key = str(it.get("order_line_number") or it.get("line_number") or clean_sel).strip()
            pack_type = cfg.pack_type.upper()
            ref_prefix = "RL" if pack_type == "ROLL" else "CTN"

            # Determine number of blank rows for this line based on user's carton count configuration
            carton_count = 1
            if cfg.line_carton_counts:
                c_val = cfg.line_carton_counts.get(clean_sel) or cfg.line_carton_counts.get(norm_key)
                if c_val is not None:
                    try:
                        carton_count = max(1, int(c_val))
                    except (ValueError, TypeError):
                        carton_count = 1

            for box_idx in range(1, carton_count + 1):
                carton_ref = f"{ref_prefix}-{str(running_carton_idx).zfill(2)}"
                carton_no_formatted = str(box_idx)
                sample_lines.append({
                    "po_number": po.po_number,
                    "po_item": norm_key,
                    "pack_number": "",
                    "carton_number": carton_no_formatted,
                    "supplier_carton_ref": "",
                    "product_code": it.get("material_code", "ELST1K 000615"),
                    "lot_number": "",
                    "width": "",
                    "gw": "",
                    "nw": "",
                    "quantity": "",  # Blank: user enters actual roll/carton meters/pieces without auto-split
                    "uom": it.get("uom") or it.get("size") or "M",
                    "delivery_date": "",  # Blank: user can enter YYYY-MM-DD or leave blank to pick online
                })
                running_carton_idx += 1

    excel_bytes = generate_packing_template(sample_lines, supplier_code=supp_code)
    filename = "Packing_List_Tailored.xlsx"
    if len(payload.configs) == 1:
        filename = f"Packing_List_{payload.configs[0].po_number}_Tailored.xlsx"

    return StreamingResponse(
        io.BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


@router.post("/validate-excel")
async def validate_excel_packing_list(
    file: UploadFile = File(...),
    supplier_id: Optional[str] = Form(None),
    supplier_code: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Upload and parse a 12-column factory packing sheet Excel file.
    Performs live verification against DB open PO quantities and weight validation rules.
    """
    if not is_admin(current_user):
        supplier_id, supplier_code = scoped_supplier_id(current_user, None), current_user.supplier_code
    if not file.filename or not (file.filename.endswith(".xlsx") or file.filename.endswith(".xls")):
        raise CodedHTTPException(code="EXCEL_FILE_TYPE",
            status_code=400,
            detail="Only Excel spreadsheets (.xlsx or .xls) are accepted",
        )

    file_bytes = await file.read()
    if not file_bytes:
        raise CodedHTTPException(code="FILE_EMPTY", status_code=400, detail="Uploaded file is empty")

    supplier_uuid = None
    if supplier_id:
        try:
            supplier_uuid = uuid.UUID(supplier_id)
        except ValueError:
            pass

    validation_result = await validate_packing_excel(
        file_bytes=file_bytes,
        db=db,
        supplier_id=supplier_uuid,
        supplier_code=supplier_code,
    )

    return validation_result.to_dict()


@router.post("/create-from-excel")
async def create_shipment_from_excel(
    file: UploadFile = File(...),
    packing_slip_number: Optional[str] = Form(None),
    supplier_code: str = Form("0000018194"),
    supplier_name: str = Form("COATS THREAD EXPORTS (PVT) LTD"),
    supplier_id: Optional[str] = Form(None),
    plant_code: str = Form("PPC1"),
    storage_location: Optional[str] = Form("0101"),
    carrier: Optional[str] = Form(None),
    tracking_number: Optional[str] = Form(None),
    estimated_arrival: Optional[str] = Form(None),
    packing_slip_dates: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Create a complete shipment directly from the 12-column Excel file:
    1. Parse & validate the Excel packing sheet
    2. Atomically allocate 20-digit Calzedonia Handling Units (HUs)
    3. Save Shipment and individual carton PackingSlip records
    4. Automatically generate and validate the Calzedonia SdDataSlice ASN XML
    5. Save ASNRecord ready for dispatch
    """
    if not file.filename or not (file.filename.endswith(".xlsx") or file.filename.endswith(".xls")):
        raise CodedHTTPException(code="EXCEL_FILE_TYPE", status_code=400, detail="Only Excel files (.xlsx) are accepted")
    if not is_admin(current_user):
        supplier_id = scoped_supplier_id(current_user, None)
        supplier_code = current_user.supplier_code or supplier_code

    ps_clean = str(packing_slip_number or "").strip()

    # Validate delivery dates up front (before HU allocation / DB writes).
    est_arrival_date = parse_delivery_date(estimated_arrival)
    ps_dates_map: dict[str, date] = {}
    if packing_slip_dates:
        import json

        try:
            raw_map = json.loads(packing_slip_dates)
        except ValueError:
            raise CodedHTTPException(
                code="DELIVERY_DATE_INVALID",
                params={"value": "packing_slip_dates"},
                status_code=422,
                detail="packing_slip_dates must be a JSON object of {packing slip: YYYY-MM-DD}.",
            )
        if isinstance(raw_map, dict):
            for k, v in raw_map.items():
                parsed = parse_delivery_date(v, label=f"Delivery date for packing slip {k}")
                if parsed:
                    ps_dates_map[str(k).strip()] = parsed

    file_bytes = await file.read()
    if not file_bytes:
        raise CodedHTTPException(code="FILE_EMPTY", status_code=400, detail="File is empty")

    supplier_uuid = None
    if supplier_id:
        try:
            supplier_uuid = uuid.UUID(supplier_id)
        except ValueError:
            pass

    # ─── 1. Live Validation ─────────────────────────────────────────
    validation_res = await validate_packing_excel(
        file_bytes=file_bytes,
        db=db,
        supplier_id=supplier_uuid,
        supplier_code=supplier_code,
    )
    if not validation_res.is_valid:
        raise CodedHTTPException(code="EXCEL_VALIDATION_FAILED",
            status_code=422,
            detail={
                "message": "Excel file contains validation errors",
                "errors": validation_res.general_errors,
                "lines": [s.errors for s in validation_res.line_summaries if not s.is_valid],
            },
        )

    if not validation_res.rows:
        raise CodedHTTPException(code="EXCEL_NO_ROWS", status_code=400, detail="No carton data rows found in Excel sheet")

    # Fetch PO from DB first to get actual company_id, supplier_id, and destination
    distinct_pos = list({r.po_number for r in validation_res.rows if r.po_number})
    await _check_pos_for_supplier(db, current_user, distinct_pos)
    po_cache: dict[str, PurchaseOrder] = {}
    po_obj = None
    if distinct_pos:
        try:
            pos_stmt = select(PurchaseOrder).where(PurchaseOrder.po_number.in_(distinct_pos))
            pos_res = await db.execute(pos_stmt)
            for p in pos_res.scalars().all():
                po_cache[p.po_number] = p
            po_obj = po_cache.get(validation_res.rows[0].po_number)
        except Exception as e:
            logger.warning("Could not pre-fetch POs for Excel shipment: %s", e)

    company_id = po_obj.company_id if (po_obj and po_obj.company_id) else None
    if not company_id:
        comp_stmt = select(Company.id).limit(1)
        comp_res = await db.execute(comp_stmt)
        company_id = comp_res.scalar_one_or_none() or uuid.UUID("00000000-0000-0000-0000-000000000001")

    # ─── 2. Resolve Supplier & Plant Details ────────────────────────
    # 0. A supplier login always ships as itself
    supp = await _token_supplier(db, current_user)
    # 1. Prioritize po_obj.supplier_id if PO belongs to a known supplier
    if not supp and po_obj and po_obj.supplier_id:
        supp_res = await db.execute(select(Supplier).where(Supplier.id == po_obj.supplier_id))
        supp = supp_res.scalar_one_or_none()

    # 2. Try finding by supplier_uuid
    if not supp and supplier_uuid:
        supp_res = await db.execute(select(Supplier).where(Supplier.id == supplier_uuid))
        supp = supp_res.scalar_one_or_none()

    # 3. Try finding by supplier_code from form
    supp_code_clean = (supplier_code or "0000018194").lstrip("0").zfill(10)
    if not supp and supplier_code:
        try:
            stmt = select(Supplier).where(
                (Supplier.supplier_code == supp_code_clean)
                | (Supplier.supplier_code == supp_code_clean.lstrip("0"))
            )
            res = await db.execute(stmt)
            supp = res.scalar_one_or_none()
        except Exception as e:
            logger.warning("Could not query supplier: %s", e)

    # 4. Fallback to first supplier in DB
    if not supp:
        supp_res = await db.execute(select(Supplier).limit(1))
        supp = supp_res.scalar_one_or_none()

    supplier_id = supp.id if supp else uuid.UUID("074830fc-dc21-42bb-9877-e6b6a45790a5")
    actual_supp_name = supp.name if supp else supplier_name
    actual_supp_code = supp.supplier_code if supp else supp_code_clean

    # Resolve company name and group code based on plant (PPA1, PPB1, PPC1, PPD1, PPE1)
    plant_upper = (plant_code or "PPA1").upper()
    if "PPA" in plant_upper or "OMEGA" in plant_upper:
        company_name = "Omega Line Ltd"
        group_code = "OMEGALINENEW"
    elif "PPB" in plant_upper or "ALPHA" in plant_upper:
        company_name = "Alpha Apparels Ltd"
        group_code = "ALPHA"
    elif "PPC" in plant_upper or "BENJI" in plant_upper:
        company_name = "Benji Ltd"
        group_code = "BENJI"
    elif "PPD" in plant_upper or "SIRIO" in plant_upper:
        company_name = "Sirio Ltd"
        group_code = "SIRIONEW"
    elif "PPE" in plant_upper or "VAVUNIYA" in plant_upper:
        company_name = "Vavuniya Apparels Ltd"
        group_code = "VAVUNIYA"
    else:
        company_name = "Omega Line Ltd"
        group_code = "OMEGALINENEW"

    # ─── 3. Generate or use provided 20-digit Handling Units (HUs) ──
    prefix = "1" + actual_supp_code.lstrip("0").zfill(9)
    for r in validation_res.rows:
        if getattr(r, "hu_number", None) and str(r.hu_number).strip():
            clean = re.sub(r"\D", "", str(r.hu_number).strip())
            if len(clean) == 20:
                r.hu_number = clean
            elif 0 < len(clean) <= 10:
                r.hu_number = f"{prefix}{clean.zfill(10)}"

    total_cartons = len(validation_res.rows)
    provided_hus = [
        r.hu_number.strip()
        for r in validation_res.rows
        if getattr(r, "hu_number", None) and len(str(r.hu_number).strip()) == 20 and str(r.hu_number).strip().isdigit()
    ]
    if len(provided_hus) == total_cartons:
        hu_numbers = provided_hus
        # Update sequence table to continue seamlessly from supplier's highest serial
        try:
            prefix = "1" + actual_supp_code.lstrip("0").zfill(9)
            serials = [int(h[10:]) for h in hu_numbers if h.startswith(prefix) and h[10:].isdigit()]
            if serials:
                await sync_hu_sequence_max(db, supplier_id, max(serials))
        except Exception as e:
            logger.warning("Could not sync HU sequence with provided Excel HUs: %s", e)
    else:
        hu_numbers = await generate_batch_hu(
            session=db,
            supplier_code=actual_supp_code,
            count=total_cartons,
            company_id=company_id,
            supplier_id=supplier_id,
        )

    # Attach allocated hu_numbers back to validation_res.rows so row.hu_number is available
    for idx, r in enumerate(validation_res.rows):
        r.hu_number = hu_numbers[idx]

    if supp and hu_numbers:
        supp.current_hu_number = hu_numbers[-1]

    # ─── 4. Group Cartons by Packing Slip ID (Multi-Pack Slip support) ───
    groups_by_ps: dict[str, list[ParsedCartonRow]] = {}
    for r in validation_res.rows:
        row_ps = r.pack_number.strip() if r.pack_number and r.pack_number.strip() else ps_clean
        if not row_ps:
            raise CodedHTTPException(code="PACKING_SLIP_MISSING_ROW", params={"row": r.row_index},
                status_code=422,
                detail=f"Row {r.row_index}: Packing Slip Number is missing. Please provide in 'Packing Slip No.' column.",
            )
        groups_by_ps.setdefault(row_ps, []).append(r)

    # All-or-Nothing check for existing shipment numbers in DB
    distinct_ps = list(groups_by_ps.keys())
    existing_stmt = select(Shipment.shipment_number).where(
        Shipment.shipment_number.in_(distinct_ps),
        Shipment.status != "CANCELLED",
    )
    existing_res = await db.scalars(existing_stmt)
    existing_list = list(existing_res.all())
    if existing_list:
        raise CodedHTTPException(code="PACKING_SLIP_EXISTS", params={"numbers": ", ".join(existing_list)},
            status_code=409,
            detail=f"Packing slip / Shipment number(s) '{', '.join(existing_list)}' already exist. Please use unique numbers.",
        )

    shipment_date = date.today()

    po_items_list = (po_obj.extra_data or {}).get("items", []) if po_obj else []
    po_order_date = getattr(po_obj, "order_date", None) or shipment_date

    processed_shipments: list[dict[str, Any]] = []

    for s_num, group_rows in groups_by_ps.items():
        sub_total_cartons = len(group_rows)
        sub_total_qty = int(sum(r.quantity for r in group_rows))

        ps_arrival_date = ps_dates_map.get(s_num) or est_arrival_date
        if not ps_arrival_date:
            for gr in group_rows:
                if getattr(gr, "delivery_date", None):
                    try:
                        row_date = datetime.strptime(str(gr.delivery_date).strip(), "%Y-%m-%d").date()
                        if row_date >= _earliest_local_today():
                            ps_arrival_date = row_date
                            break
                    except Exception:
                        pass

        shipment = Shipment(
            id=uuid.uuid4(),
            company_id=company_id,
            supplier_id=supplier_id,
            shipment_number=s_num,
            plant_code=plant_code,
            storage_location=storage_location,
            status=ShipmentStatus.PACKED.value,
            total_boxes=sub_total_cartons,
            total_pieces=sub_total_qty,
            ship_date=shipment_date,
            estimated_arrival=ps_arrival_date,
            carrier=carrier,
            tracking_number=tracking_number,
        )

        boxes_for_xml: list[dict[str, Any]] = []
        packing_slips: list[PackingSlip] = []

        for b_idx, row in enumerate(group_rows, start=1):
            hu_num = row.hu_number
            slip_number = f"PS-{s_num}-{b_idx}"

            carton_meta = {
                "po_number": row.po_number,
                "po_line": row.po_item,
                "product_code": row.product_code,
                "lot_number": row.lot_number,
                "width": row.width,
                "supplier_carton_ref": row.supplier_carton_ref,
                "quantity": row.quantity,
                "uom": row.uom,
                "box_index": b_idx,
                "total_boxes": sub_total_cartons,
                "carton_number": str(row.carton_number),
            }

            ps = PackingSlip(
                id=uuid.uuid4(),
                company_id=company_id,
                shipment_id=shipment.id,
                slip_number=slip_number,
                box_number=b_idx,
                hu_number=hu_num,
                barcode_data=hu_num,
                net_weight=Decimal(str(row.net_weight)),
                gross_weight=Decimal(str(row.gross_weight)),
                dimensions=carton_meta,
                status="PACKED",
            )
            packing_slips.append(ps)

            clean_row_item = str(row.po_item).split("-")[0].zfill(5)
            row_po = po_cache.get(row.po_number) or po_obj
            row_po_items = (row_po.extra_data or {}).get("items", []) if row_po else po_items_list
            po_item_info = next(
                (
                    it for it in row_po_items
                    if str(it.get("order_line_number") or it.get("line_number", "")).split("-")[0].zfill(5) == clean_row_item
                ),
                None
            )
            mat_desc = (po_item_info.get("description") or po_item_info.get("item_description") or "") if po_item_info else ""
            partner_code = (
                (po_item_info.get("partner_item_code") or po_item_info.get("partner_code") or po_item_info.get("partner_product_code"))
                if po_item_info else ""
            ) or ""

            # Extract order_date directly from the PO record
            row_order_date = None
            if row_po:
                if row_po.extra_data and isinstance(row_po.extra_data, dict):
                    row_order_date = row_po.extra_data.get("order_date")
                    if not row_order_date and po_item_info:
                        row_order_date = po_item_info.get("order_date")
                if not row_order_date and getattr(row_po, "order_date", None):
                    row_order_date = getattr(row_po, "order_date")
                if not row_order_date and getattr(row_po, "created_at", None):
                    row_order_date = row_po.created_at
            if not row_order_date:
                row_order_date = shipment_date

            official_line = (
                str(po_item_info.get("order_line_number") or po_item_info.get("line_number", "")).strip()
                if po_item_info
                else str(row.po_item).strip()
            ) or str(row.po_item).strip()

            boxes_for_xml.append({
                "po_number": row.po_number,
                "po_line": official_line,
                "order_date": row_order_date,
                "order_type": "ZA6A",
                "hu_number": hu_num,
                "material_code": row.product_code,
                "material_desc": mat_desc,
                "partner_product_code": partner_code,
                "lot_number": row.lot_number,
                "supplier_carton_ref": row.supplier_carton_ref,
                "quantity": row.quantity,
                "uom": row.uom,
                "gross_weight": row.gross_weight,
                "net_weight": row.net_weight,
            })

        # Group lines for ShipmentLine
        line_map: dict[tuple[str, str], float] = {}
        for row in group_rows:
            k = (row.po_number, row.po_item)
            line_map[k] = line_map.get(k, 0.0) + row.quantity

        shipment_lines: list[ShipmentLine] = []
        for (po_num, po_item), total_qty in line_map.items():
            try:
                line_int = int(po_item.split("-")[0])
            except ValueError:
                line_int = 100

            sl = ShipmentLine(
                id=uuid.uuid4(),
                company_id=company_id,
                shipment_id=shipment.id,
                po_id=po_obj.id if po_obj else None,
                po_number=po_num,
                po_line_number=line_int,
                material_number=group_rows[0].product_code,
                quantity=int(total_qty),
                unit_of_measure=group_rows[0].uom,
            )
            shipment_lines.append(sl)

        # ─── Generate Calzedonia ASN XML (SdDataSlice) per Pack Slip ───
        xml_content = generate_asn_xml(
            company_name=company_name,
            group_code=group_code,
            supplier_code=actual_supp_code,
            packing_slip_number=s_num,
            packing_slip_date=shipment_date,
            delivery_date=ps_arrival_date or shipment_date,
            boxes=boxes_for_xml,
            note=note or "",
        )

        val_xml_result = validate_asn_xml(
            xml_content=xml_content,
            supplier_code=actual_supp_code,
        )
        is_xml_valid = val_xml_result.valid

        asn_number = f"ASN-{s_num}"
        asn_record = ASNRecord(
            id=uuid.uuid4(),
            company_id=company_id,
            supplier_id=supplier_id,
            shipment_id=shipment.id,
            asn_number=asn_number,
            xml_content=xml_content,
            xml_validated=is_xml_valid,
            status=ASNStatus.VALIDATED.value if is_xml_valid else ASNStatus.DRAFT.value,
        )

        db.add(shipment)
        for ps in packing_slips:
            db.add(ps)
        for sl in shipment_lines:
            db.add(sl)
        db.add(asn_record)

        processed_shipments.append({
            "shipment": shipment,
            "asn": asn_record,
            "rows": group_rows,
            "val_xml": val_xml_result,
            "xml_content": xml_content,
        })

    # ─── Atomic Database Commit ─────────────────────────────────────
    try:
        await db.flush()
        # Update PO statuses (PARTIAL / COMPLETED)
        affected_pos = list({row.po_number for row in validation_res.rows if row.po_number})
        await update_po_statuses(db, affected_pos)
        for item in processed_shipments:
            shp_created = item["shipment"]
            await notification_service.notify_supplier(
                db,
                shp_created.supplier_id,
                "SHIPMENT_CREATED",
                params={"shipment": shp_created.shipment_number, "cartons": shp_created.total_boxes},
                link=f"/shipments/{shp_created.id}",
            )
        await db.commit()
    except Exception as e:
        logger.error("DB commit failed for multi-shipment creation: %s", e)
        await db.rollback()
        raise CodedHTTPException(code="SHIPMENT_SAVE_FAILED",
            status_code=500,
            detail=f"Failed to save shipment(s) to database: {str(e)}",
        )

    created_list = [
        {
            "id": str(item["shipment"].id),
            "shipment_number": item["shipment"].shipment_number,
            "plant_code": item["shipment"].plant_code,
            "status": item["shipment"].status,
            "total_boxes": item["shipment"].total_boxes,
            "total_pieces": item["shipment"].total_pieces,
            "ship_date": item["shipment"].ship_date.isoformat() if item["shipment"].ship_date else None,
            "estimated_arrival": item["shipment"].estimated_arrival.isoformat() if item["shipment"].estimated_arrival else None,
            "delivery_date": item["shipment"].estimated_arrival.isoformat() if item["shipment"].estimated_arrival else None,
            "carrier": item["shipment"].carrier,
            "handling_units": [r.hu_number for r in item["rows"]],
            "asn_record_id": str(item["asn"].id),
            "xml_filename": get_asn_xml_filename(item["shipment"].shipment_number, actual_supp_code),
        }
        for item in processed_shipments
    ]

    first = processed_shipments[0]
    return {
        "success": True,
        "message": f"Successfully created {len(processed_shipments)} shipment(s) with {total_cartons} total cartons",
        "count": len(processed_shipments),
        "shipments": created_list,
        # Backwards compatibility fields for single-shipment consumers
        "shipment": created_list[0],
        "asn": {
            "id": str(first["asn"].id),
            "asn_number": first["asn"].asn_number,
            "status": first["asn"].status,
            "xml_validated": first["asn"].xml_validated,
            "xml_filename": get_asn_xml_filename(first["shipment"].shipment_number, actual_supp_code),
            "email_subject": get_asn_email_subject(
                actual_supp_code, extract_asn_po_numbers(first["asn"].xml_content)
            ),
        },
        "handling_units": hu_numbers,
        "xml_validation": first["val_xml"].to_dict(),
    }



class DirectCartonItem(BaseModel):
    po_number: str
    po_line: str = "00100"
    product_code: str
    description: Optional[str] = ""
    partner_product_code: Optional[str] = ""
    lot_number: Optional[str] = "DEFAULT"
    quantity: float
    uom: str = "M"
    net_weight: Optional[float] = None
    gross_weight: Optional[float] = None
    supplier_carton_ref: Optional[str] = None
    packaging_type: Optional[str] = "BOX"
    hu_number: Optional[str] = None
    pack_number: Optional[str] = None
    width: Optional[float] = None
    order_date: Optional[str] = None


class CreateDirectShipmentRequest(BaseModel):
    packing_slip_number: str
    plant_code: str = "PPD1"
    supplier_code: Optional[str] = "0000018194"
    supplier_name: Optional[str] = "COATS THREAD EXPORTS (PVT) LTD"
    supplier_id: Optional[str] = None
    storage_location: Optional[str] = "SL01"
    estimated_arrival: Optional[str] = None
    carrier: Optional[str] = "EXPRESS FREIGHT"
    tracking_number: Optional[str] = None
    note: Optional[str] = ""
    cartons: list[DirectCartonItem]


@router.post("/create-direct")
async def create_direct_shipment(
    req: CreateDirectShipmentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Create shipment directly from Web Packing Wizard (JSON carton payload)
    or ERP API integration.
    Allocates 20-digit Calzedonia HUs, validates DTD, and generates official ASN XML.
    """
    if not req.cartons:
        raise CodedHTTPException(code="CARTONS_REQUIRED", status_code=400, detail="At least one carton is required.")

    ps_clean = str(req.packing_slip_number or "").strip()
    if not ps_clean:
        raise CodedHTTPException(code="PACKING_SLIP_REQUIRED",
            status_code=422,
            detail="Packing Slip / Delivery Note Number is required",
        )

    # Delivery date: today or later (validated before any HU allocation / DB write).
    est_arrival_date = parse_delivery_date(req.estimated_arrival)

    # Check for duplicate shipment / packing slip number
    existing_shipment = await db.scalar(
        select(Shipment.id).where(Shipment.shipment_number == ps_clean)
    )
    if existing_shipment:
        raise CodedHTTPException(code="PACKING_SLIP_EXISTS", params={"numbers": ps_clean},
            status_code=409,
            detail=f"Packing slip / Shipment number '{ps_clean}' already exists. Please enter a unique number.",
        )

    # 1. Validate weights and quantities (with auto-fallback for optional fields)
    for idx, c in enumerate(req.cartons):
        if c.quantity <= 0:
            raise CodedHTTPException(code="CARTON_QTY_INVALID", params={"carton": idx + 1},
                status_code=422,
                detail=f"Carton {idx + 1}: Quantity must be greater than 0",
            )
        # Validate mandatory weights: GW >= NW > 0
        if c.net_weight is None or c.net_weight <= 0:
            raise CodedHTTPException(code="CARTON_NW_REQUIRED", params={"carton": idx + 1},
                status_code=422,
                detail=f"Carton {idx + 1}: Net weight is mandatory and must be greater than 0 kg",
            )
        if c.gross_weight is None or c.gross_weight <= 0:
            raise CodedHTTPException(code="CARTON_GW_REQUIRED", params={"carton": idx + 1},
                status_code=422,
                detail=f"Carton {idx + 1}: Gross weight is mandatory and must be greater than 0 kg",
            )
        if c.gross_weight < c.net_weight:
            raise CodedHTTPException(code="CARTON_GW_NOT_GREATER", params={"carton": idx + 1, "gw": c.gross_weight, "nw": c.net_weight},
                status_code=422,
                detail=f"Carton {idx + 1}: Gross weight ({c.gross_weight} kg) cannot be less than net weight ({c.net_weight} kg)",
            )

        if not c.lot_number or not c.lot_number.strip():
            c.lot_number = "DEFAULT"

    await _check_pos_for_supplier(db, current_user, [c.po_number for c in req.cartons])

    # Fetch PO from DB to link company_id, supplier_id, and plant destination
    first_po_num = req.cartons[0].po_number if req.cartons else None
    po_obj = None
    if first_po_num:
        try:
            po_res = await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == first_po_num))
            po_obj = po_res.scalar_one_or_none()
        except Exception:
            pass

    # 2. Resolve company and plant details
    effective_plant = req.plant_code
    if (not effective_plant or effective_plant in ("PPA1", "PPD1")) and po_obj:
        po_plant = po_obj.destination or po_obj.client_code or ""
        if po_plant:
            effective_plant = po_plant

    plant_upper = (effective_plant or "PPA1").upper()
    if "PPA" in plant_upper or "OMEGA" in plant_upper:
        company_name = "Omega Line Ltd"
        group_code = "OMEGALINENEW"
    elif "PPB" in plant_upper or "ALPHA" in plant_upper:
        company_name = "Alpha Apparels Ltd"
        group_code = "ALPHA"
    elif "PPC" in plant_upper or "BENJI" in plant_upper:
        company_name = "Benji Ltd"
        group_code = "BENJI"
    elif "PPD" in plant_upper or "SIRIO" in plant_upper:
        company_name = "Sirio Ltd"
        group_code = "SIRIONEW"
    elif "PPE" in plant_upper or "VAVUNIYA" in plant_upper:
        company_name = "Vavuniya Apparels Ltd"
        group_code = "VAVUNIYA"
    else:
        company_name = "Omega Line Ltd"
        group_code = "OMEGALINENEW"

    company_id = po_obj.company_id if (po_obj and po_obj.company_id) else None
    if not company_id:
        comp_stmt = select(Company.id).limit(1)
        comp_res = await db.execute(comp_stmt)
        company_id = comp_res.scalar_one_or_none() or uuid.UUID("00000000-0000-0000-0000-000000000001")

    # 3. Resolve supplier (a supplier login always ships as itself)
    supp = await _token_supplier(db, current_user)
    if not supp and po_obj and po_obj.supplier_id:
        supp_res = await db.execute(select(Supplier).where(Supplier.id == po_obj.supplier_id))
        supp = supp_res.scalar_one_or_none()

    if not supp and req.supplier_id:
        try:
            supp_uuid = uuid.UUID(req.supplier_id)
            res = await db.execute(select(Supplier).where(Supplier.id == supp_uuid))
            supp = res.scalar_one_or_none()
        except ValueError:
            pass

    supp_code_clean = (req.supplier_code or "0000018194").strip().zfill(10)
    if not supp and req.supplier_code:
        res = await db.execute(
            select(Supplier).where(
                (Supplier.supplier_code == supp_code_clean)
                | (Supplier.supplier_code == supp_code_clean.lstrip("0"))
            )
        )
        supp = res.scalar_one_or_none()

    if not supp:
        res = await db.execute(select(Supplier).limit(1))
        supp = res.scalar_one_or_none()

    supplier_id = supp.id if supp else uuid.UUID("00000000-0000-0000-0000-000000018194")
    actual_supp_name = supp.name if supp else req.supplier_name or "COATS THREAD EXPORTS (PRIVATE) LIMITED"
    actual_supp_code = supp.supplier_code if supp else supp_code_clean

    total_cartons = len(req.cartons)

    # 4. Generate or validate 20-digit Handling Units (SSCC)
    provided_hus = [
        c.hu_number.strip()
        for c in req.cartons
        if c.hu_number and len(c.hu_number.strip()) == 20 and c.hu_number.strip().isdigit()
    ]
    if len(provided_hus) == total_cartons:
        hu_numbers = provided_hus
        # Update sequence table to ensure next shipments continue seamlessly
        try:
            prefix = "1" + actual_supp_code.lstrip("0").zfill(9)
            serials = [int(h[10:]) for h in hu_numbers if h.startswith(prefix) and h[10:].isdigit()]
            if serials:
                await sync_hu_sequence_max(db, supplier_id, max(serials))
        except Exception as e:
            logger.warning("Could not sync HU sequence with provided HUs: %s", e)
    else:
        hu_numbers = await generate_batch_hu(
            session=db,
            supplier_code=actual_supp_code,
            count=total_cartons,
            company_id=company_id,
            supplier_id=supplier_id,
        )

    if supp and hu_numbers:
        supp.current_hu_number = hu_numbers[-1]

    # 5. Build Shipment entity
    shipment_date = date.today()

    # Use supplier-provided packing slip / delivery note number as shipment number
    shipment_number = ps_clean

    total_units = int(sum(c.quantity for c in req.cartons))

    shipment = Shipment(
        id=uuid.uuid4(),
        company_id=company_id,
        supplier_id=supplier_id,
        shipment_number=shipment_number,
        plant_code=effective_plant or req.plant_code,
        storage_location=req.storage_location or "SL01",
        status=ShipmentStatus.PACKED.value,
        total_boxes=total_cartons,
        total_pieces=total_units,
        ship_date=shipment_date,
        estimated_arrival=est_arrival_date,
        carrier=req.carrier or "EXPRESS FREIGHT",
        tracking_number=req.tracking_number,
    )

    boxes_for_xml: list[dict[str, Any]] = []
    packing_slips: list[PackingSlip] = []

    po_cache: dict[str, Any] = {}
    if first_po_num and po_obj:
        po_cache[first_po_num] = po_obj

    for idx, c in enumerate(req.cartons):
        hu_num = hu_numbers[idx]
        slip_number = f"PS-{shipment_number}-{idx + 1}"

        if c.po_number not in po_cache:
            p_res = await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == c.po_number))
            po_cache[c.po_number] = p_res.scalar_one_or_none()
        c_po = po_cache.get(c.po_number)
        c_po_items = (c_po.extra_data or {}).get("items", []) if c_po else []
        c_order_date = getattr(c, "order_date", None)
        if not c_order_date and c_po:
            if c_po.extra_data and isinstance(c_po.extra_data, dict):
                c_order_date = c_po.extra_data.get("order_date")
            if not c_order_date and getattr(c_po, "order_date", None):
                c_order_date = getattr(c_po, "order_date")
            if not c_order_date and getattr(c_po, "created_at", None):
                c_order_date = c_po.created_at
        if not c_order_date:
            c_order_date = shipment_date

        clean_c_line = str(c.po_line).split("-")[0].zfill(5)
        po_item_info = next(
            (
                it for it in c_po_items
                if str(it.get("order_line_number") or it.get("line_number", "")).split("-")[0].zfill(5) == clean_c_line
            ),
            None
        )
        mat_desc = c.description or ((po_item_info.get("description") or po_item_info.get("item_description") or "") if po_item_info else "") or ""
        partner_code = (
            c.partner_product_code
            or (
                (po_item_info.get("partner_item_code") or po_item_info.get("partner_code") or po_item_info.get("partner_product_code"))
                if po_item_info else ""
            )
            or ""
        )

        carton_meta = {
            "po_number": c.po_number,
            "po_line": c.po_line,
            "product_code": c.product_code,
            "lot_number": c.lot_number,
            "supplier_carton_ref": c.supplier_carton_ref,
            "pack_number": c.pack_number,
            "width": c.width,
            "quantity": c.quantity,
            "uom": c.uom,
            "box_index": idx + 1,
            "total_boxes": total_cartons,
        }

        ps = PackingSlip(
            id=uuid.uuid4(),
            company_id=company_id,
            shipment_id=shipment.id,
            slip_number=slip_number,
            box_number=idx + 1,
            hu_number=hu_num,
            barcode_data=hu_num,
            net_weight=Decimal(str(c.net_weight)),
            gross_weight=Decimal(str(c.gross_weight)),
            dimensions=carton_meta,
            status="PACKED",
        )
        packing_slips.append(ps)

        official_line = (
            str(po_item_info.get("order_line_number") or po_item_info.get("line_number", "")).strip()
            if po_item_info
            else str(c.po_line).strip()
        ) or str(c.po_line).strip()

        boxes_for_xml.append({
            "po_number": c.po_number,
            "po_line": official_line,
            "order_date": c_order_date,
            "order_type": "ZA6A",
            "hu_number": hu_num,
            "material_code": c.product_code,
            "material_desc": mat_desc,
            "partner_product_code": partner_code,
            "lot_number": c.lot_number or "DEFAULT",
            "supplier_carton_ref": c.supplier_carton_ref,
            "pack_number": c.pack_number,
            "width": c.width,
            "quantity": c.quantity,
            "uom": c.uom or "M",
            "gross_weight": c.gross_weight,
            "net_weight": c.net_weight,
            "packaging_type": c.packaging_type or "BOX",
        })

    # Group lines for ShipmentLine
    line_map: dict[tuple[str, str], float] = {}
    for c in req.cartons:
        k = (c.po_number, c.po_line)
        line_map[k] = line_map.get(k, 0.0) + c.quantity

    shipment_lines: list[ShipmentLine] = []
    for (po_num, po_item), total_qty in line_map.items():
        try:
            line_int = int(str(po_item).split("-")[0])
        except ValueError:
            line_int = 100

        # Query PO to link po_id
        po_stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == po_num)
        po_res = await db.execute(po_stmt)
        po_obj = po_res.scalar_one_or_none()

        sample_carton = next((c for c in req.cartons if c.po_number == po_num), req.cartons[0])

        sl = ShipmentLine(
            id=uuid.uuid4(),
            company_id=company_id,
            shipment_id=shipment.id,
            po_id=po_obj.id if po_obj else None,
            po_number=po_num,
            po_line_number=line_int,
            material_number=sample_carton.product_code,
            quantity=int(total_qty),
            unit_of_measure=sample_carton.uom or "M",
        )
        shipment_lines.append(sl)

    # 6. Generate Calzedonia ASN XML (SdDataSlice)
    xml_content = generate_asn_xml(
        company_name=company_name,
        group_code=group_code,
        supplier_code=actual_supp_code,
        packing_slip_number=shipment_number,
        packing_slip_date=shipment_date,
        delivery_date=est_arrival_date or shipment_date,
        boxes=boxes_for_xml,
        note=req.note or "",
    )

    # 7. Validate ASN XML with Two-Phase Validator
    val_xml_result = validate_asn_xml(
        xml_content=xml_content,
        supplier_code=actual_supp_code,
    )
    is_xml_valid = val_xml_result.valid

    asn_number = f"ASN-{shipment_number}"
    asn_record = ASNRecord(
        id=uuid.uuid4(),
        company_id=company_id,
        supplier_id=supplier_id,
        shipment_id=shipment.id,
        asn_number=asn_number,
        xml_content=xml_content,
        xml_validated=is_xml_valid,
        status=ASNStatus.VALIDATED.value if is_xml_valid else ASNStatus.DRAFT.value,
    )

    # 8. Save to DB
    try:
        db.add(shipment)
        for ps in packing_slips:
            db.add(ps)
        for sl in shipment_lines:
            db.add(sl)
        db.add(asn_record)
        await db.flush()

        # Update PO statuses (PARTIAL / COMPLETED)
        affected_pos = list({c.po_number for c in req.cartons if c.po_number})
        await update_po_statuses(db, affected_pos)

        await notification_service.notify_supplier(
            db,
            shipment.supplier_id,
            "SHIPMENT_CREATED",
            params={"shipment": shipment.shipment_number, "cartons": shipment.total_boxes},
            link=f"/shipments/{shipment.id}",
        )

        await db.commit()
    except Exception as e:
        logger.error("DB commit failed for direct shipment: %s", e)
        await db.rollback()
        raise CodedHTTPException(code="SHIPMENT_SAVE_FAILED",
            status_code=500,
            detail=f"Failed to save shipment to database: {str(e)}",
        )

    return {
        "success": True,
        "message": f"Shipment {shipment_number} created successfully with {total_cartons} cartons",
        "shipment": {
            "id": str(shipment.id),
            "shipment_number": shipment.shipment_number,
            "plant_code": shipment.plant_code,
            "status": shipment.status,
            "total_boxes": shipment.total_boxes,
            "total_pieces": shipment.total_pieces,
            "ship_date": shipment.ship_date.isoformat() if shipment.ship_date else None,
            "carrier": shipment.carrier,
        },
        "asn": {
            "id": str(asn_record.id),
            "asn_number": asn_record.asn_number,
            "status": asn_record.status,
            "xml_validated": asn_record.xml_validated,
            "xml_filename": get_asn_xml_filename(shipment_number, actual_supp_code),
            "email_subject": get_asn_email_subject(actual_supp_code, extract_asn_po_numbers(xml_content)),
            "xml_content": xml_content,
        },
        "handling_units": hu_numbers,
        "xml_validation": val_xml_result.to_dict(),
    }


# So searching the list for a plant's name works; shipments store only its code.
PLANT_SEARCH_NAMES = {
    "PPA1": "omega line ltd",
    "PPA2": "vavuniya apparels ltd",
    "PPB1": "alpha apparels ltd",
    "PPC1": "benji ltd",
    "PPD1": "sirio ltd",
}


@router.get("")
@router.get("/", include_in_schema=False)
async def list_shipments(
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    supplier_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    response: Response = None,  # type: ignore[assignment]  # injected by FastAPI
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    """
    One page of shipments, newest first, with carton, PO, and status details.
    The X-Total-Count header holds the number of matches on all pages.
    Suppliers see only their own.
    """
    supplier_id = scoped_supplier_id(current_user, supplier_id)
    try:
        stmt = (
            select(Shipment, ASNRecord.id.label("asn_id"), ASNRecord.xml_content)
            .outerjoin(ASNRecord, ASNRecord.shipment_id == Shipment.id)
            .options(selectinload(Shipment.lines), selectinload(Shipment.packing_slips))
            .order_by(desc(Shipment.created_at), Shipment.id)
        )
        if supplier_id:
            try:
                stmt = stmt.where(Shipment.supplier_id == uuid.UUID(supplier_id))
            except (ValueError, TypeError):
                pass
        if status and status != "ALL":
            stmt = stmt.where(Shipment.status == status)
        if search:
            search_clean = search.strip()
            po_subq = select(ShipmentLine.shipment_id).where(
                ShipmentLine.po_number.icontains(search_clean, autoescape=True)
            )
            carton_po_subq = select(PackingSlip.shipment_id).where(
                PackingSlip.dimensions.op("->>", return_type=String)("po_number").icontains(search_clean, autoescape=True)
            )
            plant_codes = [code for code, name in PLANT_SEARCH_NAMES.items() if search_clean.lower() in name]
            stmt = stmt.where(
                or_(
                    Shipment.shipment_number.icontains(search_clean, autoescape=True),
                    Shipment.plant_code.icontains(search_clean, autoescape=True),
                    Shipment.carrier.icontains(search_clean, autoescape=True),
                    Shipment.id.in_(po_subq),
                    Shipment.id.in_(carton_po_subq),
                    *(Shipment.plant_code.istartswith(code) for code in plant_codes),
                )
            )

        total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
        response.headers["X-Total-Count"] = str(total or 0)
        stmt = stmt.limit(limit).offset(offset)

        res = await db.execute(stmt)
        rows = res.all()

        results = []
        for s, asn_id, xml_content in rows:
            po_set = {line.po_number for line in (s.lines or []) if line.po_number}
            for ps in (s.packing_slips or []):
                if ps.dimensions and isinstance(ps.dimensions, dict) and ps.dimensions.get("po_number"):
                    po_set.add(str(ps.dimensions["po_number"]))

            primary_uom = s.lines[0].unit_of_measure if (s.lines and s.lines[0].unit_of_measure) else "M"
            if not s.lines and s.packing_slips:
                for ps in s.packing_slips:
                    if ps.dimensions and isinstance(ps.dimensions, dict) and ps.dimensions.get("uom"):
                        primary_uom = str(ps.dimensions["uom"])
                        break

            gw = sum(float(ps.gross_weight or 0) for ps in (s.packing_slips or []))
            nw = sum(float(ps.net_weight or 0) for ps in (s.packing_slips or []))

            # Extract exact destination plant (LegalName) from the official ASN XML
            destination_plant = None
            if xml_content:
                import re
                m = re.search(r"<LegalName>(.*?)</LegalName>", xml_content)
                if m:
                    legal_name = m.group(1).strip()
                    if s.plant_code and s.plant_code not in legal_name:
                        destination_plant = f"{legal_name} ({s.plant_code})"
                    else:
                        destination_plant = legal_name

            if not destination_plant and s.plant_code:
                pu = (s.plant_code or "").upper()
                if "PPB" in pu or "ALPHA" in pu:
                    destination_plant = f"Alpha Apparels Ltd ({s.plant_code})"
                elif "PPC" in pu or "BENJI" in pu:
                    destination_plant = f"Benji Ltd ({s.plant_code})"
                elif "PPD" in pu or "SIRIO" in pu:
                    destination_plant = f"Sirio Ltd ({s.plant_code})"
                elif "PPE" in pu or "VAVUNIYA" in pu:
                    destination_plant = f"Vavuniya Apparels Ltd ({s.plant_code})"
                else:
                    destination_plant = f"Omega Line Ltd ({s.plant_code})"

            results.append({
                "id": str(s.id),
                "shipment_number": s.shipment_number,
                "plant_code": s.plant_code,
                "destination_plant": destination_plant,
                "storage_location": s.storage_location,
                "status": s.status,
                "total_boxes": s.total_boxes,
                "total_pieces": s.total_pieces,
                "uom": primary_uom,
                "po_numbers": sorted(list(po_set)),
                "gross_weight": round(gw, 2) if gw > 0 else None,
                "net_weight": round(nw, 2) if nw > 0 else None,
                "ship_date": s.ship_date.isoformat() if s.ship_date else None,
                "carrier": s.carrier,
                "tracking_number": s.tracking_number,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "asn_id": str(asn_id) if asn_id else None,
            })
        return results
    except Exception as e:
        logger.warning("DB query for shipments failed: %s", e)
        return []


@router.get("/{id}")
async def get_shipment_detail(
    id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Retrieve full shipment details including lines and cartons."""
    try:
        stmt = (
            select(Shipment)
            .where(Shipment.id == id)
            .options(selectinload(Shipment.lines))
        )
        res = await db.execute(stmt)
        s = res.scalar_one_or_none()
        if not s or not owns_record(current_user, s.supplier_id):
            raise _shipment_not_found()

        # Get packing slips / cartons
        ps_stmt = select(PackingSlip).where(PackingSlip.shipment_id == id).order_by(PackingSlip.box_number)
        ps_res = await db.execute(ps_stmt)
        cartons = ps_res.scalars().all()

        # Get ASN record
        asn_stmt = select(ASNRecord).where(ASNRecord.shipment_id == id)
        asn_res = await db.execute(asn_stmt)
        asn = asn_res.scalar_one_or_none()

        po_set = {line.po_number for line in (s.lines or []) if line.po_number}
        for c in cartons:
            if c.dimensions and isinstance(c.dimensions, dict) and c.dimensions.get("po_number"):
                po_set.add(str(c.dimensions["po_number"]))

        primary_uom = s.lines[0].unit_of_measure if (s.lines and s.lines[0].unit_of_measure) else "M"
        if not s.lines and cartons:
            for c in cartons:
                if c.dimensions and isinstance(c.dimensions, dict) and c.dimensions.get("uom"):
                    primary_uom = str(c.dimensions["uom"])
                    break

        gw = sum(float(c.gross_weight or 0) for c in cartons)
        nw = sum(float(c.net_weight or 0) for c in cartons)

        destination_plant = None
        if asn and asn.xml_content:
            import re
            m = re.search(r"<LegalName>(.*?)</LegalName>", asn.xml_content)
            if m:
                legal_name = m.group(1).strip()
                if s.plant_code and s.plant_code not in legal_name:
                    destination_plant = f"{legal_name} ({s.plant_code})"
                else:
                    destination_plant = legal_name

        if not destination_plant and s.plant_code:
            pu = (s.plant_code or "").upper()
            if "PPB" in pu or "ALPHA" in pu:
                destination_plant = f"Alpha Apparels Ltd ({s.plant_code})"
            elif "PPC" in pu or "BENJI" in pu:
                destination_plant = f"Benji Ltd ({s.plant_code})"
            elif "PPD" in pu or "SIRIO" in pu:
                destination_plant = f"Sirio Ltd ({s.plant_code})"
            elif "PPE" in pu or "VAVUNIYA" in pu:
                destination_plant = f"Vavuniya Apparels Ltd ({s.plant_code})"
            else:
                destination_plant = f"Omega Line Ltd ({s.plant_code})"

        return {
            "id": str(s.id),
            "shipment_number": s.shipment_number,
            "plant_code": s.plant_code,
            "destination_plant": destination_plant,
            "storage_location": s.storage_location,
            "status": s.status,
            "total_boxes": s.total_boxes,
            "total_pieces": s.total_pieces,
            "uom": primary_uom,
            "po_numbers": sorted(list(po_set)),
            "gross_weight": round(gw, 2) if gw > 0 else None,
            "net_weight": round(nw, 2) if nw > 0 else None,
            "ship_date": s.ship_date.isoformat() if s.ship_date else None,
            "carrier": s.carrier,
            "tracking_number": s.tracking_number,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "cartons": [
                {
                    "box_number": c.box_number,
                    "hu_number": c.hu_number,
                    "gross_weight": float(c.gross_weight or 0),
                    "net_weight": float(c.net_weight or 0),
                    "details": c.dimensions or {},
                }
                for c in cartons
            ],
            "asn": {
                "id": str(asn.id) if asn else None,
                "asn_number": asn.asn_number if asn else None,
                "status": asn.status if asn else None,
                "xml_validated": asn.xml_validated if asn else False,
                "xml_content": asn.xml_content if asn else None,
            } if asn else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error retrieving shipment detail: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{id}/labels")
async def download_shipment_labels(
    id: uuid.UUID,
    size: str = Query("6x4", description="Label size: '6x4', '4x6', '4x3', 'a4' or 'custom'"),
    width: Optional[float] = Query(None, description="Custom label width"),
    height: Optional[float] = Query(None, description="Custom label height"),
    unit: str = Query("in", description="Unit of width and height: 'in', 'mm' or 'cm'"),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """
    Generate and stream industrial PDF labels with Code 39 barcodes
    for all cartons/boxes in this shipment with customizable size.
    """
    custom_size = None
    size_name = size if size in LABEL_SIZES else "6x4"  # goes into a header: never echo free text
    if size == "custom":
        try:
            custom_size = parse_custom_size(width or 0, height or 0, unit)
        except ValueError as e:
            raise CodedHTTPException(code="LABEL_SIZE_INVALID", status_code=400, detail=str(e))
        size_name = f"{width:g}x{height:g}{unit}"
    try:
        stmt = select(Shipment).where(Shipment.id == id)
        res = await db.execute(stmt)
        shipment = res.scalar_one_or_none()
        if not shipment or not owns_record(current_user, shipment.supplier_id):
            raise _shipment_not_found()

        # Get cartons
        ps_stmt = select(PackingSlip).where(PackingSlip.shipment_id == id).order_by(PackingSlip.box_number)
        ps_res = await db.execute(ps_stmt)
        cartons = ps_res.scalars().all()

        if not cartons:
            raise CodedHTTPException(code="NO_CARTONS", status_code=400, detail="No carton records found for this shipment")

        # Supplier info
        supp_name = "COATS THREAD EXPORTS (PVT) LTD"
        supp_code = "0000018194"
        if shipment.supplier_id:
            supp_stmt = select(Supplier).where(Supplier.id == shipment.supplier_id)
            supp_res = await db.execute(supp_stmt)
            supp = supp_res.scalar_one_or_none()
            if supp:
                supp_name = supp.name
                supp_code = supp.supplier_code

        # Resolve destination plant title for HU label header banner (e.g. SIRIO LTD, BENJI LTD, OMEGA LINE LTD)
        dest_plant_name = "SIRIO LTD"
        raw_plant_target = ""

        # 1. Try ASN record LegalName if available
        asn_stmt = select(ASNRecord).where(ASNRecord.shipment_id == id)
        asn_res = await db.execute(asn_stmt)
        asn_rec = asn_res.scalars().first()
        if asn_rec and asn_rec.xml_content:
            m = re.search(r"<LegalName>(.*?)</LegalName>", asn_rec.xml_content)
            if m and m.group(1).strip():
                raw_plant_target = m.group(1).strip()

        # 2. Try shipment.plant_code
        if not raw_plant_target and shipment.plant_code:
            raw_plant_target = shipment.plant_code

        # 3. Try checking carton POs
        buyer_val = None
        if cartons:
            first_po = (cartons[0].dimensions or {}).get("po_number")
            if first_po and first_po != "N/A":
                po_stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == str(first_po))
                po_res = await db.execute(po_stmt)
                po_obj = po_res.scalar_one_or_none()
                if po_obj:
                    buyer_val = (
                        getattr(po_obj, "client_code", None)
                        or (po_obj.extra_data.get("buyer_name") if getattr(po_obj, "extra_data", None) else None)
                        or getattr(po_obj, "buyer_name", None)
                    )
                    if not raw_plant_target:
                        raw_plant_target = po_obj.destination or getattr(po_obj, "plant_code", "") or ""

        if raw_plant_target or buyer_val:
            resolved = resolve_plant_and_location(raw_plant_target, buyer_name=buyer_val)
            dest_plant_name = resolved.get("plant_name", "").strip().upper() or "SIRIO LTD"

        labels_data: list[dict[str, Any]] = []
        total_boxes = len(cartons)

        for c in cartons:
            meta = c.dimensions or {}
            labels_data.append({
                "hu_number": c.hu_number or c.barcode_data or "",
                "supplier_name": supp_name,
                "supplier_code": supp_code,
                "destination_plant": dest_plant_name,
                "po_number": meta.get("po_number", "N/A"),
                "po_line_number": str(meta.get("po_line", "100")),
                "material_code": meta.get("product_code", "MATERIAL"),
                "material_description": f"Item {meta.get('product_code', '')}",
                "product_code_partner": meta.get("supplier_carton_ref", ""),
                "qty": float(meta.get("quantity", 0.0)),
                "unit_of_measure": meta.get("uom", "M"),
                "batch_code": meta.get("lot_number", ""),
                "gross_weight": float(c.gross_weight or 0.0),
                "net_weight": float(c.net_weight or 0.0),
                "box_index": c.box_number or 1,
                "total_boxes": total_boxes,
                "label_date": shipment.ship_date.strftime("%d-%m-%Y") if shipment.ship_date else datetime.now().strftime("%d-%m-%Y"),
            })

        pdf_bytes = generate_batch_labels(labels_data, size=size, custom_size=custom_size)

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename=Labels_{shipment.shipment_number}_{size_name}.pdf",
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Label generation failed: %s", e)
        raise CodedHTTPException(code="LABELS_FAILED", status_code=500, detail=f"Failed to generate labels: {str(e)}")


@router.delete("/{shipment_id}")
async def delete_shipment(
    shipment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Delete a shipment and restore allocated Purchase Order quantities and statuses.
    1. Collects all affected PO numbers from shipment_lines and packing_slips.
    2. Deletes associated ASNRecord and PackingSlip entries.
    3. Deletes ShipmentLine and Shipment.
    4. Automatically recalculates and restores PO statuses back to ACTIVE / open balance.
    """
    stmt = (
        select(Shipment)
        .options(
            selectinload(Shipment.lines),
            selectinload(Shipment.packing_slips),
            selectinload(Shipment.asn_records),
        )
        .where(Shipment.id == shipment_id)
    )
    res = await db.execute(stmt)
    shipment = res.scalar_one_or_none()
    if not shipment or not owns_record(current_user, shipment.supplier_id):
        raise _shipment_not_found()

    # Collect affected PO numbers
    affected_pos = set()
    for line in shipment.lines:
        if line.po_number:
            affected_pos.add(line.po_number.strip())
    for ps in shipment.packing_slips:
        if ps.dimensions and isinstance(ps.dimensions, dict):
            po_num = ps.dimensions.get("po_number")
            if po_num:
                affected_pos.add(str(po_num).strip())

    shipment_num = shipment.shipment_number

    # 1. Delete associated ASNRecords
    for asn_rec in shipment.asn_records:
        await db.delete(asn_rec)
    asn_fallback = await db.execute(select(ASNRecord).where(ASNRecord.shipment_id == shipment_id))
    for extra_asn in asn_fallback.scalars().all():
        await db.delete(extra_asn)

    # 2. Delete associated PackingSlips
    for ps_rec in shipment.packing_slips:
        await db.delete(ps_rec)
    ps_fallback = await db.execute(select(PackingSlip).where(PackingSlip.shipment_id == shipment_id))
    for extra_ps in ps_fallback.scalars().all():
        await db.delete(extra_ps)

    # 3. Delete ShipmentLines
    for sl_rec in shipment.lines:
        await db.delete(sl_rec)
    sl_fallback = await db.execute(select(ShipmentLine).where(ShipmentLine.shipment_id == shipment_id))
    for extra_sl in sl_fallback.scalars().all():
        await db.delete(extra_sl)

    # 4. Delete Shipment
    await db.delete(shipment)
    await db.flush()

    # 5. Recalculate PO statuses for all affected POs so they return to ACTIVE and 100% balance
    if affected_pos:
        await update_po_statuses(db, list(affected_pos))

    await db.commit()
    logger.info("Deleted shipment %s and restored PO balances for %s", shipment_num, list(affected_pos))

    return {
        "success": True,
        "message": f"Shipment {shipment_num} deleted and PO balances successfully restored",
        "affected_pos": list(affected_pos),
    }

