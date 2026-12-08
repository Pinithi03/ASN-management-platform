"""
IUNGO / EDI dispatch settings: the address ASN XML emails are sent to.
Admins set it on the Settings page; it is stored in
companies.settings["iungo_dispatch_email"]. The sending account is always the
server's own mailbox (SMTP_* in .env).

Admins are not tied to one plant, so these are platform-wide settings: they
are written to every company row and read from the first one.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company


async def first_company(db: AsyncSession) -> Company | None:
    res = await db.execute(select(Company).order_by(Company.created_at).limit(1))
    return res.scalar_one_or_none()


def dispatch_recipient(comp: Company | None) -> str | None:
    """The configured IUNGO dispatch address, or None if no admin has set one."""
    if comp and comp.settings:
        value = (comp.settings.get("iungo_dispatch_email") or "").strip()
        return value or None
    return None
