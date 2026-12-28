import threading
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from conftest import ADMIN_URL, APP_URL
from memory import Database, tenant_tx
from memory.identity_llm import (
    AdjudicationRequest,
    AdjudicationResult,
)
from memory.identity_resolution import ResolutionPlan
from memory.identity_service import IdentityService, _ResolutionInputs

CLEANUP_TABLES = (
    "identity_review_queue",
    "identity_links",
    "identity_resolution_decisions",
    "evidence",
    "raw_items",
    "person_aliases",
    "persons",
    "account_aliases",
    "accounts",
)


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


def make_tenant(admin: psycopg.Connection[Any]) -> UUID:
    tenant_id = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, %s)",
        (tenant_id, f"identity-extended-{tenant_id}"),
    )
    return tenant_id


def make_evidence(
    admin: psycopg.Connection[Any],
    tenant_id: UUID,
) -> UUID:
    now = datetime.now(UTC)
    raw_id = admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id, content_hash,
            s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, %s, 's3://test/extended', %s)
        RETURNING id
        """,
        (tenant_id, str(uuid4()), str(uuid4()), now),
    ).fetchone()[0]

    return admin.execute(
        """
        INSERT INTO evidence (
            tenant_id, raw_item_id, source_type, occurred_at,
            quote, quote_span, extraction_version
        )
        VALUES (%s, %s, 'ticket', %s, 'Extended identity evidence',
                '[0,26)', 'v1')
        RETURNING id
        """,
        (tenant_id, raw_id, now),
    ).fetchone()[0]


def make_account(
    admin: psycopg.Connection[Any],
    tenant_id: UUID,
    *,
    name: str,
    domain: str | None = None,
    crm_id: str | None = None,
) -> UUID:
    return admin.execute(
        """
        INSERT INTO accounts (tenant_id, name, domain, crm_id)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        """,
        (tenant_id, name, domain, crm_id or f"crm-{uuid4()}"),
    ).fetchone()[0]


def cleanup(admin: psycopg.Connection[Any], tenant_id: UUID) -> None:
    for table in CLEANUP_TABLES:
        admin.execute(
            f"DELETE FROM {table} WHERE tenant_id = %s",
            (tenant_id,),
        )
    admin.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))


def test_resolve_evidence_reuses_one_open_review_case(db, admin):
    tenant_id = make_tenant(admin)
    evidence_id = make_evidence(admin, tenant_id)
    service = IdentityService(db)

    try:
        first = service.resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=f"unknown-{uuid4()}",
        )
        second = service.resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=f"unknown-{uuid4()}",
        )

        assert first["outcome"] == "review"
        assert second["outcome"] == "review"

        open_reviews = admin.execute(
            """
            SELECT count(*)
            FROM identity_review_queue
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND status IN ('pending', 'in_review')
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]
        assert open_reviews == 1
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_sends_fuzzy_account_match_to_review(db, admin):
    tenant_id = make_tenant(admin)
    account_id = make_account(
        admin,
        tenant_id,
        name="Acme Corporation",
        domain="acme.example",
    )
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            name="Acme Corporaton",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "fuzzy"
        assert result["entity_id"] is None
        assert result["link_id"] is None

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()
        assert review is not None
        candidates = review[0]
        assert any(
            str(candidate["entity_id"]) == str(account_id) for candidate in candidates
        )

        active_links = admin.execute(
            """
            SELECT count(*)
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]
        assert active_links == 0

        decision = admin.execute(
            """
            SELECT method, outcome, rationale
            FROM identity_resolution_decisions
            WHERE tenant_id = %s AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()
        assert decision[0] == "fuzzy"
        assert decision[1] == "review"
        assert decision[2]["reason"] == "fuzzy_candidates_require_review"
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_fuzzy_account_respects_tenant_isolation(db, admin):
    tenant_a = make_tenant(admin)
    tenant_b = make_tenant(admin)
    make_account(
        admin,
        tenant_a,
        name="Globex Corporation",
    )
    evidence_b = make_evidence(admin, tenant_b)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_b,
            evidence_id=evidence_b,
            entity_type="account",
            name="Globex Corporaton",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "deterministic"
        assert result["entity_id"] is None

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s AND evidence_id = %s
            """,
            (tenant_b, evidence_b),
        ).fetchone()
        assert review is not None
        assert review[0] == []
    finally:
        cleanup(admin, tenant_a)
        cleanup(admin, tenant_b)


def test_resolve_evidence_unknown_crm_id_never_falls_back_to_fuzzy(db, admin):
    tenant_id = make_tenant(admin)
    make_account(
        admin,
        tenant_id,
        name="Initech Corporation",
        domain="initech.example",
    )
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            crm_id=f"missing-{uuid4()}",
            name="Initech Corporation",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "deterministic"
        assert result["entity_id"] is None

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()
        assert review is not None
        assert review[0] == []
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_links_account_by_domain_only(db, admin):
    tenant_id = make_tenant(admin)
    domain = f"domain-only-{uuid4().hex}.example"
    account_id = make_account(
        admin,
        tenant_id,
        name="Domain Only Company",
        domain=domain,
    )
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            domain=f"  {domain.upper()}  ",
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"
        assert result["entity_id"] == account_id
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_uses_domain_when_email_is_invalid(db, admin):
    tenant_id = make_tenant(admin)
    domain = f"invalid-email-{uuid4().hex}.example"
    account_id = make_account(
        admin,
        tenant_id,
        name="Invalid Email Company",
        domain=domain,
    )
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email="not-an-email",
            domain=f" {domain.upper()} ",
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"
        assert result["entity_id"] == account_id
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_exact_domain_priority_over_fuzzy_account(db, admin):
    tenant_id = make_tenant(admin)
    domain = f"target-{uuid4().hex}.example"
    make_account(
        admin,
        tenant_id,
        name="Acme Corporation",
    )
    exact_id = make_account(
        admin,
        tenant_id,
        name="Zeta Holdings",
        domain=domain,
    )
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Corporation",
        )

        assert result["outcome"] == "linked"
        assert result["method"] == "deterministic"
        assert result["entity_id"] == exact_id
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_co_occurrence_signal_routes_to_review(db, admin):
    tenant_id = make_tenant(admin)
    account_id = make_account(
        admin,
        tenant_id,
        name="Northwind Traders",
        domain="northwind.example",
    )
    admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name, email)
        VALUES (%s, %s, 'Alice Partner', %s)
        """,
        (tenant_id, account_id, f"alice-{uuid4()}@partner.example"),
    )
    person_email = admin.execute(
        "SELECT email FROM persons WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchone()[0]
    evidence_id = make_evidence(admin, tenant_id)

    try:
        result = IdentityService(db).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=person_email,
            name="Northwind Traders",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "deterministic"
        assert result["entity_id"] is None

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s AND evidence_id = %s
            """,
            (tenant_id, evidence_id),
        ).fetchone()
        assert review is not None
        candidates = review[0]
        assert len(candidates) == 1
        assert str(candidates[0]["entity_id"]) == str(account_id)
        assert candidates[0]["signal"] == "co_occurrence_person_account"

        active_links = admin.execute(
            """
            SELECT count(*)
            FROM identity_links
            WHERE tenant_id = %s AND evidence_id = %s AND valid_to IS NULL
            """,
            (tenant_id, evidence_id),
        ).fetchone()[0]
        assert active_links == 0
    finally:
        cleanup(admin, tenant_id)


class FakeAdjudicator:
    def __init__(
        self,
        result: AdjudicationResult | None = None,
        error: Exception | None = None,
        during: Any = None,
    ) -> None:
        self.result = result
        self.error = error
        self.during = during
        self.requests: list[AdjudicationRequest] = []

    def adjudicate(self, request: AdjudicationRequest) -> AdjudicationResult:
        self.requests.append(request)
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise RuntimeError("Fake adjudicator has no result")
        return self.result


def make_ambiguous_accounts(
    admin: psycopg.Connection[Any],
    tenant_id: UUID,
) -> tuple[UUID, UUID, str]:
    domain = f"shared-{uuid4().hex}.example"
    first = make_account(
        admin,
        tenant_id,
        name="Acme Ltd",
        domain=domain,
    )
    second = make_account(
        admin,
        tenant_id,
        name="Acme Group",
        domain=domain,
    )
    make_evidence(admin, tenant_id)
    return first, second, domain


def test_llm_adjudication_selects_candidate_but_never_auto_links(db, admin):
    tenant_id = make_tenant(admin)
    first_id, second_id, domain = make_ambiguous_accounts(admin, tenant_id)
    adjudicator = FakeAdjudicator(
        result=AdjudicationResult(
            decision="select",
            selected_entity_id=str(first_id),
            confidence=1.0,
            reason="Name matches the supplied evidence",
            model="mock-llm",
        )
    )

    try:
        result = IdentityService(
            db,
            adjudicator=adjudicator,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=admin.execute(
                "SELECT id FROM evidence WHERE tenant_id = %s",
                (tenant_id,),
            ).fetchone()[0],
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "llm"
        assert result["entity_id"] is None
        assert result["link_id"] is None
        assert result["recommended_entity_id"] == str(first_id)

        assert len(adjudicator.requests) == 1
        request = adjudicator.requests[0]
        assert request.tenant_id == str(tenant_id)
        assert [candidate.entity_id for candidate in request.candidates] == [
            str(first_id),
            str(second_id),
        ]
        assert request.request_key.startswith("identity-adjudication:")

        active_links = admin.execute(
            """
            SELECT count(*)
            FROM identity_links
            WHERE tenant_id = %s AND valid_to IS NULL
            """,
            (tenant_id,),
        ).fetchone()[0]
        assert active_links == 0

        decision = admin.execute(
            """
            SELECT method, outcome, confidence, model, rationale
            FROM identity_resolution_decisions
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert decision[0] == "llm"
        assert decision[1] == "review"
        assert float(decision[2]) == 1.0
        assert decision[3] == "mock-llm"
        assert decision[4]["adjudication"]["selected_entity_id"] == str(first_id)

        review = admin.execute(
            """
            SELECT reason, candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert "manual confirmation required" in review[0]
        assert any(
            candidate["entity_id"] == str(first_id)
            and candidate.get("llm_selected") is True
            for candidate in review[1]
        )
    finally:
        cleanup(admin, tenant_id)


def test_llm_invalid_selection_falls_back_to_review(db, admin):
    tenant_id = make_tenant(admin)
    _first, _second, domain = make_ambiguous_accounts(admin, tenant_id)
    evidence_id = admin.execute(
        "SELECT id FROM evidence WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchone()[0]
    adjudicator = FakeAdjudicator(
        result=AdjudicationResult(
            decision="select",
            selected_entity_id=str(uuid4()),
            confidence=0.99,
            reason="Invented ID",
        )
    )

    try:
        result = IdentityService(
            db,
            adjudicator=adjudicator,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "llm"
        assert result["recommended_entity_id"] is None

        decision = admin.execute(
            """
            SELECT rationale
            FROM identity_resolution_decisions
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert decision[0]["fallback"] == "AdjudicationInvalidSelection"
    finally:
        cleanup(admin, tenant_id)


def test_llm_abstention_and_gateway_failure_fall_back_to_review(db, admin):
    tenant_id = make_tenant(admin)
    _first, _second, domain = make_ambiguous_accounts(admin, tenant_id)
    evidence_id = admin.execute(
        "SELECT id FROM evidence WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchone()[0]

    try:
        abstain = FakeAdjudicator(
            result=AdjudicationResult(
                decision="abstain",
                selected_entity_id=None,
                confidence=0.1,
                reason="Too ambiguous",
            )
        )
        result = IdentityService(
            db,
            adjudicator=abstain,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "llm"
        assert result["recommended_entity_id"] is None

        review = admin.execute(
            """
            SELECT reason
            FROM identity_review_queue
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert "abstained" in review[0]

        timeout = FakeAdjudicator(error=TimeoutError("gateway timeout"))
        result = IdentityService(
            db,
            adjudicator=timeout,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "llm"
        assert result["recommended_entity_id"] is None

        latest = admin.execute(
            """
            SELECT rationale
            FROM identity_resolution_decisions
            WHERE tenant_id = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (tenant_id,),
        ).fetchone()
        assert latest[0]["adjudication"]["decision"] == "error"
        assert latest[0]["adjudication"]["error_type"] == "TimeoutError"
    finally:
        cleanup(admin, tenant_id)


def test_llm_revalidates_candidates_before_persisting(db, admin):
    tenant_id = make_tenant(admin)
    first_id, _second_id, domain = make_ambiguous_accounts(admin, tenant_id)
    evidence_id = admin.execute(
        "SELECT id FROM evidence WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchone()[0]

    def add_candidate() -> None:
        make_account(
            admin,
            tenant_id,
            name="Acme Holdings",
            domain=domain,
        )

    adjudicator = FakeAdjudicator(
        result=AdjudicationResult(
            decision="select",
            selected_entity_id=str(first_id),
            confidence=0.95,
            reason="Name match",
        ),
        during=add_candidate,
    )

    try:
        result = IdentityService(
            db,
            adjudicator=adjudicator,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert result["outcome"] == "review"
        assert result["method"] == "llm"
        assert result["recommended_entity_id"] is None

        decision = admin.execute(
            """
            SELECT rationale
            FROM identity_resolution_decisions
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert decision[0]["fallback"] == "candidates_changed"

        review = admin.execute(
            """
            SELECT candidate_entities
            FROM identity_review_queue
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()
        assert len(review[0]) == 3
    finally:
        cleanup(admin, tenant_id)


def test_resolve_evidence_waits_for_person_lock_before_linking(db, admin):
    tenant_id = make_tenant(admin)
    account_id = make_account(
        admin,
        tenant_id,
        name="Locked Person Account",
    )
    email = f"locked-{uuid4()}@example.com"
    person_id = admin.execute(
        """
        INSERT INTO persons (tenant_id, account_id, name, email)
        VALUES (%s, %s, 'Locked Person', %s)
        RETURNING id
        """,
        (tenant_id, account_id, email),
    ).fetchone()[0]
    evidence_id = make_evidence(admin, tenant_id)
    inputs = _ResolutionInputs(
        tenant_id=tenant_id,
        evidence_id=evidence_id,
        entity_type="person",
        crm_id=None,
        email=email,
        alias_type=None,
        alias_value=None,
        name="Locked Person",
        domain=None,
    )
    plan = ResolutionPlan(
        entity_type="person",
        outcome="linked",
        method="deterministic",
        entity_id=str(person_id),
        confidence=1.0,
        signal="exact_email",
        resolution_reason="exact_email",
        review_reason="",
        rationale={"signal": "exact_email"},
    )
    service = IdentityService(db)
    outcome: dict[str, Any] = {}
    blocker = psycopg.connect(ADMIN_URL)
    thread: threading.Thread | None = None

    try:
        blocker.execute(
            "SELECT id FROM persons WHERE id = %s FOR UPDATE",
            (person_id,),
        )

        def link_person() -> None:
            try:
                with tenant_tx(db, tenant_id) as conn:
                    outcome["pid"] = conn.info.backend_pid
                    outcome["value"] = service._persist_linked(
                        conn,
                        inputs,
                        plan,
                    )
            except Exception as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=link_person)
        thread.start()

        deadline = time.monotonic() + 5.0
        while "pid" not in outcome and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "pid" in outcome

        waiting = 0
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            waiting = blocker.execute(
                """
                SELECT count(*)
                FROM pg_locks
                WHERE pid = %s AND NOT granted
                """,
                (outcome["pid"],),
            ).fetchone()[0]
            if waiting:
                break
            time.sleep(0.01)
        assert waiting >= 1

        blocker.execute(
            "UPDATE persons SET archived_at = now() WHERE id = %s",
            (person_id,),
        )
        blocker.commit()
        thread.join(5.0)
        assert not thread.is_alive()

        error = outcome.get("error")
        assert isinstance(error, ValueError)
        assert "archived" in str(error)

        decision_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_resolution_decisions
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()[0]
        link_count = admin.execute(
            """
            SELECT count(*)
            FROM identity_links
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        ).fetchone()[0]
        assert decision_count == 0
        assert link_count == 0
    finally:
        blocker.close()
        if thread is not None:
            thread.join(5.0)
        cleanup(admin, tenant_id)


def test_llm_request_does_not_hold_database_transaction(admin):
    tenant_id = make_tenant(admin)
    _first, _second, domain = make_ambiguous_accounts(admin, tenant_id)
    evidence_id = admin.execute(
        "SELECT id FROM evidence WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchone()[0]

    narrow_db = Database(APP_URL, min_size=1, max_size=1, timeout=1.0)
    nested_query_completed = False

    def query_during_adjudication() -> None:
        nonlocal nested_query_completed
        with tenant_tx(narrow_db, tenant_id) as conn:
            value = conn.execute("SELECT 1 AS value").fetchone()
            assert value is not None
        nested_query_completed = True

    adjudicator = FakeAdjudicator(
        result=AdjudicationResult(
            decision="abstain",
            selected_entity_id=None,
            confidence=0.1,
            reason="Ambiguous",
        ),
        during=query_during_adjudication,
    )

    try:
        result = IdentityService(
            narrow_db,
            adjudicator=adjudicator,
        ).resolve_evidence(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type="account",
            email=f"alice@{domain}",
            name="Acme Ltd",
        )

        assert nested_query_completed is True
        assert result["outcome"] == "review"
        assert result["method"] == "llm"
    finally:
        narrow_db.close()
        cleanup(admin, tenant_id)
