"""Seed two test tenants using the ADMIN role.
Tenants are created outside the app role.
Usage: set DATABASE_ADMIN_URL and DATABASE_URL, then run python scripts/seed.py.
"""

import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import psycopg
from dotenv import load_dotenv
from memory import (
    AccountRepo,
    Database,
    EvidenceRepo,
    PersonRepo,
    RawItemRepo,
    tenant_tx,
)

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

TENANTS = {
    "acme-test": UUID("00000000-0000-0000-0000-00000000000a"),
    "globex-test": UUID("00000000-0000-0000-0000-00000000000b"),
}


def main() -> None:
    admin_url = os.environ["DATABASE_ADMIN_URL"].replace("+psycopg", "")
    with psycopg.connect(admin_url, autocommit=True) as admin:
        for name, tid in TENANTS.items():
            admin.execute(
                "INSERT INTO tenants (id, name) "
                "VALUES (%s,%s) ON CONFLICT (id) DO NOTHING",
                (tid, name),
            )
            admin.execute(
                "INSERT INTO users (tenant_id, email, role) VALUES (%s,%s,'admin') "
                "ON CONFLICT (tenant_id, email) DO NOTHING",
                (tid, f"pm@{name}.example"),
            )

    db = Database()
    now = datetime.now(UTC)
    for name, tid in TENANTS.items():
        with tenant_tx(
            db, tid
        ) as conn:  # data goes in through the same path the app uses
            acc = AccountRepo(conn, tid).upsert_by_crm_id(
                f"crm-{name}-1", f"{name} Customer Co", f"{name}.com"
            )
            person_repo = PersonRepo(conn, tid)
            email = f"user@{name}.com"

            person = person_repo.upsert_by_email(
                acc["id"],
                "Test User",
                email,
                "admin",
            )

            raw, _ = RawItemRepo(conn, tid).register(
                "ticket", "T-1", f"hash-{name}", f"s3://raw/{name}/ticket/T-1", now
            )
            EvidenceRepo(conn, tid).insert(
                raw_item_id=raw["id"],
                source_type="ticket",
                occurred_at=now,
                quote="export to CSV keeps failing",
                quote_span=(0, 27),
                extraction_version="seed-v0",
                account_id=acc["id"],
                person_id=person["id"],
                pain="CSV export fails",
                confidence=0.9,
            )

            # Deletion-test persona: safe to erase end to end with U2.
            PersonRepo(conn, tid).upsert_by_email(
                acc["id"],
                "Deletion Test Persona",
                f"delete-me@{name}.com",
                "member",
            )
    db.close()
    print("seeded:", ", ".join(TENANTS))


if __name__ == "__main__":
    main()
