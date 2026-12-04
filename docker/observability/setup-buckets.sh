#!/usr/bin/env bash
# 在 MinIO 里创建 Langfuse 需要的 bucket（镜像内没有 mc，改用宿主机 boto3）
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
set -a; . ./.env; set +a

BUCKET="${LANGFUSE_S3_EVENT_UPLOAD_BUCKET:-langfuse}"
ENDPOINT="${MINIO_ENDPOINT:-http://127.0.0.1:9000}"

python3 - "$ENDPOINT" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" "$BUCKET" <<'PY'
import sys, boto3, botocore
endpoint, user, password, bucket = sys.argv[1:5]
s3 = boto3.client(
    "s3",
    endpoint_url=endpoint,
    aws_access_key_id=user,
    aws_secret_access_key=password,
    region_name="us-east-1",
    config=botocore.config.Config(signature_version="s3v4", s3={"addressing_style": "path"}),
)
try:
    s3.create_bucket(Bucket=bucket)
    print(f"created bucket: {bucket}")
except s3.exceptions.BucketAlreadyOwnedByYou:
    print(f"bucket exists: {bucket}")
print("buckets:", [b["Name"] for b in s3.list_buckets()["Buckets"]])
PY
