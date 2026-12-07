"""
Settings API (admin only) — backs the Settings page's System Health tab.

  GET /settings/health            — live status of every backing service
  GET /settings/health?mail=true  — the same, plus logging in to the PO mailbox
                                    (IMAP) and the sending mailbox (SMTP)

Every check really connects to the service at the moment it is called. The
mail checks are opt-in because logging in to a mailbox every few seconds can
get the account rate-limited; the page runs them on open and on "Re-check now".
"""

from __future__ import annotations

import asyncio
import imaplib
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.v1.deps import get_db, require_admin
from app.core.config import get_settings
from app.services.email_sender import open_smtp, resolve_dispatch_smtp

router = APIRouter(dependencies=[Depends(require_admin)])

CHECK_TIMEOUT_SECONDS = 8.0


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


def _short(exc: BaseException) -> str:
    return (str(exc).strip() or exc.__class__.__name__)[:300]


# ─── Service checks (each returns a short detail or raises) ─────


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
        return f"Connected · {mem} used"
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

    replies = celery.control.ping(timeout=1.0) or []  # waits the full timeout for replies
    if not replies:
        raise RuntimeError("No worker is answering — PO emails are not being processed")
    return f"{len(replies)} worker(s) running"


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


def _check_imap() -> str:
    s = get_settings()
    if not s.IMAP_USERNAME or not s.IMAP_PASSWORD:
        raise RuntimeError("IMAP_USERNAME / IMAP_PASSWORD are not set on the server")
    conn = None
    try:
        if s.IMAP_USE_SSL:
            conn = imaplib.IMAP4_SSL(s.IMAP_HOST, s.IMAP_PORT, timeout=CHECK_TIMEOUT_SECONDS)
        else:
            conn = imaplib.IMAP4(s.IMAP_HOST, s.IMAP_PORT, timeout=CHECK_TIMEOUT_SECONDS)
        conn.login(s.IMAP_USERNAME, s.IMAP_PASSWORD)
        status, data = conn.select(s.IMAP_MAILBOX, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Logged in as {s.IMAP_USERNAME}, but folder {s.IMAP_MAILBOX} could not be opened")
        count = int(data[0]) if data and data[0] else 0
        return f"{s.IMAP_USERNAME} · {s.IMAP_MAILBOX}: {count} messages"
    except imaplib.IMAP4.error as e:
        raise RuntimeError(f"{s.IMAP_USERNAME}: {_short(e)}") from e
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


def _check_smtp() -> str:
    cfg = resolve_dispatch_smtp()
    if not cfg["username"] or not cfg["password"]:
        raise RuntimeError("SMTP username / password are not set on the server")
    server = open_smtp(cfg["host"], cfg["port"], cfg["use_tls"], cfg["username"], cfg["password"], timeout=CHECK_TIMEOUT_SECONDS)
    try:
        server.noop()  # logged in; nothing is sent
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return f"{cfg['username']} · {cfg['host']}:{cfg['port']}"


async def _run(name: str, fn: Callable[[], Any] | Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        if asyncio.iscoroutinefunction(fn):
            detail = await asyncio.wait_for(fn(), timeout=CHECK_TIMEOUT_SECONDS + 2)
        else:
            detail = await asyncio.wait_for(run_in_threadpool(fn), timeout=CHECK_TIMEOUT_SECONDS + 2)
        return {"name": name, "ok": True, "detail": detail, "duration_ms": _ms(start)}
    except asyncio.TimeoutError:
        return {"name": name, "ok": False, "detail": "Timed out", "duration_ms": _ms(start)}
    except Exception as e:
        return {"name": name, "ok": False, "detail": _short(e), "duration_ms": _ms(start)}


@router.get("/health")
async def system_health(
    mail: bool = Query(False, description="Also log in to the PO mailbox (IMAP) and sending mailbox (SMTP)"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    async def check_db() -> str:
        await db.execute(text("SELECT 1"))
        version = (await db.execute(text("SHOW server_version"))).scalar()
        return f"Connected · PostgreSQL {version}"

    # Import the client libraries once, here, before the checks run in parallel
    # threads: importing the same module from two threads at once can deadlock
    # on Python's import lock.
    import kombu  # noqa: F401
    import redis  # noqa: F401

    import app.core.celery_app  # noqa: F401
    import app.storage.minio_client  # noqa: F401

    checks: list[tuple[str, Callable[[], Any]]] = [
        ("Redis", _check_redis),
        ("RabbitMQ", _check_rabbitmq),
        ("Celery workers", _check_celery),
        ("MinIO storage", _check_minio),
        ("Keycloak", _check_keycloak),
    ]
    if mail:
        checks += [("PO mailbox (IMAP)", _check_imap), ("Sending mailbox (SMTP)", _check_smtp)]

    # The database check uses the request's session, so it runs first and alone;
    # the others are independent and run in parallel.
    results = [await _run("PostgreSQL", check_db)]
    results += await asyncio.gather(*(_run(name, fn) for name, fn in checks))
    return {"ok": all(r["ok"] for r in results), "checks": results}
