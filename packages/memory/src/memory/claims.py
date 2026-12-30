"""Claim-level evidence repository and span helpers (U1)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from .repos import Row, _Repo

CLAIM_TYPES = (
    "goal",
    "pain",
    "workaround",
    "impact",
    "frequency",
    "requested_solution",
    "praise",
    "churn_intent",
    "competitor",
)
ASSERTED_BY = (
    "customer",
    "prospect",
    "our_staff_about_customer",
    "unknown",
)
COUNTED_ASSERTED_BY = frozenset({"customer", "prospect"})

LEGACY_FIELD_MAP = {
    "goal": "goal",
    "pain": "pain",
    "workaround": "workaround",
    "impact": "impact",
    "frequency": "frequency",
    "requested_solution": "requested_solution",
}


class SpanVerificationError(ValueError):
    """Raised when a quote cannot be located exactly in stored text."""


def build_span(
    *,
    segment_id: str,
    quote: str,
    source_text: str | None = None,
    text_version: str | None = None,
) -> dict[str, Any]:
    """Compute character offsets in code, never from a model output.

    When offsets are supplied by a caller they are ignored. If source_text is
    present the quote must appear exactly in it, otherwise the span is marked
    unverified with null offsets.
    """
    if not segment_id.strip():
        raise ValueError("segment_id must not be empty")
    span: dict[str, Any] = {
        "segment_id": segment_id.strip(),
        "quote": quote,
        "char_start": None,
        "char_end": None,
        "text_version": text_version,
    }
    if source_text is not None and quote:
        start = source_text.find(quote)
        if start >= 0:
            span["char_start"] = start
            span["char_end"] = start + len(quote)
            span["verified_exact"] = True
        else:
            span["verified_exact"] = False
    return span


class ClaimsRepo(_Repo):
    """Write one claim per row into the append-only ``claims`` table."""

    def insert(
        self,
        *,
        raw_item_id: UUID,
        claim_type: str,
        statement: str,
        spans: list[dict[str, Any]],
        asserted_by: str = "unknown",
        polarity: str = "affirmed",
        modality: str = "happened",
        abstained: bool = False,
        account_id: UUID | None = None,
        person_id: UUID | None = None,
        source_type: str | None = None,
        occurred_at: datetime | None = None,
        impact_value: float | None = None,
        impact_unit: str | None = None,
        need_ref: UUID | None = None,
        extraction_version: str = "v2",
        model: str | None = None,
        prompt_version: str | None = None,
        normalisation_policy_version: str | None = None,
        supersedes: UUID | None = None,
        support_status: str = "unchecked",
        support_score: float | None = None,
        support_method: str | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> Row | None:
        if claim_type not in CLAIM_TYPES:
            raise ValueError(f"Unknown claim_type: {claim_type}")
        if asserted_by not in ASSERTED_BY:
            raise ValueError(f"Unknown asserted_by: {asserted_by}")
        if polarity not in ("affirmed", "negated"):
            raise ValueError("polarity must be affirmed or negated")
        if modality not in (
            "happened",
            "happens_repeatedly",
            "hypothetical",
            "reported_second_hand",
        ):
            raise ValueError("Invalid modality")
        if support_status not in ("supported", "partial", "unsupported", "unchecked"):
            raise ValueError("Invalid support_status")
        if support_score is not None and not 0.0 <= support_score <= 1.0:
            raise ValueError("support_score must be between 0 and 1")
        if not statement.strip():
            raise ValueError("statement must not be empty")
        if not spans:
            raise ValueError("spans must contain at least one item")
        for span in spans:
            if not span.get("segment_id") or not isinstance(span.get("quote"), str):
                raise ValueError("span requires segment_id and quote")

        return self.conn.execute(
            """
            INSERT INTO claims (
                tenant_id, raw_item_id, account_id, person_id, source_type,
                occurred_at, claim_type, statement, asserted_by, polarity,
                modality, spans, impact_value, impact_unit, need_ref,
                abstained, extraction_version, model, prompt_version,
                normalisation_policy_version, supersedes, support_status,
                support_score, support_method, provenance
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (
                raw_item_id, extraction_version, segment_id, span_hash,
                claim_type
            )
            DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                raw_item_id,
                account_id,
                person_id,
                source_type,
                occurred_at,
                claim_type,
                statement,
                asserted_by,
                polarity,
                modality,
                Jsonb(spans),
                impact_value,
                impact_unit,
                need_ref,
                abstained,
                extraction_version,
                model,
                prompt_version,
                normalisation_policy_version,
                supersedes,
                support_status,
                support_score,
                support_method,
                Jsonb(provenance or {}),
            ),
        ).fetchone()

    def get_by_id(self, claim_id: UUID) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM claims WHERE tenant_id = %s AND id = %s",
            (self.tenant_id, claim_id),
        ).fetchone()

    def get_existing(
        self,
        *,
        raw_item_id: UUID,
        extraction_version: str,
        claim_type: str,
        spans: list[dict[str, Any]],
    ) -> Row | None:
        """Return an already-persisted claim for idempotent activity retries."""
        if not spans:
            return None
        segment_id = spans[0].get("segment_id")
        return self.conn.execute(
            """
            SELECT * FROM claims
            WHERE tenant_id = %s
              AND raw_item_id = %s
              AND extraction_version = %s
              AND claim_type = %s
              AND segment_id = %s
              AND spans = %s::jsonb
            """,
            (
                self.tenant_id,
                raw_item_id,
                extraction_version,
                claim_type,
                segment_id,
                Jsonb(spans),
            ),
        ).fetchone()

    def set_support(
        self,
        claim_id: UUID,
        *,
        status: str,
        score: float | None,
        method: str | None,
    ) -> Row | None:
        """Update the verifier-owned support columns for one claim."""
        if status not in ("supported", "partial", "unsupported", "unchecked"):
            raise ValueError("Invalid support_status")
        if score is not None and not 0.0 <= score <= 1.0:
            raise ValueError("support_score must be between 0 and 1")
        self.conn.execute("SELECT set_config('app.support_verifier', 'on', true)")
        try:
            return self.conn.execute(
                """
                UPDATE claims
                SET support_status = %s,
                    support_score = %s,
                    support_method = %s
                WHERE tenant_id = %s AND id = %s
                RETURNING *
                """,
                (status, score, method, self.tenant_id, claim_id),
            ).fetchone()
        finally:
            self.conn.execute("SELECT set_config('app.support_verifier', '', true)")

    def for_account(self, account_id: UUID, limit: int = 100) -> list[Row]:
        return self.conn.execute(
            """
            SELECT * FROM claims
            WHERE tenant_id = %s AND account_id = %s
            ORDER BY occurred_at DESC NULLS LAST
            LIMIT %s
            """,
            (self.tenant_id, account_id, limit),
        ).fetchall()

    def distinct_customer_account_count(self) -> int:
        """Count distinct accounts with customer-attributed claims only."""
        row = self.conn.execute(
            """
            SELECT count(DISTINCT account_id) AS total
            FROM claims
            WHERE tenant_id = %s
              AND account_id IS NOT NULL
              AND asserted_by = ANY(%s)
            """,
            (self.tenant_id, list(COUNTED_ASSERTED_BY)),
        ).fetchone()
        if row is None:
            raise RuntimeError("Failed to count distinct accounts")
        return int(row["total"])

    def legacy_for_account(self, account_id: UUID, limit: int = 100) -> list[Row]:
        """Legacy display path reads only the evidence_v1 compatibility view."""
        return self.conn.execute(
            """
            SELECT * FROM evidence_v1
            WHERE tenant_id = %s AND account_id = %s
            ORDER BY occurred_at DESC
            LIMIT %s
            """,
            (self.tenant_id, account_id, limit),
        ).fetchall()

    def support_summary(self) -> dict[str, Any]:
        """Return stored claim support counts used as the main quality metric."""
        row = self.conn.execute(
            """
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE support_status = 'supported') AS supported,
                   count(*) FILTER (WHERE support_status = 'partial') AS partial,
                   count(*) FILTER (WHERE support_status = 'unsupported')
                       AS unsupported,
                   count(*) FILTER (WHERE support_status = 'unchecked') AS unchecked
            FROM claims
            WHERE tenant_id = %s
            """,
            (self.tenant_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Failed to summarize claim support")
        total = int(row["total"])
        supported = int(row["supported"])
        return {
            "total": total,
            "supported": supported,
            "partial": int(row["partial"]),
            "unsupported": int(row["unsupported"]),
            "unchecked": int(row["unchecked"]),
            "support_rate": (supported / total) if total else None,
        }
