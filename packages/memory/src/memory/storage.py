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
        encrypt_key: bytes | None = None,
        subject_key_id: UUID | None = None,
    ) -> tuple[str, str]:
        """Store content by SHA-256 and return (content_hash, payload_ref).

        When ``encrypt_key`` is supplied, the stored object is AES-GCM
        ciphertext of the content and the metadata records the subject key.
        """

        if not content:
            raise ValueError("Raw content cannot be empty")

        if not re.fullmatch(r"[a-zA-Z0-9_-]+", source_type):
            raise ValueError("Invalid source_type")

        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")

        content_hash = hashlib.sha256(content).hexdigest()
        body = content
        metadata = {"sha256": content_hash}
        if encrypt_key is not None:
            from .keys import encrypt_payload

            body = encrypt_payload(content, encrypt_key)
            metadata["encrypted"] = "true"
            if subject_key_id is not None:
                metadata["subject_key_id"] = str(subject_key_id)
        timestamp = occurred_at.astimezone(UTC)
        if encrypt_key is not None and subject_key_id is not None:
            encryption_context = f"key-{subject_key_id}"
        elif encrypt_key is not None:
            encryption_context = "encrypted"
        else:
            encryption_context = "plain"

        key = (
            f"{tenant_id}/{source_type}/{timestamp:%Y/%m}/"
            f"{content_hash}/{encryption_context}"
        )
        expected_encrypted = encrypt_key is not None
        expected_key_id = (
            str(subject_key_id)
            if expected_encrypted and subject_key_id is not None
            else None
        )

        try:
            existing = self.client.head_object(
                Bucket=self.bucket,
                Key=key,
            )
            stored_metadata = existing.get("Metadata", {})
            stored_hash = stored_metadata.get("sha256")
            stored_encrypted = stored_metadata.get("encrypted") == "true"
            stored_key_id = stored_metadata.get("subject_key_id")

            if stored_hash != content_hash:
                raise RuntimeError(f"Existing object failed hash verification: {key}")
            if (
                stored_encrypted != expected_encrypted
                or stored_key_id != expected_key_id
            ):
                raise RuntimeError(
                    f"Existing object encryption metadata does not match: {key}"
                )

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
                Body=body,
                ContentType=content_type,
                Metadata=metadata,
            )

        payload_ref = f"s3://{self.bucket}/{key}"

        return content_hash, payload_ref

    def delete(self, payload_ref: str) -> None:
        """Delete one stored object (used by the deletion worker).

        Raises when the reference is not in the configured bucket or when S3
        rejects the delete. S3 deletes are idempotent for missing keys.
        """
        parsed = urlsplit(payload_ref)
        if parsed.scheme != "s3" or parsed.netloc != self.bucket:
            raise ValueError("Invalid or unexpected S3 payload reference")
        key = parsed.path.lstrip("/")
        if not key:
            raise ValueError("S3 object key cannot be empty")
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def get(
        self,
        payload_ref: str,
        expected_hash: str | None = None,
        decrypt_key: bytes | None = None,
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

        metadata = response.get("Metadata", {})
        if metadata.get("encrypted") == "true":
            if decrypt_key is None:
                from .keys import KeyDestroyedError

                raise KeyDestroyedError("Encrypted object requires a live key")
            from .keys import decrypt_payload

            content = decrypt_payload(content, decrypt_key)

        actual_hash = hashlib.sha256(content).hexdigest()
        stored_hash = metadata.get("sha256")

        if stored_hash != actual_hash:
            raise RuntimeError("Stored object SHA-256 verification failed")

        if expected_hash is not None and actual_hash != expected_hash:
            raise RuntimeError("Raw item content hash does not match database")

        return content
