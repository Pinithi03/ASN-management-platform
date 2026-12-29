"""GET /shipments: pages, total count header and search, so shipments past the first 50 can be reached."""

import uuid

import pytest

from app.api.v1.deps import CurrentUser, get_current_user
from app.core.config import get_settings
from app.db.session import async_session_factory
from app.main import app
from app.models.company import Company
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.packing_slip import PackingSlip
from app.models.shipment import Shipment
from app.models.supplier import Supplier

URL = f"{get_settings().API_V1_PREFIX}/shipments"


@pytest.fixture
async def supplier():
    """A supplier with 55 shipments; one goes to Benji and carries PO 77%31."""
    company = Company(id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Paging test company")
    supp = Supplier(id=uuid.uuid4(), supplier_code=f"T{uuid.uuid4().hex[:8]}", name="S", email="s@example.com")
    tag = uuid.uuid4().hex[:8]
    ships = [
        Shipment(
            id=uuid.uuid4(), company_id=company.id, supplier_id=supp.id, shipment_number=f"{tag}-{i:03d}",
            plant_code="PPC1" if i == 0 else "PPA1", status="XML_SENT" if i < 5 else "PACKED", total_boxes=1, total_pieces=1,
        )
        for i in range(55)
    ]
    carton = PackingSlip(
        id=uuid.uuid4(), company_id=company.id, shipment_id=ships[0].id, slip_number=tag, box_number=1,
        dimensions={"po_number": "77%31"},
    )
    async with async_session_factory() as db:
        db.add_all([company, supp])
        await db.commit()
        db.add_all(ships)
        await db.commit()
        db.add(carton)
        await db.commit()
    user = CurrentUser(
        keycloak_id="t", role=UserRole.SUPPLIER, supplier_id=supp.id, supplier_code=supp.supplier_code,
        permissions=frozenset(ROLE_PERMISSIONS["SUPPLIER"]),
    )
    app.dependency_overrides[get_current_user] = lambda: user
    yield supp
    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        await db.delete(await db.get(PackingSlip, carton.id))
        await db.commit()
        for s in ships:
            await db.delete(await db.get(Shipment, s.id))
        await db.commit()
        await db.delete(await db.get(Supplier, supp.id))
        await db.delete(await db.get(Company, company.id))
        await db.commit()


async def test_pages_cover_every_shipment_once(client, supplier):
    first = await client.get(URL, params={"limit": 50})
    second = await client.get(URL, params={"limit": 50, "offset": 50})
    assert first.headers["X-Total-Count"] == second.headers["X-Total-Count"] == "55"
    ids = [s["id"] for s in first.json() + second.json()]
    assert len(ids) == len(set(ids)) == 55


@pytest.mark.parametrize("params,total", [
    ({"status": "XML_SENT"}, "5"),
    ({"search": "benji"}, "1"),
    ({"search": "77%31"}, "1"),
    ({"search": "%"}, "1"),  # a typed % is text, not a wildcard
    ({"search": "nothing-like-this"}, "0"),
])
async def test_filters_count_all_pages(client, supplier, params, total):
    res = await client.get(URL, params=params)
    assert res.headers["X-Total-Count"] == total
