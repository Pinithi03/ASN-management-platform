"""
Supplier Management Endpoints — /api/v1/suppliers

Suppliers are onboarded only by an admin. Every endpoint here is admin-only,
except:
  - GET  /suppliers/me                 the logged-in supplier's own profile
  - POST /suppliers/{id}/avatar        admin, or that supplier itself
  - POST /suppliers/{id}/hu-number     admin, or that supplier itself (once)
A supplier's identity always comes from the token, never from the URL or body.
"""

from __future__ import annotations

import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.languages import Language, normalise_language, to_keycloak_locale
from app.api.v1.deps import CurrentUser, get_current_user, require_admin
from app.models.enums import UserRole
from app.services.keycloak_admin import (
    verify_admin_password,
    set_supplier_enabled_in_keycloak,
    delete_supplier_from_keycloak,
)
from app.db.session import get_db
from app.models.parsed_data import ParsedData
from app.models.purchase_order import PurchaseOrder
from app.models.supplier import Supplier
from app.models.user import User
from app.services import notification_service, supplier_onboarding

logger = logging.getLogger(__name__)

router = APIRouter()


async def set_supplier_hu_sequence(db: AsyncSession, supplier_id: uuid.UUID, hu_number_str: str) -> None:
    """Synchronize a supplier's current HU number with the atomic hu_sequences sequence tracker."""
    from app.models.hu_sequence import HUSequence
    from app.models.packing_slip import PackingSlip
    from app.models.shipment import Shipment

    clean = hu_number_str.strip()
    digits = "".join(filter(str.isdigit, clean))
    if not digits:
        return
    running_seq = int(digits[-10:]) if len(digits) >= 10 else int(digits)

    # Check if this supplier already has packing slips/shipments using higher or equal HU serials
    max_hu_stmt = (
        select(PackingSlip.hu_number)
        .join(Shipment, PackingSlip.shipment_id == Shipment.id)
        .where(
            Shipment.supplier_id == supplier_id,
            Shipment.status != "CANCELLED",
        )
    )
    existing_res = await db.execute(max_hu_stmt)
    existing_hus = existing_res.scalars().all()
    serials = [int(h[10:]) for h in existing_hus if len(h) == 20 and h[10:].isdigit()]
    if serials:
        max_used = max(serials)
        if running_seq < max_used:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Cannot set last used HU sequence to #{running_seq}. "
                    f"Handling Units up to #{max_used} have already been used in existing active shipments. "
                    f"Last used sequence must be at least #{max_used} (next carton will be #{running_seq + 1}). "
                    f"To start from a lower number, please delete or cancel the existing test shipments first."
                ),
            )

    # The number entered by the user is the LAST USED number (e.g. 0 for new supplier, or 50 if already used up to 50).
    # Since get_next_hu_sequence and generate_hu_numbers allocate starting from last_number + 1,
    # we directly store running_seq as last_number so the very next carton generated is running_seq + 1.
    last_num = max(0, running_seq)
    stmt = select(HUSequence).where(HUSequence.supplier_id == supplier_id)
    res = await db.execute(stmt)
    seq = res.scalar_one_or_none()
    if seq:
        seq.last_number = last_num
    else:
        seq = HUSequence(supplier_id=supplier_id, last_number=last_num)
        db.add(seq)


# ─── Pydantic Schemas ───────────────────────────────────────────

class SupplierDeleteRequest(BaseModel):
    admin_password: Optional[str] = None
    permanent: Optional[bool] = False


class SupplierHUNumberRequest(BaseModel):
    current_hu_number: str = Field(..., min_length=1, max_length=50)


class SupplierResponse(BaseModel):
    id: str
    supplier_code: str
    name: str
    email: str
    contact_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = None
    tax_id: Optional[str] = None
    category: Optional[str] = None
    profile_picture_url: Optional[str] = None
    current_hu_number: Optional[str] = None
    hu_locked: bool = False
    preferred_language: str = "en"
    is_active: bool = True
    is_deleted: bool = False
    deleted_at: Optional[str] = None
    onboarded_at: str
    updated_at: Optional[str] = None
    last_profile_updated_at: Optional[str] = None
    total_pos: int = 0
    latest_po_date: Optional[str] = None
    detected_via: Optional[str] = None
    is_pending_approval: bool = False
    has_credentials_issued: bool = False
    # Set only in the POST /suppliers response: shown to the admin once, never stored.
    temporary_password: Optional[str] = None
    temp_password_expires_at: Optional[str] = None
    requires_password_change: bool = False
    credentials_emailed: bool = False
    linked_pos: int = 0
    # Portal link for the login dialog; same value the welcome email uses (PORTAL_URL).
    portal_url: Optional[str] = None

    model_config = {"from_attributes": True}


class SupplierCredentialsResponse(BaseModel):
    """A freshly issued temporary password, returned once (Keycloak keeps only its hash)."""
    supplier_id: str
    supplier_code: str
    name: str
    email: str
    username: str
    temporary_password: str
    portal_url: str
    requires_password_change: bool = True
    credentials_emailed: bool = False
    message: str = "Temporary password set. The supplier must change it at first login."


class SupplierCreateRequest(BaseModel):
    supplier_code: str = Field(..., min_length=2, max_length=50)
    name: str = Field(..., min_length=2, max_length=200)
    email: str = Field(..., min_length=3, max_length=255)
    contact_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = "Sri Lanka"
    tax_id: Optional[str] = None
    category: Optional[str] = "Textiles & Garments"
    profile_picture_url: Optional[str] = None
    current_hu_number: Optional[str] = None
    is_active: bool = True
    preferred_language: Language = "en"


class SupplierUpdateRequest(BaseModel):
    name: Optional[str] = None
    supplier_code: Optional[str] = None
    email: Optional[str] = None
    contact_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = None
    tax_id: Optional[str] = None
    category: Optional[str] = None
    profile_picture_url: Optional[str] = None
    current_hu_number: Optional[str] = None
    hu_locked: Optional[bool] = None
    is_active: Optional[bool] = None
    preferred_language: Optional[Language] = None


# ─── ENDPOINTS ──────────────────────────────────────────────────

def _to_response(supp: Supplier, *, total_pos: int = 0, latest_po_date: Optional[datetime] = None, **extra) -> SupplierResponse:
    now = datetime.now(timezone.utc).isoformat()
    return SupplierResponse(
        id=str(supp.id),
        supplier_code=supp.supplier_code,
        name=supp.name,
        email=supp.email,
        contact_name=supp.contact_name,
        phone=supp.phone,
        address=supp.address,
        country=supp.country,
        tax_id=supp.tax_id,
        category=supp.category,
        profile_picture_url=supp.profile_picture_url,
        current_hu_number=supp.current_hu_number,
        hu_locked=bool(supp.hu_locked),
        preferred_language=supp.preferred_language or "en",
        is_active=bool(supp.is_active),
        is_deleted=bool(supp.is_deleted),
        deleted_at=supp.deleted_at.isoformat() if supp.deleted_at else None,
        onboarded_at=supp.created_at.isoformat() if supp.created_at else now,
        updated_at=supp.updated_at.isoformat() if supp.updated_at else None,
        last_profile_updated_at=supp.updated_at.isoformat() if supp.updated_at else None,
        total_pos=total_pos,
        latest_po_date=latest_po_date.isoformat() if latest_po_date else None,
        **extra,
    )


async def _po_count(db: AsyncSession, supplier_id: uuid.UUID) -> int:
    return (
        await db.execute(select(func.count(PurchaseOrder.id)).where(PurchaseOrder.supplier_id == supplier_id))
    ).scalar() or 0


def _has_login(keycloak_id: Optional[str]) -> bool:
    """Placeholder ids ("kc-supp-<code>") were written when Keycloak provisioning failed."""
    return bool(keycloak_id) and not keycloak_id.startswith("kc-supp-")


def _ensure_own_supplier(current_user: CurrentUser, supp: Supplier) -> None:
    """Admins may act on any supplier; a supplier only on the one in its token."""
    if current_user.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        return
    if current_user.supplier_id is None or current_user.supplier_id != supp.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only change your own profile.")


@router.get("/me", response_model=SupplierResponse)
async def get_my_supplier(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> SupplierResponse:
    """
    The logged-in supplier's own profile, from the supplier_id in the token.
    Archived suppliers are returned too (is_deleted=true) so the portal can show its lockout screen.
    """
    if current_user.role != UserRole.SUPPLIER or not current_user.supplier_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This login is not linked to a supplier.")
    supp = (
        await db.execute(select(Supplier).where(Supplier.id == current_user.supplier_id))
    ).scalar_one_or_none()
    if supp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier profile not found.")
    return _to_response(supp, total_pos=await _po_count(db, supp.id), has_credentials_issued=True)


@router.get("", response_model=list[SupplierResponse], dependencies=[Depends(require_admin)])
@router.get("/", response_model=list[SupplierResponse], include_in_schema=False, dependencies=[Depends(require_admin)])
async def list_suppliers(
    db: AsyncSession = Depends(get_db),
    search: Optional[str] = Query(None, description="Search by name, code, email, or contact"),
    active_only: Optional[bool] = Query(None, description="Filter by active status"),
    archived_only: Optional[bool] = Query(False, description="Filter for archived/deleted suppliers only"),
    include_deleted: Optional[bool] = Query(False, description="Include soft-deleted suppliers"),
) -> list[SupplierResponse]:
    """List onboarded suppliers (admin only), with PO counts and whether a portal login exists."""
    query = select(Supplier).order_by(Supplier.name.asc())
    if archived_only:
        query = query.where(Supplier.is_deleted.is_(True))
    elif not include_deleted:
        query = query.where(Supplier.is_deleted.is_(False))

    if isinstance(active_only, bool):
        query = query.where(Supplier.is_active == active_only)
    if isinstance(search, str) and search.strip():
        s_term = f"%{search.strip()}%"
        query = query.where(
            or_(
                Supplier.name.ilike(s_term),
                Supplier.supplier_code.ilike(s_term),
                Supplier.email.ilike(s_term),
                Supplier.contact_name.ilike(s_term),
            )
        )

    res = await db.execute(query)
    suppliers = res.scalars().all()

    # Pre-fetch PO stats per supplier
    po_counts_stmt = select(
        PurchaseOrder.supplier_id,
        func.count(PurchaseOrder.id).label("total_pos"),
        func.max(PurchaseOrder.created_at).label("latest_po_date"),
    ).where(PurchaseOrder.supplier_id.isnot(None)).group_by(PurchaseOrder.supplier_id)

    po_counts_res = await db.execute(po_counts_stmt)
    po_stats_map = {
        row.supplier_id: (row.total_pos, row.latest_po_date)
        for row in po_counts_res.fetchall()
    }

    with_login: set[uuid.UUID] = set()
    if suppliers:
        login_rows = await db.execute(
            select(User.supplier_id, User.keycloak_id).where(User.supplier_id.in_([x.id for x in suppliers]))
        )
        with_login = {row.supplier_id for row in login_rows.all() if _has_login(row.keycloak_id)}

    result = []
    for supp in suppliers:
        total_pos, latest_po = po_stats_map.get(supp.id, (0, None))
        result.append(
            _to_response(
                supp,
                total_pos=total_pos,
                latest_po_date=latest_po,
                detected_via="Iungo System Email" if total_pos > 0 else "Manual Onboarding",
                is_pending_approval=not supp.is_active and not supp.is_deleted,
                has_credentials_issued=supp.id in with_login,
            )
        )
    return result


@router.get("/lookup-xml/{supplier_code}", dependencies=[Depends(require_admin)])
async def lookup_supplier_xml(
    supplier_code: str,
    db: AsyncSession = Depends(get_db),
):
    """
    Search inbound parsed XML attachments in parsed_data for a supplier code
    and return prefilled supplier information for onboarding.
    """
    code_raw = supplier_code.strip()
    code_clean = code_raw.lstrip("0")
    code_padded = code_clean.zfill(10) if code_clean.isdigit() else code_raw

    # Check existing Supplier record if present
    supp_stmt = select(Supplier).where(
        or_(
            Supplier.supplier_code == code_raw,
            Supplier.supplier_code == code_clean,
            Supplier.supplier_code == code_padded,
        )
    )
    supp_res = await db.execute(supp_stmt)
    existing_supp = supp_res.scalars().first()

    stmt = select(ParsedData).where(
        or_(
            ParsedData.supplier_id_extracted == code_raw,
            ParsedData.supplier_id_extracted == code_clean,
            ParsedData.supplier_id_extracted == code_padded,
        )
    ).order_by(desc(ParsedData.created_at))
    res = await db.execute(stmt)
    all_pd = res.scalars().all()

    # Aggregate best available fields from all parsed XML records
    best_name = None
    best_country = None
    best_source_file = None

    for pd in all_pd:
        raw = pd.raw_extracted if pd and isinstance(pd.raw_extracted, dict) else {}
        if not raw:
            continue

        # Name
        s_name = raw.get("supplier_name") or raw.get("partner_name")
        if s_name and not best_name and not str(s_name).startswith("Supplier #"):
            best_name = str(s_name).strip()

        # Country
        s_country = raw.get("country")
        if s_country and not best_country and str(s_country).strip():
            best_country = str(s_country).strip()

        if not best_source_file and raw.get("source_filename"):
            best_source_file = raw.get("source_filename")

    # Blend with existing supplier in DB if not found in XML
    if existing_supp:
        if not best_name and existing_supp.name:
            best_name = existing_supp.name
        if not best_country and existing_supp.country:
            best_country = existing_supp.country

    # Verified fallbacks for known partner codes
    if code_clean == "111924":
        best_name = best_name or "ORIENT INTERNATIONAL HOLDING SHANGH FOREIGN TRADE CO.,LTD."
        best_country = best_country or "China"
    elif code_clean == "1122":
        best_name = best_name or "HAYLEYS FABRIC PLC"
        best_country = best_country or "Sri Lanka"
    elif code_clean == "18194":
        best_name = best_name or "COATS THREAD EXPORTS (PRIVATE) LIMITED"
        best_country = best_country or "Sri Lanka"
    elif code_clean == "80589":
        best_name = best_name or "SOUTH ASIA TEXTILES (PRIVATE) LIMITED"
        best_country = best_country or "Sri Lanka"

    if not all_pd and not existing_supp and not best_name:
        return {"found": False, "supplier_code": code_padded}

    return {
        "found": True,
        "supplier_code": code_padded,
        "name": best_name or f"Supplier #{code_padded}",
        "country": best_country or ("China" if code_clean == "111924" else "Sri Lanka"),
        "source_filename": best_source_file or "Inbound XML",
    }


async def _ensure_user_row(db: AsyncSession, supp: Supplier, keycloak_id: str) -> None:
    """One users row per supplier login, keyed by the real Keycloak id."""
    from app.models.company import Company

    usr = (
        await db.execute(
            select(User)
            .where(or_(User.keycloak_id == keycloak_id, User.supplier_id == supp.id))
            .order_by((User.keycloak_id == keycloak_id).desc())
            .limit(1)
        )
    ).scalars().first()
    if usr is None:
        company = (await db.execute(select(Company).limit(1))).scalar_one_or_none()
        usr = User(
            company_id=company.id if company else None,
            keycloak_id=keycloak_id,
            email=supp.email,
            full_name=supp.name,
            role="SUPPLIER",
            supplier_id=supp.id,
            is_active=True,
        )
        db.add(usr)
    else:
        usr.keycloak_id = keycloak_id
        usr.email = supp.email
        usr.full_name = supp.name
        usr.role = "SUPPLIER"
        usr.supplier_id = supp.id
        usr.is_active = True
    await db.flush()


async def _provision_login(supp: Supplier, temporary_password: str) -> dict:
    """Create or update the supplier's Keycloak user with a temporary password. Raises 502 on failure."""
    from app.services.keycloak_admin import provision_supplier_in_keycloak

    try:
        return await run_in_threadpool(
            provision_supplier_in_keycloak,
            supplier_code=supp.supplier_code,
            email=supp.email,
            name=supp.name,
            supplier_id=str(supp.id),
            temporary_password=temporary_password,
            locale=to_keycloak_locale(normalise_language(supp.preferred_language) or "en"),
        )
    except Exception as ex:  # noqa: BLE001 — any Keycloak problem means "no login"
        logger.error("Keycloak provisioning failed for supplier %s: %s", supp.supplier_code, ex)
        if "409" in str(ex):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Another Keycloak login already uses {supp.email}. Use a different email. Nothing was saved.",
            ) from ex
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not create the supplier's login in Keycloak, so nothing was saved. "
            "Check that Keycloak is running and try again.",
        ) from ex


def _portal_url() -> str:
    """The one portal link for suppliers: PORTAL_URL from .env, without a trailing slash."""
    return (get_settings().PORTAL_URL or "http://localhost:3000").rstrip("/")


def _send_welcome_email(supp: Supplier, temporary_password: str) -> bool:
    try:
        from app.services.email_sender import send_supplier_welcome_email

        return bool(
            send_supplier_welcome_email(
                to_email=supp.email,
                supplier_name=supp.name,
                supplier_code=supp.supplier_code,
                temporary_password=temporary_password,
                portal_url=_portal_url(),
                language=supp.preferred_language,
            )
        )
    except Exception as ex:  # noqa: BLE001 — the admin also gets the password on screen
        logger.error("Failed to send welcome email to %s: %s", supp.email, ex)
        return False


@router.post("", response_model=SupplierResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
@router.post("/", response_model=SupplierResponse, status_code=status.HTTP_201_CREATED, include_in_schema=False, dependencies=[Depends(require_admin)])
async def create_supplier(
    payload: SupplierCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> SupplierResponse:
    """
    Onboard a supplier (admin only) and create its Keycloak login.

    Keycloak is called before the commit: if it fails, nothing is saved (502).
    The temporary password is returned once in this response and is not stored.
    """
    code = payload.supplier_code.strip()
    problem = supplier_onboarding.email_problem(payload.email)
    if problem:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)

    dup = await supplier_onboarding.find_supplier_by_code(db, code)
    if dup:
        if dup.is_deleted:
            detail = f"Supplier #{dup.supplier_code} ({dup.name}) is archived. Restore it from the Archive instead."
        else:
            detail = f"Supplier code '{code}' already exists as #{dup.supplier_code} ({dup.name})."
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    country = payload.country.strip() if payload.country and payload.country.strip() else None
    if not country:
        xml_data = await lookup_supplier_xml(code, db)
        country = xml_data.get("country") if xml_data.get("found") else "Sri Lanka"

    has_hu = bool(payload.current_hu_number and payload.current_hu_number.strip())
    hu_str = payload.current_hu_number.strip() if has_hu else None
    if hu_str:
        digits = "".join(filter(str.isdigit, hu_str))
        if digits:
            running_seq = int(digits[-10:]) if len(digits) >= 10 else int(digits)
            hu_str = f"1{code.lstrip('0').zfill(9)}{str(running_seq).zfill(10)}"

    new_supp = Supplier(
        supplier_code=code,
        name=payload.name.strip(),
        email=payload.email.strip().lower(),
        contact_name=payload.contact_name.strip() if payload.contact_name else None,
        phone=payload.phone.strip() if payload.phone else None,
        address=payload.address.strip() if payload.address else None,
        country=country,
        tax_id=payload.tax_id.strip() if payload.tax_id else None,
        category=payload.category.strip() if payload.category else "Textiles & Garments",
        profile_picture_url=payload.profile_picture_url.strip() if payload.profile_picture_url else None,
        current_hu_number=hu_str,
        hu_locked=has_hu,
        is_active=payload.is_active,
        preferred_language=payload.preferred_language,
    )
    db.add(new_supp)
    await db.flush()
    if hu_str:
        await set_supplier_hu_sequence(db, new_supp.id, hu_str)
    linked = await supplier_onboarding.link_unassigned_pos(db, new_supp)

    temp_pw = supplier_onboarding.generate_temporary_password()
    try:
        kc = await _provision_login(new_supp, temp_pw)
    except HTTPException:
        await db.rollback()
        raise

    try:
        await _ensure_user_row(db, new_supp, kc["keycloak_id"])
        await notification_service.notify_admins(
            db,
            "SUPPLIER_ONBOARDED",
            params={"name": new_supp.name, "code": new_supp.supplier_code},
            link=f"/suppliers/{new_supp.id}/edit",
        )
        await db.commit()
    except Exception as ex:
        await db.rollback()
        logger.error("Saving supplier %s failed after Keycloak provisioning: %s", code, ex)
        if kc.get("action") == "created":
            await run_in_threadpool(delete_supplier_from_keycloak, code)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The supplier could not be saved, so its new login was removed again. Nothing was saved.",
        ) from ex
    await db.refresh(new_supp)

    email_sent = await run_in_threadpool(_send_welcome_email, new_supp, temp_pw)

    return _to_response(
        new_supp,
        total_pos=linked,
        has_credentials_issued=True,
        temporary_password=temp_pw,
        requires_password_change=True,
        credentials_emailed=email_sent,
        linked_pos=linked,
        portal_url=_portal_url(),
    )


@router.put("/{supplier_id}", response_model=SupplierResponse, dependencies=[Depends(require_admin)])
async def update_supplier(
    supplier_id: str,
    payload: SupplierUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> SupplierResponse:
    """
    Update an existing supplier profile and keep it 100% synchronized with database.
    """
    # Search by UUID or by supplier_code
    supp: Optional[Supplier] = None
    try:
        supp_uuid = uuid.UUID(supplier_id)
        res = await db.execute(select(Supplier).where(Supplier.id == supp_uuid))
        supp = res.scalar_one_or_none()
    except ValueError:
        pass

    if not supp:
        res = await db.execute(
            select(Supplier).where(Supplier.supplier_code == supplier_id)
        )
        supp = res.scalar_one_or_none()

    if not supp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Supplier with ID or code '{supplier_id}' not found.",
        )

    # Update provided fields
    if payload.name is not None:
        supp.name = payload.name.strip()
    if payload.supplier_code is not None and payload.supplier_code.strip() != supp.supplier_code:
        other = await supplier_onboarding.find_supplier_by_code(db, payload.supplier_code)
        if other is not None and other.id != supp.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Supplier code '{payload.supplier_code.strip()}' already exists as #{other.supplier_code} ({other.name}).",
            )
        supp.supplier_code = payload.supplier_code.strip()
    if payload.email is not None:
        problem = supplier_onboarding.email_problem(payload.email)
        if problem:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)
        supp.email = payload.email.strip().lower()
    if payload.contact_name is not None:
        supp.contact_name = payload.contact_name.strip() or None
    if payload.phone is not None:
        supp.phone = payload.phone.strip() or None
    if payload.address is not None:
        supp.address = payload.address.strip() or None
    if payload.country is not None:
        supp.country = payload.country.strip() or None
    if payload.tax_id is not None:
        supp.tax_id = payload.tax_id.strip() or None
    if payload.category is not None:
        supp.category = payload.category.strip() or None
    if payload.profile_picture_url is not None:
        supp.profile_picture_url = payload.profile_picture_url.strip() or None
    if payload.current_hu_number is not None:
        hu_val = payload.current_hu_number.strip() if payload.current_hu_number else None
        if hu_val:
            digits = "".join(filter(str.isdigit, hu_val))
            if digits:
                running_seq = int(digits[-10:]) if len(digits) >= 10 else int(digits)
                clean_code = (supp.supplier_code or "").lstrip("0").zfill(9)
                formatted_hu = f"1{clean_code}{str(running_seq).zfill(10)}"
                supp.current_hu_number = formatted_hu
            else:
                supp.current_hu_number = hu_val
            supp.hu_locked = True
            await set_supplier_hu_sequence(db, supp.id, hu_val)
        else:
            supp.current_hu_number = None
            supp.hu_locked = False
            from app.models.hu_sequence import HUSequence
            stmt = select(HUSequence).where(HUSequence.supplier_id == supp.id)
            res = await db.execute(stmt)
            seq = res.scalar_one_or_none()
            if seq:
                seq.last_number = 0
    if payload.hu_locked is not None:
        supp.hu_locked = payload.hu_locked
    if payload.is_active is not None:
        supp.is_active = payload.is_active
    language_changed = (
        payload.preferred_language is not None and payload.preferred_language != supp.preferred_language
    )
    if payload.preferred_language is not None:
        supp.preferred_language = payload.preferred_language

    await db.commit()
    await db.refresh(supp)

    if language_changed:
        # Keep the supplier's Keycloak login language in sync (best effort)
        from app.services.keycloak_admin import set_supplier_locale_in_keycloak
        await run_in_threadpool(
            set_supplier_locale_in_keycloak, supp.supplier_code, to_keycloak_locale(supp.preferred_language)
        )

    # Count POs
    po_cnt = (
        await db.execute(
            select(func.count(PurchaseOrder.id)).where(
                PurchaseOrder.supplier_id == supp.id
            )
        )
    ).scalar() or 0

    return SupplierResponse(
        id=str(supp.id),
        supplier_code=supp.supplier_code,
        name=supp.name,
        email=supp.email,
        contact_name=supp.contact_name,
        phone=supp.phone,
        address=supp.address,
        country=supp.country,
        tax_id=supp.tax_id,
        category=supp.category,
        profile_picture_url=supp.profile_picture_url,
        current_hu_number=supp.current_hu_number,
        hu_locked=bool(supp.hu_locked),
        preferred_language=supp.preferred_language or "en",
        is_active=supp.is_active,
        is_deleted=bool(supp.is_deleted),
        deleted_at=supp.deleted_at.isoformat() if supp.deleted_at else None,
        onboarded_at=supp.created_at.isoformat() if supp.created_at else datetime.now(timezone.utc).isoformat(),
        updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        last_profile_updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        total_pos=po_cnt,
        latest_po_date=None,
    )


class SupplierAvatarRequest(BaseModel):
    profile_picture_url: Optional[str] = None


@router.post("/{supplier_id_or_code}/avatar", response_model=SupplierResponse)
@router.put("/{supplier_id_or_code}/avatar", response_model=SupplierResponse)
async def update_supplier_avatar(
    supplier_id_or_code: str,
    payload: SupplierAvatarRequest,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Update or remove a supplier's profile picture (admin, or that supplier itself)."""
    supp = None
    try:
        val_uuid = uuid.UUID(supplier_id_or_code)
        supp = (await db.execute(select(Supplier).where(Supplier.id == val_uuid))).scalar_one_or_none()
    except (ValueError, AttributeError):
        pass

    if not supp:
        supp = (
            await db.execute(select(Supplier).where(Supplier.supplier_code == supplier_id_or_code.strip()))
        ).scalar_one_or_none()

    if not supp:
        clean = supplier_id_or_code.strip().lstrip("0")
        if clean:
            supp = (
                await db.execute(
                    select(Supplier).where(func.ltrim(Supplier.supplier_code, "0") == clean)
                )
            ).scalar_one_or_none()

    if not supp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Supplier '{supplier_id_or_code}' not found.",
        )
    _ensure_own_supplier(current_user, supp)

    supp.profile_picture_url = payload.profile_picture_url.strip() if payload.profile_picture_url else None
    await db.commit()
    await db.refresh(supp)

    po_cnt = (
        await db.execute(
            select(func.count(PurchaseOrder.id)).where(PurchaseOrder.supplier_id == supp.id)
        )
    ).scalar() or 0

    return SupplierResponse(
        id=str(supp.id),
        supplier_code=supp.supplier_code,
        name=supp.name,
        email=supp.email,
        contact_name=supp.contact_name,
        phone=supp.phone,
        address=supp.address,
        country=supp.country,
        tax_id=supp.tax_id,
        category=supp.category,
        profile_picture_url=supp.profile_picture_url,
        current_hu_number=supp.current_hu_number,
        hu_locked=bool(supp.hu_locked),
        preferred_language=supp.preferred_language or "en",
        is_active=supp.is_active,
        is_deleted=bool(supp.is_deleted),
        deleted_at=supp.deleted_at.isoformat() if supp.deleted_at else None,
        onboarded_at=supp.created_at.isoformat() if supp.created_at else datetime.now(timezone.utc).isoformat(),
        updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        last_profile_updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        total_pos=po_cnt,
        latest_po_date=None,
    )


@router.delete("/{supplier_id}", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin)])
@router.post("/{supplier_id}/delete", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin)])
async def delete_supplier(
    supplier_id: str,
    payload: Optional[SupplierDeleteRequest] = None,
    admin_password: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict:
    """
    Safely soft-delete/archive a supplier partner after verifying the administrator's password against Keycloak.
    Preserves all historical purchase orders and records for 1-click restore.
    """
    pwd = (payload.admin_password if payload and payload.admin_password else None) or admin_password
    if not pwd or not pwd.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Administrator password is required to verify deletion.",
        )

    admin_identifier = (current_user.username or current_user.email) if current_user else None
    if not verify_admin_password(admin_identifier, pwd.strip()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Security Verification Failed: Invalid administrator password. Deletion denied.",
        )

    supp: Optional[Supplier] = None
    try:
        supp_uuid = uuid.UUID(supplier_id)
        res = await db.execute(select(Supplier).where(Supplier.id == supp_uuid))
        supp = res.scalar_one_or_none()
    except ValueError:
        pass

    if not supp:
        res = await db.execute(
            select(Supplier).where(Supplier.supplier_code == supplier_id)
        )
        supp = res.scalar_one_or_none()

    if not supp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Supplier with ID or code '{supplier_id}' not found.",
        )

    code = supp.supplier_code.strip()

    is_perm = bool(payload and payload.permanent)

    # Soft-delete: mark is_deleted=True, deactivate, set timestamp
    # CRITICAL: We do NOT detach purchase orders or delete users, preserving all historical data and backup!
    supp.is_deleted = True
    supp.is_active = False
    supp.deleted_at = datetime.now(timezone.utc)

    # Sync with Keycloak
    try:
        if is_perm:
            delete_supplier_from_keycloak(code)
        else:
            set_supplier_enabled_in_keycloak(code, enabled=False)
    except Exception as ex:
        logger.warning("Could not sync supplier %s state to Keycloak: %s", code, ex)

    await notification_service.notify_admins(
        db,
        "SUPPLIER_ARCHIVED",
        params={"name": supp.name, "code": supp.supplier_code},
        link="/suppliers",
    )
    await db.commit()
    return {
        "status": "success",
        "message": f"Supplier {supp.name} (#{supp.supplier_code}) successfully moved to Archive / Trash. Login access has been disabled in Keycloak.",
        "id": str(supp.id),
        "supplier_code": supp.supplier_code,
    }


@router.post("/{supplier_id}/restore", response_model=SupplierResponse, dependencies=[Depends(require_admin)])
async def restore_supplier(
    supplier_id: str,
    db: AsyncSession = Depends(get_db),
) -> SupplierResponse:
    """
    Restore an archived / soft-deleted supplier partner back to active status.
    """
    supp: Optional[Supplier] = None
    try:
        supp_uuid = uuid.UUID(supplier_id)
        res = await db.execute(select(Supplier).where(Supplier.id == supp_uuid))
        supp = res.scalar_one_or_none()
    except ValueError:
        pass

    if not supp:
        res = await db.execute(
            select(Supplier).where(Supplier.supplier_code == supplier_id)
        )
        supp = res.scalar_one_or_none()

    if not supp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Supplier with ID or code '{supplier_id}' not found.",
        )

    code = supp.supplier_code.strip()

    supp.is_deleted = False
    supp.deleted_at = None
    supp.is_active = True

    # Re-enable in Keycloak
    try:
        set_supplier_enabled_in_keycloak(code, enabled=True)
    except Exception as ex:
        logger.warning("Could not re-enable supplier %s in Keycloak: %s", code, ex)

    await notification_service.notify_admins(
        db,
        "SUPPLIER_RESTORED",
        params={"name": supp.name, "code": supp.supplier_code},
        link=f"/suppliers/{supp.id}/edit",
    )
    await db.commit()
    await db.refresh(supp)

    po_cnt = (
        await db.execute(
            select(func.count(PurchaseOrder.id)).where(
                PurchaseOrder.supplier_id == supp.id
            )
        )
    ).scalar() or 0

    return SupplierResponse(
        id=str(supp.id),
        supplier_code=supp.supplier_code,
        name=supp.name,
        email=supp.email,
        contact_name=supp.contact_name,
        phone=supp.phone,
        address=supp.address,
        country=supp.country,
        tax_id=supp.tax_id,
        category=supp.category,
        profile_picture_url=supp.profile_picture_url,
        current_hu_number=supp.current_hu_number,
        hu_locked=bool(supp.hu_locked),
        preferred_language=supp.preferred_language or "en",
        is_active=supp.is_active,
        is_deleted=False,
        deleted_at=None,
        onboarded_at=supp.created_at.isoformat() if supp.created_at else datetime.now(timezone.utc).isoformat(),
        updated_at=supp.updated_at.isoformat() if supp.updated_at else None,
        last_profile_updated_at=supp.updated_at.isoformat() if supp.updated_at else None,
        total_pos=po_cnt,
        latest_po_date=None,
    )


def _is_uuid(val: str) -> bool:
    try:
        uuid.UUID(str(val))
        return True
    except (ValueError, TypeError):
        return False


# ─── REISSUE LOGIN ───────────────────────────────────────────────

@router.post(
    "/{supplier_id}/activate-credentials",
    response_model=SupplierCredentialsResponse,
    dependencies=[Depends(require_admin)],
)
async def activate_supplier_credentials(
    supplier_id: str,
    db: AsyncSession = Depends(get_db),
) -> SupplierCredentialsResponse:
    """
    "Reissue login" (admin only): set a new temporary password in Keycloak,
    activate the supplier and return the password once. The old password
    stops working. Creates the Keycloak user if it is missing.
    """
    supp_uuid = uuid.UUID(supplier_id) if _is_uuid(supplier_id) else None
    supplier = None
    if supp_uuid:
        supplier = (await db.execute(select(Supplier).where(Supplier.id == supp_uuid))).scalar_one_or_none()
    if supplier is None:
        supplier = await supplier_onboarding.find_supplier_by_code(db, supplier_id)
    if supplier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier not found")
    if supplier.is_deleted:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Restore this supplier before reissuing its login.")
    problem = supplier_onboarding.email_problem(supplier.email)
    if problem:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Add the supplier's real email on its profile first. {problem}",
        )

    temp_pw = supplier_onboarding.generate_temporary_password()
    kc = await _provision_login(supplier, temp_pw)

    supplier.is_active = True
    await _ensure_user_row(db, supplier, kc["keycloak_id"])
    await db.commit()

    email_sent = await run_in_threadpool(_send_welcome_email, supplier, temp_pw)

    return SupplierCredentialsResponse(
        supplier_id=str(supplier.id),
        supplier_code=supplier.supplier_code,
        name=supplier.name,
        email=supplier.email,
        username=kc.get("username") or supplier.supplier_code,
        temporary_password=temp_pw,
        portal_url=_portal_url(),
        credentials_emailed=email_sent,
    )


@router.post("/{supplier_id}/hu-number", response_model=SupplierResponse)
@router.put("/{supplier_id}/hu-number", response_model=SupplierResponse)
async def set_supplier_hu_number(
    supplier_id: str,
    payload: SupplierHUNumberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> SupplierResponse:
    """
    Configure or update the current/starting Handling Unit (HU) number for a supplier.
    - Suppliers can only set this ONCE in the Supplier Portal profile settings.
    - If hu_locked is True, subsequent edits by suppliers are prohibited and require System Admin assistance.
    - System Administrators can view and edit this field anytime from the Admin Dashboard.
    """
    supp: Optional[Supplier] = None
    try:
        supp_uuid = uuid.UUID(supplier_id)
        res = await db.execute(select(Supplier).where(Supplier.id == supp_uuid))
        supp = res.scalar_one_or_none()
    except (ValueError, AttributeError):
        pass

    if supp is None:
        res = await db.execute(select(Supplier).where(Supplier.supplier_code == supplier_id.strip()))
        supp = res.scalar_one_or_none()

    if supp is None:
        clean_code = supplier_id.strip().lstrip("0")
        res = await db.execute(select(Supplier).where(func.lstrip(Supplier.supplier_code, "0") == clean_code))
        supp = res.scalar_one_or_none()

    if supp is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Supplier with ID or code '{supplier_id}' not found.",
        )
    _ensure_own_supplier(current_user, supp)

    # Security & Role check:
    # Admin / Super Admin can edit anytime
    is_admin = current_user.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN)

    # If not admin, check if already locked
    if not is_admin and supp.hu_locked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Handling Unit (HU) Number is locked and can only be set once. Please contact your System Administrator to change it.",
        )

    hu_val = payload.current_hu_number.strip()
    if not hu_val:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="HU Number cannot be empty.",
        )

    digits = "".join(filter(str.isdigit, hu_val))
    if digits:
        running_seq = int(digits[-10:]) if len(digits) >= 10 else int(digits)
        clean_code = (supp.supplier_code or "0000018194").lstrip("0").zfill(9)
        formatted_hu = f"1{clean_code}{str(running_seq).zfill(10)}"
        supp.current_hu_number = formatted_hu
    else:
        supp.current_hu_number = hu_val

    supp.hu_locked = True
    await set_supplier_hu_sequence(db, supp.id, hu_val)
    await db.commit()
    await db.refresh(supp)

    po_cnt = (
        await db.execute(
            select(func.count(PurchaseOrder.id)).where(PurchaseOrder.supplier_id == supp.id)
        )
    ).scalar() or 0

    return SupplierResponse(
        id=str(supp.id),
        supplier_code=supp.supplier_code,
        name=supp.name,
        email=supp.email,
        contact_name=supp.contact_name,
        phone=supp.phone,
        address=supp.address,
        country=supp.country,
        tax_id=supp.tax_id,
        category=supp.category,
        profile_picture_url=supp.profile_picture_url,
        current_hu_number=supp.current_hu_number,
        hu_locked=bool(supp.hu_locked),
        preferred_language=supp.preferred_language or "en",
        is_active=supp.is_active,
        is_deleted=bool(supp.is_deleted),
        deleted_at=supp.deleted_at.isoformat() if supp.deleted_at else None,
        onboarded_at=supp.created_at.isoformat() if supp.created_at else datetime.now(timezone.utc).isoformat(),
        updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        last_profile_updated_at=supp.updated_at.isoformat() if supp.updated_at else datetime.now(timezone.utc).isoformat(),
        total_pos=po_cnt,
        latest_po_date=None,
    )

