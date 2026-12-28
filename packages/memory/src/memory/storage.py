import hashlib
import os
import re
from datetime import UTC, datetime
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import ClientError  # type: ignore[import-untyped]


class S3RawStore:
    def __init__(self) -> None:
        self.bucket = os.environ["S3_BUCKET"]

        self.client = boto3.client(
            "s3",
            endpoint_url=f"http://localhost:{os.getenv('MINIO_API_PORT', '9000')}",
            aws_access_key_id=os.environ["MINIO_ROOT_USER"],
            aws_secret_access_key=os.environ["MINIO_ROOT_PASSWORD"],
            region_name="us-east-1",
            config=Config(s3={"addressing_style": "path"}),
        )

    def put(
        self,
        tenant_id: UUID,
        source_type: str,
        occurred_at: datetime,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> tuple[str, str]:
        """Store content by SHA-256 and return (content_hash, payload_ref)."""

        if not content:
            raise ValueError("Raw content cannot be empty")

        if not re.fullmatch(r"[a-zA-Z0-9_-]+", source_type):
            raise ValueError("Invalid source_type")

        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")

        content_hash = hashlib.sha256(content).hexdigest()
        timestamp = occurred_at.astimezone(UTC)

        key = f"{tenant_id}/{source_type}/{timestamp:%Y/%m}/{content_hash}"

        try:
            existing = self.client.head_object(
                Bucket=self.bucket,
                Key=key,
            )
            stored_hash = existing.get("Metadata", {}).get("sha256")

            if stored_hash != content_hash:
                raise RuntimeError(f"Existing object failed hash verification: {key}")

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")

            if (
                error_code not in ("404", "NoSuchKey", "NotFound")
                and status_code != 404
            ):
                raise

            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=content,
                ContentType=content_type,
                Metadata={"sha256": content_hash},
            )

        payload_ref = f"s3://{self.bucket}/{key}"

        return content_hash, payload_ref

    def get(
        self,
        payload_ref: str,
        expected_hash: str | None = None,
    ) -> bytes:
        """Retrieve raw content and verify its SHA-256 hash."""

        parsed = urlsplit(payload_ref)

        if parsed.scheme != "s3" or parsed.netloc != self.bucket:
            raise ValueError("Invalid or unexpected S3 payload reference")

        key = parsed.path.lstrip("/")

        if not key:
            raise ValueError("S3 object key cannot be empty")

        response = self.client.get_object(
            Bucket=self.bucket,
            Key=key,
        )

        content = cast(bytes, response["Body"].read())

        if not content:
            raise ValueError("Stored raw content is empty")

        actual_hash = hashlib.sha256(content).hexdigest()
        stored_hash = response.get("Metadata", {}).get("sha256")

        if stored_hash != actual_hash:
            raise RuntimeError("Stored object SHA-256 verification failed")

        if expected_hash is not None and actual_hash != expected_hash:
            raise RuntimeError("Raw item content hash does not match database")

        return content
