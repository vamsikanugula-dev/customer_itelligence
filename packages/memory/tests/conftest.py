import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[3]

load_dotenv(ROOT / ".env")

_admin = make_url(os.environ["DATABASE_ADMIN_URL"])

# Admin connection for test database
ADMIN_URL = _admin.set(
    drivername="postgresql",
    database="cip_test",
).render_as_string(hide_password=False)

# Restricted application connection for test database
APP_URL = _admin.set(
    drivername="postgresql",
    username="app_user",
    password=os.environ["APP_DB_PASSWORD"],
    database="cip_test",
).render_as_string(hide_password=False)

NOW = datetime.now(UTC)


def alembic(*args: str) -> None:
    env = {
        **os.environ,
        "DATABASE_ADMIN_URL": ADMIN_URL.replace(
            "postgresql://", "postgresql+psycopg://"
        ),
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "migrations/alembic.ini", *args],
        cwd=ROOT,
        env=env,
        check=True,
    )


@pytest.fixture(scope="session", autouse=True)
def migrated():
    alembic("upgrade", "head")
    yield


@pytest.fixture
def admin():
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        yield c


@pytest.fixture
def two_tenants(admin):
    """Create two tenants with account and evidence rows as admin."""
    out = {}
    for label in ("A", "B"):
        tid = uuid4()
        admin.execute(
            "INSERT INTO tenants (id,name) VALUES (%s,%s)", (tid, f"tenant-{label}")
        )
        acc = admin.execute(
            "INSERT INTO accounts (tenant_id,name,crm_id) "
            "VALUES (%s,%s,%s) RETURNING id",
            (tid, f"acct-{label}", f"crm-{label}-{tid}"),
        ).fetchone()[0]
        raw = admin.execute(
            """INSERT INTO raw_items (
                tenant_id, source_type, source_id, content_hash,
                s3_uri, occurred_at
            )
               VALUES (%s,'ticket','1','h','s3://x',%s) RETURNING id""",
            (tid, NOW),
        ).fetchone()[0]
        ev = admin.execute(
            """INSERT INTO evidence (
                tenant_id, raw_item_id, account_id, source_type,
                occurred_at, quote, quote_span, extraction_version
            )
               VALUES (%s,%s,%s,'ticket',%s,'q','[0,1)','v1') RETURNING id""",
            (tid, raw, acc, NOW),
        ).fetchone()[0]
        need = admin.execute(
            "INSERT INTO needs (tenant_id,canonical_name) VALUES (%s,'n') RETURNING id",
            (tid,),
        ).fetchone()[0]
        admin.execute(
            "INSERT INTO need_evidence ("
            "need_id,evidence_id,tenant_id,assignment_confidence,mapping_version) "
            "VALUES (%s,%s,%s,0.9,1)",
            (need, ev, tid),
        )
        out[label] = dict(tenant=tid, account=acc, raw=raw, evidence=ev, need=need)
    yield out
    for (
        d
    ) in out.values():  # cleanup via admin (app role cannot delete evidence by design)
        for t in (
            "need_evidence",
            "needs",
            "evidence",
            "raw_items",
            "accounts",
            "users",
        ):
            admin.execute(f"DELETE FROM {t} WHERE tenant_id=%s", (d["tenant"],))
        admin.execute("DELETE FROM tenants WHERE id=%s", (d["tenant"],))


@pytest.fixture
def app():
    """Connection as app_user (NOBYPASSRLS)."""
    with psycopg.connect(APP_URL) as c:
        yield c


def as_tenant(conn, tid: UUID):
    conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tid),))
