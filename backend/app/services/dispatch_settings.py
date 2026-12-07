"""
IUNGO / EDI dispatch settings: where ASN XML emails go and which SMTP account
sends them. Admins edit these on the Settings page; they are stored on the
companies table (recipient in companies.settings["iungo_dispatch_email"],
SMTP override in the smtp_* columns, password encrypted).

Admins are not tied to one plant, so these are platform-wide settings: they
are written to every company row and read from the first one.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import decrypt_secret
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


def company_smtp_config(comp: Company | None) -> dict | None:
    """The admin's SMTP override (password decrypted), or None to use the server's SMTP_* settings."""
    if not comp or not (comp.smtp_host or "").strip():
        return None
    return {
        "smtp_host": comp.smtp_host,
        "smtp_port": comp.smtp_port,
        "smtp_username": comp.smtp_username,
        "smtp_password": decrypt_secret(comp.smtp_password),
        "smtp_from_address": comp.smtp_from_address,
        "smtp_use_tls": comp.smtp_use_tls,
    }
