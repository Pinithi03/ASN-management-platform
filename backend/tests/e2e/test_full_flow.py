"""
End-to-end: one supplier, from IUNGO purchase-order email to the ASN XML email.

Runs the same code production runs, in order:

  1. Admin sets the IUNGO dispatch address (Settings page API).
  2. Admin onboards the supplier (Keycloak faked).
  3. A PO email arrives in the mailbox: the real Celery poll task
     (email.poll_mailboxes → email.process_inbound_email) reads it from a fake
     IMAP server and saves email + PO, linked to the supplier by PartnerId.
  4. The same email is delivered again: no duplicate email or PO.
  5. The supplier sees the PO; another supplier gets 404 on it.
  6. The supplier packs a shipment: 20-digit HUs with the supplier's prefix,
     a valid SdDataSlice ASN XML.
  7. The supplier sends the ASN, trying to redirect it to another address:
     it goes to the configured IUNGO address anyway, with the XML attached
     (SMTP faked, the real MIME message is captured and checked).

Only the outside world is faked: IMAP server, SMTP server, Keycloak, MinIO.
Needs the test database (same as the other DB tests).
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest
from sqlalchemy import delete, func, select, text

from app.api.v1.deps import CurrentUser, get_current_user
from app.core.config import get_settings
from app.db.session import async_session_factory
from app.email.imap_client import RawEmail
from app.main import app
from app.models.asn import ASNRecord
from app.models.company import Company
from app.models.email_message import EmailRecord
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.purchase_order import PurchaseOrder
from app.models.shipment import Shipment
from app.models.supplier import Supplier
from app.services import email_sender, keycloak_admin
from app.storage import minio_client
from app.tasks import email_tasks

API = get_settings().API_V1_PREFIX
DISPATCH_TO = "iungo-test-inbox@example.com"


# ─── Fakes for the outside world ─────────────────────────────────


class FakeIMAP:
    """A mailbox holding raw messages; honours existing_message_ids like the real client."""

    messages: list[bytes] = []
    ignore_known_ids = False  # True = re-deliver everything (as if the Message-ID check failed)

    def __init__(self, config):
        self.config = config

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetch_unprocessed(self, existing_message_ids=None, limit=25, scan_depth=50):
        from app.email.mime_decoder import decode

        out = []
        for i, raw in enumerate(self.messages):
            mid = (decode(raw).message_id or "").strip()
            if existing_message_ids and mid in existing_message_ids and not self.ignore_known_ids:
                continue
            out.append(RawEmail(uid=str(i + 1).encode(), raw=raw, mailbox="INBOX"))
        return out[:limit]

    def mark_as_read(self, uid):
        pass


class FakeSMTP:
    """Captures what would have been sent."""

    sent: list = []

    def __init__(self, host=None, port=None, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


@pytest.fixture
def outside_world(monkeypatch):
    FakeIMAP.messages = []
    FakeIMAP.ignore_known_ids = False
    FakeSMTP.sent = []

    # IMAP: the poll task reads credentials from the environment
    monkeypatch.setenv("IMAP_USERNAME", "po-inbox@example.com")
    monkeypatch.setenv("IMAP_PASSWORD", "x")
    monkeypatch.setattr(email_tasks, "IMAPClient", FakeIMAP)

    # SMTP (ASN dispatch + welcome email)
    monkeypatch.setattr(email_sender.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email_sender.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(email_sender, "send_supplier_welcome_email", lambda **_: True)

    # Keycloak
    monkeypatch.setattr(
        keycloak_admin,
        "provision_supplier_in_keycloak",
        lambda **kw: {
            "keycloak_id": f"kc-{uuid.uuid4()}",
            "action": "created",
            "username": kw["supplier_code"],
        },
    )

    # MinIO: keep attachments in memory
    store: dict[str, bytes] = {}

    def fake_upload(content, object_key, content_type="application/octet-stream", **_):
        import hashlib

        store[object_key] = content
        return {
            "bucket": "test",
            "key": object_key,
            "checksum_sha256": hashlib.sha256(content).hexdigest(),
        }

    monkeypatch.setattr(minio_client, "upload_attachment", fake_upload)

    # Run the worker task inline instead of queueing it on RabbitMQ: .delay(**kw)
    # becomes a direct call of the same task function, as the worker would make.
    monkeypatch.setattr(
        email_tasks.process_inbound_email,
        "delay",
        lambda **kw: email_tasks.process_inbound_email(**kw),
    )
    return store


# ─── Test data ───────────────────────────────────────────────────


def _as(role: UserRole, supplier: Supplier | None = None) -> None:
    user = CurrentUser(
        keycloak_id=f"test-{uuid.uuid4()}",
        username="tester",
        role=role,
        supplier_id=supplier.id if supplier else None,
        supplier_code=supplier.supplier_code if supplier else None,
        permissions=frozenset(ROLE_PERMISSIONS[role.value]),
    )
    app.dependency_overrides[get_current_user] = lambda: user


def _numeric_code() -> str:
    # 10-digit IUNGO partner code with leading zeros, like real ones (0000058376)
    return f"{random.randint(10**6, 10**7 - 1):010d}"


def _iungo_po_email(supplier_code: str, po_number: str, delivery: date) -> bytes:
    """A PO email shaped like IUNGO's: SdDataSlice XML with one SdOrder attached."""
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE SdDataSlice SYSTEM "m2Data_Partner.dtd">
<SdDataSlice>
  <SdCompanyHeader>
    <LegalName>Sirio Ltd</LegalName>
    <Group>SIRIONEW</Group>
    <TransmissionDate>{datetime.now():%d-%m-%Y %H:%M}</TransmissionDate>
  </SdCompanyHeader>
  <SdPartner>
    <PartnerId>{supplier_code}</PartnerId>
    <LegalName>E2E Test Supplier Ltd</LegalName>
    <Email>orders@e2e-supplier.example.com</Email>
  </SdPartner>
  <SdOrder>
    <OrderNumber>{po_number}</OrderNumber>
    <OrderDate>{date.today():%d-%m-%Y}</OrderDate>
    <PartnerId>{supplier_code}</PartnerId>
    <Currency>EUR</Currency>
    <DeliveryAddress>PPD1 Sirio Plant</DeliveryAddress>
    <SdOrderLine>
      <OrderLineNumber>00010</OrderLineNumber>
      <ItemCode>ELST1K 00016</ItemCode>
      <PartnerItemCode>SK104546-006</PartnerItemCode>
      <ItemDescription>Elastic Tape 15mm Black</ItemDescription>
      <Qty>2600</Qty>
      <QtyUnit>M</QtyUnit>
      <Price>0.12</Price>
      <DeliveryDate>{delivery:%d-%m-%Y}</DeliveryDate>
    </SdOrderLine>
  </SdOrder>
</SdDataSlice>"""
    msg = MIMEMultipart("mixed")
    msg["From"] = "orders@iungo.example.com"
    msg["To"] = "asn@asnportal.tech"
    msg["Subject"] = f"New order {po_number}"
    msg["Message-ID"] = f"<e2e-{uuid.uuid4().hex}@iungo.example.com>"
    msg.attach(MIMEText(f"Please find attached order {po_number}.", "plain"))
    att = MIMEApplication(xml.encode(), Name=f"{po_number}.xml")
    att["Content-Disposition"] = f'attachment; filename="{po_number}.xml"'
    msg.attach(att)
    return msg.as_bytes()


@pytest.fixture
async def company():
    """A company row for the mailbox (DEFAULT_COMPANY_ID), cleaned up with everything created under it."""
    started = datetime.now(UTC)
    comp = Company(id=uuid.uuid4(), code=f"E{uuid.uuid4().hex[:8]}", name="E2E company")
    async with async_session_factory() as db:
        db.add(comp)
        await db.commit()
    created_codes: list[str] = []
    yield comp, created_codes

    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        sup_ids = list(
            (
                await db.execute(
                    select(Supplier.id).where(Supplier.supplier_code.in_(created_codes))
                )
            ).scalars()
        )
        params = {"c": comp.id, "s": sup_ids or [uuid.uuid4()]}
        for stmt in [
            "DELETE FROM asn_records WHERE company_id = :c OR supplier_id = ANY(:s)",
            "DELETE FROM packing_slips WHERE company_id = :c",
            "DELETE FROM shipment_lines WHERE company_id = :c",
            "DELETE FROM shipments WHERE company_id = :c OR supplier_id = ANY(:s)",
            "DELETE FROM po_history WHERE company_id = :c",
            "DELETE FROM purchase_orders WHERE company_id = :c",
            "DELETE FROM parsed_data WHERE company_id = :c",
            "DELETE FROM email_attachments WHERE company_id = :c",
            "DELETE FROM email_records WHERE company_id = :c",
            "DELETE FROM hu_sequences WHERE supplier_id = ANY(:s)",
            "DELETE FROM supplier_plants WHERE supplier_id = ANY(:s)",
            "DELETE FROM users WHERE supplier_id = ANY(:s)",
            "DELETE FROM notifications WHERE supplier_id = ANY(:s)",
            "DELETE FROM suppliers WHERE id = ANY(:s)",
        ]:
            await db.execute(text(stmt), params)
        await db.execute(text("DELETE FROM notifications WHERE created_at >= :t"), {"t": started})
        await db.execute(delete(Company).where(Company.id == comp.id))
        await db.commit()


async def _restore_dispatch_settings(snapshot: list[tuple]) -> None:
    async with async_session_factory() as db:
        for cid, settings_json in snapshot:
            c = await db.get(Company, cid)
            if c:
                c.settings = settings_json
        await db.commit()


@pytest.fixture
async def dispatch_snapshot():
    """Dispatch settings are platform-wide (written to every company): put them back afterwards."""
    async with async_session_factory() as db:
        snap = [
            (c.id, dict(c.settings or {})) for c in (await db.execute(select(Company))).scalars()
        ]
    yield
    await _restore_dispatch_settings(snap)


async def _poll_mailbox() -> None:
    # The Celery task is synchronous and calls asyncio.run() itself, so run it in a thread.
    await asyncio.to_thread(email_tasks.poll_mailboxes)


# ─── The flow ────────────────────────────────────────────────────


async def test_po_email_to_asn_dispatch(
    client, company, outside_world, dispatch_snapshot, monkeypatch
):
    comp, created_codes = company
    monkeypatch.setenv("DEFAULT_COMPANY_ID", str(comp.id))

    code = _numeric_code()
    created_codes.append(code)
    po_number = f"45{random.randint(10**7, 10**8 - 1)}"
    delivery = date.today() + timedelta(days=30)

    # 1. Admin configures where ASNs go
    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/asn/dispatch-settings", json={"recipient_email": DISPATCH_TO})
    assert res.status_code == 200, res.text

    # 2. Admin onboards the supplier
    res = await client.post(
        f"{API}/suppliers",
        json={
            "supplier_code": code,
            "name": "E2E Test Supplier Ltd",
            "email": "orders@e2e-supplier.example.com",
        },
    )
    assert res.status_code == 201, res.text
    async with async_session_factory() as db:
        supplier = (
            await db.execute(select(Supplier).where(Supplier.supplier_code == code))
        ).scalar_one()

    # 3. The PO email arrives and the poll task ingests it
    raw = _iungo_po_email(code, po_number, delivery)
    FakeIMAP.messages = [raw]
    await _poll_mailbox()

    async with async_session_factory() as db:
        pos = list(
            (
                await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == po_number))
            ).scalars()
        )
        emails = list(
            (
                await db.execute(select(EmailRecord).where(EmailRecord.company_id == comp.id))
            ).scalars()
        )
    assert len(emails) == 1, "the PO email should be saved once"
    assert emails[0].status != "ERROR", emails[0].error_message
    assert pos, "the PO from the email should be saved"
    assert {p.supplier_id for p in pos} == {supplier.id}, (
        "the PO must be linked to the supplier by PartnerId"
    )
    assert all(p.company_id == comp.id for p in pos)

    # 4. Same email again: skipped by Message-ID, and even a forced re-delivery creates no duplicates
    await _poll_mailbox()
    FakeIMAP.ignore_known_ids = True
    await _poll_mailbox()
    async with async_session_factory() as db:
        email_count = await db.scalar(
            select(func.count()).select_from(EmailRecord).where(EmailRecord.company_id == comp.id)
        )
        po_rows = list(
            (
                await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == po_number))
            ).scalars()
        )
    assert email_count == 1
    assert {p.id for p in po_rows} == {p.id for p in pos}, "re-delivery must not create new PO rows"

    # 5. The supplier sees its PO; another supplier does not
    po_id = pos[0].id
    _as(UserRole.SUPPLIER, supplier)
    res = await client.get(f"{API}/purchase-orders/{po_id}")
    assert res.status_code == 200, res.text
    po_detail = res.json()

    other = Supplier(
        id=uuid.uuid4(),
        supplier_code=_numeric_code(),
        name="Other supplier",
        email="other@example.com",
    )
    created_codes.append(other.supplier_code)
    async with async_session_factory() as db:
        db.add(other)
        await db.commit()
    _as(UserRole.SUPPLIER, other)
    assert (await client.get(f"{API}/purchase-orders/{po_id}")).status_code == 404

    # 6. The supplier packs two cartons
    _as(UserRole.SUPPLIER, supplier)
    line = (po_detail.get("lines") or po_detail.get("line_items") or [{}])[0]
    po_line = str(
        line.get("order_line_number") or line.get("po_line") or line.get("line_number") or "00010"
    )
    packing_slip = f"E2E{random.randint(10**6, 10**7 - 1)}"
    carton = {
        "po_number": po_number,
        "po_line": po_line,
        "product_code": "ELST1K 00016",
        "description": "Elastic Tape 15mm Black",
        "quantity": 1300,
        "uom": "M",
        "net_weight": 4.6,
        "gross_weight": 5.0,
    }
    res = await client.post(
        f"{API}/shipments/create-direct",
        json={
            "packing_slip_number": packing_slip,
            "plant_code": "PPD1",
            "estimated_arrival": delivery.isoformat(),
            # A supplier login always ships as itself — these must be ignored:
            "supplier_code": other.supplier_code,
            "supplier_id": str(other.id),
            "cartons": [carton, {**carton, "quantity": 1300}],
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    asn_id = body["asn"]["id"]

    async with async_session_factory() as db:
        shp = (
            await db.execute(
                text("SELECT id, supplier_id FROM shipments WHERE shipment_number = :n"),
                {"n": packing_slip},
            )
        ).one()
        hus = list(
            (
                await db.execute(
                    text("SELECT hu_number FROM packing_slips WHERE shipment_id = :s"),
                    {"s": shp.id},
                )
            ).scalars()
        )
        asn = (
            await db.execute(
                text("SELECT xml_content, supplier_id FROM asn_records WHERE id = :i"),
                {"i": uuid.UUID(asn_id)},
            )
        ).one()
    assert shp.supplier_id == supplier.id and asn.supplier_id == supplier.id
    prefix = "1" + code.lstrip("0").zfill(9)
    hu_list = [h for h in hus if h]
    assert hu_list, "cartons should get HU numbers"
    assert all(len(h) == 20 and h.isdigit() and h.startswith(prefix) for h in hu_list), hu_list
    assert len(set(hu_list)) == len(hu_list), "HU numbers must be unique"

    from app.services.asn_xml_generator_service import validate_asn_xml

    xml = asn.xml_content
    assert "<SdDataSlice>" in xml and po_number in xml and packing_slip in xml
    validation = validate_asn_xml(xml, code)
    assert validation.valid, getattr(validation, "errors", validation)

    # 7. The supplier sends it, trying to redirect it elsewhere
    res = await client.post(
        f"{API}/asn/{asn_id}/send", params={"recipient_email": "somewhere-else@example.com"}
    )
    assert res.status_code == 200, res.text
    assert len(FakeSMTP.sent) == 1, "exactly one ASN email should be sent"
    msg = FakeSMTP.sent[0]
    assert msg["To"] == DISPATCH_TO, "a supplier cannot change where the ASN goes"
    attachments = [p for p in msg.walk() if p.get_filename()]
    assert len(attachments) == 1 and attachments[0].get_filename().endswith(".xml")
    assert packing_slip.encode() in attachments[0].get_payload(decode=True)

    async with async_session_factory() as db:
        status = await db.scalar(
            text("SELECT status FROM asn_records WHERE id = :i"), {"i": uuid.UUID(asn_id)}
        )
    assert status == "XML_SENT"


async def test_asn_send_refuses_when_no_dispatch_address(
    client, company, outside_world, dispatch_snapshot
):
    """No silent fallback to a made-up address: sending fails clearly until an admin sets one."""
    comp, created_codes = company
    async with async_session_factory() as db:
        for c in (await db.execute(select(Company))).scalars():
            s = dict(c.settings or {})
            s.pop("iungo_dispatch_email", None)
            c.settings = s
        sup = Supplier(
            id=uuid.uuid4(), supplier_code=_numeric_code(), name="S", email="s@example.com"
        )
        created_codes.append(sup.supplier_code)
        db.add(sup)
        await db.flush()
        shp = Shipment(
            id=uuid.uuid4(),
            company_id=comp.id,
            supplier_id=sup.id,
            shipment_number=f"E2E{uuid.uuid4().hex[:10]}",
            plant_code="PPD1",
            status="PACKED",
            total_pieces=1,
            total_boxes=1,
            ship_date=date.today(),
        )
        db.add(shp)
        await db.flush()
        asn = ASNRecord(
            id=uuid.uuid4(),
            company_id=comp.id,
            supplier_id=sup.id,
            shipment_id=shp.id,
            asn_number=f"ASN-{shp.shipment_number}",
            status="GENERATED",
            xml_validated=True,
            xml_content="<SdDataSlice/>",
        )
        db.add(asn)
        asn_id = asn.id
        await db.commit()

    _as(UserRole.SUPPLIER, sup)
    res = await client.post(f"{API}/asn/{asn_id}/send")
    assert res.status_code == 400
    assert (
        res.json().get("code") == "DISPATCH_EMAIL_NOT_CONFIGURED"
        or "DISPATCH_EMAIL_NOT_CONFIGURED" in res.text
    )
    assert FakeSMTP.sent == []
