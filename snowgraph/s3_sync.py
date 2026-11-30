import json
from pathlib import Path


def sync_public_bucket(bucket: str, prefix: str, dest: Path) -> None:
    """Download objects from an S3 bucket using explicit credentials.

    Mirrors the bucket/prefix into the provided destination directory.
    Credentials are required via a root-level config.json.

    Parameters:
        bucket: S3 bucket name (e.g., "snowplow-complete-benchmarks")
        prefix: optional key prefix to limit scope (may be "")
        dest: local directory where files will be saved
    """
    try:
        import boto3
        from botocore.config import Config as BotoConfig
    except Exception as e:
        raise RuntimeError(
            "boto3 is required to sync from S3. Please install it: pip install boto3"
        ) from e

    dest.mkdir(parents=True, exist_ok=True)

    # Require project-level credentials from config.json (root)
    # Supported formats (new preferred first):
    #  - {"s3_access_key": "...", "s3_secret_key": "...", "s3_url": "https://example.com"}
    #  - {"aws_access_key_id": "...", "aws_secret_access_key": "...", "region": "us-east-1"}
    root = Path.cwd()
    cfg_file = root / "config.json"
    if not cfg_file.exists():
        raise RuntimeError(
            "Missing credentials: config.json not found in project root. Snowgraph does not attempt anonymous access."
        )

    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(f"Failed to parse credentials file {cfg_file}: {e}") from e

    # Preferred new keys
    key = cfg.get("s3_access_key") or cfg.get("aws_access_key_id") or cfg.get("access_key")
    sec = cfg.get("s3_secret_key") or cfg.get("aws_secret_access_key") or cfg.get("secret_key")
    endpoint_url = cfg.get("s3_url") or cfg.get("endpoint_url")
    region = cfg.get("region") or cfg.get("region_name") or "us-east-1"

    if not key or not sec:
        raise RuntimeError(
            "config.json is missing required S3 credentials: 's3_access_key'/'s3_secret_key' (or aws_* equivalents)."
        )

    session = boto3.session.Session(
        aws_access_key_id=key,
        aws_secret_access_key=sec,
        region_name=region,
    )
    client_kwargs = {}
    if endpoint_url:
        # Custom S3-compatible endpoint (e.g., MinIO, Ceph, or vendor endpoint)
        client_kwargs["endpoint_url"] = endpoint_url
        client_kwargs["config"] = BotoConfig(signature_version="s3v4")

    s3 = session.client("s3", **client_kwargs)

    paginator = s3.get_paginator("list_objects_v2")
    pagination_config = {"PageSize": 1000}

    kwargs = {"Bucket": bucket, "Prefix": prefix or ""}

    for page in paginator.paginate(**kwargs, PaginationConfig=pagination_config):
        contents = page.get("Contents", [])
        for obj in contents:
            key = obj["Key"]
            # skip "directories"
            if key.endswith("/"):
                continue
            target = dest / key
            target.parent.mkdir(parents=True, exist_ok=True)

            # If file exists with same size, skip
            size = obj.get("Size")
            if target.exists() and size is not None and target.stat().st_size == size:
                continue

            s3.download_file(bucket, key, str(target))
