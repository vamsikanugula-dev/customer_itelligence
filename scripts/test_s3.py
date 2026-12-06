import boto3
from botocore.config import Config
from dotenv import dotenv_values

env = dotenv_values(".env")

s3 = boto3.client(
    "s3",
    endpoint_url=f"http://localhost:{env.get('MINIO_API_PORT', '9000')}",
    aws_access_key_id=env["MINIO_ROOT_USER"],
    aws_secret_access_key=env["MINIO_ROOT_PASSWORD"],
    region_name="us-east-1",
    config=Config(s3={"addressing_style": "path"}),
)

response = s3.list_buckets()
print("S3 connection successful")
print("Existing buckets:", [b["Name"] for b in response.get("Buckets", [])])
