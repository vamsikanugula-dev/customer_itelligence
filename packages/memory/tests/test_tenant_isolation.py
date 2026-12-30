"""Task 1 DoD: tenant A can never read tenant B, including via joins and views."""

import psycopg
import pytest
from conftest import ADMIN_URL, NOW, alembic, as_tenant

TENANT_TABLES = [
    "users",
    "raw_items",
    "accounts",
    "account_aliases",
    "persons",
    "person_aliases",
    "evidence",
    "needs",
    "need_evidence",
    "features",
    "need_features",
    "signals",
    "account_profiles",
    "embeddings",
    "feedback_events",
    "deals",
    "connector_installations",
    "connector_sync_state",
    "connector_sync_runs",
    "identity_resolution_decisions",
    "identity_links",
    "identity_review_queue",
    "identity_merge_events",
    "claims",
    "review_tasks",
    "need_aliases",
    "eval_runs",
    "audit_log",
    "deletion_manifest",
    "suppression_list",
    "subject_keys",
    "ticket_segments",
    "tenant_understanding_settings",
    "ticket_relevance_results",
    "understanding_metric_events",
    "understanding_failure_events",
    "ticket_content_dedupe",
]


def test_app_role_cannot_bypass_rls(app):
    r = app.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    assert r == (False, False)


@pytest.mark.parametrize("table", TENANT_TABLES + ["tenants"])
def test_rls_enabled_and_forced_everywhere(admin, table):
    r = admin.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname=%s",
        (table,),
    ).fetchone()
    assert r == (True, True), f"{table} missing RLS"


def test_no_tenant_context_sees_nothing(app, two_tenants):
    for t in ("accounts", "evidence", "raw_items", "needs", "tenants"):
        assert app.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0


def test_tenant_a_sees_only_own_rows(app, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    as_tenant(app, a["tenant"])
    ids = {r[0] for r in app.execute("SELECT id FROM accounts").fetchall()}
    assert ids == {a["account"]}
    assert (
        app.execute(
            "SELECT count(*) FROM accounts WHERE id=%s", (b["account"],)
        ).fetchone()[0]
        == 0
    )
    assert (
        app.execute(
            "SELECT count(*) FROM evidence WHERE id=%s", (b["evidence"],)
        ).fetchone()[0]
        == 0
    )
    assert app.execute("SELECT count(*) FROM tenants").fetchone()[0] == 1


def test_joins_do_not_leak(app, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    as_tenant(app, a["tenant"])
    # join deliberately NOT filtered by tenant_id: RLS must still clamp both sides
    n = app.execute(
        """SELECT count(*) FROM evidence e
           JOIN accounts ac ON ac.id = e.account_id
           JOIN need_evidence ne ON ne.evidence_id = e.id"""
    ).fetchone()[0]
    assert n == 1
    assert (
        app.execute(
            "SELECT count(*) FROM evidence e "
            "JOIN accounts ac ON ac.id=e.account_id WHERE ac.id=%s",
            (b["account"],),
        ).fetchone()[0]
        == 0
    )


def test_view_does_not_leak(app, two_tenants):
    a = two_tenants["A"]
    as_tenant(app, a["tenant"])
    rows = app.execute("SELECT tenant_id FROM v_account_needs").fetchall()
    assert rows and {r[0] for r in rows} == {a["tenant"]}


def test_cannot_write_into_other_tenant(app, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    as_tenant(app, a["tenant"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # RLS WITH CHECK
        app.execute(
            "INSERT INTO accounts (tenant_id,name) VALUES (%s,'evil')", (b["tenant"],)
        )
    app.rollback()


def test_cross_tenant_foreign_key_rejected(admin, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    # Even as admin (RLS bypassed), tenant A evidence cannot reference
    # tenant B's account.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        admin.execute(
            """INSERT INTO evidence (
                tenant_id, raw_item_id, account_id, source_type,
                occurred_at, quote, quote_span, extraction_version
            )
               VALUES (%s,%s,%s,'ticket',%s,'q','[5,6)','v1')""",
            (a["tenant"], a["raw"], b["account"], NOW),
        )


def test_evidence_is_append_only_for_app_role(app, two_tenants):
    a = two_tenants["A"]
    as_tenant(app, a["tenant"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute(
            "UPDATE evidence SET quote='tampered' WHERE id=%s", (a["evidence"],)
        )
    app.rollback()
    as_tenant(app, a["tenant"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("DELETE FROM evidence WHERE id=%s", (a["evidence"],))
    app.rollback()


def test_same_crm_id_is_isolated_between_tenants(app, two_tenants):
    a, b = two_tenants["A"], two_tenants["B"]
    shared_crm_id = "shared-crm-company-001"

    as_tenant(app, a["tenant"])
    app.execute(
        """
        INSERT INTO accounts (tenant_id, crm_id, name)
        VALUES (%s, %s, %s)
        """,
        (a["tenant"], shared_crm_id, "Tenant A Company"),
    )

    as_tenant(app, b["tenant"])
    app.execute(
        """
        INSERT INTO accounts (tenant_id, crm_id, name)
        VALUES (%s, %s, %s)
        """,
        (b["tenant"], shared_crm_id, "Tenant B Company"),
    )

    as_tenant(app, a["tenant"])
    rows_a = app.execute(
        "SELECT name FROM accounts WHERE crm_id = %s",
        (shared_crm_id,),
    ).fetchall()
    assert rows_a == [("Tenant A Company",)]

    as_tenant(app, b["tenant"])
    rows_b = app.execute(
        "SELECT name FROM accounts WHERE crm_id = %s",
        (shared_crm_id,),
    ).fetchall()
    assert rows_b == [("Tenant B Company",)]
    app.rollback()


def test_tenant_context_does_not_leak_across_pooled_transactions(app, two_tenants):
    a = two_tenants["A"]
    as_tenant(app, a["tenant"])
    app.commit()  # set_config(..., is_local=true) must be gone after commit
    assert app.execute("SELECT count(*) FROM accounts").fetchone()[0] == 0


def test_identity_update_privileges_are_column_scoped(admin):
    expected = {
        "identity_links": {"valid_to"},
        "identity_review_queue": {
            "assigned_to",
            "candidate_entities",
            "decision_id",
            "reason",
            "resolution",
            "resolved_at",
            "status",
            "updated_at",
        },
    }

    for table, allowed in expected.items():
        rows = admin.execute(
            """
            SELECT column_name,
                   has_column_privilege(
                       'app_user', %s, column_name, 'UPDATE'
                   )
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            """,
            (table, table),
        ).fetchall()
        assert rows
        granted = {name for name, can_update in rows if can_update}
        assert granted == allowed


def test_migrations_roll_back_and_reapply():
    alembic("downgrade", "base")
    with psycopg.connect(ADMIN_URL) as c:
        left = c.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' "
            "AND table_name IN ('tenants','evidence','accounts')"
        ).fetchone()[0]
        assert left == 0
    alembic("upgrade", "head")
