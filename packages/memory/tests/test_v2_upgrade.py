"""U1/U2 regression tests: claims, crypto-shredding, deletion, retention."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from conftest import ADMIN_URL, APP_URL, NOW
from memory import AccountRepo, Database, PersonRepo, RawItemRepo, tenant_tx
from memory.claims import ClaimsRepo, build_span
from memory.deletion import (
    delete_subject,
    expire_raw_items,
    process_re_deletions,
    request_re_deletion,
)
from memory.keys import (
    KeyDestroyedError,
    LocalKeyService,
    decrypt_payload,
    encrypt_payload,
)
from memory.redaction import evaluate_redaction, redact_structured, redact_text
from psycopg.rows import dict_row

MASTER_KEY = b"k" * 32


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


def _tenant(admin):
    tid = uuid4()
    admin.execute("INSERT INTO tenants (id,name) VALUES (%s,'v2')", (tid,))
    return tid


def _cleanup(admin, tid):
    admin.execute("SET app.deletion_mode = 'on'")
    for table in (
        "understanding_failure_events",
        "understanding_metric_events",
        "ticket_relevance_results",
        "ticket_segments",
        "ticket_content_dedupe",
        "tenant_understanding_settings",
        "claims",
        "review_tasks",
        "need_aliases",
        "eval_runs",
        "audit_log",
        "deletion_manifest",
        "suppression_list",
        "subject_keys",
        "embeddings",
        "account_profiles",
        "signals",
        "identity_links",
        "identity_review_queue",
        "identity_resolution_decisions",
        "evidence",
        "raw_items",
        "persons",
        "accounts",
        "users",
    ):
        admin.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (tid,))
    admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))
    admin.execute("RESET app.deletion_mode")


def test_claim_span_offsets_are_computed_in_code():
    span = build_span(
        segment_id="seg-1",
        quote="export fails",
        source_text="The export fails on CSV",
        text_version="v1",
    )
    assert span["char_start"] == 4
    assert span["char_end"] == 16
    assert span["verified_exact"] is True
    missing = build_span(segment_id="s", quote="absent", source_text="text")
    assert missing["char_start"] is None


def test_claims_insert_idempotent_and_valid_contract(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register("ticket", "c-1", "h-1", "s3://x", NOW)
            spans = [{"segment_id": "seg-1", "quote": "q"}]
            repo = ClaimsRepo(c, tid)
            first = repo.insert(
                raw_item_id=raw["id"],
                claim_type="pain",
                statement="CSV export fails",
                spans=spans,
                asserted_by="customer",
            )
            second = repo.insert(
                raw_item_id=raw["id"],
                claim_type="pain",
                statement="CSV export fails",
                spans=spans,
                asserted_by="customer",
            )
            assert first is not None and second is None
            import sys
            from pathlib import Path

            sys.path.insert(
                0,
                str(
                    Path(__file__).resolve().parents[3]
                    / "packages/contracts/generated/python"
                ),
            )
            from evidence_claim_v2 import validate_contract

            validate_contract(
                {
                    "claim_type": first["claim_type"],
                    "statement": first["statement"],
                    "asserted_by": first["asserted_by"],
                    "polarity": first["polarity"],
                    "modality": first["modality"],
                    "spans": first["spans"],
                    "abstained": first["abstained"],
                }
            )
            with pytest.raises(ValueError):
                repo.insert(
                    raw_item_id=raw["id"],
                    claim_type="not-a-type",
                    statement="x",
                    spans=spans,
                )
    finally:
        _cleanup(admin, tid)


def test_claims_are_append_only_but_verifier_can_set_support(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register("ticket", "a-1", "h", "s3://x", NOW)
            claim = ClaimsRepo(c, tid).insert(
                raw_item_id=raw["id"],
                claim_type="goal",
                statement="wants export",
                spans=[{"segment_id": "seg-1", "quote": "q"}],
            )
            assert claim is not None
        with tenant_tx(db, tid) as c:
            with pytest.raises(
                (psycopg.errors.InsufficientPrivilege, psycopg.errors.RaiseException)
            ):
                c.execute(
                    "UPDATE claims SET statement = 'tampered' WHERE id = %s",
                    (claim["id"],),
                )
        with tenant_tx(db, tid) as c:
            c.execute("SELECT set_config('app.support_verifier', 'on', true)")
            updated = c.execute(
                "UPDATE claims SET support_status = 'supported', support_score = 0.9 "
                "WHERE id = %s RETURNING support_status",
                (claim["id"],),
            ).fetchone()
            assert updated["support_status"] == "supported"
        with tenant_tx(db, tid) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("DELETE FROM claims WHERE id = %s", (claim["id"],))
        with pytest.raises(
            (psycopg.errors.InsufficientPrivilege, psycopg.errors.RaiseException)
        ):
            with tenant_tx(db, tid) as c:
                c.execute("SELECT set_config('app.deletion_mode', 'on', true)")
                c.execute("DELETE FROM claims WHERE id = %s", (claim["id"],))
    finally:
        _cleanup(admin, tid)


def test_distinct_account_count_excludes_staff_and_unknown(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            a1 = AccountRepo(c, tid).upsert_by_crm_id("a1", "A1")
            a2 = AccountRepo(c, tid).upsert_by_crm_id("a2", "A2")
            a3 = AccountRepo(c, tid).upsert_by_crm_id("a3", "A3")
            raw, _ = RawItemRepo(c, tid).register("ticket", "d-1", "h", "s3://x", NOW)
            repo = ClaimsRepo(c, tid)
            spans = [{"segment_id": "seg-1", "quote": "q"}]
            for account, asserted_by in (
                (a1, "customer"),
                (a1, "prospect"),
                (a2, "our_staff_about_customer"),
                (a3, "unknown"),
            ):
                repo.insert(
                    raw_item_id=raw["id"],
                    claim_type="pain",
                    statement=f"statement {account['id']}",
                    spans=spans,
                    account_id=account["id"],
                    asserted_by=asserted_by,
                )
            assert repo.distinct_customer_account_count() == 1
    finally:
        _cleanup(admin, tid)


def test_claims_and_new_tables_enforce_rls(app, admin, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    from conftest import as_tenant

    tenant_b = b["tenant"]
    admin.execute(
        """
        INSERT INTO claims (
            tenant_id, raw_item_id, account_id, claim_type, statement,
            asserted_by, polarity, modality, spans, extraction_version
        ) VALUES (
            %s, %s, %s, 'pain', 'tenant B claim', 'customer',
            'affirmed', 'happened',
            '[{"segment_id":"rls-b","quote":"q"}]'::jsonb, 'v2'
        )
        """,
        (tenant_b, b["raw"], b["account"]),
    )
    admin.execute(
        """
        INSERT INTO review_tasks (tenant_id, kind, target_type, target_id)
        VALUES (%s, 'identity', 'account', %s)
        """,
        (tenant_b, b["account"]),
    )
    admin.execute(
        """
        INSERT INTO need_aliases (
            tenant_id, old_need_id, new_need_id, reason
        ) VALUES (%s, %s, %s, 'rls')
        """,
        (tenant_b, b["need"], b["need"]),
    )
    admin.execute(
        """
        INSERT INTO eval_runs (tenant_id, component, dataset_version,
            candidate_version)
        VALUES (%s, 'identity', 'v1', 'candidate')
        """,
        (tenant_b,),
    )
    admin.execute(
        """
        INSERT INTO audit_log (tenant_id, action, target_type)
        VALUES (%s, 'rls_seed', 'account')
        """,
        (tenant_b,),
    )
    admin.execute(
        """
        INSERT INTO deletion_manifest (tenant_id, subject_type, subject_id)
        VALUES (%s, 'person', 'rls-person')
        """,
        (tenant_b,),
    )
    admin.execute(
        """
        INSERT INTO suppression_list (
            tenant_id, subject_type, subject_id, reason
        ) VALUES (%s, 'person', 'rls-person', 'rls')
        """,
        (tenant_b,),
    )
    admin.execute(
        """
        INSERT INTO subject_keys (tenant_id, subject_type, subject_id,
            wrapped_key)
        VALUES (%s, 'person', 'rls-person', %s)
        """,
        (tenant_b, b"key"),
    )
    try:
        as_tenant(app, a["tenant"])
        for table in (
            "claims",
            "review_tasks",
            "need_aliases",
            "eval_runs",
            "audit_log",
            "deletion_manifest",
            "suppression_list",
            "subject_keys",
        ):
            assert app.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert app.execute("SELECT count(*) FROM evidence_v1").fetchone()[0] == 1
        app.rollback()
    finally:
        admin.execute("SET app.deletion_mode = 'on'")
        for table in (
            "claims",
            "review_tasks",
            "need_aliases",
            "eval_runs",
            "audit_log",
            "deletion_manifest",
            "suppression_list",
            "subject_keys",
        ):
            admin.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant_b,))
        admin.execute("RESET app.deletion_mode")


def test_evidence_v1_reconciles_legacy_and_claims(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register("ticket", "v-1", "h", "s3://x", NOW)
            # A new claim written through the repository shows up in the view.
            from memory import EvidenceRepo

            assert (
                EvidenceRepo(c, tid).insert(
                    raw_item_id=raw["id"],
                    source_type="ticket",
                    occurred_at=NOW,
                    quote="q",
                    quote_span=(0, 1),
                    extraction_version="v2",
                    pain="new claim pain",
                )
                is not None
            )
            rows = c.execute(
                "SELECT legacy, pain FROM evidence_v1 WHERE tenant_id=%s",
                (tid,),
            ).fetchall()
            assert any(
                r["legacy"] is False and r["pain"] == "new claim pain" for r in rows
            )
    finally:
        _cleanup(admin, tid)


def test_encryption_and_crypto_shred(db, admin):
    tid = _tenant(admin)
    try:
        plaintext = b"secret customer text"
        key = b"k" * 32
        ciphertext = encrypt_payload(plaintext, key)
        assert ciphertext != plaintext
        assert decrypt_payload(ciphertext, key) == plaintext

        with tenant_tx(db, tid) as c:
            service = LocalKeyService(c, MASTER_KEY)
            key_id, raw_key = service.get_or_create_subject_key(
                tid, "person", str(uuid4())
            )
            same_id, same_key = service.get_or_create_subject_key(tid, "person", "x")
            assert same_key != raw_key
            assert same_id != key_id
            blob = encrypt_payload(plaintext, raw_key)
        # Key destruction is a privileged operation; app_user has no UPDATE
        # grant on subject_keys key material.
        with psycopg.connect(ADMIN_URL, row_factory=dict_row) as admin_conn:
            admin_service = LocalKeyService(admin_conn, MASTER_KEY)
            destroyed = admin_service.destroy(tid, key_id)
            assert destroyed is True
            assert admin_service.destroy(tid, key_id) is False
            with pytest.raises(KeyDestroyedError):
                admin_service.unwrap(tid, key_id)
            admin_conn.commit()
        assert blob != plaintext
    finally:
        _cleanup(admin, tid)


def test_delete_subject_end_to_end_and_redelete(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            account = AccountRepo(c, tid).upsert_by_crm_id("d1", "Delete Co")
            person = PersonRepo(c, tid).create(
                account["id"], "Del Person", "del@example.com"
            )
            service = LocalKeyService(c, MASTER_KEY)
            key_id, key = service.get_or_create_subject_key(
                tid, "person", str(person["id"])
            )
            raw, _ = RawItemRepo(c, tid).register(
                "ticket",
                "del-1",
                "h-del",
                "s3://bucket/del",
                NOW,
                subject_key_id=key_id,
            )
            claim = ClaimsRepo(c, tid).insert(
                raw_item_id=raw["id"],
                claim_type="pain",
                statement="private claim",
                spans=[{"segment_id": "seg-1", "quote": "q"}],
                account_id=account["id"],
                person_id=person["id"],
            )
            c.execute(
                """
                INSERT INTO understanding_failure_events (
                    tenant_id, raw_item_id, claim_id, segment_id,
                    error_code, detector
                ) VALUES (%s, %s, %s, 'seg-1', 'ERR-01', 'test')
                """,
                (tid, raw["id"], claim["id"]),
            )
            c.execute(
                """
                INSERT INTO account_profiles (
                    account_id, tenant_id, version
                ) VALUES (%s, %s, 1)
                """,
                (account["id"], tid),
            )
            c.execute(
                """
                INSERT INTO signals (
                    tenant_id, account_id, kind, severity, explanation
                ) VALUES (%s, %s, 'risk', 1, 'x')
                """,
                (tid, account["id"]),
            )
            c.execute(
                """
                INSERT INTO embeddings (
                    tenant_id, owner_type, owner_id, vector, model
                ) VALUES (
                    %s, 'account', %s,
                    array_fill(0.0::real, ARRAY[1536])::vector, 'm'
                )
                """,
                (tid, account["id"]),
            )

        with psycopg.connect(ADMIN_URL, row_factory=dict_row) as admin_conn:
            result = delete_subject(
                admin_conn,
                tenant_id=tid,
                subject_type="person",
                subject_id=str(person["id"]),
            )
            admin_conn.commit()
            assert result["keys_shredded"] >= 1
            assert result["claims_deleted"] == 1
            assert result["raw_objects_deleted"] == 1
            assert result["verified"] is True
            redacted_person = admin_conn.execute(
                "SELECT name, email, archived_at FROM persons "
                "WHERE tenant_id=%s AND id=%s",
                (tid, person["id"]),
            ).fetchone()
            assert redacted_person["name"] is None
            assert redacted_person["email"] is None
            assert redacted_person["archived_at"] is not None
            manifest = admin_conn.execute(
                "SELECT completed_at, result FROM deletion_manifest "
                "WHERE tenant_id=%s AND id=%s",
                (tid, result["manifest_id"]),
            ).fetchone()
            assert manifest["completed_at"] is not None
            assert manifest["result"]["verified"] is True
            audit = admin_conn.execute(
                "SELECT count(*) AS n FROM audit_log WHERE tenant_id=%s "
                "AND action='subject_deleted'",
                (tid,),
            ).fetchone()["n"]
            assert audit == 1
            # Crypto-shred proof: key material is gone.
            assert (
                admin_conn.execute(
                    "SELECT wrapped_key FROM subject_keys WHERE id=%s", (key_id,)
                ).fetchone()["wrapped_key"]
                is None
            )

            # Simulate a backup restore of the claim, then re-delete it.
            admin_conn.execute(
                """
                INSERT INTO claims (
                    tenant_id, raw_item_id, account_id, person_id,
                    claim_type, statement, asserted_by, polarity, modality,
                    spans, extraction_version
                ) VALUES (
                    %s, %s, %s, %s, 'pain', 'restored', 'customer',
                    'affirmed', 'happened',
                    '[{"segment_id":"seg-restore","quote":"q"}]'::jsonb,
                    'v2'
                )
                """,
                (tid, raw["id"], account["id"], person["id"]),
            )
            assert request_re_deletion(
                admin_conn,
                tenant_id=tid,
                subject_type="person",
                subject_id=str(person["id"]),
            )
            processed = process_re_deletions(admin_conn)
            admin_conn.commit()
            assert len(processed) == 1
            left = admin_conn.execute(
                "SELECT count(*) AS n FROM claims WHERE tenant_id=%s", (tid,)
            ).fetchone()["n"]
            assert left == 0
    finally:
        _cleanup(admin, tid)


def test_retention_deletes_expired_raw_items_and_audits(db, admin):
    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            RawItemRepo(c, tid).register(
                "ticket",
                "exp-1",
                "h-exp",
                "s3://bucket/exp",
                NOW,
                retention_expires_at=datetime.now(UTC) - timedelta(days=1),
            )

        class FakeStore:
            def __init__(self) -> None:
                self.deleted: list[str] = []

            def delete(self, payload_ref: str) -> None:
                self.deleted.append(payload_ref)

        fake_store = FakeStore()
        with psycopg.connect(ADMIN_URL, row_factory=dict_row) as admin_conn:
            expired = expire_raw_items(admin_conn, store=fake_store)
            admin_conn.commit()
            assert expired and expired[0]["deleted"] == 1
            assert fake_store.deleted == ["s3://bucket/exp"]
            assert (
                admin_conn.execute(
                    "SELECT count(*) AS n FROM raw_items WHERE tenant_id=%s "
                    "AND deleted_at IS NOT NULL",
                    (tid,),
                ).fetchone()["n"]
                == 1
            )
    finally:
        _cleanup(admin, tid)


def test_seeded_v1_backfill_reconciles_into_claims():
    from conftest import alembic

    alembic("downgrade", "c9a8b4bd591d")
    with psycopg.connect(ADMIN_URL, autocommit=True) as a:
        tid = a.execute(
            "INSERT INTO tenants (name) VALUES ('backfill') RETURNING id"
        ).fetchone()[0]
        raw = a.execute(
            """INSERT INTO raw_items (
                tenant_id, source_type, source_id, content_hash, s3_uri, occurred_at
            ) VALUES (%s,'ticket','bf-1','h-bf','s3://x',now()) RETURNING id""",
            (tid,),
        ).fetchone()[0]
        a.execute(
            """INSERT INTO evidence (
                tenant_id, raw_item_id, source_type, occurred_at, quote,
                quote_span, extraction_version, goal, pain
            ) VALUES (%s,%s,'ticket',now(),'q','[0,1)','v1','goal text',
                      'pain text')""",
            (tid, raw),
        )
    alembic("upgrade", "head")
    try:
        with psycopg.connect(ADMIN_URL, row_factory=dict_row) as a:
            rows = a.execute(
                "SELECT claim_type, statement, asserted_by, extraction_version, "
                "spans FROM claims WHERE tenant_id=%s ORDER BY claim_type",
                (tid,),
            ).fetchall()
            assert [(r["claim_type"], r["statement"]) for r in rows] == [
                ("goal", "goal text"),
                ("pain", "pain text"),
            ]
            assert all(r["extraction_version"] == "legacy_v1" for r in rows)
            assert all(r["asserted_by"] == "unknown" for r in rows)
            assert all(r["spans"][0]["char_start"] is None for r in rows)
            assert all(r["spans"][0]["legacy"] is True for r in rows)
            legacy_rows = a.execute(
                "SELECT count(*) AS n FROM evidence_v1 WHERE tenant_id=%s "
                "AND legacy = true",
                (tid,),
            ).fetchone()["n"]
            assert legacy_rows == 1
            original = a.execute(
                "SELECT count(*) AS n FROM evidence WHERE tenant_id=%s", (tid,)
            ).fetchone()["n"]
            assert original == 1
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as a:
            a.execute("SET app.deletion_mode='on'")
            a.execute("DELETE FROM claims WHERE tenant_id=%s", (tid,))
            a.execute("DELETE FROM evidence WHERE tenant_id=%s", (tid,))
            a.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
            a.execute("DELETE FROM tenants WHERE id=%s", (tid,))
            a.execute("RESET app.deletion_mode")


def test_redaction_and_goldset_status():
    result = redact_text("Email jane@example.com or call 555-123-4567")
    assert "jane@example.com" not in result.text
    assert result.counts.get("email") == 1
    nested = redact_structured({"note": "mail me at a@b.com"})
    assert "a@b.com" not in nested["note"]
    assert evaluate_redaction([])["status"] == "not measured"
    measured = evaluate_redaction(
        [{"text": "mail a@b.com", "expected": "mail [REDACTED_EMAIL]"}]
    )
    assert measured["status"] == "measured"
    missed = evaluate_redaction(
        [
            {
                "text": "alice@example.com müller@example.com",
                "expected": "[REDACTED_EMAIL] [REDACTED_EMAIL]",
            }
        ]
    )
    assert missed["recall"] == pytest.approx(0.5)
    assert missed["precision"] == pytest.approx(1.0)


def test_identity_resolution_accepts_claim_ids(db, admin):
    from memory import EvidenceRepo
    from memory.identity_service import IdentityService

    tid = _tenant(admin)
    try:
        with tenant_tx(db, tid) as c:
            account = AccountRepo(c, tid).upsert_by_crm_id("claim-id-1", "Claim Co")
            raw, _ = RawItemRepo(c, tid).register(
                "ticket", "claim-id-raw", "h-claim-id", "s3://x", NOW
            )
            claim = EvidenceRepo(c, tid).insert(
                raw_item_id=raw["id"],
                source_type="ticket",
                occurred_at=NOW,
                quote="q",
                quote_span=(0, 1),
                extraction_version="v2",
                pain="claim text",
            )
            assert claim is not None
        result = IdentityService(Database(APP_URL)).resolve_evidence(
            tid,
            claim["id"],
            "account",
            crm_id="claim-id-1",
        )
        assert result["outcome"] == "linked"
        assert result["entity_id"] == account["id"]
    finally:
        _cleanup(admin, tid)


def test_tenant_cannot_insert_global_eval_run(app, two_tenants):
    from conftest import as_tenant

    a = two_tenants["A"]
    as_tenant(app, a["tenant"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute(
            """
            INSERT INTO eval_runs (
                tenant_id, component, dataset_version, candidate_version
            ) VALUES (NULL, 'identity', 'v1', 'candidate')
            """
        )
    app.rollback()
