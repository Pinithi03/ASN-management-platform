"""
Production seed: the rows the app needs before the first email arrives.

Creates only the primary company (00000000-0000-0000-0000-000000000001, "SIRIO").
Email ingest, shipments, user sync and the inbox Sync button all fall back to
this company ID, so it must exist. No demo suppliers, users, POs or emails:
suppliers are onboarded by an admin, users come from Keycloak.

Plants (Omega, Alpha, Benji, ...) are not database rows; they are defined in
frontend/src/utils/plantResolver.ts, so there is nothing to seed for them.

Safe to run more than once: rows that already exist are left alone.

Run once, after the first start (migrations run automatically when the backend starts):

    docker compose -f docker-compose.yml -f docker-compose.prod.yml \\
        exec backend python -m app.scripts.seed_production
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import or_, select

import app.models  # noqa: F401  (registers every model for the relationships)
from app.db.session import async_session_factory
from app.models.company import Company

logger = logging.getLogger("seed_production")

PRIMARY_COMPANY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

COMPANIES: list[dict] = [
    {
        "id": PRIMARY_COMPANY_ID,
        "code": "SIRIO",
        "name": "Sirio S.r.l.",
        "imap_port": 993,
        "imap_folder": "INBOX",
        "imap_poll_interval_seconds": 120,
        "imap_use_ssl": True,
        "smtp_port": 587,
        "smtp_use_tls": True,
        "is_active": True,
    },
]


async def seed() -> int:
    """Insert missing companies. Returns how many rows were created."""
    created = 0
    async with async_session_factory() as db:
        for data in COMPANIES:
            existing = (
                await db.execute(select(Company).where(or_(Company.id == data["id"], Company.code == data["code"])))
            ).scalars().first()
            if existing is None:
                db.add(Company(**data))
                created += 1
                logger.info("Created company %s (%s)", data["code"], data["id"])
            elif existing.id != data["id"]:
                logger.warning(
                    "Company code %s already exists with id %s, not %s. Left unchanged; "
                    "set DEFAULT_COMPANY_ID to that id or fix the row by hand.",
                    data["code"], existing.id, data["id"],
                )
            else:
                logger.info("Company %s already exists", data["code"])
        await db.commit()
    return created


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    created = asyncio.run(seed())
    logger.info("Production seed done: %d row(s) created.", created)


if __name__ == "__main__":
    main()
