from datetime import UTC, datetime
from uuid import uuid4

from dotenv import load_dotenv
from memory import S3RawStore

load_dotenv()

store = S3RawStore()

tenant_id = uuid4()
occurred_at = datetime.now(UTC)
content = b"Customer reported a payment processing issue."

hash1, ref1 = store.put(tenant_id, "ticket", occurred_at, content)

hash2, ref2 = store.put(tenant_id, "ticket", occurred_at, content)

assert hash1 == hash2
assert ref1 == ref2

print("First upload:", ref1)
print("Second upload:", ref2)
print("Same content hash:", hash1 == hash2)
print("Idempotent object key:", ref1 == ref2)
