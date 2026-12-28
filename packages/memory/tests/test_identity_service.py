from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from conftest import APP_URL
from memory import Database, tenant_tx
from memory.identity_service import IdentityService
from memory.repos import (
    AccountRepo,
    IdentityDecisionRepo,
    IdentityLinkRepo,
    IdentityReviewRepo,
    PersonRepo,
)


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


def test_merge_accounts_preserves_history_and_retargets_identity(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-merge-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Acme Ltd', %s)
        RETURNING id
        """,
        (tenant_id, f"source-{uuid4()}"),
    ).fetchone()[0]

    target_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Acme Corporation', %s)
        RETURNING id
        """,
        (tenant_id, f"target-{uuid4()}"),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, 'merge-hash', 's3://test/merge', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, account_id, source_type,
            occurred_at, quote, quote_span, extraction_version
        )
        VALUES (%s, %s, %s, 'ticket', %s, 'Acme evidence',
                '[0,13)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, source_id, now),
    ).fetchone()[0]

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name)
        VALUES (%s, %s, 'Alice')
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    alias_id = admin.execute(
        """
        INSERT INTO account_aliases (
            tenant_id, account_id, alias_type, alias_value,
            confidence, source, version
        )
        VALUES (%s, %s, 'name', 'Acme Limited', 1.0, 'test', 1)
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    try:
        with tenant_tx(db, tenant_id) as conn:
            decisions = IdentityDecisionRepo(conn, tenant_id)
            links = IdentityLinkRepo(conn, tenant_id)

            decision = decisions.record_decision(
                evidence_id=evidence_id,
                entity_type="account",
                method="deterministic",
                outcome="linked",
                confidence=0.95,
                rationale={"reason": "initial test link"},
                resolver_version="test-v1",
            )

            original_link = links.create_link(
                evidence_id=evidence_id,
                decision_id=decision["id"],
                confidence=0.95,
                account_id=source_id,
            )

        service = IdentityService(db)
        event = service.merge_accounts(
            tenant_id=tenant_id,
            source_account_id=source_id,
            target_account_id=target_id,
            reason="Confirmed duplicate accounts",
        )

        assert event["operation"] == "merge"
        assert event["source_account_id"] == source_id
        assert event["target_account_id"] == target_id

        source = admin.execute(
            "SELECT archived_at FROM accounts WHERE id = %s",
            (source_id,),
        ).fetchone()
        assert source[0] is not None

        person = admin.execute(
            "SELECT account_id FROM persons WHERE id = %s",
            (person_id,),
        ).fetchone()
        assert person[0] == target_id

        old_alias = admin.execute(
            "SELECT valid_to FROM account_aliases WHERE id = %s",
            (alias_id,),
        ).fetchone()
        assert old_alias[0] is not None

        new_alias = admin.execute(
            """
            SELECT id FROM account_aliases
            WHERE tenant_id = %s
              AND account_id = %s
              AND alias_type = 'name'
              AND alias_value = 'Acme Limited'
              AND valid_to IS NULL
            """,
            (tenant_id, target_id),
        ).fetchone()
        assert new_alias is not None

        old_link = admin.execute(
            "SELECT valid_to FROM identity_links WHERE id = %s",
            (original_link["id"],),
        ).fetchone()
        assert old_link[0] is not None

        current_link = admin.execute(
            """
            SELECT account_id, version
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()

        assert current_link[0] == target_id
        assert current_link[1] == 2

        historical_evidence = admin.execute(
            "SELECT account_id FROM evidence WHERE id = %s",
            (evidence_id,),
        ).fetchone()
        assert historical_evidence[0] == source_id

        split_event = IdentityService(db).split_account(
            tenant_id=tenant_id,
            source_account_id=target_id,
            name="Split Account",
            evidence_ids=(evidence_id,),
            reason="Move merged evidence to a new account",
        )
        split_account_id = split_event["target_account_id"]
        split_link = admin.execute(
            """
            SELECT account_id, version
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()
        assert split_link[0] == split_account_id
        assert split_link[1] == 3

    finally:
        for table in (
            "identity_merge_events",
            "identity_links",
            "identity_resolution_decisions",
            "account_aliases",
            "persons",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_merge_accounts_rolls_back_on_audit_failure(db, admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'merge-rollback-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Source Account', %s)
        RETURNING id
        """,
        (tenant_id, f"source-{uuid4()}"),
    ).fetchone()[0]

    target_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Target Account', %s)
        RETURNING id
        """,
        (tenant_id, f"target-{uuid4()}"),
    ).fetchone()[0]

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name)
        VALUES (%s, %s, 'Alice')
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    try:
        service = IdentityService(db)

        # A nonexistent user violates the audit event's foreign key.
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            service.merge_accounts(
                tenant_id=tenant_id,
                source_account_id=source_id,
                target_account_id=target_id,
                reason="Test transactional rollback",
                performed_by=uuid4(),
            )

        source = admin.execute(
            "SELECT archived_at FROM accounts WHERE id = %s",
            (source_id,),
        ).fetchone()
        assert source[0] is None

        person = admin.execute(
            "SELECT account_id FROM persons WHERE id = %s",
            (person_id,),
        ).fetchone()
        assert person[0] == source_id

        event_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_merge_events
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()[0]
        assert event_count == 0

    finally:
        admin.execute(
            "DELETE FROM persons WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM identity_merge_events WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_merge_accounts_does_not_duplicate_existing_target_alias(db, admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'merge-alias-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Source Account', %s)
        RETURNING id
        """,
        (tenant_id, f"source-{uuid4()}"),
    ).fetchone()[0]

    target_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Target Account', %s)
        RETURNING id
        """,
        (tenant_id, f"target-{uuid4()}"),
    ).fetchone()[0]

    alias_value = "Acme Limited"

    admin.execute(
        """
        INSERT INTO account_aliases (
            tenant_id, account_id, alias_type, alias_value,
            confidence, source, version
        )
        VALUES
            (%s, %s, 'name', %s, 0.9, 'source', 1),
            (%s, %s, 'name', %s, 1.0, 'target', 1)
        """,
        (
            tenant_id,
            source_id,
            alias_value,
            tenant_id,
            target_id,
            alias_value,
        ),
    )

    try:
        IdentityService(db).merge_accounts(
            tenant_id=tenant_id,
            source_account_id=source_id,
            target_account_id=target_id,
            reason="Duplicate alias test",
        )

        target_alias_count = admin.execute(
            """
            SELECT count(*)
            FROM account_aliases
            WHERE tenant_id = %s
              AND account_id = %s
              AND alias_type = 'name'
              AND alias_value = %s
              AND valid_to IS NULL
            """,
            (tenant_id, target_id, alias_value),
        ).fetchone()[0]

        assert target_alias_count == 1

        source_alias = admin.execute(
            """
            SELECT valid_to
            FROM account_aliases
            WHERE tenant_id = %s
              AND account_id = %s
              AND alias_value = %s
            """,
            (tenant_id, source_id, alias_value),
        ).fetchone()

        assert source_alias[0] is not None

    finally:
        admin.execute(
            "DELETE FROM account_aliases WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM identity_merge_events WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_merge_accounts_rejects_duplicate_crm_id_at_database_level(db, admin):
    tenant_id = uuid4()
    crm_id = f"shared-{uuid4()}"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'merge-crm-test')",
        (tenant_id,),
    )

    try:
        admin.execute(
            """
            INSERT INTO accounts (tenant_id, name, crm_id)
            VALUES (%s, 'Source Account', %s)
            """,
            (tenant_id, crm_id),
        )

        with pytest.raises(psycopg.errors.UniqueViolation):
            with admin.transaction():
                admin.execute(
                    """
                    INSERT INTO accounts (tenant_id, name, crm_id)
                    VALUES (%s, 'Target Account', %s)
                    """,
                    (tenant_id, crm_id),
                )

        account_count = admin.execute(
            """
            SELECT count(*)
            FROM accounts
            WHERE tenant_id = %s AND crm_id = %s
            """,
            (tenant_id, crm_id),
        ).fetchone()[0]

        assert account_count == 1

    finally:
        admin.execute(
            "DELETE FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_merge_accounts_preserves_archived_people(db, admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'merge-archived-person-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Source Account', %s)
        RETURNING id
        """,
        (tenant_id, f"source-{uuid4()}"),
    ).fetchone()[0]

    target_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Target Account', %s)
        RETURNING id
        """,
        (tenant_id, f"target-{uuid4()}"),
    ).fetchone()[0]

    person_id = admin.execute(
        """
        INSERT INTO persons (
            tenant_id, account_id, name, archived_at
        )
        VALUES (%s, %s, 'Archived Alice', now())
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    try:
        IdentityService(db).merge_accounts(
            tenant_id=tenant_id,
            source_account_id=source_id,
            target_account_id=target_id,
            reason="Preserve archived person history",
        )

        person = admin.execute(
            """
            SELECT account_id, archived_at
            FROM persons
            WHERE id = %s
            """,
            (person_id,),
        ).fetchone()

        assert person[0] == source_id
        assert person[1] is not None

    finally:
        admin.execute(
            "DELETE FROM identity_merge_events WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM persons WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_links_account_by_crm_id(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    crm_id = f"hubspot-{uuid4()}"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-resolve-test')",
        (tenant_id,),
    )

    account_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id)
        VALUES (%s, 'Acme Ltd', %s)
        RETURNING id
        """,
        (tenant_id, crm_id),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/identity', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Acme account issue',
                '[0,18)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=crm_id,
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"
        assert result["entity_id"] == account_id

        with tenant_tx(db, tenant_id) as conn:
            link = IdentityLinkRepo(conn, tenant_id).get_current_by_evidence(
                evidence_id
            )

        assert link is not None
        assert link["account_id"] == account_id
        assert link["person_id"] is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_sends_unknown_crm_id_to_review(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    crm_id = f"unknown-{uuid4()}"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-review-test')",
        (tenant_id,),
    )

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/review', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Unknown account issue',
                '[0,21)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=crm_id,
        )

        assert result["outcome"] == "review"
        assert result["method"] == "deterministic"

        review_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_review_queue
            WHERE tenant_id = %s
              AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]

        assert review_count == 1

        link_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]

        assert link_count == 0

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_links_person_by_email(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    email = f"alice-{uuid4()}@example.com"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'person-email-test')",
        (tenant_id,),
    )

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, name, email)
        VALUES (%s, 'Alice', %s)
        RETURNING id
        """,
        (tenant_id, email),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/person', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Alice needs support',
                '[0,18)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="person",
            email=email.upper(),
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"

        linked_person_id = admin.execute(
            """
            SELECT person_id
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]

        assert linked_person_id == person_id

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "person_aliases",
            "persons",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_links_account_by_corporate_email_domain(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    domain = f"acme-{uuid4().hex}.com"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-domain-test')",
        (tenant_id,),
    )

    account_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id, domain)
        VALUES (%s, 'Acme Ltd', %s, %s)
        RETURNING id
        """,
        (tenant_id, f"crm-{uuid4()}", domain),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/domain', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Acme account issue',
                '[0,18)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"
        assert result["entity_id"] == account_id

        with tenant_tx(db, tenant_id) as conn:
            link = IdentityLinkRepo(conn, tenant_id).get_current_by_evidence(
                evidence_id
            )

        assert link is not None
        assert link["account_id"] == account_id
        assert link["person_id"] is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_sends_fuzzy_person_match_to_review(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'person-fuzzy-test')",
        (tenant_id,),
    )

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, name, email)
        VALUES (%s, 'Alice Johnson', %s)
        RETURNING id
        """,
        (tenant_id, f"alice-{uuid4()}@example.com"),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/person-fuzzy', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Alicia Johnson needs support',
                '[0,29)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="person",
            name="Alicia Johnson",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "fuzzy"
        assert result["entity_id"] is None
        assert result["link_id"] is None

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s
              AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()

        assert review is not None

        candidates = review[0]
        assert any(
            str(candidate["entity_id"]) == str(person_id) for candidate in candidates
        )

        active_links = admin.execute(
            """
            SELECT COUNT(*)
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]

        assert active_links == 0

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "person_aliases",
            "persons",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_sends_public_email_domain_to_review(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-public-domain-test')",
        (tenant_id,),
    )

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/public-domain', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Account issue', '[0,12)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email="alice@gmail.com",
        )

        assert result["outcome"] == "review"
        assert result["entity_id"] is None
        assert result["link_id"] is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_sends_unknown_corporate_domain_to_review(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-unknown-domain-test')",
        (tenant_id,),
    )

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/unknown-domain', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Account issue', '[0,12)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@unknown-{uuid4().hex}.com",
        )

        assert result["outcome"] == "review"
        assert result["entity_id"] is None
        assert result["link_id"] is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_sends_ambiguous_corporate_domain_to_review(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    domain = f"shared-{uuid4().hex}.com"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-ambiguous-domain-test')",
        (tenant_id,),
    )

    account_ids = []
    for name in ("Acme Ltd", "Acme Group"):
        account_id = admin.execute(
            """
            INSERT INTO accounts (tenant_id, name, crm_id, domain)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (tenant_id, name, f"crm-{uuid4()}", domain),
        ).fetchone()[0]
        account_ids.append(account_id)

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/ambiguous-domain', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Account issue', '[0,12)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
        )

        assert result["outcome"] == "review"
        assert result["entity_id"] is None
        assert result["link_id"] is None

        with tenant_tx(db, tenant_id) as conn:
            reviews = IdentityReviewRepo(conn, tenant_id).get_pending()
            review = next(
                (item for item in reviews if item["evidence_id"] == evidence_id),
                None,
            )

        assert review is not None
        assert len(review["candidate_entities"]) == 2
        assert {item["entity_id"] for item in review["candidate_entities"]} == {
            str(account_id) for account_id in account_ids
        }

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_prioritizes_crm_id_over_email_domain(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)
    domain = f"priority-{uuid4().hex}.com"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-crm-priority-test')",
        (tenant_id,),
    )

    admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, crm_id, domain)
        VALUES (%s, 'Acme Ltd', %s, %s)
        RETURNING id
        """,
        (tenant_id, f"crm-{uuid4()}", domain),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/crm-priority', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Account issue', '[0,12)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=f"unknown-{uuid4()}",
            email=f"alice@{domain}",
        )

        assert result["outcome"] == "review"
        assert result["entity_id"] is None
        assert result["link_id"] is None

        with tenant_tx(db, tenant_id) as conn:
            link = IdentityLinkRepo(conn, tenant_id).get_current_by_evidence(
                evidence_id
            )

        assert link is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_resolve_evidence_rejects_low_confidence_person_alias(db, admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'person-alias-test')",
        (tenant_id,),
    )

    now = datetime.now(UTC)

    try:
        with tenant_tx(db, tenant_id) as conn:
            account = AccountRepo(conn, tenant_id).upsert_by_crm_id(
                "person-alias-account",
                "Acme",
            )
            person = PersonRepo(conn, tenant_id).create(
                account["id"],
                "Jane Doe",
                "jane@example.com",
            )
            PersonRepo(conn, tenant_id).add_alias(
                person["id"],
                "previous_name",
                "Jane Smith",
                0.60,
                "test",
            )

        raw_item_id = admin.execute(
            """
            INSERT INTO raw_items (
                tenant_id, source_type, source_id, content_hash,
                s3_uri, occurred_at
            )
            VALUES (%s, 'ticket', %s, %s, 's3://test/person-alias', %s)
            RETURNING id
            """,
            (tenant_id, str(uuid4()), str(uuid4()), now),
        ).fetchone()[0]

        evidence_id = admin.execute(
            """
            INSERT INTO evidence (
                tenant_id, raw_item_id, source_type, occurred_at,
                quote, quote_span, extraction_version
            )
            VALUES (%s, %s, 'ticket', %s, 'Jane Smith needs support',
                    '[0,22)', 'v1')
            RETURNING id
            """,
            (tenant_id, raw_item_id, now),
        ).fetchone()[0]

        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="person",
            alias_type="previous_name",
            alias_value="Jane Smith",
        )

        assert result["outcome"] == "review"
        assert result["entity_id"] is None

    finally:
        for table in (
            "identity_review_queue",
            "identity_links",
            "identity_resolution_decisions",
            "evidence",
            "raw_items",
            "person_aliases",
            "persons",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_split_account_moves_selected_records_and_preserves_history(db, admin):
    tenant_id = uuid4()
    now = datetime.now(UTC)

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'identity-split-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name)
        VALUES (%s, 'Original Account')
        RETURNING id
        """,
        (tenant_id,),
    ).fetchone()[0]

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name)
        VALUES (%s, %s, 'Alice')
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    deal_id = admin.execute(
        """
        INSERT INTO deals (tenant_id, crm_id, account_id, name)
        VALUES (%s, %s, %s, 'Selected Deal')
        RETURNING id
        """,
        (tenant_id, f"split-deal-{uuid4()}", source_id),
    ).fetchone()[0]

    alias_id = admin.execute(
        """
        INSERT INTO account_aliases (
            tenant_id, account_id, alias_type, alias_value,
            confidence, source, version
        )
        VALUES (%s, %s, 'name', 'New Account Alias', 1.0, 'test', 1)
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/split', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    evidence_id = admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, account_id, source_type,
            occurred_at, quote, quote_span, extraction_version
        )
        VALUES (%s, %s, %s, 'ticket', %s, 'Split evidence',
                '[0,14)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, source_id, now),
    ).fetchone()[0]

    try:
        with tenant_tx(db, tenant_id) as conn:
            decisions = IdentityDecisionRepo(conn, tenant_id)
            links = IdentityLinkRepo(conn, tenant_id)

            decision = decisions.record_decision(
                evidence_id=evidence_id,
                entity_type="account",
                method="deterministic",
                outcome="linked",
                confidence=0.95,
                rationale={"reason": "initial split test link"},
                resolver_version="test-v1",
            )

            original_link = links.create_link(
                evidence_id=evidence_id,
                decision_id=decision["id"],
                confidence=0.95,
                account_id=source_id,
            )

        service = IdentityService(db)
        event = service.split_account(
            tenant_id=tenant_id,
            source_account_id=source_id,
            name="New Account",
            domain="NEW-ACCOUNT.COM",
            person_ids=(person_id,),
            deal_ids=(deal_id,),
            alias_ids=(alias_id,),
            evidence_ids=(evidence_id,),
            reason="Records belong to a separate business",
        )

        new_account_id = event["target_account_id"]

        assert event["operation"] == "split"
        assert event["source_account_id"] == source_id
        assert new_account_id != source_id

        new_account = admin.execute(
            "SELECT name, domain FROM accounts WHERE id = %s",
            (new_account_id,),
        ).fetchone()
        assert new_account == ("New Account", "new-account.com")

        source = admin.execute(
            "SELECT archived_at FROM accounts WHERE id = %s",
            (source_id,),
        ).fetchone()
        assert source[0] is None

        person = admin.execute(
            "SELECT account_id FROM persons WHERE id = %s",
            (person_id,),
        ).fetchone()
        assert person[0] == new_account_id

        deal = admin.execute(
            "SELECT account_id FROM deals WHERE id = %s",
            (deal_id,),
        ).fetchone()
        assert deal[0] == new_account_id

        old_alias = admin.execute(
            "SELECT valid_to FROM account_aliases WHERE id = %s",
            (alias_id,),
        ).fetchone()
        assert old_alias[0] is not None

        new_alias = admin.execute(
            """
            SELECT version
            FROM account_aliases
            WHERE tenant_id = %s
              AND account_id = %s
              AND alias_value = 'New Account Alias'
              AND valid_to IS NULL
            """,
            (tenant_id, new_account_id),
        ).fetchone()
        assert new_alias[0] == 1

        old_link = admin.execute(
            "SELECT valid_to FROM identity_links WHERE id = %s",
            (original_link["id"],),
        ).fetchone()
        assert old_link[0] is not None

        current_link = admin.execute(
            """
            SELECT account_id, version
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()

        assert current_link[0] == new_account_id
        assert current_link[1] == 2

        historical_evidence = admin.execute(
            "SELECT account_id FROM evidence WHERE id = %s",
            (evidence_id,),
        ).fetchone()
        assert historical_evidence[0] == source_id

    finally:
        for table in (
            "identity_merge_events",
            "identity_links",
            "identity_resolution_decisions",
            "account_aliases",
            "deals",
            "persons",
            "evidence",
            "raw_items",
            "accounts",
        ):
            admin.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s",
                (tenant_id,),
            )

        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_split_account_rolls_back_on_audit_failure(db, admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'split-rollback-test')",
        (tenant_id,),
    )

    source_id = admin.execute(
        """
        INSERT INTO accounts (tenant_id, name)
        VALUES (%s, 'Source Account')
        RETURNING id
        """,
        (tenant_id,),
    ).fetchone()[0]

    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name)
        VALUES (%s, %s, 'Alice')
        RETURNING id
        """,
        (tenant_id, source_id),
    ).fetchone()[0]

    try:
        service = IdentityService(db)

        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            service.split_account(
                tenant_id=tenant_id,
                source_account_id=source_id,
                name="New Account",
                person_ids=(person_id,),
                reason="Test transactional rollback",
                performed_by=uuid4(),
            )

        source = admin.execute(
            "SELECT archived_at FROM accounts WHERE id = %s",
            (source_id,),
        ).fetchone()
        assert source[0] is None

        person = admin.execute(
            "SELECT account_id FROM persons WHERE id = %s",
            (person_id,),
        ).fetchone()
        assert person[0] == source_id

        account_count = admin.execute(
            "SELECT count(*) FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchone()[0]
        assert account_count == 1

        event_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_merge_events
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()[0]
        assert event_count == 0

    finally:
        admin.execute(
            "DELETE FROM persons WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM identity_merge_events WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM accounts WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )
