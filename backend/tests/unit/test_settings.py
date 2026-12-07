"""
Settings page API: dispatch address (admin sets, validated, no fake default)
and System Health (admin only, honest per-service results, mail checks opt-in).
Runs against the test database.
"""

import uuid

import pytest
from sqlalchemy import select

from app.api.v1.deps import CurrentUser, get_current_user
from app.api.v1.endpoints import settings as settings_endpoints
from app.core.config import get_settings
from app.db.session import async_session_factory
from app.main import app
from app.models.company import Company
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.supplier import Supplier

API = get_settings().API_V1_PREFIX
SERVICES_OK = {
    "_check_redis": "Connected",
    "_check_rabbitmq": "Broker reachable",
    "_check_celery": "1 worker(s) running",
    "_check_minio": "Bucket ready",
    "_check_keycloak": "Realm reachable",
}


def _as(role: UserRole, supplier: Supplier | None = None) -> None:
    user = CurrentUser(
        keycloak_id=f"test-{uuid.uuid4()}",
        role=role,
        supplier_id=supplier.id if supplier else None,
        supplier_code=supplier.supplier_code if supplier else None,
        permissions=frozenset(ROLE_PERMISSIONS[role.value]),
    )
    app.dependency_overrides[get_current_user] = lambda: user


def _fake_services(monkeypatch, **overrides):
    for name, detail in {**SERVICES_OK, **overrides}.items():
        if isinstance(detail, Exception):

            def fail(exc=detail):
                raise exc

            monkeypatch.setattr(settings_endpoints, name, fail)
        else:
            monkeypatch.setattr(settings_endpoints, name, lambda d=detail: d)


@pytest.fixture
async def world():
    """One company and one supplier; every company's settings restored afterwards."""
    company = Company(id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Settings test company")
    supplier = Supplier(id=uuid.uuid4(), supplier_code=f"T{uuid.uuid4().hex[:8]}", name="S", email="s@example.com")
    async with async_session_factory() as db:
        snapshot = [(c.id, dict(c.settings or {})) for c in (await db.execute(select(Company))).scalars()]
        db.add_all([company, supplier])
        await db.commit()
    yield company, supplier
    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        for cid, s in snapshot:
            c = await db.get(Company, cid)
            if c:
                c.settings = s
        await db.delete(await db.get(Supplier, supplier.id))
        await db.delete(await db.get(Company, company.id))
        await db.commit()


# ─── Dispatch address ────────────────────────────────────────────


async def test_admin_sets_dispatch_address(client, world):
    _as(UserRole.ADMIN)
    res = await client.post(f"{API}/asn/dispatch-settings", json={"recipient_email": "iungo@example.com"})
    assert res.status_code == 200, res.text
    assert (await client.get(f"{API}/asn/dispatch-settings")).json()["recipient_email"] == "iungo@example.com"


async def test_invalid_dispatch_address_is_rejected(client, world):
    _as(UserRole.ADMIN)
    for bad in ["", "not-an-email", "a@b", "two words@example.com"]:
        res = await client.post(f"{API}/asn/dispatch-settings", json={"recipient_email": bad})
        assert res.status_code == 400, bad


async def test_supplier_cannot_set_dispatch_address(client, world):
    _, supplier = world
    _as(UserRole.SUPPLIER, supplier)
    res = await client.post(f"{API}/asn/dispatch-settings", json={"recipient_email": "me@example.com"})
    assert res.status_code == 403


async def test_unset_dispatch_address_is_empty_not_a_fake_default(client, world):
    async with async_session_factory() as db:
        for c in (await db.execute(select(Company))).scalars():
            s = dict(c.settings or {})
            s.pop("iungo_dispatch_email", None)
            c.settings = s
        await db.commit()
    _as(UserRole.ADMIN)
    assert (await client.get(f"{API}/asn/dispatch-settings")).json()["recipient_email"] == ""


# ─── System Health ───────────────────────────────────────────────


async def test_supplier_cannot_see_health(client, world):
    _, supplier = world
    _as(UserRole.SUPPLIER, supplier)
    assert (await client.get(f"{API}/settings/health")).status_code == 403


async def test_health_reports_each_failure_with_its_error(client, world, monkeypatch):
    _fake_services(monkeypatch, _check_celery=RuntimeError("No worker is answering"))
    _as(UserRole.ADMIN)
    data = (await client.get(f"{API}/settings/health")).json()
    checks = {c["name"]: c for c in data["checks"]}
    assert checks["PostgreSQL"]["ok"] is True  # real check against the test database
    assert checks["Redis"]["ok"] is True
    assert checks["Celery workers"]["ok"] is False
    assert checks["Celery workers"]["detail"] == "No worker is answering"
    assert data["ok"] is False
    assert "PO mailbox (IMAP)" not in checks  # mail checks are opt-in


async def test_mail_checks_only_when_asked(client, world, monkeypatch):
    _fake_services(monkeypatch)
    monkeypatch.setattr(settings_endpoints, "_check_imap", lambda: "po@example.com · INBOX: 3 messages")

    def smtp_down():
        raise RuntimeError("(535, b'Authentication failed')")

    monkeypatch.setattr(settings_endpoints, "_check_smtp", smtp_down)
    _as(UserRole.ADMIN)
    data = (await client.get(f"{API}/settings/health", params={"mail": "true"})).json()
    checks = {c["name"]: c for c in data["checks"]}
    assert checks["PO mailbox (IMAP)"]["ok"] is True
    assert checks["Sending mailbox (SMTP)"]["ok"] is False
    assert "Authentication failed" in checks["Sending mailbox (SMTP)"]["detail"]
    assert data["ok"] is False


async def test_imap_check_reports_missing_credentials(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_USERNAME", "")
    monkeypatch.setattr(s, "IMAP_PASSWORD", "")
    with pytest.raises(RuntimeError, match="IMAP_USERNAME"):
        settings_endpoints._check_imap()


async def test_imap_check_reports_real_connection_failure(client, world, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_USERNAME", "x@example.com")
    monkeypatch.setattr(s, "IMAP_PASSWORD", "x")
    monkeypatch.setattr(s, "IMAP_HOST", "127.0.0.1")
    monkeypatch.setattr(s, "IMAP_PORT", 1)  # nothing listens here
    _fake_services(monkeypatch)
    monkeypatch.setattr(settings_endpoints, "_check_smtp", lambda: "ok")
    _as(UserRole.ADMIN)
    data = (await client.get(f"{API}/settings/health", params={"mail": "true"})).json()
    imap = {c["name"]: c for c in data["checks"]}["PO mailbox (IMAP)"]
    assert imap["ok"] is False and imap["detail"]


async def test_smtp_check_logs_in_without_sending(monkeypatch):
    calls = []

    class FakeServer:
        def noop(self):
            calls.append("noop")

        def quit(self):
            calls.append("quit")

        def send_message(self, *_):
            raise AssertionError("the check must not send email")

    monkeypatch.setattr(
        settings_endpoints,
        "resolve_dispatch_smtp",
        lambda: {"host": "smtp.example.com", "port": 587, "use_tls": True, "username": "u@example.com", "password": "pw"},
    )
    monkeypatch.setattr(settings_endpoints, "open_smtp", lambda *a, **k: calls.append(a) or FakeServer())
    assert settings_endpoints._check_smtp() == "u@example.com · smtp.example.com:587"
    assert ("smtp.example.com", 587, True, "u@example.com", "pw") in calls
    assert "noop" in calls and "quit" in calls
