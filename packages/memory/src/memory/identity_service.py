"""Transactional identity resolution, merge, and split operations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from memory.db import Database, tenant_tx
from memory.identity import email_domain, is_public_email_domain
from memory.identity_llm import (
    AdjudicationCandidate,
    AdjudicationEvidence,
    AdjudicationRequest,
    AdjudicationResult,
    IdentityAdjudicator,
    LLMGatewayConfig,
    build_adjudication_request_key,
    validate_adjudication_result,
)
from memory.identity_policy import IdentityPolicy
from memory.identity_resolution import (
    CandidateEntity,
    ResolutionPlan,
    apply_policy,
    plan_account_resolution,
    plan_person_resolution,
)
from memory.repos import (
    AccountRepo,
    IdentityDecisionRepo,
    IdentityLinkRepo,
    IdentityMergeRepo,
    IdentityReviewRepo,
    PersonRepo,
)

RESOLVER_VERSION = "identity-v1"


@dataclass(frozen=True, slots=True)
class _ResolutionInputs:
    tenant_id: UUID
    evidence_id: UUID
    entity_type: str
    crm_id: str | None
    email: str | None
    alias_type: str | None
    alias_value: str | None
    name: str | None
    domain: str | None


def _normalize_inputs(
    *,
    tenant_id: UUID,
    evidence_id: UUID,
    entity_type: str,
    crm_id: str | None,
    email: str | None,
    alias_type: str | None,
    alias_value: str | None,
    name: str | None,
    domain: str | None,
) -> _ResolutionInputs:
    if entity_type not in ("account", "person"):
        raise ValueError("entity_type must be 'account' or 'person'")

    normalized_crm_id = crm_id.strip() if crm_id else None
    normalized_email = email.strip().casefold() if email else None
    normalized_alias_type = alias_type.strip() if alias_type else None
    normalized_alias_value = alias_value.strip() if alias_value else None
    normalized_name = name.strip() if name else None
    normalized_domain = domain.strip().casefold() if domain else None

    if entity_type == "account":
        if (
            not normalized_crm_id
            and not normalized_email
            and not normalized_domain
            and not normalized_name
        ):
            raise ValueError(
                "Account resolution requires crm_id, email, domain, or name"
            )

    if entity_type == "person":
        if bool(normalized_alias_type) != bool(normalized_alias_value):
            raise ValueError("alias_type and alias_value must be provided together")

        if (
            not normalized_email
            and not (normalized_alias_type and normalized_alias_value)
            and not normalized_name
        ):
            raise ValueError("Person resolution requires email, alias, or name")

    return _ResolutionInputs(
        tenant_id=tenant_id,
        evidence_id=evidence_id,
        entity_type=entity_type,
        crm_id=normalized_crm_id,
        email=normalized_email,
        alias_type=normalized_alias_type,
        alias_value=normalized_alias_value,
        name=normalized_name,
        domain=normalized_domain,
    )


def _candidate_signature(
    candidates: tuple[CandidateEntity, ...],
) -> tuple[tuple[str, str, float, str, str, str], ...]:
    return tuple(
        sorted(
            (
                candidate.entity_type,
                candidate.entity_id,
                candidate.confidence,
                candidate.method,
                candidate.signal,
                json.dumps(
                    candidate.details,
                    sort_keys=True,
                    default=str,
                ),
            )
            for candidate in candidates
        )
    )


class IdentityService:
    """Coordinate auditable identity operations."""

    def __init__(
        self,
        db: Database,
        adjudicator: IdentityAdjudicator | None = None,
        policy: IdentityPolicy | None = None,
    ) -> None:
        self.db = db
        self.adjudicator = adjudicator
        self.policy = policy or IdentityPolicy()

    def resolve_evidence(
        self,
        tenant_id: UUID,
        evidence_id: UUID,
        entity_type: str,
        crm_id: str | None = None,
        email: str | None = None,
        alias_type: str | None = None,
        alias_value: str | None = None,
        name: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Resolve evidence using deterministic, fuzzy, and LLM assistance."""
        inputs = _normalize_inputs(
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            entity_type=entity_type,
            crm_id=crm_id,
            email=email,
            alias_type=alias_type,
            alias_value=alias_value,
            name=name,
            domain=domain,
        )

        # Phase 1: read evidence and build a candidate plan in one transaction.
        with tenant_tx(self.db, inputs.tenant_id) as conn:
            plan = self._load_plan(conn, inputs)
            if plan.outcome == "linked":
                return self._persist_linked(conn, inputs, plan)

        snapshot_signature = _candidate_signature(plan.candidates)
        adjudication_attempted = self.adjudicator is not None and bool(plan.candidates)
        adjudication_result: AdjudicationResult | None = None
        adjudication_error: str | None = None
        adjudication_error_type: str | None = None

        # Phase 2: call the LLM gateway only after the transaction is closed.
        if adjudication_attempted and self.adjudicator is not None:
            request = self._build_adjudication_request(inputs, plan)
            candidate_ids = {candidate.entity_id for candidate in plan.candidates}
            try:
                raw_result = self.adjudicator.adjudicate(request)
                adjudication_result = validate_adjudication_result(
                    raw_result,
                    candidate_ids,
                )
            except Exception as exc:
                adjudication_error_type = type(exc).__name__
                adjudication_error = str(exc)[:500]

        # Phase 3: revalidate evidence and candidates before persisting.
        with tenant_tx(self.db, inputs.tenant_id) as conn:
            fresh_plan = self._load_plan(conn, inputs)
            if fresh_plan.outcome == "linked":
                return self._persist_linked(conn, inputs, fresh_plan)

            candidates_unchanged = (
                _candidate_signature(fresh_plan.candidates) == snapshot_signature
            )

            return self._persist_review(
                conn=conn,
                inputs=inputs,
                plan=fresh_plan,
                adjudication_attempted=adjudication_attempted,
                adjudication_result=adjudication_result,
                adjudication_error_type=adjudication_error_type,
                adjudication_error=adjudication_error,
                candidates_unchanged=candidates_unchanged,
            )

    def _load_plan(
        self,
        conn: Any,
        inputs: _ResolutionInputs,
    ) -> ResolutionPlan:
        evidence = conn.execute(
            """
            SELECT id
            FROM evidence
            WHERE tenant_id = %s
            AND id = %s
            """,
            (inputs.tenant_id, inputs.evidence_id),
        ).fetchone()

        if evidence is None:
            raise ValueError("Evidence does not exist")

        if inputs.entity_type == "account":
            account_repo = AccountRepo(conn, inputs.tenant_id)

            crm_account = None
            if inputs.crm_id:
                crm_account = conn.execute(
                    """
                    SELECT *
                    FROM accounts
                    WHERE tenant_id = %s
                    AND crm_id = %s
                    AND archived_at IS NULL
                    """,
                    (inputs.tenant_id, inputs.crm_id),
                ).fetchone()

            lookup_domain = email_domain(inputs.email) if inputs.email else None
            if lookup_domain is None:
                lookup_domain = inputs.domain
            domain_matches: list[dict[str, Any]] = []
            if lookup_domain and not is_public_email_domain(lookup_domain):
                domain_matches = account_repo.find_by_domain(lookup_domain)

            person_email_matches = (
                PersonRepo(conn, inputs.tenant_id).find_by_email(inputs.email)
                if inputs.email
                else []
            )

            accounts_by_id: dict[str, dict[str, Any]] = {}
            for person in person_email_matches:
                account_id = person.get("account_id")
                if account_id is None:
                    continue
                key = str(account_id)
                if key in accounts_by_id:
                    continue
                account = account_repo.get(account_id)
                if account is not None:
                    accounts_by_id[key] = account

            plan = plan_account_resolution(
                crm_id=inputs.crm_id,
                email=inputs.email,
                name=inputs.name,
                domain=inputs.domain,
                crm_account=crm_account,
                domain_matches=domain_matches,
                person_email_matches=person_email_matches,
                accounts_by_id=accounts_by_id,
                directory_accounts=None,
                load_directory_accounts=account_repo.list_all,
            )
        else:
            person_repo = PersonRepo(conn, inputs.tenant_id)
            email_matches = (
                person_repo.find_by_email(inputs.email) if inputs.email else []
            )
            alias_matches = []
            if inputs.alias_type and inputs.alias_value:
                alias_matches = person_repo.find_by_alias(
                    inputs.alias_type,
                    inputs.alias_value,
                )
            plan = plan_person_resolution(
                email=inputs.email,
                alias_type=inputs.alias_type,
                alias_value=inputs.alias_value,
                name=inputs.name,
                email_matches=email_matches,
                alias_matches=alias_matches,
                directory_persons=None,
                load_directory_persons=person_repo.list_all,
            )

        return apply_policy(plan, self.policy)

    def _build_adjudication_request(
        self,
        inputs: _ResolutionInputs,
        plan: ResolutionPlan,
    ) -> AdjudicationRequest:
        candidates = tuple(
            AdjudicationCandidate(
                entity_type=candidate.entity_type,
                entity_id=candidate.entity_id,
                confidence=candidate.confidence,
                signal=candidate.signal,
                details=dict(candidate.details),
            )
            for candidate in plan.candidates
        )
        candidate_ids = [candidate.entity_id for candidate in plan.candidates]
        evidence = AdjudicationEvidence(
            entity_type=inputs.entity_type,
            evidence_id=str(inputs.evidence_id),
            crm_id=inputs.crm_id,
            email=inputs.email,
            alias_type=inputs.alias_type,
            alias_value=inputs.alias_value,
            name=inputs.name,
            domain=inputs.domain,
        )
        model: str | None = None
        max_tokens: int | None = None
        config = getattr(self.adjudicator, "config", None)
        if isinstance(config, LLMGatewayConfig):
            model = config.model
            max_tokens = config.max_tokens
        else:
            raw_model = getattr(self.adjudicator, "model", None)
            if isinstance(raw_model, str):
                model = raw_model

        return AdjudicationRequest(
            tenant_id=str(inputs.tenant_id),
            evidence=evidence,
            candidates=candidates,
            request_key=build_adjudication_request_key(
                tenant_id=str(inputs.tenant_id),
                evidence_id=str(inputs.evidence_id),
                candidate_ids=candidate_ids,
                resolver_version=RESOLVER_VERSION,
                evidence=evidence.as_dict(),
                candidates=[candidate.as_dict() for candidate in candidates],
                model=model,
                max_tokens=max_tokens,
            ),
        )

    def _persist_linked(
        self,
        conn: Any,
        inputs: _ResolutionInputs,
        plan: ResolutionPlan,
    ) -> dict[str, Any]:
        if plan.entity_id is None:
            raise RuntimeError("Linked plan is missing an entity ID")

        entity_uuid = UUID(plan.entity_id)

        decision = IdentityDecisionRepo(conn, inputs.tenant_id).record_decision(
            evidence_id=inputs.evidence_id,
            entity_type=plan.entity_type,
            method=plan.method,
            outcome="linked",
            confidence=plan.confidence,
            rationale={
                **plan.rationale,
                "signal": plan.signal,
                "policy": self.policy.explain(
                    method=plan.method,
                    confidence=plan.confidence,
                    signal=plan.signal,
                ),
            },
            resolver_version=RESOLVER_VERSION,
        )

        link_repo = IdentityLinkRepo(conn, inputs.tenant_id)
        if plan.entity_type == "account":
            locked_account = conn.execute(
                """
                SELECT id
                FROM accounts
                WHERE tenant_id = %s
                  AND id = %s
                  AND archived_at IS NULL
                FOR SHARE
                """,
                (inputs.tenant_id, entity_uuid),
            ).fetchone()
            if locked_account is None:
                raise ValueError("Account does not exist or is archived")

            link = link_repo.create_link(
                evidence_id=inputs.evidence_id,
                decision_id=decision["id"],
                confidence=plan.confidence,
                account_id=entity_uuid,
            )
        else:
            locked_person = conn.execute(
                """
                SELECT id
                FROM persons
                WHERE tenant_id = %s
                  AND id = %s
                  AND archived_at IS NULL
                FOR SHARE
                """,
                (inputs.tenant_id, entity_uuid),
            ).fetchone()
            if locked_person is None:
                raise ValueError("Person does not exist or is archived")

            link = link_repo.create_link(
                evidence_id=inputs.evidence_id,
                decision_id=decision["id"],
                confidence=plan.confidence,
                person_id=entity_uuid,
            )

        return {
            "outcome": "linked",
            "method": plan.method,
            "entity_id": entity_uuid,
            "decision_id": decision["id"],
            "link_id": link["id"],
        }

    def _persist_review(
        self,
        *,
        conn: Any,
        inputs: _ResolutionInputs,
        plan: ResolutionPlan,
        adjudication_attempted: bool,
        adjudication_result: AdjudicationResult | None,
        adjudication_error_type: str | None,
        adjudication_error: str | None,
        candidates_unchanged: bool,
    ) -> dict[str, Any]:
        method = "llm" if adjudication_attempted else plan.method
        recommended_entity_id: str | None = None
        confidence = 0.0 if adjudication_attempted else plan.confidence
        review_reason = plan.review_reason
        adjudication_payload: dict[str, Any] | None = None

        rationale: dict[str, Any] = {
            "reason": plan.resolution_reason,
            "candidate_count": len(plan.candidates),
            "plan": plan.rationale,
            "policy": self.policy.explain(
                method=plan.method,
                confidence=plan.confidence,
                signal=plan.signal,
            ),
        }

        if adjudication_attempted:
            if adjudication_result is not None:
                adjudication_payload = {
                    "decision": adjudication_result.decision,
                    "selected_entity_id": adjudication_result.selected_entity_id,
                    "confidence": adjudication_result.confidence,
                    "reason": adjudication_result.reason,
                    "model": adjudication_result.model,
                }

                if not candidates_unchanged:
                    review_reason = (
                        "Candidates changed during LLM adjudication; "
                        "manual review required"
                    )
                    rationale["fallback"] = "candidates_changed"
                elif adjudication_result.decision == "select":
                    recommended_entity_id = adjudication_result.selected_entity_id
                    confidence = adjudication_result.confidence
                    review_reason = (
                        "LLM recommended a candidate; manual confirmation required"
                    )
                else:
                    confidence = adjudication_result.confidence
                    review_reason = "LLM abstained; manual review required"
            else:
                adjudication_payload = {
                    "decision": "error",
                    "error_type": adjudication_error_type,
                    "error": adjudication_error,
                }
                review_reason = "LLM adjudication failed; manual review required"
                rationale["fallback"] = adjudication_error_type or "adjudication_error"

            rationale["adjudication"] = adjudication_payload
        else:
            rationale["adjudication"] = None

        candidate_payloads: list[dict[str, Any]] = []
        for candidate in plan.candidates:
            item = candidate.review_dict()
            if recommended_entity_id is not None:
                item["llm_selected"] = candidate.entity_id == recommended_entity_id
            candidate_payloads.append(item)

        decision = IdentityDecisionRepo(conn, inputs.tenant_id).record_decision(
            evidence_id=inputs.evidence_id,
            entity_type=plan.entity_type,
            method=method,
            outcome="review",
            confidence=confidence,
            rationale=rationale,
            resolver_version=RESOLVER_VERSION,
            model=(
                adjudication_result.model if adjudication_result is not None else None
            ),
        )

        IdentityReviewRepo(conn, inputs.tenant_id).create_review(
            evidence_id=inputs.evidence_id,
            reason=review_reason,
            candidate_entities=candidate_payloads,
            decision_id=decision["id"],
        )

        return {
            "outcome": "review",
            "method": method,
            "entity_id": None,
            "decision_id": decision["id"],
            "link_id": None,
            "recommended_entity_id": recommended_entity_id,
        }

    def merge_accounts(
        self,
        tenant_id: UUID,
        source_account_id: UUID,
        target_account_id: UUID,
        reason: str,
        performed_by: UUID | None = None,
    ) -> dict[str, Any]:
        """Merge one account into another atomically."""

        if source_account_id == target_account_id:
            raise ValueError("Source and target accounts must differ")

        normalized_reason = reason.strip()
        if not normalized_reason:
            raise ValueError("reason must not be empty")

        with tenant_tx(self.db, tenant_id) as conn:
            # Lock both accounts in a consistent order to reduce deadlocks.
            rows = conn.execute(
                """
                SELECT id, archived_at, crm_id
                FROM accounts
                WHERE tenant_id = %s
                  AND id IN (%s, %s)
                ORDER BY id
                FOR UPDATE
                """,
                (tenant_id, source_account_id, target_account_id),
            ).fetchall()

            accounts = {row["id"]: row for row in rows}
            source = accounts.get(source_account_id)
            target = accounts.get(target_account_id)

            if source is None or target is None:
                raise ValueError("Source or target account does not exist")

            if source["archived_at"] is not None:
                raise ValueError("Source account is already archived")

            if target["archived_at"] is not None:
                raise ValueError("Target account is archived")

            if source["crm_id"] is not None and source["crm_id"] == target["crm_id"]:
                raise ValueError("Source and target CRM IDs conflict")

            # Move deals to the surviving account.
            conn.execute(
                """
                UPDATE deals
                SET account_id = %s,
                    updated_at = now()
                WHERE tenant_id = %s
                  AND account_id = %s
                """,
                (target_account_id, tenant_id, source_account_id),
            )

            # Move active people. Archived people remain historical records.
            conn.execute(
                """
                UPDATE persons
                SET account_id = %s,
                    updated_at = now()
                WHERE tenant_id = %s
                  AND account_id = %s
                  AND archived_at IS NULL
                """,
                (target_account_id, tenant_id, source_account_id),
            )

            # Signals require an account, so retarget them as well.
            conn.execute(
                """
                UPDATE signals
                SET account_id = %s
                WHERE tenant_id = %s
                  AND account_id = %s
                """,
                (target_account_id, tenant_id, source_account_id),
            )

            # Preserve alias history. Close each source alias and create
            # a new target alias unless the target already has that alias.
            aliases = conn.execute(
                """
                SELECT id, alias_type, alias_value, confidence, source,
                       valid_from
                FROM account_aliases
                WHERE tenant_id = %s
                  AND account_id = %s
                  AND valid_to IS NULL
                ORDER BY id
                FOR UPDATE
                """,
                (tenant_id, source_account_id),
            ).fetchall()

            for alias in aliases:
                conn.execute(
                    """
                    UPDATE account_aliases
                    SET valid_to = GREATEST(
                        clock_timestamp(),
                        valid_from + INTERVAL '1 microsecond'
                    )
                    WHERE tenant_id = %s
                      AND id = %s
                      AND valid_to IS NULL
                    """,
                    (tenant_id, alias["id"]),
                )

                target_alias = conn.execute(
                    """
                    SELECT id
                    FROM account_aliases
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND alias_type = %s
                      AND alias_value = %s
                      AND valid_to IS NULL
                    LIMIT 1
                    """,
                    (
                        tenant_id,
                        target_account_id,
                        alias["alias_type"],
                        alias["alias_value"],
                    ),
                ).fetchone()

                if target_alias is not None:
                    continue

                conn.execute(
                    """
                    INSERT INTO account_aliases (
                        tenant_id,
                        account_id,
                        alias_type,
                        alias_value,
                        confidence,
                        source,
                        version
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s,
                        (
                            SELECT COALESCE(MAX(version), 0) + 1
                            FROM account_aliases
                            WHERE tenant_id = %s
                              AND account_id = %s
                              AND alias_type = %s
                              AND alias_value = %s
                        )
                    )
                    """,
                    (
                        tenant_id,
                        target_account_id,
                        alias["alias_type"],
                        alias["alias_value"],
                        alias["confidence"],
                        alias["source"],
                        tenant_id,
                        target_account_id,
                        alias["alias_type"],
                        alias["alias_value"],
                    ),
                )

            # Version current identity links rather than rewriting history.
            # Match create_link(): advisory locks before row locks.
            link_repo = IdentityLinkRepo(conn, tenant_id)
            locked_evidence_ids: set[str] = set()
            while True:
                current_ids = conn.execute(
                    """
                    SELECT evidence_id
                    FROM identity_links
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND valid_to IS NULL
                    ORDER BY evidence_id
                    """,
                    (tenant_id, source_account_id),
                ).fetchall()
                new_ids = [
                    row["evidence_id"]
                    for row in current_ids
                    if str(row["evidence_id"]) not in locked_evidence_ids
                ]
                if not new_ids:
                    break
                link_repo.lock_evidence_ids(new_ids)
                locked_evidence_ids.update(str(item) for item in new_ids)

            current_links = conn.execute(
                """
                SELECT evidence_id, confidence
                FROM identity_links
                WHERE tenant_id = %s
                  AND account_id = %s
                  AND valid_to IS NULL
                ORDER BY evidence_id
                FOR UPDATE
                """,
                (tenant_id, source_account_id),
            ).fetchall()

            decision_repo = IdentityDecisionRepo(conn, tenant_id)

            for link in current_links:
                confidence = float(link["confidence"])

                decision = decision_repo.record_decision(
                    evidence_id=link["evidence_id"],
                    entity_type="account",
                    method="manual",
                    outcome="linked",
                    confidence=confidence,
                    rationale={
                        "operation": "account_merge",
                        "reason": normalized_reason,
                        "source_account_id": str(source_account_id),
                        "target_account_id": str(target_account_id),
                    },
                    resolver_version="identity-merge-v1",
                )

                link_repo.create_link(
                    evidence_id=link["evidence_id"],
                    decision_id=decision["id"],
                    confidence=confidence,
                    account_id=target_account_id,
                )

            # Evidence and account profile snapshots are deliberately
            # retained against the source as historical records.

            conn.execute(
                """
                UPDATE accounts
                SET archived_at = now(),
                    updated_at = now()
                WHERE tenant_id = %s
                  AND id = %s
                """,
                (tenant_id, source_account_id),
            )

            # The audit event is part of the same transaction.
            event = IdentityMergeRepo(conn, tenant_id).record_event(
                entity_type="account",
                operation="merge",
                source_account_id=source_account_id,
                target_account_id=target_account_id,
                reason=normalized_reason,
                performed_by=performed_by,
                metadata={
                    "source_crm_id": source["crm_id"],
                    "target_crm_id": target["crm_id"],
                    "moved_alias_count": len(aliases),
                    "versioned_identity_link_count": len(current_links),
                },
            )

            return event

    def split_account(
        self,
        tenant_id: UUID,
        source_account_id: UUID,
        name: str,
        domain: str | None = None,
        person_ids: tuple[UUID, ...] = (),
        deal_ids: tuple[UUID, ...] = (),
        alias_ids: tuple[UUID, ...] = (),
        evidence_ids: tuple[UUID, ...] = (),
        reason: str = "",
        performed_by: UUID | None = None,
    ) -> dict[str, Any]:
        """Split selected records into a new account atomically."""
        normalized_name = name.strip()
        normalized_domain = domain.strip().lower() or None if domain else None
        normalized_reason = reason.strip()

        if not normalized_name:
            raise ValueError("name must not be empty")

        if not normalized_reason:
            raise ValueError("reason must not be empty")

        if len(set(person_ids)) != len(person_ids):
            raise ValueError("person_ids must not contain duplicates")

        if len(set(deal_ids)) != len(deal_ids):
            raise ValueError("deal_ids must not contain duplicates")

        if len(set(alias_ids)) != len(alias_ids):
            raise ValueError("alias_ids must not contain duplicates")

        if len(set(evidence_ids)) != len(evidence_ids):
            raise ValueError("evidence_ids must not contain duplicates")
        with tenant_tx(self.db, tenant_id) as conn:
            source = conn.execute(
                """
                SELECT id, archived_at
                FROM accounts
                WHERE tenant_id = %s
                  AND id = %s
                FOR UPDATE
                """,
                (tenant_id, source_account_id),
            ).fetchone()

            if source is None:
                raise ValueError("Source account does not exist")

            if source["archived_at"] is not None:
                raise ValueError("Source account is archived")

            new_account = conn.execute(
                """
                INSERT INTO accounts (
                    tenant_id,
                    name,
                    domain
                )
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (tenant_id, normalized_name, normalized_domain),
            ).fetchone()

            if new_account is None:
                raise RuntimeError("Failed to create split account")

            new_account_id = new_account["id"]
            if person_ids:
                rows = conn.execute(
                    """
                    SELECT id
                    FROM persons
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND archived_at IS NULL
                      AND id = ANY(%s)
                    ORDER BY id
                    FOR UPDATE
                    """,
                    (tenant_id, source_account_id, list(person_ids)),
                ).fetchall()

                if len(rows) != len(person_ids):
                    raise ValueError(
                        "One or more persons do not belong to the active source account"
                    )

                conn.execute(
                    """
                    UPDATE persons
                    SET account_id = %s,
                        updated_at = now()
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND archived_at IS NULL
                      AND id = ANY(%s)
                    """,
                    (
                        new_account_id,
                        tenant_id,
                        source_account_id,
                        list(person_ids),
                    ),
                )
            if deal_ids:
                rows = conn.execute(
                    """
                    SELECT id
                    FROM deals
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND archived_at IS NULL
                      AND id = ANY(%s)
                    ORDER BY id
                    FOR UPDATE
                    """,
                    (tenant_id, source_account_id, list(deal_ids)),
                ).fetchall()

                if len(rows) != len(deal_ids):
                    raise ValueError(
                        "One or more deals do not belong to the active source account"
                    )

                conn.execute(
                    """
                    UPDATE deals
                    SET account_id = %s,
                        updated_at = now()
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND archived_at IS NULL
                      AND id = ANY(%s)
                    """,
                    (
                        new_account_id,
                        tenant_id,
                        source_account_id,
                        list(deal_ids),
                    ),
                )
            if alias_ids:
                aliases = conn.execute(
                    """
                    SELECT id, alias_type, alias_value, confidence, source,
                           valid_from
                    FROM account_aliases
                    WHERE tenant_id = %s
                      AND account_id = %s
                      AND id = ANY(%s)
                      AND valid_to IS NULL
                    ORDER BY id
                    FOR UPDATE
                    """,
                    (tenant_id, source_account_id, list(alias_ids)),
                ).fetchall()

                if len(aliases) != len(alias_ids):
                    raise ValueError(
                        "One or more aliases are not active "
                        "aliases of the source account"
                    )

                for alias in aliases:
                    conn.execute(
                        """
                        UPDATE account_aliases
                        SET valid_to = GREATEST(
                            clock_timestamp(),
                            valid_from + INTERVAL '1 microsecond'
                        )
                        WHERE tenant_id = %s
                          AND id = %s
                          AND valid_to IS NULL
                        """,
                        (tenant_id, alias["id"]),
                    )

                    conn.execute(
                        """
                        INSERT INTO account_aliases (
                            tenant_id,
                            account_id,
                            alias_type,
                            alias_value,
                            confidence,
                            source,
                            version
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s,
                            (
                                SELECT COALESCE(MAX(version), 0) + 1
                                FROM account_aliases
                                WHERE tenant_id = %s
                                  AND account_id = %s
                                  AND alias_type = %s
                                  AND alias_value = %s
                            )
                        )
                        """,
                        (
                            tenant_id,
                            new_account_id,
                            alias["alias_type"],
                            alias["alias_value"],
                            alias["confidence"],
                            alias["source"],
                            tenant_id,
                            new_account_id,
                            alias["alias_type"],
                            alias["alias_value"],
                        ),
                    )
            if evidence_ids:
                link_repo = IdentityLinkRepo(conn, tenant_id)
                link_repo.lock_evidence_ids(evidence_ids)
                current_links = conn.execute(
                    """
                    SELECT il.evidence_id, il.confidence
                    FROM identity_links il
                    JOIN evidence e
                      ON e.tenant_id = il.tenant_id
                     AND e.id = il.evidence_id
                    WHERE il.tenant_id = %s
                      AND il.account_id = %s
                      AND il.valid_to IS NULL
                      AND il.evidence_id = ANY(%s)
                    ORDER BY il.evidence_id
                    FOR UPDATE OF il
                    """,
                    (
                        tenant_id,
                        source_account_id,
                        list(evidence_ids),
                    ),
                ).fetchall()

                if len(current_links) != len(evidence_ids):
                    raise ValueError(
                        "One or more evidence links do not belong to the source account"
                    )

                decision_repo = IdentityDecisionRepo(conn, tenant_id)

                for link in current_links:
                    decision = decision_repo.record_decision(
                        evidence_id=link["evidence_id"],
                        entity_type="account",
                        method="manual",
                        outcome="linked",
                        confidence=float(link["confidence"]),
                        rationale={
                            "operation": "account_split",
                            "reason": normalized_reason,
                            "source_account_id": str(source_account_id),
                            "new_account_id": str(new_account_id),
                        },
                        resolver_version="identity-split-v1",
                    )

                    link_repo.create_link(
                        evidence_id=link["evidence_id"],
                        decision_id=decision["id"],
                        confidence=float(link["confidence"]),
                        account_id=new_account_id,
                    )
            event = IdentityMergeRepo(conn, tenant_id).record_event(
                entity_type="account",
                operation="split",
                source_account_id=source_account_id,
                target_account_id=new_account_id,
                reason=normalized_reason,
                performed_by=performed_by,
                metadata={
                    "new_account_name": normalized_name,
                    "new_account_domain": normalized_domain,
                    "moved_person_count": len(person_ids),
                    "moved_deal_count": len(deal_ids),
                    "versioned_alias_count": len(alias_ids),
                    "versioned_identity_link_count": len(evidence_ids),
                },
            )
            return event
