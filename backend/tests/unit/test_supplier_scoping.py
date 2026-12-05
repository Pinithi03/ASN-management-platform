"""
Supplier scoping: a supplier login always gets its own data, whatever
supplier_id the browser sends; another supplier's records answer 404; admin
tools answer 403. Runs against the test database.
"""

import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select

from app.api.v1.deps import CurrentUser, get_current_user
from app.api.v1.endpoints import shipments as shipments_endpoints
from app.core.config import get_settings
from app.core.exceptions import CodedHTTPException
from app.db.session import async_session_factory
from app.main import app, create_app
from app.models.company import Company
from app.models.email_attachment import EmailAttachment
from app.models.email_message import EmailRecord
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.purchase_order import PurchaseOrder
from app.models.shipment import Shipment
from app.models.supplier import Supplier
from app.services import supplier_onboarding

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


def _as(role: UserRole, supplier: Supplier | None = None) -> CurrentUser:
    user = CurrentUser(
        keycloak_id=f"test-{uuid.uuid4()}",
        role=role,
        supplier_id=supplier.id if supplier else None,
        supplier_code=supplier.supplier_code if supplier else None,
        permissions=frozenset(ROLE_PERMISSIONS[role.value]),
    )
    app.dependency_overrides[get_current_user] = lambda: user
    return user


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


# ─── Admin-only tools, PO / email ownership ──────────────────────


@pytest.fixture
async def records():
    """
    Suppliers A and B, each with a PO and an assigned email (B's has an attachment),
    plus one unassigned PO and two unassigned emails: one that A's PO came from,
    and one with no PO at all.
    """
    company = Company(id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Test company")
    a, b = _supplier(), _supplier()

    def email(owner: Supplier | None) -> EmailRecord:
        return EmailRecord(
            id=uuid.uuid4(),
            company_id=company.id,
            supplier_id=owner.id if owner else None,
            message_id=f"<{uuid.uuid4()}@test>",
            subject="PO test",
            status="ERROR",
        )

    email_a, email_b, email_from_a_po, email_orphan = email(a), email(b), email(None), email(None)

    def po(owner: Supplier | None, source: EmailRecord | None = None) -> PurchaseOrder:
        return PurchaseOrder(
            id=uuid.uuid4(),
            company_id=company.id,
            supplier_id=owner.id if owner else None,
            source_email_id=source.id if source else None,
            po_number=f"PO{uuid.uuid4().hex[:10]}",
            status="ACTIVE",
        )

    po_a, po_b, po_unassigned = po(a, email_from_a_po), po(b), po(None)
    attachment_b = EmailAttachment(
        id=uuid.uuid4(), company_id=company.id, email_record_id=email_b.id, filename="po.xml", minio_key="test/po.xml"
    )

    async with async_session_factory() as db:
        db.add_all([company, a, b])
        await db.flush()
        db.add_all([email_a, email_b, email_from_a_po, email_orphan])
        await db.flush()
        db.add_all([po_a, po_b, po_unassigned, attachment_b])
        await db.commit()

    yield {
        "a": a, "b": b,
        "po_a": po_a, "po_b": po_b, "po_unassigned": po_unassigned,
        "email_a": email_a, "email_b": email_b,
        "email_from_a_po": email_from_a_po, "email_orphan": email_orphan,
        "attachment_b": attachment_b,
    }

    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        await db.execute(delete(PurchaseOrder).where(PurchaseOrder.company_id == company.id))
        await db.execute(delete(EmailAttachment).where(EmailAttachment.id == attachment_b.id))
        await db.execute(delete(EmailRecord).where(EmailRecord.company_id == company.id))
        await db.execute(delete(Supplier).where(Supplier.id.in_([a.id, b.id])))
        await db.execute(delete(Company).where(Company.id == company.id))
        await db.commit()


def _admin_only_requests(r: dict) -> list[tuple[str, str, dict]]:
    """(method, path, request kwargs) for every admin-only endpoint."""
    user_id = uuid.uuid4()
    return [
        ("GET", f"{API}/users", {}),
        ("GET", f"{API}/users/{user_id}", {}),
        ("PATCH", f"{API}/users/{user_id}", {"json": {"is_active": False}}),
        ("DELETE", f"{API}/users/{user_id}", {}),
        ("POST", f"{API}/users/{user_id}/reset-password", {}),
        ("POST", f"{API}/emails/upload", {"files": {"file": ("x.eml", b"Subject: x\r\n\r\nx", "message/rfc822")}}),
        ("POST", f"{API}/emails/sync", {}),
        ("GET", f"{API}/emails/test-pipeline", {}),
        ("GET", f"{API}/emails/test-poll", {}),
        ("PATCH", f"{API}/emails/{r['email_a'].id}", {"json": {"status": "PROCESSED"}}),
        ("POST", f"{API}/emails/{r['email_a'].id}/reprocess", {}),
        ("POST", f"{API}/purchase-orders/sync-statuses", {}),
        ("PATCH", f"{API}/purchase-orders/{r['po_a'].id}", {"json": {"quantity": 1}}),
    ]


async def test_supplier_gets_403_on_admin_tools(client, records):
    _as(UserRole.SUPPLIER, records["a"])
    for method, path, kwargs in _admin_only_requests(records):
        res = await client.request(method, path, **kwargs)
        assert res.status_code == 403, f"{method} {path} -> {res.status_code}"


async def test_admin_still_reaches_admin_tools(client, records):
    _as(UserRole.ADMIN)
    assert (await client.get(f"{API}/users")).status_code == 200
    assert (await client.post(f"{API}/purchase-orders/sync-statuses")).status_code == 200
    assert (await client.patch(f"{API}/purchase-orders/{records['po_b'].id}", json={"quantity": 3})).status_code == 200
    assert (await client.patch(f"{API}/emails/{records['email_b'].id}", json={"status": "ERROR"})).status_code == 200
    assert (await client.post(f"{API}/emails/{records['email_b'].id}/reprocess")).status_code == 200
    assert (await client.get(f"{API}/purchase-orders/{records['po_b'].id}")).status_code == 200
    assert (await client.get(f"{API}/emails/{records['email_b'].id}")).status_code == 200


async def test_supplier_gets_404_on_other_suppliers_po(client, records):
    _as(UserRole.SUPPLIER, records["a"])
    assert (await client.get(f"{API}/purchase-orders/{records['po_a'].id}")).status_code == 200
    assert (await client.get(f"{API}/purchase-orders/{records['po_b'].id}")).status_code == 404
    assert (await client.get(f"{API}/purchase-orders/{records['po_unassigned'].id}")).status_code == 404


async def test_supplier_gets_404_on_other_suppliers_email_and_attachment(client, records):
    _as(UserRole.SUPPLIER, records["a"])
    b_email, att = records["email_b"].id, records["attachment_b"].id
    assert (await client.get(f"{API}/emails/{b_email}")).status_code == 404
    assert (await client.get(f"{API}/emails/{b_email}/attachments/{att}")).status_code == 404


async def test_supplier_email_access_follows_owner_or_own_po(client, records):
    _as(UserRole.SUPPLIER, records["a"])
    assert (await client.get(f"{API}/emails/{records['email_a'].id}")).status_code == 200
    # Unassigned, but A's PO came from it (supplier onboarded after the PO arrived)
    assert (await client.get(f"{API}/emails/{records['email_from_a_po'].id}")).status_code == 200
    # Unassigned and no PO of A's
    assert (await client.get(f"{API}/emails/{records['email_orphan'].id}")).status_code == 404


async def test_supplier_cannot_ship_unassigned_po(records):
    user = _as(UserRole.SUPPLIER, records["a"])
    async with async_session_factory() as db:
        await shipments_endpoints._check_pos_for_supplier(db, user, [records["po_a"].po_number])
        with pytest.raises(CodedHTTPException) as err:
            await shipments_endpoints._check_pos_for_supplier(db, user, [records["po_unassigned"].po_number])
    assert err.value.status_code == 404


async def test_onboarding_link_also_assigns_source_emails(records):
    """Linking earlier POs to a new supplier also gives it the emails they came from."""
    po, a = records["po_a"], records["a"]
    async with async_session_factory() as db:
        row = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.id == po.id))).scalar_one()
        row.supplier_id = None
        row.extra_data = {"supplier_code": a.supplier_code}
        await db.commit()
        assert await supplier_onboarding.link_unassigned_pos(db, a) == 1
        await db.commit()
        email = (
            await db.execute(select(EmailRecord).where(EmailRecord.id == records["email_from_a_po"].id))
        ).scalar_one()
        assert email.supplier_id == a.id


async def test_dev_tools_answer_404_in_production(client, records, monkeypatch):
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    _as(UserRole.ADMIN)
    assert (await client.get(f"{API}/emails/test-pipeline")).status_code == 404
    assert (await client.get(f"{API}/emails/test-poll")).status_code == 404


def test_api_docs_are_off_in_production(monkeypatch):
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    prod = create_app()
    assert prod.docs_url is None and prod.redoc_url is None and prod.openapi_url is None
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "development")
    assert create_app().openapi_url == "/openapi.json"
