"""
Settings API (admin only) — backs the Settings page.

  GET  /settings/overview   — companies, the inbound mailbox the poller reads,
                              and the SMTP account ASN dispatch emails use
                              (read-only; secrets are reported as set / not set)
  POST /settings/test-imap  — log in to the inbound mailbox and report the result
  POST /settings/test-smtp  — connect + log in to the dispatch SMTP server (sends nothing)
  GET  /settings/health     — live status of every backing service

The mailbox and SMTP values come from the server's .env, so they are shown
read-only: changing them means editing .env and restarting, not a browser form.
"""

from __future__ import annotations

import asyncio
import imaplib
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.v1.deps import get_db, require_admin
from app.core.config import get_settings
from app.models.company import Company
from app.services.dispatch_settings import company_smtp_config, dispatch_recipient, first_company
from app.services.email_sender import open_smtp, resolve_dispatch_smtp

router = APIRouter(dependencies=[Depends(require_admin)])

CHECK_TIMEOUT_SECONDS = 8.0


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


def _short(exc: BaseException) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    if isinstance(msg, bytes):  # imaplib errors sometimes carry bytes
        msg = msg.decode(errors="replace")
    return msg[:300]


# ─── Overview ───────────────────────────────────────────────────


@router.get("/overview")
async def settings_overview(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    s = get_settings()
    res = await db.execute(select(Company).order_by(Company.code))
    companies = [{"id": str(c.id), "code": c.code, "name": c.name} for c in res.scalars().all()]

    comp = await first_company(db)
    smtp = resolve_dispatch_smtp(company_smtp_config(comp))

    return {
        "companies": companies,
        "inbound_mailbox": {
            "host": s.IMAP_HOST,
            "port": s.IMAP_PORT,
            "username": s.IMAP_USERNAME,
            "mailbox": s.IMAP_MAILBOX,
            "use_ssl": s.IMAP_USE_SSL,
            "password_set": bool(s.IMAP_PASSWORD),
            "poll_interval_seconds": s.EMAIL_POLL_INTERVAL_SECONDS,
        },
        "dispatch_smtp": {
            "host": smtp["host"],
            "port": smtp["port"],
            "username": smtp["username"],
            "sender": smtp["sender"],
            "use_tls": smtp["use_tls"],
            "password_set": bool(smtp["password"]),
            "source": smtp["source"],
        },
        "dispatch_recipient": dispatch_recipient(comp) or "",
        "environment": s.ENVIRONMENT,
    }


# ─── Connection tests ───────────────────────────────────────────


def _test_imap() -> dict[str, Any]:
    s = get_settings()
    if not s.IMAP_USERNAME or not s.IMAP_PASSWORD:
        return {
            "ok": False,
            "message": "IMAP_USERNAME / IMAP_PASSWORD are not set in the server .env.",
            "duration_ms": 0,
        }
    start = time.perf_counter()
    conn = None
    try:
        if s.IMAP_USE_SSL:
            conn = imaplib.IMAP4_SSL(s.IMAP_HOST, s.IMAP_PORT, timeout=CHECK_TIMEOUT_SECONDS)
        else:
            conn = imaplib.IMAP4(s.IMAP_HOST, s.IMAP_PORT, timeout=CHECK_TIMEOUT_SECONDS)
        conn.login(s.IMAP_USERNAME, s.IMAP_PASSWORD)
        status, data = conn.select(s.IMAP_MAILBOX, readonly=True)
        if status != "OK":
            return {
                "ok": False,
                "message": f"Logged in, but could not open folder {s.IMAP_MAILBOX}.",
                "duration_ms": _ms(start),
            }
        count = int(data[0]) if data and data[0] else 0
        return {
            "ok": True,
            "message": f"Logged in to {s.IMAP_USERNAME} at {s.IMAP_HOST}:{s.IMAP_PORT}; {s.IMAP_MAILBOX} has {count} message(s).",
            "duration_ms": _ms(start),
        }
    except (TimeoutError, imaplib.IMAP4.error, OSError) as e:
        return {"ok": False, "message": f"IMAP failed: {_short(e)}", "duration_ms": _ms(start)}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


def _test_smtp(cfg: dict) -> dict[str, Any]:
    if not cfg["username"] or not cfg["password"]:
        return {
            "ok": False,
            "message": "No SMTP username / password configured for ASN dispatch.",
            "duration_ms": 0,
        }
    start = time.perf_counter()
    try:
        server = open_smtp(
            cfg["host"],
            cfg["port"],
            cfg["use_tls"],
            cfg["username"],
            cfg["password"],
            timeout=CHECK_TIMEOUT_SECONDS,
        )
        try:
            server.noop()
        finally:
            try:
                server.quit()
            except Exception:
                pass
        where = "Settings page override" if cfg["source"] == "settings_page" else "server .env"
        return {
            "ok": True,
            "message": f"Logged in to {cfg['host']}:{cfg['port']} as {cfg['username']} ({where}). No email was sent.",
            "duration_ms": _ms(start),
        }
    except Exception as e:  # smtplib raises many types (SMTPException, OSError, ssl errors)
        return {"ok": False, "message": f"SMTP failed: {_short(e)}", "duration_ms": _ms(start)}


@router.post("/test-imap")
async def test_imap() -> dict[str, Any]:
    return await run_in_threadpool(_test_imap)


@router.post("/test-smtp")
async def test_smtp(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cfg = resolve_dispatch_smtp(company_smtp_config(await first_company(db)))
    return await run_in_threadpool(_test_smtp, cfg)


# ─── Health ─────────────────────────────────────────────────────


def _check_redis() -> str:
    import redis

    client = redis.Redis.from_url(
        get_settings().REDIS_URL,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
    )
    try:
        client.ping()
        mem = client.info("memory").get("used_memory_human", "?")
        return f"Ping OK, {mem} used"
    finally:
        client.close()


def _check_rabbitmq() -> str:
    from kombu import Connection

    from app.core.celery_app import celery

    with Connection(celery.conf.broker_url, connect_timeout=CHECK_TIMEOUT_SECONDS) as conn:
        conn.ensure_connection(max_retries=1, timeout=CHECK_TIMEOUT_SECONDS)
    return "Broker reachable"


def _check_celery() -> str:
    from app.core.celery_app import celery

    replies = celery.control.ping(timeout=1.0)  # waits the full timeout for replies or []
    if not replies:
        raise RuntimeError(
            "No Celery worker answered (mailbox polling and background jobs are not running)"
        )
    return f"{len(replies)} worker(s) answering"


def _check_minio() -> str:
    from app.storage.minio_client import get_bucket_name, get_minio_client

    bucket = get_bucket_name()
    if not get_minio_client().bucket_exists(bucket):
        raise RuntimeError(f"Bucket '{bucket}' does not exist")
    return f"Bucket '{bucket}' ready"


def _check_keycloak() -> str:
    s = get_settings()
    url = f"{s.KEYCLOAK_INTERNAL_URL.rstrip('/')}/realms/{s.KEYCLOAK_REALM}"
    r = httpx.get(url, timeout=CHECK_TIMEOUT_SECONDS)
    r.raise_for_status()
    return f"Realm '{s.KEYCLOAK_REALM}' reachable"


async def _run(name: str, fn: Callable[[], Any] | Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        if asyncio.iscoroutinefunction(fn):
            detail = await asyncio.wait_for(fn(), timeout=CHECK_TIMEOUT_SECONDS + 2)
        else:
            detail = await asyncio.wait_for(
                run_in_threadpool(fn), timeout=CHECK_TIMEOUT_SECONDS + 2
            )
        return {"name": name, "ok": True, "detail": detail, "duration_ms": _ms(start)}
    except TimeoutError:
        return {"name": name, "ok": False, "detail": "Timed out", "duration_ms": _ms(start)}
    except Exception as e:
        return {"name": name, "ok": False, "detail": _short(e), "duration_ms": _ms(start)}


@router.get("/health")
async def system_health(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    async def check_db() -> str:
        await db.execute(text("SELECT 1"))
        version = (await db.execute(text("SHOW server_version"))).scalar()
        return f"Connected (PostgreSQL {version})"

    # Import the client libraries here, once, before the checks run in parallel
    # threads: importing the same module from two threads at once can deadlock
    # on Python's import lock.
    import kombu  # noqa: F401
    import redis  # noqa: F401

    import app.core.celery_app  # noqa: F401
    import app.storage.minio_client  # noqa: F401

    # The database check uses the request's session, so it runs first and alone;
    # the others are independent and run in parallel.
    results = [await _run("PostgreSQL", check_db)]
    results += await asyncio.gather(
        _run("Redis", _check_redis),
        _run("RabbitMQ", _check_rabbitmq),
        _run("Celery workers", _check_celery),
        _run("MinIO storage", _check_minio),
        _run("Keycloak", _check_keycloak),
    )
    return {"ok": all(r["ok"] for r in results), "checks": results}
