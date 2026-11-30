"""
Supplier scoping on shipments and ASNs: a supplier login always gets its own
data, whatever supplier_id the browser sends, and another supplier's records
answer 404. Runs against the test database.
"""

import uuid
from datetime import date

import pytest
from sqlalchemy import delete

from app.api.v1.deps import CurrentUser, get_current_user
from app.core.config import get_settings
from app.db.session import async_session_factory
from app.main import app
from app.models.company import Company
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.shipment import Shipment
from app.models.supplier import Supplier

API = get_settings().API_V1_PREFIX


def _supplier() -> Supplier:
    code = f"T{uuid.uuid4().hex[:8]}"
    return Supplier(id=uuid.uuid4(), supplier_code=code, name=f"Test {code}", email=f"{code}@example.com")


def _shipment(company: Company, supplier: Supplier) -> Shipment:
    return Shipment(
        id=uuid.uuid4(),
        company_id=company.id,
        supplier_id=supplier.id,
        shipment_number=f"SH{uuid.uuid4().hex[:12]}",
        plant_code="PPB1",
        status="PACKED",
        total_pieces=1,
        total_boxes=1,
        ship_date=date(2026, 6, 15),
    )


def _as(role: UserRole, supplier: Supplier | None = None) -> None:
    user = CurrentUser(
        keycloak_id=f"test-{uuid.uuid4()}",
        role=role,
        supplier_id=supplier.id if supplier else None,
        supplier_code=supplier.supplier_code if supplier else None,
        permissions=frozenset(ROLE_PERMISSIONS[role.value]),
    )
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture
async def world():
    company = Company(id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Test company")
    a, b = _supplier(), _supplier()
    sa, sb = _shipment(company, a), _shipment(company, b)
    async with async_session_factory() as db:
        db.add_all([company, a, b])
        await db.flush()
        db.add_all([sa, sb])
        await db.commit()
    yield a, b, sa, sb
    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        await db.execute(delete(Shipment).where(Shipment.id.in_([sa.id, sb.id])))
        await db.execute(delete(Supplier).where(Supplier.id.in_([a.id, b.id])))
        await db.execute(delete(Company).where(Company.id == company.id))
        await db.commit()


async def test_supplier_list_ignores_browser_supplier_id(client, world):
    a, b, sa, sb = world
    _as(UserRole.SUPPLIER, a)
    res = await client.get(f"{API}/shipments", params={"supplier_id": str(b.id), "limit": 100})
    ids = {row["id"] for row in res.json()}
    assert str(sa.id) in ids
    assert str(sb.id) not in ids


async def test_supplier_cannot_open_another_suppliers_shipment(client, world):
    a, _, sa, sb = world
    _as(UserRole.SUPPLIER, a)
    assert (await client.get(f"{API}/shipments/{sa.id}")).status_code == 200
    assert (await client.get(f"{API}/shipments/{sb.id}")).status_code == 404
    assert (await client.delete(f"{API}/shipments/{sb.id}")).status_code == 404


async def test_admin_can_filter_by_supplier(client, world):
    _, b, sa, sb = world
    _as(UserRole.ADMIN)
    res = await client.get(f"{API}/shipments", params={"supplier_id": str(b.id), "limit": 100})
    ids = {row["id"] for row in res.json()}
    assert ids == {str(sb.id)}
    assert (await client.get(f"{API}/shipments/{sa.id}")).status_code == 200


async def test_supplier_cannot_change_dispatch_settings(client, world):
    a, *_ = world
    _as(UserRole.SUPPLIER, a)
    assert (await client.post(f"{API}/asn/dispatch-settings", json={"recipient_email": "x@example.com"})).status_code == 403
    settings = (await client.get(f"{API}/asn/dispatch-settings")).json()
    assert "smtp_username" not in settings
