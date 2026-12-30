from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from conftest import APP_URL
from memory import Database, tenant_tx
from memory.understanding import (
    AccountingSettings,
    SupportChecker,
    UnderstandingPipeline,
)
from memory.understanding.cleaning import build_ticket_segments
from memory.understanding.extractors import ExtractionOutcome, OfflineRuleExtractor
from memory.understanding.failures import detect_claim_failures
from memory.understanding.models import ExtractedClaim
from memory.understanding.normalisation import (
    NORMALISATION_POLICY_VERSION,
    find_exact_normalised,
    normalise_text,
)
from memory.understanding.pipeline import _find_stored_quote
from memory.understanding.relevance import rule_relevance
from memory.understanding.support import deterministic_signal

NOW = datetime.now(UTC)


class FakeStore:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self.payloads = payloads

    def get(self, payload_ref: str, **kwargs: object) -> bytes:
        del kwargs
        return self.payloads[payload_ref]


@pytest.fixture
def understanding_setup(admin):
    tenant_id = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'understanding-test')",
        (tenant_id,),
    )
    account_id = admin.execute(
        "INSERT INTO accounts (tenant_id, name, crm_id) "
        "VALUES (%s, 'Acme Corp', 'zendesk-org-1') RETURNING id",
        (tenant_id,),
    ).fetchone()[0]
    person_id = admin.execute(
        "INSERT INTO persons (tenant_id, name, email) "
        "VALUES (%s, 'Jane Doe', 'jane@acme.com') RETURNING id",
        (tenant_id,),
    ).fetchone()[0]

    def create_raw(payload: dict[str, object], source_id: str) -> tuple[object, str]:
        content = json.dumps(payload).encode()
        content_hash = hashlib.sha256(content).hexdigest()
        ref = f"s3://test/{source_id}"
        raw_id = admin.execute(
            """
            INSERT INTO raw_items (
                tenant_id, source_type, source_id, content_hash, s3_uri, occurred_at
            )
            VALUES (%s, 'ticket', %s, %s, %s, %s)
            RETURNING id
            """,
            (tenant_id, source_id, content_hash, ref, NOW),
        ).fetchone()[0]
        return raw_id, ref

    raw_id, ref = create_raw(
        {
            "id": "zd-1",
            "source": "zendesk",
            "channel": "email",
            "account_external_id": "zendesk-org-1",
            "requester_email": "jane@acme.com",
            "requester_name": "Jane Doe",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m1",
                    "body": (
                        "Customer cannot export report 1 to CSV. "
                        "Email jane@acme.com for help.\n--\nJane Doe"
                    ),
                    "author": {"type": "customer", "name": "Jane Doe"},
                    "created_at": NOW.isoformat(),
                }
            ],
        },
        "zd-1",
    )
    noise_id, noise_ref = create_raw(
        {
            "id": "zd-2",
            "source": "zendesk",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m2",
                    "body": "Out of office: I will reply when I return.",
                    "author": {"type": "customer"},
                    "created_at": NOW.isoformat(),
                }
            ],
        },
        "zd-2",
    )
    partial_id, partial_ref = create_raw(
        {
            "id": "zd-3",
            "source": "zendesk",
            "subject": "Support ticket",
            "account_external_id": "zendesk-org-1",
            "requester_email": "jane@acme.com",
            "messages": [
                {
                    "id": "m3",
                    "body": (
                        "Customer cannot export report 1 to CSV; "
                        "it also deletes archived customer data."
                    ),
                    "author": {"type": "customer"},
                    "created_at": NOW.isoformat(),
                }
            ],
        },
        "zd-3",
    )
    store = FakeStore(
        {ref: json.dumps({}).encode(), noise_ref: b"{}", partial_ref: b"{}"}
    )
    # Fill actual payload bytes for each ref.
    db = Database(APP_URL)
    pipeline = UnderstandingPipeline(
        db,
        store,
        extractor=OfflineRuleExtractor(),
        support_checker=SupportChecker(offline_fallback=True),
    )
    # store payload JSON bytes directly keyed by ref via re-fetch from admin
    for raw in (raw_id, noise_id, partial_id):
        row = admin.execute(
            "SELECT s3_uri FROM raw_items WHERE id = %s", (raw,)
        ).fetchone()
        content = None
        # raw payload was created inside create_raw; reconstruct from known list
        del row, content
    # Simpler: fetch payloads recorded during creation.
    payloads = {
        ref: store.payloads[ref],
    }
    del payloads
    try:
        yield {
            "db": db,
            "admin": admin,
            "tenant_id": tenant_id,
            "account_id": account_id,
            "person_id": person_id,
            "raw_id": raw_id,
            "noise_id": noise_id,
            "partial_id": partial_id,
            "pipeline": pipeline,
            "store": store,
            "refs": {"main": ref, "noise": noise_ref, "partial": partial_ref},
        }
    finally:
        db.close()
        admin.execute("SELECT set_config('app.deletion_mode', 'on', false)")
        for table in (
            "understanding_failure_events",
            "review_tasks",
            "ticket_segments",
            "ticket_relevance_results",
            "understanding_metric_events",
            "tenant_understanding_settings",
            "claims",
            "raw_items",
            "persons",
            "accounts",
        ):
            admin.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant_id,))
        admin.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))


def test_normalisation_matches_curves_and_whitespace_exactly() -> None:
    text = "Customer cannot export report 1 to CSV."
    match = find_exact_normalised(
        "  customer   cannot export report 1 to CSV. ",
        text,
        NORMALISATION_POLICY_VERSION,
    )
    assert match is not None
    assert text[match.char_start : match.char_end] == text
    assert (
        find_exact_normalised(
            "Customer cannot export report 2 to CSV.",
            text,
            NORMALISATION_POLICY_VERSION,
        )
        is None
    )


def test_normalisation_keeps_spaces_combining_and_expansion_bounds() -> None:
    assert normalise_text("a b") == "a b"
    assert find_exact_normalised("nowhere", "now here") is None
    assert find_exact_normalised("\u00e9", "e\u0301") is not None
    assert find_exact_normalised(".", "\u2026") is None
    ellipsis = find_exact_normalised("...", "\u2026")
    assert ellipsis is not None
    assert (ellipsis.char_start, ellipsis.char_end) == (0, 1)


def test_normalisation_composes_hangul_jamo() -> None:
    match = find_exact_normalised(
        "\uac00", "\u1100\u1161", NORMALISATION_POLICY_VERSION
    )
    assert match is not None
    assert (match.char_start, match.char_end) == (0, 2)


def test_cleaning_offsets_at_retained_boundaries_and_quoted_pii() -> None:
    disabled = AccountingSettings(tenant_id=uuid4(), redaction_enabled=False)
    _, segments = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "boundary",
            "messages": [
                {
                    "id": "m1",
                    "body": "A\n> x\nB",
                    "author": {"type": "customer"},
                }
            ],
        },
        settings=disabled,
    )
    segment = segments[0]
    assert segment.redacted_text == "A\nB"
    assert segment.map_to_raw(2, 3) == (6, 7)
    _, quoted = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "quoted-pii",
            "messages": [
                {
                    "id": "m1",
                    "body": "> x\nx@y.com",
                    "author": {"type": "customer"},
                }
            ],
        },
        settings=AccountingSettings(tenant_id=uuid4()),
    )
    assert quoted[0].map_to_raw(0, len(quoted[0].redacted_text)) == (4, 11)


def test_relevance_mixed_rules_are_uncertain() -> None:
    mixed = rule_relevance(None, "Feature request: please add an unsubscribe button")
    assert mixed is None
    noise = rule_relevance(None, "Out of office: I will reply when I return.")
    assert noise is not None and noise.decision == "noise"


def test_support_unicode_impact_and_staff_attribution() -> None:
    unicode_claim = ExtractedClaim(
        claim_type="pain",
        statement="\u5bfc\u51fa\u529f\u80fd is broken.",
        asserted_by="customer",
        polarity="affirmed",
        modality="happened",
        spans=(),
    )
    unicode_signal = deterministic_signal(
        unicode_claim, "\u5bfc\u5165\u529f\u80fd is broken."
    )
    assert unicode_signal.decision == "needs_judge"
    impact_claim = ExtractedClaim(
        claim_type="impact",
        statement="The dashboard takes 10 seconds to load.",
        asserted_by="customer",
        polarity="affirmed",
        modality="happened",
        spans=(),
        impact_value=99.0,
        impact_unit="seconds",
    )
    assert (
        "impact_signal"
        in deterministic_signal(
            impact_claim, "The dashboard takes 10 seconds to load."
        ).signals
    )
    staff_claim = ExtractedClaim(
        claim_type="pain",
        statement="The customer says exports fail.",
        asserted_by="our_staff_about_customer",
        polarity="affirmed",
        modality="happened",
        spans=(),
    )
    findings = detect_claim_failures(
        claim=staff_claim,
        quote="The customer told me exports fail.",
        author_role="agent",
    )
    assert all(finding.code != "ERR-06" for finding in findings)


def test_gateway_placeholder_quote_maps_back_to_stored_pii() -> None:
    settings = AccountingSettings(
        tenant_id=uuid4(),
        redaction_categories=("email",),
    )
    _, segments = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "gateway-map",
            "messages": [
                {
                    "id": "m1",
                    "body": "Call 555-123-4567 now.",
                    "author": {"type": "customer"},
                }
            ],
        },
        settings=settings,
    )
    segment = segments[0]
    assert segment.redacted_text == "Call 555-123-4567 now."
    matched = _find_stored_quote("[REDACTED_PHONE]", segment, {})
    assert matched is not None
    match, exact_quote = matched
    assert exact_quote == "555-123-4567"
    assert segment.redacted_text[match.char_start : match.char_end] == exact_quote


def test_cleaning_bottom_post_and_offset_after_redaction() -> None:
    settings = AccountingSettings(tenant_id=uuid4())
    _, segments = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "bottom-post",
            "messages": [
                {
                    "id": "m1",
                    "body": "> old quoted line\nCSV export still fails.",
                    "author": {"type": "customer"},
                }
            ],
        },
        settings=settings,
    )
    assert segments[0].cleaned_text == "CSV export still fails."
    _, redacted_segments = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "offset-after-redaction",
            "messages": [
                {
                    "id": "m1",
                    "body": "a@b.co X",
                    "author": {"type": "customer"},
                }
            ],
        },
        settings=settings,
    )
    segment = redacted_segments[0]
    assert segment.redacted_text == "[REDACTED_EMAIL] X"
    index = segment.redacted_text.index("X")
    assert segment.map_to_raw(index, index + 1) == (7, 8)


def test_support_signals_attribution_order_and_repetition() -> None:
    attributed = ExtractedClaim(
        claim_type="pain",
        statement="Customer cannot export reports.",
        asserted_by="customer",
        polarity="affirmed",
        modality="happened",
        spans=(),
    )
    checker = SupportChecker(offline_fallback=True)
    result, _ = checker.check(
        tenant_id="t",
        claim=attributed,
        quote="Customer cannot export reports.",
        support_model="test",
        idempotency_key="k1",
        author_role="agent",
    )
    assert result.status == "unsupported"
    assert result.method == "deterministic_attribution"

    ordered = ExtractedClaim(
        claim_type="pain",
        statement="The CSV export crashes.",
        asserted_by="customer",
        polarity="affirmed",
        modality="happened",
        spans=(),
    )
    assert (
        deterministic_signal(
            ordered, "The CSV export works. The PDF export crashes."
        ).decision
        == "needs_judge"
    )
    repeated = ExtractedClaim(
        claim_type="pain",
        statement="The export crashed yesterday.",
        asserted_by="customer",
        polarity="affirmed",
        modality="happens_repeatedly",
        spans=(),
    )
    assert (
        "modality_signal"
        in deterministic_signal(repeated, "The export crashed yesterday.").signals
    )


def test_cleaning_strips_signature_and_keeps_offset_map() -> None:
    settings = AccountingSettings(tenant_id=uuid4())
    metadata, segments = build_ticket_segments(
        raw_item_id=str(uuid4()),
        payload={
            "id": "zd-clean",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m1",
                    "body": "First message email a@b.com\n--\nSignature",
                    "author": {"type": "customer"},
                },
                {
                    "id": "m2",
                    "body": "Reply line\n> quoted old text",
                    "author": {"type": "agent"},
                },
            ],
        },
        settings=settings,
    )
    assert len(metadata["messages"]) == 2
    assert len(segments) == 2
    assert segments[0].cleaned_text == "First message email a@b.com"
    assert segments[0].redacted_text == "First message email [REDACTED_EMAIL]"
    assert "Signature" not in segments[0].cleaned_text
    assert segments[1].cleaned_text == "Reply line"
    quote = segments[0].redacted_text
    start = segments[0].redacted_text.find(quote)
    raw_start, raw_end = segments[0].map_to_raw(start, start + len(quote))
    assert raw_start == 0
    assert raw_end == len("First message email a@b.com")
    assert segments[0].segment_id == segments[0].segment_id


def test_pipeline_persists_grounded_claim_with_provenance_and_is_idempotent(
    understanding_setup,
) -> None:
    setup = understanding_setup
    refs = setup["refs"]
    store = setup["store"]
    store.payloads[refs["main"]] = json.dumps(
        {
            "id": "zd-1",
            "source": "zendesk",
            "channel": "email",
            "account_external_id": "zendesk-org-1",
            "requester_email": "jane@acme.com",
            "requester_name": "Jane Doe",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m1",
                    "body": (
                        "Customer cannot export report 1 to CSV. "
                        "Email jane@acme.com for help.\n--\nJane Doe"
                    ),
                    "author": {"type": "customer", "name": "Jane Doe"},
                    "created_at": NOW.isoformat(),
                }
            ],
        }
    ).encode()
    store.payloads[refs["noise"]] = json.dumps(
        {
            "id": "zd-2",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m2",
                    "body": "Out of office: I will reply when I return.",
                    "author": {"type": "customer"},
                }
            ],
        }
    ).encode()
    store.payloads[refs["partial"]] = json.dumps(
        {
            "id": "zd-3",
            "source": "zendesk",
            "account_external_id": "zendesk-org-1",
            "requester_email": "jane@acme.com",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m3",
                    "body": (
                        "Customer cannot export report 1 to CSV; "
                        "it also deletes archived customer data."
                    ),
                    "author": {"type": "customer"},
                }
            ],
        }
    ).encode()
    # Raw item content hashes were computed before payloads were assigned; update
    # the expected hashes to the actual bytes used by the fake store.
    for key, raw_key in (
        ("main", "raw_id"),
        ("noise", "noise_id"),
        ("partial", "partial_id"),
    ):
        content = store.payloads[refs[key]]
        setup["admin"].execute(
            "UPDATE raw_items SET content_hash = %s WHERE id = %s",
            (hashlib.sha256(content).hexdigest(), setup[raw_key]),
        )

    pipeline = setup["pipeline"]
    tenant_id = setup["tenant_id"]
    result = pipeline.process_raw_item(tenant_id, setup["raw_id"])
    assert result.relevance.decision == "feedback"
    assert len(result.persisted_claim_ids) == 1
    assert result.discarded == 0

    again = pipeline.process_raw_item(tenant_id, setup["raw_id"])
    assert again.persisted_claim_ids == result.persisted_claim_ids
    assert again.duplicate_claims == 1

    noise = pipeline.process_raw_item(tenant_id, setup["noise_id"])
    assert noise.relevance.decision == "noise"
    assert noise.persisted_claim_ids == []

    partial = pipeline.process_raw_item(tenant_id, setup["partial_id"])
    assert len(partial.persisted_claim_ids) == 1
    assert "ERR-03" in partial.failure_codes

    with tenant_tx(setup["db"], tenant_id) as conn:
        claims = conn.execute(
            "SELECT * FROM claims WHERE tenant_id = %s ORDER BY created_at",
            (tenant_id,),
        ).fetchall()
        assert len(claims) == 2
        main_claim = next(
            claim for claim in claims if claim["support_status"] == "supported"
        )
        assert main_claim["account_id"] == setup["account_id"]
        assert main_claim["person_id"] == setup["person_id"]
        assert main_claim["extraction_version"] == "understanding-v1"
        assert main_claim["normalisation_policy_version"] == (
            NORMALISATION_POLICY_VERSION
        )
        assert main_claim["provenance"]["segment_id"]
        assert main_claim["provenance"]["support"]["status"] == "supported"
        span = main_claim["spans"][0]
        assert "[REDACTED_EMAIL]" in span["quote"]
        assert "jane@acme.com" not in span["quote"]
        assert span["verified_exact"] is True
        segment = conn.execute(
            "SELECT * FROM ticket_segments "
            "WHERE tenant_id = %s AND raw_item_id = %s LIMIT 1",
            (tenant_id, setup["raw_id"]),
        ).fetchone()
        assert segment is not None
        assert span["quote"] in segment["redacted_text"]
        assert (
            segment["redacted_text"][span["char_start"] : span["char_end"]]
            == span["quote"]
        )
        failures = conn.execute(
            "SELECT error_code FROM understanding_failure_events WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchall()
        assert "ERR-03" in {row["error_code"] for row in failures}
        review = conn.execute(
            "SELECT * FROM review_tasks WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchone()
        assert review is not None


class _RepairExtractor:
    def __init__(self) -> None:
        self.calls = 0

    def extract(self, *, segment_id: str, **kwargs: object) -> ExtractionOutcome:
        del kwargs
        self.calls += 1
        return ExtractionOutcome(
            claim=ExtractedClaim(
                claim_type="pain",
                statement="Customer cannot export report 1 to CSV.",
                asserted_by="customer",
                polarity="affirmed",
                modality="happened",
                spans=({"segment_id": segment_id, "quote": "fabricated quote"},),
            ),
            model="test",
        )

    def repair(
        self,
        *,
        segment_id: str,
        claim: ExtractedClaim,
        **kwargs: object,
    ) -> ExtractionOutcome:
        del kwargs
        return ExtractionOutcome(
            claim=ExtractedClaim(
                claim_type=claim.claim_type,
                statement=claim.statement,
                asserted_by=claim.asserted_by,
                polarity=claim.polarity,
                modality=claim.modality,
                spans=(
                    {
                        "segment_id": segment_id,
                        "quote": "Customer cannot export report 1 to CSV.",
                    },
                ),
            ),
            model="test-repair",
        )


def test_gate1_repairs_once_then_persists_exact_quote(understanding_setup) -> None:
    setup = understanding_setup
    refs = setup["refs"]
    setup["store"].payloads[refs["main"]] = json.dumps(
        {
            "id": "zd-1",
            "source": "zendesk",
            "subject": "Support ticket",
            "messages": [
                {
                    "id": "m1",
                    "body": "Customer cannot export report 1 to CSV.",
                    "author": {"type": "customer"},
                }
            ],
        }
    ).encode()
    setup["admin"].execute(
        "UPDATE raw_items SET content_hash = %s WHERE id = %s",
        (
            hashlib.sha256(setup["store"].payloads[refs["main"]]).hexdigest(),
            setup["raw_id"],
        ),
    )
    extractor = _RepairExtractor()
    pipeline = UnderstandingPipeline(setup["db"], setup["store"], extractor=extractor)
    result = pipeline.process_raw_item(setup["tenant_id"], setup["raw_id"])
    assert extractor.calls == 1
    assert len(result.persisted_claim_ids) == 1
    with tenant_tx(setup["db"], setup["tenant_id"]) as conn:
        claim = conn.execute(
            "SELECT * FROM claims WHERE id = %s",
            (result.persisted_claim_ids[0],),
        ).fetchone()
        assert claim["spans"][0]["repaired"] is True
        assert claim["spans"][0]["quote"] == "Customer cannot export report 1 to CSV."
