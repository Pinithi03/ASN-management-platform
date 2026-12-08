"""
Supplier onboarding: admin-only endpoints, /suppliers/me, reliable create
(Keycloak first, nothing saved on failure), one-time password, PO linking.

Keycloak and the welcome email are mocked. Runs against the test database
(same pattern as test_notifications.py).
"""

import random
import string
import uuid

import pytest
from sqlalchemy import delete, select

from app.api.v1.deps import CurrentUser, get_current_user
from app.core.config import get_settings
from app.db.session import async_session_factory
from app.main import app
from app.models.company import Company
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.notification import Notification
from app.models.purchase_order import PurchaseOrder
from app.models.supplier import Supplier
from app.models.user import User
from app.services import email_sender, keycloak_admin
from app.services import supplier_onboarding as so

API = get_settings().API_V1_PREFIX


# ─── Pure helpers ────────────────────────────────────────────────


def test_temporary_password_meets_realm_policy():
    for _ in range(200):
        pw = so.generate_temporary_password()
        assert len(pw) >= 12
        assert any(c.isupper() for c in pw)
        assert any(c.islower() for c in pw)
        assert any(c.isdigit() for c in pw)
        assert any(c in so._SPECIALS for c in pw)
    assert len({so.generate_temporary_password() for _ in range(50)}) == 50


def test_codes_match_with_or_without_leading_zeros():
    assert so.normalise_code("0000018194") == so.normalise_code("18194") == "18194"
    assert "0000018194" in so.code_variants("18194")
    assert "18194" in so.code_variants("0000018194")
    assert so.code_variants("") == []


def test_email_rules():
    assert so.email_problem(None) == "Email is required."
    assert so.email_problem("not-an-email")
    assert so.email_problem("supplier_123@supplier.local")
    assert so.email_problem("x@oniverse.local")
    assert so.email_problem("orders@hayleys.com") is None


# ─── API fixtures ────────────────────────────────────────────────


def _code() -> str:
    return "9" + "".join(random.choices(string.digits, k=7))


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


@pytest.fixture
async def world():
    """A company, two suppliers and a cleanup list of supplier codes created by the test."""
    company = Company(id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Test company")
    a = Supplier(id=uuid.uuid4(), supplier_code=_code(), name="Supplier A", email="a@example.com")
    b = Supplier(id=uuid.uuid4(), supplier_code=_code(), name="Supplier B", email="b@example.com")
    async with async_session_factory() as db:
        db.add_all([company, a, b])
        await db.commit()
    created_codes: list[str] = []
    yield company, a, b, created_codes
    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        codes = [a.supplier_code, b.supplier_code, *created_codes]
        ids = list((await db.execute(select(Supplier.id).where(Supplier.supplier_code.in_(codes)))).scalars())
        await db.execute(delete(PurchaseOrder).where(PurchaseOrder.company_id == company.id))
        await db.execute(delete(User).where(User.supplier_id.in_(ids)))
        await db.execute(delete(Notification).where(Notification.params["code"].astext.in_(codes)))
        await db.execute(delete(Supplier).where(Supplier.id.in_(ids)))
        await db.execute(delete(Company).where(Company.id == company.id))
        await db.commit()


@pytest.fixture
def keycloak(monkeypatch):
    """Fake Keycloak: records calls; set .fail = True to make provisioning fail."""

    class Fake:
        fail = False
        calls: list[dict] = []

        def provision(self, **kwargs):
            if self.fail:
                raise RuntimeError("Keycloak user creation failed: 500")
            self.calls.append(kwargs)
            return {"keycloak_id": f"kc-{uuid.uuid4()}", "action": "created", "username": kwargs["supplier_code"].lower()}

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(keycloak_admin, "provision_supplier_in_keycloak", fake.provision)
    monkeypatch.setattr(email_sender, "send_supplier_welcome_email", lambda **_: False)
    return fake


def _payload(code: str, **extra) -> dict:
    return {"supplier_code": code, "name": "New Supplier Ltd", "email": "orders@newsupplier.com", **extra}


# ─── Admin-only and /me ──────────────────────────────────────────


async def test_supplier_token_cannot_list_or_manage_suppliers(client, world):
    _, a, b, _ = world
    _as(UserRole.SUPPLIER, a)
    assert (await client.get(f"{API}/suppliers")).status_code == 403
    assert (await client.get(f"{API}/suppliers/lookup-xml/{b.supplier_code}")).status_code == 403
    assert (await client.post(f"{API}/suppliers", json=_payload(_code()))).status_code == 403
    assert (await client.put(f"{API}/suppliers/{b.id}", json={"name": "x"})).status_code == 403
    assert (await client.post(f"{API}/suppliers/{b.id}/activate-credentials")).status_code == 403


async def test_supplier_me_returns_only_own_profile(client, world):
    _, a, _, _ = world
    _as(UserRole.SUPPLIER, a)
    res = await client.get(f"{API}/suppliers/me")
    assert res.status_code == 200
    assert res.json()["id"] == str(a.id)
    assert "temporary_password" not in res.json() or res.json()["temporary_password"] is None


async def test_supplier_can_change_only_own_avatar(client, world):
    _, a, b, _ = world
    _as(UserRole.SUPPLIER, a)
    body = {"profile_picture_url": "data:image/png;base64,AAAA"}
    assert (await client.post(f"{API}/suppliers/{a.id}/avatar", json=body)).status_code == 200
    assert (await client.post(f"{API}/suppliers/{b.id}/avatar", json=body)).status_code == 403
    assert (await client.post(f"{API}/suppliers/{b.id}/hu-number", json={"current_hu_number": "5"})).status_code == 403


# ─── Create ──────────────────────────────────────────────────────


async def test_create_returns_password_once_and_links_earlier_pos(client, world, keycloak):
    company, _, _, created = world
    code = _code()
    created.append(code)
    async with async_session_factory() as db:
        db.add(
            PurchaseOrder(
                id=uuid.uuid4(),
                company_id=company.id,
                supplier_id=None,
                po_number=f"PO{uuid.uuid4().hex[:10]}",
                status="ACTIVE",
                extra_data={"supplier_code": code.zfill(10)},
            )
        )
        await db.commit()

    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/suppliers", json=_payload(code))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["linked_pos"] == 1
    pw = body["temporary_password"]
    assert pw and len(pw) >= 12
    assert keycloak.calls[0]["temporary_password"] == pw

    # Never shown again
    listed = {s["supplier_code"]: s for s in (await client.get(f"{API}/suppliers")).json()}
    assert listed[code]["temporary_password"] is None
    assert listed[code]["has_credentials_issued"] is True

    async with async_session_factory() as db:
        supp = (await db.execute(select(Supplier).where(Supplier.supplier_code == code))).scalar_one()
        user = (await db.execute(select(User).where(User.supplier_id == supp.id))).scalar_one()
        assert user.keycloak_id.startswith("kc-") and not user.keycloak_id.startswith("kc-supp-")
        linked = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.company_id == company.id))).scalar_one()
        assert linked.supplier_id == supp.id


async def test_keycloak_failure_saves_nothing(client, world, keycloak):
    code = _code()
    world[3].append(code)
    keycloak.fail = True
    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/suppliers", json=_payload(code))
    assert res.status_code == 502
    async with async_session_factory() as db:
        assert (await db.execute(select(Supplier).where(Supplier.supplier_code == code))).first() is None


async def test_duplicate_code_with_leading_zeros_is_rejected(client, world, keycloak):
    _, a, _, _ = world
    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/suppliers", json=_payload(a.supplier_code.zfill(10)))
    assert res.status_code == 409
    assert not keycloak.calls


async def test_placeholder_email_is_rejected(client, world, keycloak):
    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/suppliers", json=_payload(_code(), email="supplier_1@supplier.local"))
    assert res.status_code == 422
    assert not keycloak.calls


async def test_reissue_login_returns_a_new_password(client, world, keycloak):
    _, a, _, _ = world
    _as(UserRole.ADMIN)
    first = (await client.post(f"{API}/suppliers/{a.id}/activate-credentials")).json()
    second = (await client.post(f"{API}/suppliers/{a.id}/activate-credentials")).json()
    assert first["temporary_password"] != second["temporary_password"]
    assert second["username"] == a.supplier_code.lower()
    async with async_session_factory() as db:
        users = (await db.execute(select(User).where(User.supplier_id == a.id))).scalars().all()
        assert len(users) == 1


async def test_portal_url_comes_from_settings(client, world, keycloak, monkeypatch):
    """Dialog and welcome email must show the same link: PORTAL_URL, never the admin's browser address."""
    _, a, _, created = world
    monkeypatch.setattr(get_settings(), "PORTAL_URL", "https://portal.example.com/")
    emailed: list[dict] = []
    monkeypatch.setattr(email_sender, "send_supplier_welcome_email", lambda **kw: emailed.append(kw) or True)
    _as(UserRole.ADMIN)

    code = _code()
    created.append(code)
    res = await client.post(f"{API}/suppliers", json=_payload(code))
    assert res.status_code == 201, res.text
    assert res.json()["portal_url"] == "https://portal.example.com"

    res = await client.post(f"{API}/suppliers/{a.id}/activate-credentials")
    assert res.status_code == 200, res.text
    assert res.json()["portal_url"] == "https://portal.example.com"

    assert [e["portal_url"] for e in emailed] == ["https://portal.example.com"] * 2

    # Not shown outside the one-time responses
    assert (await client.get(f"{API}/suppliers")).json()[0]["portal_url"] is None


# ─── PO ingest ───────────────────────────────────────────────────


async def test_unknown_supplier_is_notified_once_per_code(world):
    code = _code()
    world[3].append(code)
    async with async_session_factory() as db:
        await so.notify_not_onboarded(db, code, name="Unknown Ltd", po_number="PO-1")
        await db.commit()
        await so.notify_not_onboarded(db, code.zfill(10), name="Unknown Ltd", po_number="PO-2")
        await db.commit()
        rows = (
            await db.execute(
                select(Notification).where(
                    Notification.type == so.SUPPLIER_NOT_ONBOARDED,
                    Notification.params["code"].astext == code,
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert (await so.find_supplier_by_code(db, code)) is None
