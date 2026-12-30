import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import load_dotenv

# Load environment before initializing database-dependent components.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

from memory import Database  # noqa: E402
from temporalio.client import Client  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from workers.temporal_python.activities import (  # noqa: E402
    DeadLetterActivities,
    ProcessedResultActivities,
    RawItemActivities,
    TenantConcurrencyActivities,
    UnderstandingActivities,
    resolve_entities,
    understand_raw_item,
)


async def main() -> None:
    address = os.getenv("TEMPORAL_ADDRESS", "localhost:7233")

    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is missing from the project environment.")

    db = Database()

    raw_item_activities = RawItemActivities(db)
    processed_result_activities = ProcessedResultActivities(db)
    dlq_activities = DeadLetterActivities(db)
    concurrency_activities = TenantConcurrencyActivities(db)
    understanding_activities = UnderstandingActivities(db)

    activity_executor = ThreadPoolExecutor(max_workers=4)

    try:
        client = await Client.connect(
            address,
            namespace="default",
        )

        worker = Worker(
            client,
            task_queue="ci-python-activities",
            activities=[
                raw_item_activities.load_raw_item,
                understand_raw_item,
                resolve_entities,
                processed_result_activities.persist_result,
                dlq_activities.record_dead_letter,
                concurrency_activities.acquire_tenant_slot,
                concurrency_activities.renew_tenant_slot,
                concurrency_activities.release_tenant_slot,
                understanding_activities.understand_support_ticket,
            ],
            activity_executor=activity_executor,
        )

        print(f"Python worker connected to {address}")
        print("Task queue: ci-python-activities")
        print("Raw item activity: loadRawItem registered")
        print("Result activity: persistResult registered")
        print("DLQ activity: recordDeadLetter registered")
        print("Concurrency activities: acquire, renew, release registered")
        print("Understanding activity: understandSupportTicket registered")

        await worker.run()
    finally:
        activity_executor.shutdown(wait=True)
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
