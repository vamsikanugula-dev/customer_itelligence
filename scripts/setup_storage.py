import os
from pathlib import Path

import boto3
from botocore.config import Config
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

s3 = boto3.client(
    "s3",
    endpoint_url=f"http://localhost:{os.getenv('MINIO_API_PORT', '9000')}",
    aws_access_key_id=os.environ["MINIO_ROOT_USER"],
    aws_secret_access_key=os.environ["MINIO_ROOT_PASSWORD"],
    region_name="us-east-1",
    config=Config(s3={"addressing_style": "path"}),
)

bucket = os.environ["S3_BUCKET"]

existing = [b["Name"] for b in s3.list_buckets().get("Buckets", [])]

if bucket not in existing:
    s3.create_bucket(Bucket=bucket)
    print(f"Created bucket: {bucket}")
else:
    print(f"Bucket already exists: {bucket}")

print("Storage setup complete.")
