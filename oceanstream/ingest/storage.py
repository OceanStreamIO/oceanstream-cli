"""The organisation's bucket: list, read, write, with its endpoint and addressing style.

Keys come from ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY`` (the run's Secret). The
endpoint and the addressing style come from the spec, and are passed explicitly: a CloudFerro
bucket takes virtual-host addressing, an EDITO MinIO bucket path-style.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .spec import StorageSpec

# Read with fsspec (stac.publish) and by process_from_raw.py's S3 backend.
ADDRESSING_ENV = "OCEANSTREAM_S3_ADDRESSING_STYLE"
ENDPOINT_ENV = "OCEANSTREAM_S3_ENDPOINT"


def client(storage: StorageSpec) -> Any:
    """A boto3 S3 client on the bucket's endpoint, with its addressing style."""
    import boto3  # noqa: PLC0415 - optional dependency (ingest extra)
    from botocore.config import Config  # noqa: PLC0415

    key, secret = os.environ.get("AWS_ACCESS_KEY_ID"), os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not (key and secret):
        raise RuntimeError(
            "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY must hold the bucket's keys"
        )
    return boto3.client(
        "s3",
        endpoint_url=storage.endpoint,
        region_name=storage.region or None,
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": storage.addressing},
            retries={"max_attempts": 8, "mode": "standard"},
        ),
    )


def fsspec_env(storage: StorageSpec) -> dict[str, str]:
    """Environment for code that reaches the bucket through fsspec (s3fs)."""
    env = {ENDPOINT_ENV: storage.endpoint, ADDRESSING_ENV: storage.addressing}
    if storage.region:
        env["AWS_DEFAULT_REGION"] = storage.region
    return env


def iter_objects(s3: Any, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    """(key, size) of every object under *prefix* (a folder: a slash is added)."""
    prefix = prefix.rstrip("/") + "/"
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith("/"):
                yield obj["Key"], int(obj["Size"])


def head_bytes(s3: Any, bucket: str, key: str, n: int = 16) -> bytes:
    """The first *n* bytes of an object."""
    data: bytes = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{n - 1}")["Body"].read()
    return data


def exists(s3: Any, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except Exception as e:  # botocore ClientError 404, or a fake's KeyError
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound") or isinstance(e, KeyError):
            return False
        raise
    return True


def download(  # noqa: PLR0913
    s3: Any, bucket: str, keys: list[str], dest: Path, *, strip: str = "", workers: int = 8
) -> int:
    """Download *keys* under *dest*, each at its key minus the *strip* prefix; returns bytes."""
    dest.mkdir(parents=True, exist_ok=True)
    strip = strip.rstrip("/") + "/" if strip else ""

    def one(key: str) -> int:
        rel = key[len(strip) :] if strip and key.startswith(strip) else key.rsplit("/", 1)[-1]
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        s3.download_file(bucket, key, str(target))
        return target.stat().st_size

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return sum(pool.map(one, keys))


def _tree(local: Path, prefix: str) -> list[tuple[Path, str]]:
    """Every file under *local*, with its key under *prefix*."""
    prefix = prefix.rstrip("/")
    files = sorted(p for p in Path(local).rglob("*") if p.is_file())
    return [(p, f"{prefix}/{p.relative_to(local).as_posix()}") for p in files]


def upload_tree(
    s3: Any, bucket: str, local: Path, prefix: str, workers: int = 16
) -> tuple[int, int]:
    """Upload every file under *local* to *prefix*/<relative path>; returns (files, bytes)."""
    files = _tree(local, prefix)

    def one(file: tuple[Path, str]) -> int:
        path, key = file
        s3.upload_file(str(path), bucket, key)
        return path.stat().st_size

    with ThreadPoolExecutor(max_workers=workers) as pool:
        sizes = list(pool.map(one, files))
    return len(files), sum(sizes)


def remove_others(
    s3: Any, bucket: str, prefix: str, keep: set[str], workers: int = 16
) -> int:
    """Delete every object under *prefix*/ whose key is not in *keep*; returns how many."""
    stale = [key for key, _ in iter_objects(s3, bucket, prefix) if key not in keep]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda key: s3.delete_object(Bucket=bucket, Key=key), stale))
    return len(stale)


def replace_tree(s3: Any, bucket: str, local: Path, prefix: str) -> tuple[int, int, int]:
    """Upload *local* to *prefix*, then delete what an earlier run left there that this one did
    not write, so the folder holds this run's output only. Returns (files, bytes, removed)."""
    files, size = upload_tree(s3, bucket, local, prefix)
    removed = remove_others(s3, bucket, prefix, {key for _, key in _tree(local, prefix)})
    return files, size, removed


def get_json(s3: Any, bucket: str, key: str) -> dict[str, Any] | None:
    if not exists(s3, bucket, key):
        return None
    data: dict[str, Any] = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    return data


def put_json(s3: Any, bucket: str, key: str, data: Any) -> None:
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=(json.dumps(data, indent=1) + "\n").encode(),
        ContentType="application/json",
    )
