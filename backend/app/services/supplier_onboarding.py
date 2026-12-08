"""
Supplier onboarding helpers.

Suppliers are created only by an admin (POST /suppliers). PO ingestion never
creates suppliers: a PO for an unknown code is saved with supplier_id=None and
its code in extra_data["supplier_code"]; onboarding that code later links it.
"""

from __future__ import annotations

import logging
import re
import secrets
import string
from typing import Optional

from sqlalchemy import String, and_, func, literal_column, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.email_message import EmailRecord
from app.models.notification import Notification
from app.models.purchase_order import PurchaseOrder
from app.models.supplier import Supplier
from app.services import notification_service

logger = logging.getLogger(__name__)

SUPPLIER_NOT_ONBOARDED = "SUPPLIER_NOT_ONBOARDED"

# Placeholder domains the old auto-import used; never a real supplier inbox.
PLACEHOLDER_EMAIL_DOMAINS = ("supplier.local", "oniverse.local")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Realm policy: at least 12 characters with upper, lower, digit and special.
TEMP_PASSWORD_LENGTH = 16
_SPECIALS = "!@#$%^&*-_=+?"


def normalise_code(code: Optional[str]) -> str:
    """Comparable form of a supplier code: trimmed, upper-case, no leading zeros."""
    raw = (code or "").strip().upper()
    return raw.lstrip("0") or raw


def code_variants(code: Optional[str]) -> list[str]:
    """Spellings of one supplier code: "18194", "0000018194" and the raw input."""
    raw = (code or "").strip()
    if not raw:
        return []
    clean = raw.lstrip("0") or raw
    variants = {raw, clean, raw.upper(), clean.upper()}
    if clean.isdigit():
        variants.add(clean.zfill(10))
    return sorted(variants)


def _code_match(code: str):
    """SQL condition: Supplier.supplier_code equals `code`, ignoring leading zeros and case."""
    return func.upper(func.ltrim(Supplier.supplier_code, "0")) == normalise_code(code)


async def find_supplier_by_code(
    db: AsyncSession, code: Optional[str], *, include_deleted: bool = True
) -> Optional[Supplier]:
    if not (code or "").strip():
        return None
    stmt = select(Supplier).where(_code_match(code))
    if not include_deleted:
        stmt = stmt.where(Supplier.is_deleted.is_(False))
    return (await db.execute(stmt.limit(1))).scalars().first()


def email_problem(email: Optional[str]) -> Optional[str]:
    """Why an onboarding email is not acceptable, or None when it is."""
    value = (email or "").strip().lower()
    if not value:
        return "Email is required."
    if not _EMAIL_RE.match(value):
        return "Enter a valid email address."
    domain = value.rsplit("@", 1)[1]
    if domain in PLACEHOLDER_EMAIL_DOMAINS:
        return f"@{domain} is a placeholder address. Enter the supplier's real email."
    return None


def generate_temporary_password(length: int = TEMP_PASSWORD_LENGTH) -> str:
    """Random password that satisfies the realm policy (one of each class, then shuffled)."""
    length = max(length, 12)
    pools = (string.ascii_uppercase, string.ascii_lowercase, string.digits, _SPECIALS)
    chars = [secrets.choice(pool) for pool in pools]
    everything = "".join(pools)
    chars += [secrets.choice(everything) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _po_supplier_code():
    return PurchaseOrder.extra_data.op("->>", return_type=String)(literal_column("'supplier_code'"))


async def link_unassigned_pos(db: AsyncSession, supplier: Supplier) -> int:
    """
    Attach POs saved without a supplier (unknown code at ingest) to `supplier`, and the
    unassigned emails they came from, so the supplier can open them. Returns the PO count.
    """
    stmt = (
        update(PurchaseOrder)
        .where(
            and_(
                PurchaseOrder.supplier_id.is_(None),
                func.upper(func.ltrim(_po_supplier_code(), "0")) == normalise_code(supplier.supplier_code),
            )
        )
        .values(supplier_id=supplier.id)
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(stmt)
    linked = int(result.rowcount or 0)
    if linked:
        await db.execute(
            update(EmailRecord)
            .where(
                EmailRecord.supplier_id.is_(None),
                EmailRecord.id.in_(
                    select(PurchaseOrder.source_email_id).where(PurchaseOrder.supplier_id == supplier.id)
                ),
            )
            .values(supplier_id=supplier.id)
            .execution_options(synchronize_session=False)
        )
    return linked


async def notify_not_onboarded(db: AsyncSession, code: str, *, name: Optional[str], po_number: str) -> None:
    """Tell admins a PO arrived for a supplier that is not onboarded, once per code. Never raises."""
    try:
        already = await db.execute(
            select(Notification.id)
            .where(
                Notification.type == SUPPLIER_NOT_ONBOARDED,
                or_(*[Notification.params["code"].astext == v for v in code_variants(code)]),
            )
            .limit(1)
        )
        if already.first():
            return
    except Exception:  # noqa: BLE001 — a notification must never break PO ingestion
        logger.warning("Could not check earlier %s notifications for %s", SUPPLIER_NOT_ONBOARDED, code, exc_info=True)
        return
    await notification_service.notify_admins(
        db,
        SUPPLIER_NOT_ONBOARDED,
        params={"code": code, "name": name or "", "po": po_number},
        link=f"/suppliers/new?code={code}",
    )
