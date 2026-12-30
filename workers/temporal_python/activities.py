import json
from pathlib import Path
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from memory import (
    Database,
    DeadLetterRepo,
    ProcessedResultRepo,
    RawItemRepo,
    S3RawStore,
    TenantConcurrencyRepo,
    tenant_tx,
)
from memory.keys import LocalKeyService
from temporalio import activity

SCHEMA_DIR = (
    Path(__file__).resolve().parents[2] / "packages" / "schemas" / "workflow-contracts"
)


def validate_payload(
    payload: dict[str, Any],
    schema_name: str,
) -> None:
    schema_path = SCHEMA_DIR / schema_name

    with schema_path.open(encoding="utf-8-sig") as file:
        schema = json.load(file)

    validator = Draft202012Validator(
        schema,
        format_checker=FormatChecker(),
    )
    validator.validate(payload)


@activity.defn(name="understandRawItem")
async def understand_raw_item(
    item: dict[str, Any],
) -> dict[str, Any]:
    validate_payload(item, "loaded-raw-item.schema.json")

    activity.logger.info(
        "Retrieving content for raw item %s",
        item["rawItemId"],
    )

    store = S3RawStore()
    decrypt_key: bytes | None = None
    subject_key_id = item.get("subjectKeyId")
    if subject_key_id:
        tenant_uuid = UUID(item["tenantId"])
        db = Database()
        try:
            with tenant_tx(db, tenant_uuid) as conn:
                decrypt_key = LocalKeyService(conn, tenant_id=tenant_uuid).unwrap(
                    tenant_uuid, UUID(subject_key_id)
                )
        finally:
            db.close()
    content = store.get(
        item["payloadRef"],
        expected_hash=item["contentHash"],
        decrypt_key=decrypt_key,
    )

    result = {
        **item,
        "understanding": {
            "summary": (f"Retrieved and verified raw content ({len(content)} bytes)."),
        },
    }

    validate_payload(result, "understood-raw-item.schema.json")

    activity.logger.info(
        "Retrieved and verified %s bytes for raw item %s",
        len(content),
        item["rawItemId"],
    )

    return result


@activity.defn(name="resolveEntities")
async def resolve_entities(
    item: dict[str, Any],
) -> dict[str, Any]:
    validate_payload(item, "understood-raw-item.schema.json")

    activity.logger.info(
        "Resolving entities for raw item %s",
        item["rawItemId"],
    )

    result = {
        **item,
        "resolvedEntities": [],
    }

    validate_payload(result, "resolved-raw-item.schema.json")
    return result


class RawItemActivities:
    def __init__(self, db: Database) -> None:
        self.db = db

    @activity.defn(name="loadRawItem")
    def load_raw_item(
        self,
        raw_item_id: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        tenant_uuid = UUID(tenant_id)
        raw_uuid = UUID(raw_item_id)

        info = activity.info()

        if not info.workflow_id or not info.workflow_run_id:
            raise RuntimeError("loadRawItem must be invoked from a Temporal workflow")

        with tenant_tx(self.db, tenant_uuid) as conn:
            row = RawItemRepo(
                conn,
                tenant_uuid,
            ).claim_for_processing(
                raw_item_id=raw_uuid,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
            )

            result = {
                "rawItemId": str(row["id"]),
                "tenantId": str(row["tenant_id"]),
                "sourceType": row["source_type"],
                "contentHash": row["content_hash"],
                "payloadRef": row["s3_uri"],
                "subjectKeyId": (
                    str(row["subject_key_id"])
                    if row["subject_key_id"] is not None
                    else None
                ),
            }

        validate_payload(
            result,
            "loaded-raw-item.schema.json",
        )

        activity.logger.info(
            "Claimed raw item %s for workflow %s",
            raw_item_id,
            info.workflow_id,
        )

        return result


class DeadLetterActivities:
    def __init__(self, db: Database) -> None:
        self.db = db

    @activity.defn(name="recordDeadLetter")
    def record_dead_letter(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        validate_payload(
            payload,
            "dead-letter-input.schema.json",
        )

        tenant_id = UUID(payload["tenantId"])
        raw_item_id = UUID(payload["rawItemId"])

        with tenant_tx(self.db, tenant_id) as conn:
            record, created = DeadLetterRepo(
                conn,
                tenant_id,
            ).record_failure(
                raw_item_id=raw_item_id,
                workflow_id=payload["workflowId"],
                workflow_run_id=payload["workflowRunId"],
                failure_stage=payload["failureStage"],
                failure_type=payload["failureType"],
                failure_message=payload["failureMessage"],
            )

        activity.logger.info(
            "DLQ record %s for workflow %s (created=%s)",
            record["id"],
            payload["workflowId"],
            created,
        )

        return {
            "deadLetterId": str(record["id"]),
            "created": created,
        }


class TenantConcurrencyActivities:
    def __init__(self, db: Database) -> None:
        self.db = db

    @activity.defn(name="acquireTenantSlot")
    def acquire_tenant_slot(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = UUID(payload["tenantId"])

        with tenant_tx(self.db, tenant_id) as conn:
            acquired = TenantConcurrencyRepo(conn, tenant_id).acquire(
                workflow_id=payload["workflowId"],
                workflow_run_id=payload["workflowRunId"],
                max_concurrency=payload.get("maxConcurrency", 5),
                lease_seconds=payload.get("leaseSeconds", 90),
            )

        return {"acquired": acquired}

    @activity.defn(name="renewTenantSlot")
    def renew_tenant_slot(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = UUID(payload["tenantId"])

        with tenant_tx(self.db, tenant_id) as conn:
            renewed = TenantConcurrencyRepo(conn, tenant_id).renew(
                workflow_id=payload["workflowId"],
                workflow_run_id=payload["workflowRunId"],
                lease_seconds=payload.get("leaseSeconds", 90),
            )

        return {"renewed": renewed}

    @activity.defn(name="releaseTenantSlot")
    def release_tenant_slot(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = UUID(payload["tenantId"])

        with tenant_tx(self.db, tenant_id) as conn:
            released = TenantConcurrencyRepo(conn, tenant_id).release(
                workflow_id=payload["workflowId"],
                workflow_run_id=payload["workflowRunId"],
            )

        return {"released": released}


class ProcessedResultActivities:
    def __init__(self, db: Database) -> None:
        self.db = db

    @activity.defn(name="persistResult")
    def persist_result(
        self,
        item: dict[str, Any],
    ) -> dict[str, Any]:
        # Validate the complete result before writing to the database.
        validate_payload(
            item,
            "resolved-raw-item.schema.json",
        )

        tenant_id = UUID(item["tenantId"])
        raw_item_id = UUID(item["rawItemId"])

        info = activity.info()

        if not info.workflow_id or not info.workflow_run_id:
            raise RuntimeError("persistResult must be invoked from a Temporal workflow")

        with tenant_tx(self.db, tenant_id) as conn:
            ProcessedResultRepo(
                conn,
                tenant_id,
            ).persist(
                raw_item_id=raw_item_id,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
                result=item,
            )

        activity.logger.info(
            "Persisted result and completed raw item %s for workflow %s",
            raw_item_id,
            info.workflow_id,
        )

        return {
            "rawItemId": str(raw_item_id),
            "status": "processed",
        }


class UnderstandingActivities:
    """Idempotent Task 7 activity that runs the ticket understanding pipeline."""

    def __init__(
        self,
        db: Database,
        *,
        store: Any | None = None,
        pipeline_factory: Any | None = None,
    ) -> None:
        self.db = db
        self.store = store
        self.pipeline_factory = pipeline_factory

    @activity.defn(name="understandSupportTicket")
    def understand_support_ticket(self, payload: dict[str, Any]) -> dict[str, Any]:
        from memory.understanding import UnderstandingPipeline

        tenant_id = UUID(str(payload["tenantId"]))
        raw_item_id = UUID(str(payload["rawItemId"]))

        if self.pipeline_factory is not None:
            pipeline = self.pipeline_factory(self.db, self.store)
        else:
            store = self.store if self.store is not None else S3RawStore()
            pipeline = UnderstandingPipeline(self.db, store)
        result = pipeline.process_raw_item(tenant_id, raw_item_id)
        output = result.to_dict()
        activity.logger.info(
            "Understood raw item %s: %s claims persisted",
            raw_item_id,
            len(output["persisted_claim_ids"]),
        )
        return output
