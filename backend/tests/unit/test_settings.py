"""
Settings page API: admin only, real values, secrets never returned,
SMTP password encrypted at rest, honest connection tests and health checks.
Runs against the test database.
"""

import uuid

import pytest
from sqlalchemy import select

from app.api.v1.deps import CurrentUser, get_current_user
from app.api.v1.endpoints import settings as settings_endpoints
from app.core.config import get_settings
from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.db.session import async_session_factory
from app.main import app
from app.models.company import Company
from app.models.enums import ROLE_PERMISSIONS, UserRole
from app.models.supplier import Supplier
from app.services.dispatch_settings import company_smtp_config

API = get_settings().API_V1_PREFIX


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
    """One company (so dispatch settings have somewhere to live); all companies' settings restored after."""
    company = Company(
        id=uuid.uuid4(), code=f"C{uuid.uuid4().hex[:8]}", name="Settings test company"
    )
    supplier = Supplier(
        id=uuid.uuid4(), supplier_code=f"T{uuid.uuid4().hex[:8]}", name="S", email="s@example.com"
    )
    async with async_session_factory() as db:
        snapshot = [
            (
                c.id,
                dict(c.settings or {}),
                c.smtp_host,
                c.smtp_port,
                c.smtp_username,
                c.smtp_password,
                c.smtp_from_address,
                c.smtp_use_tls,
            )
            for c in (await db.execute(select(Company))).scalars()
        ]
        db.add_all([company, supplier])
        await db.commit()
    yield company, supplier
    app.dependency_overrides.pop(get_current_user, None)
    async with async_session_factory() as db:
        for cid, s, host, port, user, pw, frm, tls in snapshot:
            c = await db.get(Company, cid)
            if c:
                c.settings, c.smtp_host, c.smtp_port, c.smtp_username = s, host, port, user
                c.smtp_password, c.smtp_from_address, c.smtp_use_tls = pw, frm, tls
        await db.delete(await db.get(Supplier, supplier.id))
        await db.delete(await db.get(Company, company.id))
        await db.commit()


# ─── Crypto helper ───────────────────────────────────────────────


def test_secret_round_trip_and_legacy_plain_text():
    enc = encrypt_secret("app-password-123")
    assert is_encrypted(enc) and "app-password-123" not in enc
    assert decrypt_secret(enc) == "app-password-123"
    assert encrypt_secret(enc) == enc  # never double-encrypted
    assert decrypt_secret("old-plain-value") == "old-plain-value"  # rows saved before encryption
    assert decrypt_secret("enc:v1:garbage") is None
    assert decrypt_secret(None) is None


# ─── Access ──────────────────────────────────────────────────────


async def test_supplier_cannot_use_settings_api(client, world):
    _, supplier = world
    _as(UserRole.SUPPLIER, supplier)
    assert (await client.get(f"{API}/settings/overview")).status_code == 403
    assert (await client.post(f"{API}/settings/test-imap")).status_code == 403
    assert (await client.post(f"{API}/settings/test-smtp")).status_code == 403
    assert (await client.get(f"{API}/settings/health")).status_code == 403


# ─── Overview + dispatch settings ────────────────────────────────


async def test_overview_shows_real_values_without_secrets(client, world, monkeypatch):
    company, _ = world
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_USERNAME", "po-inbox@example.com")
    monkeypatch.setattr(s, "IMAP_PASSWORD", "imap-secret")
    _as(UserRole.ADMIN)
    res = await client.get(f"{API}/settings/overview")
    assert res.status_code == 200
    data = res.json()
    assert company.code in {c["code"] for c in data["companies"]}
    assert data["inbound_mailbox"]["username"] == "po-inbox@example.com"
    assert data["inbound_mailbox"]["password_set"] is True
    assert data["inbound_mailbox"]["poll_interval_seconds"] == s.EMAIL_POLL_INTERVAL_SECONDS
    assert "imap-secret" not in res.text


async def test_smtp_password_is_encrypted_and_never_returned(client, world):
    _as(UserRole.ADMIN)
    res = await client.post(
        f"{API}/asn/dispatch-settings",
        json={
            "recipient_email": "iungo@example.com",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "smtp_username": "sender@example.com",
            "smtp_password": "very-secret-pw",
            "smtp_use_tls": True,
        },
    )
    assert res.status_code == 200, res.text

    async with async_session_factory() as db:
        stored = [c.smtp_password for c in (await db.execute(select(Company))).scalars()]
        comp = (await db.execute(select(Company))).scalars().first()
    assert stored and all(is_encrypted(p) for p in stored)
    assert all("very-secret-pw" not in p for p in stored)
    assert company_smtp_config(comp)["smtp_password"] == "very-secret-pw"  # decrypted for sending

    got = (await client.get(f"{API}/asn/dispatch-settings")).json()
    assert got["recipient_email"] == "iungo@example.com"
    assert got["smtp_password_set"] is True
    assert "very-secret-pw" not in str(got)

    overview = (await client.get(f"{API}/settings/overview")).json()
    assert overview["dispatch_smtp"]["source"] == "settings_page"
    assert overview["dispatch_smtp"]["host"] == "smtp.example.com"
    assert "very-secret-pw" not in str(overview)


async def test_unset_dispatch_address_is_empty_not_a_fake_default(client, world):
    async with async_session_factory() as db:
        for c in (await db.execute(select(Company))).scalars():
            s = dict(c.settings or {})
            s.pop("iungo_dispatch_email", None)
            c.settings = s
        await db.commit()
    _as(UserRole.ADMIN)
    got = (await client.get(f"{API}/asn/dispatch-settings")).json()
    assert got["recipient_email"] == ""


# ─── Connection tests + health ───────────────────────────────────


async def test_imap_test_reports_missing_credentials(client, world, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_USERNAME", "")
    monkeypatch.setattr(s, "IMAP_PASSWORD", "")
    _as(UserRole.ADMIN)
    res = (await client.post(f"{API}/settings/test-imap")).json()
    assert res["ok"] is False and "IMAP_USERNAME" in res["message"]


async def test_imap_test_reports_real_failure(client, world, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_USERNAME", "x@example.com")
    monkeypatch.setattr(s, "IMAP_PASSWORD", "x")
    monkeypatch.setattr(s, "IMAP_HOST", "127.0.0.1")
    monkeypatch.setattr(s, "IMAP_PORT", 1)  # nothing listens here
    _as(UserRole.ADMIN)
    res = (await client.post(f"{API}/settings/test-imap")).json()
    assert res["ok"] is False and res["message"].startswith("IMAP failed")


async def test_smtp_test_logs_in_without_sending(client, world, monkeypatch):
    calls = []

    class FakeServer:
        def noop(self):
            calls.append("noop")

        def quit(self):
            calls.append("quit")

        def send_message(self, *_):
            raise AssertionError("the test must not send email")

    def fake_open(host, port, use_tls, username, password, timeout=15.0):
        calls.append(("open", host, port, username, password))
        return FakeServer()

    monkeypatch.setattr(settings_endpoints, "open_smtp", fake_open)
    _as(UserRole.ADMIN)
    await client.post(
        f"{API}/asn/dispatch-settings",
        json={
            "recipient_email": "i@example.com",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "smtp_username": "u@example.com",
            "smtp_password": "pw-123",
        },
    )
    res = (await client.post(f"{API}/settings/test-smtp")).json()
    assert res["ok"] is True, res
    assert (
        "open",
        "smtp.example.com",
        587,
        "u@example.com",
        "pw-123",
    ) in calls  # decrypted password used
    assert "noop" in calls and "quit" in calls


async def test_health_reports_each_service_honestly(client, world, monkeypatch):
    monkeypatch.setattr(settings_endpoints, "_check_redis", lambda: "Ping OK")
    monkeypatch.setattr(settings_endpoints, "_check_rabbitmq", lambda: "Broker reachable")
    monkeypatch.setattr(settings_endpoints, "_check_minio", lambda: "Bucket ready")
    monkeypatch.setattr(settings_endpoints, "_check_keycloak", lambda: "Realm reachable")

    def no_workers():
        raise RuntimeError("No Celery worker answered")

    monkeypatch.setattr(settings_endpoints, "_check_celery", no_workers)
    _as(UserRole.ADMIN)
    data = (await client.get(f"{API}/settings/health")).json()
    checks = {c["name"]: c for c in data["checks"]}
    assert checks["PostgreSQL"]["ok"] is True  # real check against the test database
    assert (
        checks["Celery workers"]["ok"] is False
        and "No Celery worker" in checks["Celery workers"]["detail"]
    )
    assert data["ok"] is False
